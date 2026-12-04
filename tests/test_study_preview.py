import re
import json
from pathlib import Path

import pytest

pytest.importorskip("mcp")
from stimulus_generator.stimmas_mcp import format_preview, validate_plugin_study


def test_web_sections_round_trip_with_design_specific_examples():
    root = Path(__file__).resolve().parents[1]
    skill = root / "plugins/stimmas/skills/stimmas"
    original = (root / "static/auto-generate-properties.txt").read_bytes()
    assert (skill / "references/auto-generate-properties.txt").read_bytes() == original
    calls = re.findall(r"```json\n(.*?)\n```", (skill / "SKILL.md").read_text(), re.S)
    prompt, preview = map(json.loads, calls)
    draft = preview["study"]
    study = validate_plugin_study(draft)
    assert prompt["examples"] == study["examples"]
    for row in study["examples"]:
        assert all(value in original.decode() for value in row.values())
    web_prompt = original.decode("utf-8")
    assert study["design"] in web_prompt
    requirements = web_prompt.split("Requirements:\n", 1)[1].split("\n\nScoring Dimensions:", 1)[0]
    dimensions = web_prompt.split("Scoring Dimensions:\n", 1)[1].split("\n</Example>", 1)[0]
    assert study["validator"] == json.loads(requirements)
    assert {key: scale["description"] for key, scale in study["scorer"].items()} == json.loads(dimensions)
    assert validate_plugin_study(study) == study
    preview = format_preview(study)
    assert all(row["supportive_context"] in preview for row in study["examples"])
    del draft["Stimuli Examples"]
    with pytest.raises(ValueError, match="complete example"):
        validate_plugin_study(draft)
