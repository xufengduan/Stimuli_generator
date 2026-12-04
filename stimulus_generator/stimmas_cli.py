"""Preview and run a versioned StimMAS research design from a terminal."""

import argparse
from contextlib import redirect_stdout
import json
from multiprocessing import Value
from pathlib import Path
import signal
import sys
from threading import Event
from time import monotonic, time

from .assistant_cli import ADAPTERS, AssistantCliError


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def load_study(path):
    return validate_study(json.loads(path.read_text(encoding="utf-8-sig")))


def validate_study(study):
    if not isinstance(study, dict) or type(study.get("version")) is not int or study["version"] != 1:
        raise ValueError("Study must be a JSON object with version 1.")
    if not _text(study.get("design")) or type(study.get("items")) is not int or study["items"] < 1:
        raise ValueError("Study needs a nonempty design and a positive integer item count.")
    fields = study.get("fields")
    if not isinstance(fields, list) or not fields or not all(map(_text, fields)) or len(set(fields)) != len(fields) or "error" in fields:
        raise ValueError("Use a list of unique nonempty stimulus fields. 'error' is reserved.")
    elements = study.get("unique_elements", [])
    if not isinstance(elements, list) or any(field not in fields for field in elements) or len(set(elements)) != len(elements):
        raise ValueError("Unique elements must be distinct members of fields.")
    examples = study.get("examples", [])
    if not isinstance(examples, list) or any(not isinstance(item, dict) or set(item) != set(fields) or
                                           not all(map(_text, item.values())) for item in examples):
        raise ValueError("Each example must provide nonempty text for exactly the study fields.")
    for key in ("validator", "scorer"):
        section = study.get(key)
        if not isinstance(section, dict) or not section or not all(map(_text, section)) or "error" in section:
            raise ValueError(f"Study needs named {key} rules. 'error' is reserved.")
    if not all(map(_text, study["validator"].values())):
        raise ValueError("Give each validation criterion a text description.")
    for scale in study["scorer"].values():
        if (not isinstance(scale, dict) or not _text(scale.get("description")) or
                type(scale.get("minimum")) is not int or type(scale.get("maximum")) is not int or
                not 0 <= scale["minimum"] < scale["maximum"]):
            raise ValueError("Each score needs a description and nonnegative integer bounds in ascending order.")
    for key in ("individual_validation", "individual_scoring"):
        if key in study and type(study[key]) is not bool:
            raise ValueError(f"{key} must be true or false.")
    return study


def _settings(study, args, stop_event):
    elements = study.get("unique_elements", [])
    fields = list(dict.fromkeys(elements + study["fields"]))
    return {
        "experiment_design": study["design"], "iteration": study["items"], "batch_size": args.batch_size,
        "previous_stimuli": [{field: item[field] for field in fields} for item in study.get("examples", [])],
        "agent_1_properties": {field: {"type": "string", "description": field} for field in fields},
        "agent_2_properties": {name: {"type": "boolean", "description": description}
                               for name, description in study["validator"].items()},
        "agent_3_properties": {name: {"type": "integer", "minimum": scale["minimum"],
                                      "maximum": scale["maximum"], "description": scale["description"]}
                               for name, scale in study["scorer"].items()},
        "avoid_duplication_fields": elements,
        "agent_2_individual_validation": study.get("individual_validation", False),
        "agent_3_individual_scoring": study.get("individual_scoring", False),
        "model_choice": "assistant_cli", "assistant": args.assistant, "modelName": args.model,
        "assistant_timeout": args.timeout, "stop_event": stop_event,
        "current_iteration": Value('i', 0), "total_iterations": Value('i', study["items"]),
    }


def _confirm(question):
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return input(question).strip().lower() in {"yes", "y"}
    except (EOFError, KeyboardInterrupt):
        return False
    finally:
        signal.signal(signal.SIGINT, previous)


def _review_item(record):
    print(json.dumps(record, ensure_ascii=False, indent=2), file=sys.stderr)
    return _confirm("Continue the batch? [y/N; no stops and saves all completed items] ")


def _write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _run(study, args):
    from .backend import create_model_client, generate_stimuli
    from .csv_export import export_csv_pair

    stop_event = Event()
    settings = _settings(study, args, stop_event)
    if args.review:
        print(json.dumps(study, ensure_ascii=False, indent=2), file=sys.stderr)
        if not _confirm("Start the batch with this study? [y/N] "):
            return 0

    directory = args.output_dir
    directory.mkdir(parents=True, exist_ok=False)
    _write_json(directory / "study.json", study)

    def report_stage(name, item):
        _write_json(directory / "progress.json", {"completed_items": item - 1, "requested_items": study["items"],
                                                  "stage": {"name": name, "item": item, "started_at": time()}})

    def completed_item(record):
        _write_json(directory / "progress.json", {"completed_items": record["stimulus_id"],
                                                 "requested_items": study["items"]})
        return not args.review or _review_item(record)

    settings["review_item"] = completed_item
    settings["stage_callback"] = report_stage

    def request_stop(*_):
        stop_event.set()

    previous = {signum: signal.signal(signum, request_stop) for signum in (signal.SIGINT, signal.SIGTERM)}
    client, dataframe, failure = None, None, None
    started = monotonic()
    try:
        client = create_model_client(settings["model_choice"], settings)
        with redirect_stdout(sys.stderr):
            dataframe, _ = generate_stimuli(settings, model_client=client)
    except AssistantCliError as exc:
        failure = str(exc)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)

    count = 0 if dataframe is None else len(dataframe)
    validated = fully_scored = 0
    failure = (client.failure if client else None) or failure
    status = "failed" if failure else "stopped" if stop_event.is_set() else "completed" if count == study["items"] else "partial"
    if status == "partial":
        failure = (dataframe["message"].iloc[-1] if count and "message" in dataframe
                   else "The batch ended before reaching the requested item count.")
    if count:
        records = dataframe.to_dict('records')
        criteria = set(settings['agent_2_properties'])
        dimensions = set(settings['agent_3_properties'])
        for record in records:
            checks = record['validation_results']
            ratings = record['scores']
            validated += checks.keys() == criteria and all(value is True for value in checks.values())
            fully_scored += ratings.keys() == dimensions and all(value is not None for value in ratings.values())
        config = {"element_fields": settings["avoid_duplication_fields"],
                  "stimulus_fields": list(settings["agent_1_properties"]),
                  "score_fields": list(settings["agent_3_properties"]),
                  "validation_fields": list(settings["agent_2_properties"])}
        wide, detailed = export_csv_pair(dataframe, config)
        (directory / "materials.csv").write_bytes(wide)
        (directory / "materials.detailed.csv").write_bytes(detailed)
    summary = {"backend": "assistant_cli", "assistant": args.assistant, "requested_model": args.model,
               "assistant_version": client.version if client else None,
               "observed_models": sorted(client.models) if client else [], "calls": client.calls if client else 0,
               "status": status,
               "requested_items": study["items"], "completed_items": count,
               "validated_items": validated, "fully_scored_items": fully_scored,
               "session_strategy": "new session per model call", "temperature_override": None,
               "batch_size": args.batch_size, "timeout_seconds": args.timeout, "elapsed_seconds": round(monotonic() - started, 2), "error": failure}
    _write_json(directory / "run.json", summary)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if status == "completed" else 130 if status == "stopped" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview", help="Validate and print the study without starting a model.")
    generate = commands.add_parser("generate", help="Run a study using an installed assistant CLI.")
    web = commands.add_parser("web", help="Open the local research form with assistant CLI support.")
    web.add_argument("--port", type=int, default=5051)
    for command in (preview, generate):
        command.add_argument("--config", required=True, type=Path)
        command.add_argument("--limit", type=int, help="Cap the batch size for a pilot.")
    generate.add_argument("--batch-size", type=int, default=10, help="Items per model request for each agent.")
    generate.add_argument("--assistant", required=True, choices=ADAPTERS)
    generate.add_argument("--model", help="Model name accepted by the selected CLI.")
    generate.add_argument("--timeout", type=int, default=90, help="Seconds allowed for a single CLI call.")
    generate.add_argument("--output-dir", required=True, type=Path, help="A new directory for the batch artifacts.")
    generate.add_argument("--review", action="store_true", help="Pause before the batch and after each material item.")
    args = parser.parse_args(argv)
    try:
        if args.command == "web":
            from .app import app, socketio

            app.config["LOCAL_ASSISTANTS"] = True
            socketio.run(app, host="127.0.0.1", port=args.port, debug=False,
                         allow_unsafe_werkzeug=True)
            return 0
        study = load_study(args.config)
        if args.limit is not None:
            if args.limit < 1:
                raise ValueError("--limit must be positive.")
            study["items"] = min(study["items"], args.limit)
        if args.command == "preview":
            print(json.dumps(study, ensure_ascii=False, indent=2))
            return 0
        if args.batch_size < 1:
            raise ValueError("--batch-size must be positive.")
        if args.timeout < 1:
            raise ValueError("--timeout must be positive.")
        return _run(study, args)
    except (AssistantCliError, OSError, ValueError) as exc:
        print(f"StimMAS: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
