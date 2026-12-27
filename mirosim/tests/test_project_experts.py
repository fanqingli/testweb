import json
import shutil

import pytest

from mirosim import ROOT
from mirosim.project import experts
from mirosim.project.report import _behaviour, project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session, load_project_participants
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.loader import load_target_detail

IDS = {"p_adcompliance", "p_adsentiment", "p_adstrategy"}


@pytest.fixture
def ws(tmp_path):
    w = ProjectWorkspace.init(
        tmp_path / "p", project_id="ad", title="新套餐宣传", initial_proposal="广告主打“流量不限量”，达量限速写在小字里",
        personas_dir=str(ROOT / "examples" / "personas"),
        experts={"dir": "experts/advertising", "jurisdiction": "cn"})
    people = sorted(p.stem for p in (ROOT / "examples" / "personas").glob("p_*.json"))
    w.save_roster({"members": [{"persona_id": pid, "name": pid, "role": "stakeholder"} for pid in people]})
    return w


@pytest.fixture
def prompts(monkeypatch):
    seen, real = [], SessionMockBackend.complete

    def complete(self, system, user, *, seed, spec=None):
        seen.append(user)
        reply = json.loads(real(self, system, user, seed=seed, spec=spec))
        if '"citations"' in user:
            reply["citations"] = ["[cn_ad_8]", "made_up"]
        return json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    return seen


def test_experts_join_discussion_and_cite_with_source(ws, prompts):
    execute_project_session(ws, stage_type="discussion", rounds=2)
    events = ws.branch_events("main")
    speeches = [e for e in events if e["event_type"] == "speech"]
    spoken = [e for e in speeches if e["actor_id"] in IDS]
    assert spoken and all(e["actor_role"] == "expert" for e in spoken)
    for e in speeches:
        assert ("citations" in e["public_payload"]) == (e["actor_id"] in IDS)
    cited = [e for e in spoken if e["public_payload"]["citations"]]
    assert cited
    for e in cited:
        assert e["public_payload"]["citations"][0]["url"].startswith("http")
        assert "cn_ad_8" in e["private_payload"]["material_ids"]
        assert e["private_payload"]["unknown_citations"] == ["made_up"]
    assert not any("made_up" in p for p in prompts)
    assert any("（出处：" in p for p in prompts)
    assert sum("【你手边的行业资料】" in p for p in prompts) == len(spoken)
    report = project_report(ws)
    assert "各人表现" in report and "（出处：" in report and "沈书仪" in report
    shown = {e["actor_id"]: e["actor_name"] for e in load_target_detail(ws.root, "project")["events"]}
    assert shown[cited[0]["actor_id"]] in {"沈书仪", "唐予安", "梁启帆"}


def test_expert_discussion_replays_from_recording(ws, prompts):
    before = ws.events_path.read_bytes()
    args = dict(stage_type="discussion", session_id="s1", rounds=2, use_pool=True)
    execute_project_session(ws, **args)
    calls = len(prompts)
    ws.events_path.write_bytes(before)
    execute_project_session(ws, replay=True, **args)
    assert len(prompts) == calls


def test_experts_stay_out_of_other_stages(ws):
    people, *_ = load_project_participants(ws)
    assert not IDS & {p["persona_id"] for p in people}
    people, roles, models, _ = load_project_participants(ws, with_experts=True)
    assert IDS <= {p["persona_id"] for p in people}
    assert {roles[pid] for pid in IDS} == {"expert"} and models["p_adcompliance"] == "ds_flash"


def test_materials_follow_the_region_and_reading_scope(ws):
    text = "广告主打不限流量，限制条件写在小字里"
    found = experts.materials_for(ws, "p_adcompliance", text, [])
    assert found and all(m["jurisdiction"] in ("cn", "intl") for m in found)
    assert experts.materials_for(ws, "p_someone", text, []) is None




def test_expert_added_midway_keeps_role_and_model(ws, tmp_path):
    assert load_project_participants(ws)[2] == {}  # 没有任何分配时仍按单一模型运行
    pooled = shutil.copytree(ROOT / "examples" / "personas", tmp_path / "pooled")
    (pooled / "model_assignment.json").write_text('{"assignments": {"p_7c20de": "kimi"}}', encoding="utf-8")
    people, roles, models, library = load_project_participants(ws, personas_dir=pooled, participant_ids=["p_7c20de"])
    assert [p["persona_id"] for p in people] == ["p_7c20de"] and "p_adcompliance" in library
    assert roles["p_adcompliance"] == "expert" and models["p_adcompliance"] == "ds_flash"


def test_expert_cannot_chair(ws):
    with pytest.raises(ValueError, match="不能担任主持"):
        execute_project_session(ws, moderator_mode="stakeholder_chair", chair_persona_id="p_adcompliance")
    execute_project_session(ws, moderator_mode="stakeholder_chair", rounds=1)


def test_private_remarks_are_not_counted_as_public(ws):
    execute_project_session(ws, stage_type="caucus", participant_ids=["p_0a31f7", "p_7c20de"], rounds=2)
    events = ws.branch_events("main")
    assert any(e["event_type"] == "speech" for e in events)
    rows = [line.split("|") for line in _behaviour(events, {}) if "mock" in line]
    assert rows and all(r[3].strip() == "0" and r[5].strip() == "0" for r in rows)
