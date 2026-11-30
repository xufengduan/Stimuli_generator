"""Local stdio tools for running StimMAS from an assistant desktop client."""

import argparse
import atexit
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from time import time
from typing import Any, Literal
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .stimmas_cli import validate_study


@dataclass
class Batch:
    process: subprocess.Popen
    directory: Path
    requested_items: int
    run_mode: str
    stop_requested: bool = False

    def status(self):
        output = self.directory / "results"
        run = output / "run.json"
        if run.is_file():
            report = json.loads(run.read_text(encoding="utf-8"))
            report["run_mode"] = self.run_mode
            report["files"] = {name: str(output / name) for name in (
                "study.json", "run.json", "materials.csv", "materials.detailed.csv") if (output / name).is_file()}
            return report
        progress = output / "progress.json"
        progress_data = json.loads(progress.read_text(encoding="utf-8")) if progress.is_file() else {}
        stage = progress_data.get("stage")
        if stage:
            stage["seconds"] = int(max(0, time() - stage.pop("started_at")))
        exit_code = self.process.poll()
        status = ("stopping" if self.stop_requested else "running") if exit_code is None else (
            "stopped" if self.stop_requested else "failed")
        return {"status": status, "exit_code": exit_code,
                "completed_items": progress_data.get("completed_items", 0), "requested_items": self.requested_items,
                "run_mode": self.run_mode, "stage": stage,
                "log": str(self.directory / "batch.log")}


def study_id(study):
    # Preserve evaluation order as well as the study data for individual validation and rating.
    payload = [study, list(study['validator']), list(study['scorer'])]
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return sha256(text.encode('utf-8')).hexdigest()


def create_server(output_root):
    server = FastMCP("StimMAS")
    batches = {}

    @atexit.register
    def stop_active_batches():
        for batch in batches.values():
            if batch.process.poll() is None:
                batch.process.terminate()

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def preview_study(study: dict[str, Any]) -> dict[str, Any]:
        """Validate a study and return its preview ID without making any generation calls."""
        study = validate_study(study)
        return {"study": study, "preview_id": study_id(study)}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    def start_batch(study: dict[str, Any], assistant: Literal["codex", "codebuddy"],
                    run_mode: Literal["reviewed", "auto_research"], preview_id: str | None = None,
                    limit: int | None = None, model: str | None = None) -> dict[str, Any]:
        """Run a user-approved preview, or use auto_research when the user delegated the study and generation."""
        study = validate_study(study)
        if run_mode == "reviewed" and preview_id != study_id(study):
            raise ValueError("Preview the exact study and obtain the researcher's approval before starting.")
        if limit is not None and limit < 1:
            raise ValueError("Pilot limit must be positive.")
        batch_id = uuid4().hex
        directory = output_root / batch_id
        directory.mkdir(parents=True, exist_ok=False)
        config = directory / "requested-study.json"
        config.write_text(json.dumps(study, ensure_ascii=False), encoding="utf-8")
        module = f"{__package__}.stimmas_cli" if __package__ else "stimmas_cli"
        command = [sys.executable, "-m", module, "generate", "--config", str(config),
                   "--assistant", assistant, "--output-dir", str(directory / "results")]
        if limit is not None:
            command += ["--limit", str(limit)]
        if model is not None:
            command += ["--model=" + model]
        cwd = Path(__file__).resolve().parent
        with (directory / "batch.log").open("wb") as log:
            process = subprocess.Popen(command, cwd=cwd.parent if __package__ else cwd,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        requested = min(study["items"], limit) if limit is not None else study["items"]
        batches[batch_id] = Batch(process, directory, requested, run_mode)
        return {"batch_id": batch_id, "requested_items": requested, "status": "started", "run_mode": run_mode}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def batch_status(batch_id: str) -> dict[str, Any]:
        """Check a batch from this connection and get local result files when ready."""
        if batch_id not in batches:
            raise ValueError("Unknown batch ID for this connection.")
        return batches[batch_id].status()

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    def cancel_batch(batch_id: str) -> dict[str, Any]:
        """Stop an active batch and let StimMAS export any completed items."""
        if batch_id not in batches:
            raise ValueError("Unknown batch ID for this connection.")
        batch = batches[batch_id]
        if batch.process.poll() is None:
            batch.stop_requested = True
            batch.process.terminate()
        return batch.status()

    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=Path.home() / 'StimMAS' / 'runs')
    args = parser.parse_args(argv)
    create_server(args.output_root.resolve()).run(transport="stdio")


if __name__ == "__main__":
    main()
