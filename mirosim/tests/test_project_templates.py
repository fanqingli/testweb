import pytest

from mirosim import ROOT
from mirosim.cli import main
from mirosim.project.workspace import ProjectWorkspace


@pytest.mark.parametrize("template,kind,stage", [
    ("brand", "choice_among_options", "breakout"),
    ("crisis", "likert_scale", "diffusion"),
    ("policy", "stance_enum", "discussion"),
])
def test_template_cli_roundtrip(tmp_path, template, kind, stage):
    directory = ["--dir", str(tmp_path)]
    people = ["--personas", str(ROOT / "examples/personas")]
    assert main(["project", "init", *directory, *people, "--id", "demo", "--title", "试验",
                 "--template", template, "--proposal", "覆盖预填值", "--resolution", "vote"]) == 0
    ws = ProjectWorkspace.open(tmp_path)
    assert ws.attitude_spec.kind == kind and ws.config["resolution"] == "vote"
    assert stage in ws.config["suggested_stages"] and ws.latest_proposal()["content"] == "覆盖预填值"
    assert main(["project", "invite", *directory, *people, "--target-n", "3"]) == 0
    for step in ("panel", stage):
        assert main(["project", "run-session", *directory, "--stage-type", step, "--session-id", step]) == 0
        events = [e for e in ws.branch_events() if e["stage_type"] == step]
        assert events and not any(e["event_type"] == "invalid_turn" for e in events)
    assert main(["project", "report", *directory, "--out", str(tmp_path / "audit.md")]) == 0
    assert "未经现实数据校准" in (tmp_path / "audit.md").read_text()
