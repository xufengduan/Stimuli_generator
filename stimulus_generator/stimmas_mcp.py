"""Local stdio tools for running StimMAS from an assistant desktop client."""

import argparse
import atexit
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep, time
from typing import Annotated, Any, Literal
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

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
        exit_code = self.process.poll()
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


def require_examples(examples):
    if not isinstance(examples, list) or not examples:
        raise ValueError("Provide at least one complete example item in examples. Use the researcher's examples "
                         "or draft a design-specific example and label it as proposed in the preview.")
    for item in examples:
        if not isinstance(item, dict) or not item or not all(
            isinstance(key, str) and key.strip() and isinstance(value, str) and value.strip()
            for key, value in item.items()
        ):
            raise ValueError("Each example needs named fields with nonempty text values.")
    if any(item.keys() != examples[0].keys() for item in examples):
        raise ValueError("Use the same component fields for every example.")


def validate_plugin_study(study):
    study = dict(study)
    sections = {"Experimental Design": "design", "Stimuli Examples": "examples", "Components": "fields",
                "Requirements": "validator", "Scoring Dimensions": "scorer"}
    for section, field in sections.items():
        if section in study:
            if field in study and study[field] != study[section]:
                raise ValueError(f"Conflicting values for {section} and {field}.")
            study[field] = study.pop(section)
    require_examples(study.get("examples"))
    return validate_study(study)


def format_preview(study):
    dimensions = {name: f"{scale['description']} ({scale['minimum']}–{scale['maximum']})"
                  for name, scale in study['scorer'].items()}
    sections = (("Stimuli Examples", study['examples']), ("Components", study['fields']),
                ("Requirements", study['validator']), ("Scoring Dimensions", dimensions))
    return (f"Experimental Design:\n{study['design']}\n\nNumber of items: {study['items']}\n\n"
            + "\n\n".join(f"{title}:\n{json.dumps(value, ensure_ascii=False, indent=2)}"
                           for title, value in sections))


def create_server(output_root):
    server = FastMCP("StimMAS")
    batches = {}
    review_process = None
    review_directory = None
    review_lock = Lock()

    @atexit.register
    def stop_active_batches():
        if review_process is not None and review_process.poll() is None:
            review_process.terminate()
            review_process.wait()
        if review_directory is not None:
            review_directory.cleanup()
        for batch in batches.values():
            if batch.process.poll() is None:
                batch.process.terminate()

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def get_design_prompt(design: str, examples: list[dict[str, str]]) -> dict[str, str]:
        r"""First drafting step for a new study, including fully automatic runs. Supply the researcher's
        examples or draft a complete proposed item in the requested language. Then follow the returned
        instructions and call preview_study. Example arguments:
        {"design": "This experiment investigates whether individuals tend to prefer shorter words in predictive linguistic contexts.\nEach stimulus item consists of a word pair and two sentence contexts:\n- The two words differ in length, with the shorter being an abbreviation of the longer. They are semantically equivalent and commonly used interchangeably in everyday English (e.g., chimp/chimpanzee, math/mathematics, TV/television).\n- Word pairs that form common multi-word expressions (e.g., final exam) are excluded.\n- The target word is omitted at the end of both sentence contexts:\n- One is a neutral context, which does not predict the target word.\n- The other is a supportive context, which strongly predicts the target word.\n- Both contexts are matched in length and plausibility.", "examples": [{"word_pair": "math / mathematics", "neutral_context": "Susan introduced herself as someone who loved…", "supportive_context": "Susan was very bad at algebra, so she hated…"}, {"word_pair": "bike / bicycle", "neutral_context": "Last week John finally bought himself a…", "supportive_context": "For commuting to work, John got a new…"}]}
        """
        require_examples(examples)
        if not design.strip():
            raise ValueError("Provide the experimental design.")
        package = Path(__file__).resolve().parent
        base = (package / "web" if (package / "web").is_dir() else package.parent) if __package__ else package
        template = (base / "static" / "auto-generate-properties.txt").read_text(encoding="utf-8").rstrip()
        inputs = {"{Experimental design}": design, "{Example stimuli}": json.dumps(examples, ensure_ascii=False, indent=2)}
        return {"prompt": re.sub(r"\{Experimental design\}|\{Example stimuli\}", lambda match: inputs[match[0]], template)}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def preview_study(study: dict[str, Any]) -> dict[str, Any]:
        r"""Preview Experimental Design, Stimuli Examples, Components, Requirements and Scoring Dimensions.
        After get_design_prompt, adapt this worked example to the current experiment. Example arguments:
        {"study": {"version": 1, "items": 10, "Experimental Design": "This experiment investigates whether individuals tend to prefer shorter words in predictive linguistic contexts.\nEach stimulus item consists of a word pair and two sentence contexts:\n- The two words differ in length, with the shorter being an abbreviation of the longer. They are semantically equivalent and commonly used interchangeably in everyday English (e.g., chimp/chimpanzee, math/mathematics, TV/television).\n- Word pairs that form common multi-word expressions (e.g., final exam) are excluded.\n- The target word is omitted at the end of both sentence contexts:\n- One is a neutral context, which does not predict the target word.\n- The other is a supportive context, which strongly predicts the target word.\n- Both contexts are matched in length and plausibility.", "Stimuli Examples": [{"word_pair": "math / mathematics", "neutral_context": "Susan introduced herself as someone who loved…", "supportive_context": "Susan was very bad at algebra, so she hated…"}, {"word_pair": "bike / bicycle", "neutral_context": "Last week John finally bought himself a…", "supportive_context": "For commuting to work, John got a new…"}], "Components": ["word_pair", "neutral_context", "supportive_context"], "Requirements": {"Synonymy": "Do the two words convey the same meaning?", "Abbreviation": "Is the shorter word an abbreviation of the longer word?", "Shared morpheme": "Do both words share a common morpheme?", "Not Phrase": "Is neither word part of a multi-word phrase?", "Real Word": "Are both words attested and used in natural English?", "Short-Long Order": "Is the shorter word listed first in the pair?", "Neutral Context Unpredictive": "Is the neutral context truly non-predictive of the target word?", "Supportive Context Predictive": "Does the supportive context reliably elicit the target word?"}, "Scoring Dimensions": {"unpredictability_neutral": {"description": "Degree to which the neutral context fails to predict the target (higher = more unpredictable; from 0 to 10)", "minimum": 0, "maximum": 10}, "predictability_supportive": {"description": "Degree to which the supportive context cues the target (higher = more predictable; from 0 to 10)", "minimum": 0, "maximum": 10}, "word_pair_frequency": {"description": "Frequency with which the two words are used interchangeably(higher = more frequent; from 0 to 10)", "minimum": 0, "maximum": 10}, "word_frequency_short": {"description": "Corpus frequency of the short word(higher = more frequent; from 0 to 10)", "minimum": 0, "maximum": 10}, "word_frequency_long": {"description": "Corpus frequency of the long word(higher = more frequent; from 0 to 10)", "minimum": 0, "maximum": 10}, "neutral_context_plausibility": {"description": "Realism and coherence of the neutral context(higher = more plausible; from 0 to 10)", "minimum": 0, "maximum": 10}, "supportive_context_plausibility": {"description": "Realism and coherence of the supportive context(higher = more plausible; from 0 to 10)", "minimum": 0, "maximum": 10}}}}
        """
        study = validate_plugin_study(study)
        return {"formatted_preview": format_preview(study), "study": study, "preview_id": study_id(study)}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    def open_review(study: dict[str, Any], assistant: Literal["codex", "codebuddy"] = "codex",
                    batch_size: Annotated[int, Field(strict=True, ge=1)] = 10) -> dict[str, str]:
        """Prepare the editable local web form only after the researcher chooses frontend review. Return its URL for display."""
        nonlocal review_process, review_directory
        study = validate_plugin_study(study)
        with review_lock:
            if review_directory is None:
                review_directory = TemporaryDirectory(prefix="stimmas-review-")
            directory = Path(review_directory.name)
            ready = directory / "port"
            if review_process is None or review_process.poll() is not None:
                ready.unlink(missing_ok=True)
                module = f"{__package__}.stimmas_review" if __package__ else "stimmas_review"
                with (directory / "server.log").open("ab") as log:
                    review_process = subprocess.Popen(
                        [sys.executable, "-m", module, str(directory)],
                        cwd=Path(__file__).resolve().parents[1 if __package__ else 0],
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            deadline = monotonic() + 20
            while not ready.exists():
                if review_process.poll() is not None or monotonic() >= deadline:
                    raise RuntimeError(f"Review server unavailable. See {directory / 'server.log'}")
                sleep(0.05)
            session = uuid4()
            review = {"study": study, "assistant": assistant, "batch_size": batch_size}
            (directory / f"{session.hex}.json").write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
            port = int(ready.read_text())
            return {"review_url": f"http://127.0.0.1:{port}/{session}?study=review"}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    def start_batch(
        study: dict[str, Any],
        assistant: Literal["codex", "codebuddy"],
        run_mode: Literal["reviewed", "auto_research"],
        preview_id: str | None = None,
        limit: int | None = None,
        model: str | None = None,
        batch_size: Annotated[int, Field(
            strict=True, ge=1, description="Maximum items processed together in one model request by each agent."
        )] = 10,
    ) -> dict[str, Any]:
        """Start a batch after approval of the exact preview or an explicit choice of fully automatic generation."""
        study = validate_plugin_study(study)
        if run_mode == "reviewed" and preview_id != study_id(study):
            raise ValueError("Preview the exact study and obtain the researcher's approval before starting.")
        if limit is not None and limit < 1:
            raise ValueError("Pilot limit must be positive.")
        requested = study["items"]
        if limit is not None:
            requested = min(requested, limit)
        batch_id = uuid4().hex
        directory = output_root / batch_id
        directory.mkdir(parents=True, exist_ok=False)
        config = directory / "requested-study.json"
        config.write_text(json.dumps(study, ensure_ascii=False), encoding="utf-8")
        module = f"{__package__}.stimmas_cli" if __package__ else "stimmas_cli"
        command = [sys.executable, "-m", module, "generate", "--config", str(config),
                   "--assistant", assistant, "--output-dir", str(directory / "results"),
                   "--limit", str(requested), "--batch-size", str(batch_size)]
        if model is not None:
            command += ["--model=" + model]
        cwd = Path(__file__).resolve().parent
        with (directory / "batch.log").open("wb") as log:
            process = subprocess.Popen(command, cwd=cwd.parent if __package__ else cwd,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        batches[batch_id] = Batch(process, directory, requested, run_mode)
        return {"batch_id": batch_id, "requested_items": requested, "status": "started", "run_mode": run_mode}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def batch_status(batch_id: str) -> dict[str, Any]:
        """Read progress or result files for an existing batch ID on this connection."""
        if batch_id not in batches:
            raise ValueError("Unknown batch ID for this connection.")
        return batches[batch_id].status()

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    def cancel_batch(batch_id: str) -> dict[str, Any]:
        """Stop this batch when the researcher asks to cancel it, and export completed items."""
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
