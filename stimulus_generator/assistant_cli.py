"""Run one isolated assistant CLI turn per StimMAS model request."""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
import time


class AssistantCliError(RuntimeError):
    """The batch cannot continue with the configured assistant."""


class RetryableResponseError(RuntimeError):
    """A single turn can be retried without resuming its session."""


def _object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def _decode_object(response):
    def invalid_constant(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Repeated JSON field")
            result[key] = value
        return result

    try:
        value = json.loads(response, object_pairs_hook=unique_keys, parse_constant=invalid_constant)
    except (TypeError, ValueError) as exc:
        raise RetryableResponseError("Assistant returned invalid JSON.") from exc
    if not isinstance(value, dict):
        raise RetryableResponseError("Assistant did not return a JSON object.")
    return value


def _validate(value, properties):
    if value.keys() != properties.keys():
        raise RetryableResponseError("Assistant returned missing or unexpected fields.")
    types = {"string": (str,), "boolean": (bool,), "integer": (int,), "number": (int, float)}
    for key, spec in properties.items():
        item = value[key]
        kind = spec["type"]
        if type(item) not in types[kind]:
            raise RetryableResponseError("Assistant returned a field with the wrong type.")
        if kind == "string" and not item.strip():
            raise RetryableResponseError("Assistant returned an empty stimulus field.")
        if kind in ("integer", "number") and not spec.get("minimum", -float("inf")) <= item <= spec.get("maximum", float("inf")):
            raise RetryableResponseError("Assistant returned a score outside the requested range.")
    return value


class CodexCli:
    executable = "codex"

    def arguments(self, schema, directory, model):
        schema_path = directory / "schema.json"
        schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
        args = ["exec", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
                "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "plugins",
                "--disable", "memories", "--disable", "multi_agent_v2",
                "-c", 'web_search="disabled"', "--output-schema", str(schema_path),
                "--output-last-message", str(directory / "result.json")]
        return args + (["--model", model] if model else []) + ["-"]

    def result(self, directory, stdout, stderr):
        output_file = directory / "result.json"
        if not output_file.is_file():
            raise RetryableResponseError("Codex did not write a final response.")
        if output_file.stat().st_size > OUTPUT_LIMIT:
            raise AssistantCliError("Codex final response exceeded the output limit.")
        model = re.search(rb"^model: ([A-Za-z0-9_.:/-]+)\s*$", stderr, re.MULTILINE)
        return _decode_object(output_file.read_bytes()), model[1].decode() if model else None


class CodeBuddyCli:
    executable = "codebuddy"

    def arguments(self, schema, directory, model):
        config_path = directory / "mcp.json"
        config_path.write_text('{"mcpServers":{}}', encoding="utf-8")
        args = ["-p", "--output-format", "json", "--json-schema",
                json.dumps(schema, ensure_ascii=False), "--tools", "", "--max-turns", "2",
                "--no-session-persistence", "--strict-mcp-config", "--mcp-config", str(config_path)]
        return args + (["--model", model] if model else [])

    def result(self, directory, stdout, stderr):
        if stdout.lstrip().lower().startswith(b"authentication required"):
            raise _failure(stdout + stderr, self.executable)
        envelope = _decode_object(stdout)
        if envelope.get("is_error"):
            raise _failure(stdout + stderr, self.executable)
        value = envelope.get("structured_output", envelope.get("result"))
        if isinstance(value, dict):
            return value, envelope.get("model")
        return _decode_object(value), envelope.get("model")


ADAPTERS = {"codex": CodexCli(), "codebuddy": CodeBuddyCli()}
OUTPUT_LIMIT = 2 * 1024 * 1024


def _failure(output, executable):
    message = output.lower()
    if any(marker in message for marker in (b"not logged in", b"please log in", b"unauthorized", b"401 unauthorized", b"authentication", b"login required")):
        return AssistantCliError(f"{executable} needs a valid login. Sign in using its own CLI.")
    if any(marker in message for marker in (b"usage limit", b"quota", b"insufficient credits")):
        return AssistantCliError(f"{executable} reported a usage or quota limit.")
    if any(marker in message for marker in (b"rate limit", b"429 too many", b"connection reset", b"timed out", b"503 service unavailable")):
        return RetryableResponseError(f"{executable} reported a temporary service error.")
    if any(marker in message for marker in (b"invalid schema", b"invalid_json_schema", b"unexpected argument", b"unknown option")):
        return AssistantCliError(f"{executable} rejected the schema or CLI options. Check its version.")
    return AssistantCliError(f"{executable} failed. Verify its login, model access and installed version.")


def _stop_process(process):
    if os.name == "posix":
        # Stop the process group even if the leader exited before its children.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        process.kill()
    process.wait()


class AssistantCliClient:
    def __init__(self, assistant, model=None, timeout=90, stop_event=None):
        if assistant not in ADAPTERS:
            raise AssistantCliError(f"Unsupported assistant CLI: {assistant}")
        self.adapter = ADAPTERS[assistant]
        self.executable = shutil.which(self.adapter.executable)
        if not self.executable:
            raise AssistantCliError(f"Install {self.adapter.executable} and make it available on PATH.")
        self.version = self._version()
        self.model = model
        self.timeout = timeout
        self.stop_event = stop_event
        self.calls = 0
        self.models = set()
        self.failure = None

    def _version(self):
        try:
            reply = subprocess.run([self.executable, "--version"], stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=5, check=True)
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(rb"\b\d+\.\d+\.\d+(?:[-+.][A-Za-z0-9.-]+)?\b", reply.stdout)
        return match[0].decode() if match else None

    def get_default_params(self):
        return {}

    def generate_completion(self, prompt, properties, params=None):
        if not properties or any(spec.get("type") not in {"string", "boolean", "integer", "number"}
                                 for spec in properties.values()):
            self.failure = "Assistant CLI requires typed stimulus, validation or score fields."
            raise AssistantCliError(self.failure)
        for attempt in range(2):
            if self.stop_event is not None and self.stop_event.is_set():
                return {"error": "Stopped by user"}
            try:
                result, model = self._request(prompt, _object_schema(properties))
                if result is None:
                    return {"error": "Stopped by user"}
                if isinstance(model, str):
                    self.models.add(model)
                return _validate(result, properties)
            except RetryableResponseError as exc:
                if attempt == 1:
                    if all(spec["type"] in {"integer", "number"} for spec in properties.values()):
                        return {"error": str(exc)}
                    self.failure = str(exc)
                    raise AssistantCliError(self.failure) from exc
            except AssistantCliError as exc:
                self.failure = str(exc)
                raise

    def _request(self, prompt, schema):
        with TemporaryDirectory(prefix="stimmas-assistant-") as temporary:
            directory = Path(temporary).resolve()
            args = self.adapter.arguments(schema, directory, self.model)
            with (directory / "stdin").open("w+b") as stdin, (directory / "stdout").open("w+b") as stdout, (directory / "stderr").open("w+b") as stderr:
                stdin.write((prompt + "\n").encode("utf-8"))
                stdin.seek(0)
                try:
                    process = subprocess.Popen([self.executable, *args], cwd=directory, stdin=stdin,
                                               stdout=stdout, stderr=stderr, start_new_session=os.name == "posix")
                except OSError as exc:
                    raise AssistantCliError(f"Could not start {self.adapter.executable}.") from exc
                self.calls += 1
                deadline = time.monotonic() + self.timeout
                try:
                    while process.poll() is None:
                        if self.stop_event is not None and self.stop_event.is_set():
                            return None, None
                        if time.monotonic() >= deadline:
                            raise RetryableResponseError(f"{self.adapter.executable} timed out.")
                        if max(os.fstat(file.fileno()).st_size for file in (stdout, stderr)) > OUTPUT_LIMIT:
                            raise AssistantCliError("Assistant CLI exceeded the output limit.")
                        time.sleep(0.1)
                finally:
                    _stop_process(process)
                stdout.seek(0)
                stderr.seek(0)
                output, diagnostics = stdout.read(OUTPUT_LIMIT + 1), stderr.read(OUTPUT_LIMIT + 1)
                if max(len(output), len(diagnostics)) > OUTPUT_LIMIT:
                    raise AssistantCliError("Assistant CLI exceeded the output limit.")
                if process.returncode != 0:
                    raise _failure(output + diagnostics, self.adapter.executable)
                return self.adapter.result(directory, output, diagnostics)
