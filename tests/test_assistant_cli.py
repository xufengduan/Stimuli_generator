import csv
import json
from pathlib import Path
import sys
from threading import Event, Thread
import time

import pytest

from stimulus_generator.assistant_cli import AssistantCliClient, AssistantCliError, CodeBuddyCli
from stimulus_generator.stimmas_cli import main


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/active-passive.json"


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    capture = tmp_path / "calls.jsonl"
    monkeypatch.setenv("STIMMAS_TEST_CALLS", str(capture))
    monkeypatch.setenv("PATH", str(tmp_path))
    executable = tmp_path / "codex"
    executable.write_text(f"#!{sys.executable}\n" + '''
import json
import os
from pathlib import Path
import sys
import time

if "--version" in sys.argv:
    print("codex-cli 1.2.3")
    sys.exit(0)
path = Path(os.environ["STIMMAS_TEST_CALLS"])
schema = json.loads(Path(sys.argv[sys.argv.index("--output-schema") + 1]).read_text())
fields = schema["required"]
prompt = sys.stdin.read()
turns = path.read_text().splitlines() if path.exists() else []
with path.open("a") as log:
    log.write(json.dumps({"fields": fields, "prompt": prompt, "cwd": str(Path.cwd())}) + "\\n")
if os.getenv("STIMMAS_TEST_PAUSE"):
    time.sleep(30)
if os.getenv("STIMMAS_TEST_FAIL") == str(len(turns) + 1):
    sys.stderr.write("Unauthorized: please log in")
    sys.exit(1)
if "Verb" in fields:
    passed = "'failed_fields': ['SameMeaning']" in prompt
    result = dict(zip(fields, ["wash", "Nora", "Nora washes the mug.", "The mug is washed by Nora."]
                      if passed else ["fold", "Maya", "Maya folds the towel.", "The shirt is folded by Maya."]))
elif "SameMeaning" in fields:
    result = {key: key != "SameMeaning" or "mug" in prompt for key in fields}
else:
    result = {key: 9 for key in fields}
Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(json.dumps(result))
sys.stderr.write("model: fake-model\\n")
''', encoding="utf-8")
    executable.chmod(0o755)
    return capture


def _args(output, *extra):
    return ["generate", "--batch-size", "1", "--config", str(EXAMPLE), "--assistant", "codex", "--output-dir", str(output), *extra]


def test_roles_get_independent_calls_and_explicit_rejection_memory(tmp_path, fake_codex):
    output = tmp_path / "result"
    assert main(_args(output, "--limit", "1")) == 0
    calls = [json.loads(line) for line in fake_codex.read_text().splitlines()]
    assert len({call["cwd"] for call in calls}) == len(calls) == 5
    assert "Alice eats an apple" in calls[0]["prompt"]
    assert "'failed_fields': ['SameMeaning']" in calls[2]["prompt"]
    assert all("Alice eats an apple" not in calls[index]["prompt"] for index in (1, 3, 4))
    assert "Maya folds" not in calls[4]["prompt"]
    assert "Nora washes" in calls[4]["prompt"]
    with (output / "materials.detailed.csv").open(encoding="utf-8-sig") as csv_file:
        row, = csv.DictReader(csv_file)
    assert row["Name"] == "Nora" and row["score_Fluency"] == "9"
    manifest = json.loads((output / "run.json").read_text())
    assert manifest["observed_models"] == ["fake-model"]
    assert manifest["assistant_version"] == "1.2.3"


def test_researcher_can_stop_after_review_without_losing_item(tmp_path, fake_codex, monkeypatch):
    answers = iter(["yes", "no"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    output = tmp_path / "review"
    assert main(_args(output, "--review")) == 130
    run = json.loads((output / "run.json").read_text())
    assert (run["status"], run["completed_items"], run["requested_items"]) == ("stopped", 1, 5)
    assert (output / "materials.csv").is_file()


def test_login_failure_ends_batch_and_exports_prior_items(tmp_path, fake_codex, monkeypatch):
    monkeypatch.setenv("STIMMAS_TEST_FAIL", "6")
    output = tmp_path / "failure"
    assert main(_args(output)) == 1
    run = json.loads((output / "run.json").read_text())
    assert (run["status"], run["completed_items"], run["calls"]) == ("failed", 1, 6)
    assert "valid login" in run["error"]
    assert (output / "materials.csv").is_file()


def test_codebuddy_reports_login_required_even_with_exit_status_zero(tmp_path):
    with pytest.raises(AssistantCliError, match="valid login"):
        CodeBuddyCli().result(tmp_path, b"Authentication required. Please use /login command", b"")


def test_codebuddy_extracts_structured_output(tmp_path):
    data, model = CodeBuddyCli().result(tmp_path, b'{"structured_output":{"passed":true},"model":"demo"}', b"")
    assert data == {"passed": True} and model == "demo"


def test_cancel_in_flight_cli_without_retrying(fake_codex, monkeypatch):
    monkeypatch.setenv("STIMMAS_TEST_PAUSE", "1")
    stop = Event()
    client = AssistantCliClient("codex", stop_event=stop)
    results = []
    worker = Thread(target=lambda: results.append(client.generate_completion("study", {"test": {"type": "boolean"}})))
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while (not fake_codex.exists() or not fake_codex.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert fake_codex.exists()
    finally:
        stop.set()
        worker.join(timeout=5)
    assert not worker.is_alive() and client.calls == 1
    assert results == [{"error": "Stopped by user"}]
    assert not Path(json.loads(fake_codex.read_text())["cwd"]).exists()
