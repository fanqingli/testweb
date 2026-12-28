import json

import pytest

from mirosim import ROOT
from mirosim.project import experts
from mirosim.project.report import _behaviour, project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session, load_project_participants
from mirosim.project.stability import run_stability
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




def test_expert_added_midway_keeps_role_and_model(ws):
    people, roles, models, library = load_project_participants(ws, participant_ids=["p_7c20de"])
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
    assert rows and all(r[3].strip() == "0" and r[6].strip() == "0" for r in rows)


def test_experts_do_not_force_pool_mode(ws, tmp_path):
    result = run_stability(ws, variant="广告写明达量限速", out=tmp_path / "out", dry_run=True)
    assert set(result["members"].values()) == {"single"}
    ws.append_event(branch_id="main", session_id="s", stage_type="discussion", round_num=1, proposal_version="v0",
                    actor_id="moderator", actor_role="moderator", source="user", event_type="intervention",
                    visibility="public", public_payload={"kind": "add_participant", "persona_id": "p_adcompliance"})
    result = run_stability(ws, variant="广告写明达量限速", out=tmp_path / "out", dry_run=True)
    assert result["members"]["p_adcompliance"] == "single"


def test_role_material_reaches_only_that_role(tmp_path, prompts):
    secret = "用满100GB后降到1Mbps"
    w = ProjectWorkspace.init(
        tmp_path / "m", project_id="ad", title="新套餐宣传", initial_proposal="不限流量，随便刷",
        personas_dir=str(ROOT / "examples" / "personas"),
        experts={"dir": "experts/advertising", "jurisdiction": "cn"}, role_materials={"expert": secret})
    w.save_roster({"members": [{"persona_id": p.stem, "name": p.stem, "role": "stakeholder"}
                               for p in sorted((ROOT / "examples" / "personas").glob("p_*.json"))]})
    execute_project_session(w, session_id="s", rounds=1, moderator_mode="ai_moderator")
    turns = [p for p in prompts if "你的角色：" in p]
    assert {"你的角色：expert" in p for p in turns} == {True, False}
    assert all((secret in p) == ("你的角色：expert" in p) for p in turns)
    assert not any(secret in p for p in prompts if p not in turns)
    assert secret in project_report(w)
    prompts.clear()
    execute_project_session(w, stage_type="panel", session_id="p")
    assert prompts and not any(secret in p for p in prompts)
    with pytest.raises(ValueError, match="不存在的角色"):
        ProjectWorkspace.init(tmp_path / "x", project_id="x", title="x", role_materials={"exprt": secret})


def test_long_speech_is_heard_in_full_and_replays(ws, monkeypatch):
    real, seen = SessionMockBackend.complete, []

    def complete(self, system, user, *, seed, spec=None):
        seen.append(user)
        reply = json.loads(real(self, system, user, seed=seed, spec=spec))
        return json.dumps(reply | ({"speech": "长" * 900 + "关键结论"} if "speech" in reply else {}), ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    before = ws.events_path.read_bytes()
    for replay in (False, True):
        ws.events_path.write_bytes(before)
        execute_project_session(ws, session_id="s", rounds=1, replay=replay)
        said = [e["public_payload"] for e in ws.branch_events("main") if e["event_type"] == "speech"]
        assert said and all(p["speech"].endswith("关键结论") and not p["speech_truncated"] for p in said)
    assert any("关键结论" in p for p in seen) and "| 904 |" in project_report(ws)


def test_citation_written_as_title_is_recognised():
    materials = [{"id": i, "title": t, "date": d, "url": "http://x"} for i, t, d in [
        ("ad_13", "广告法 第十三条", "2021-04-29"), ("case", "案例：湖南“流量不限量”", "2018-08-06"),
        ("v1", "同名通知", "2018-01-01"), ("v2", "同名通知", "2020-01-01")]]
    raw = ["广告法 第十三条，2021-04-29", "ad_13", "[case] 案例：湖南“流量不限量”（2018-08-06）",
           "同名通知", "同名通知（2020-01-01）", "广告法 第十四条"]
    public, private = experts.answer(materials, {"citations": raw}, "话")
    assert [c["id"] for c in public["citations"]] == ["ad_13", "case", "v2"]
    assert private["unknown_citations"] == ["同名通知", "广告法 第十四条"]


def test_named_attendees_and_model_swap_use_roster_role_materials(tmp_path, prompts):
    from mirosim.project.model_swap import run_model_swap

    w = ProjectWorkspace.init(
        tmp_path / "m", project_id="ad", title="新套餐宣传", initial_proposal="不限流量，随便刷",
        personas_dir=str(ROOT / "examples" / "personas"),
        role_materials={"stakeholder": "普通材料", "observer": "旁听材料"})
    pids = [p.stem for p in sorted((ROOT / "examples" / "personas").glob("p_*.json"))][:2]
    w.save_roster({"members": [{"persona_id": pids[0], "role": "stakeholder"}, {"persona_id": pids[1], "role": "observer"}]})
    execute_project_session(w, session_id="s", rounds=1, participant_ids=pids)
    execute_project_session(w, stage_type="panel", session_id="p", participant_ids=pids)
    assert sum("旁听材料" in p for p in prompts) == 2 and sum("普通材料" in p for p in prompts) == 2
    prompts.clear()
    run_model_swap(w, out=tmp_path / "swap", members=["ds_flash", "kimi"])
    assert sum("旁听材料" in p for p in prompts) == sum("普通材料" in p for p in prompts) == len(prompts) / 2 > 0


def test_continuing_a_capped_session_still_replays(ws, monkeypatch):
    from mirosim.project import runner

    real = SessionMockBackend.complete

    def complete(self, system, user, *, seed, spec=None):
        reply = json.loads(real(self, system, user, seed=seed, spec=spec))
        return json.dumps(reply | ({"speech": "长" * 900} if "speech" in reply else {}), ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    before = ws.events_path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_resolve_session_max_chars", lambda *a, **kw: 400)
        execute_project_session(ws, session_id="s", rounds=1)
    execute_project_session(ws, session_id="s", rounds=1, start_round=2)

    def said():
        return [(e["actor_id"], e["public_payload"]) for e in ws.branch_events("main") if e["event_type"] == "speech"]

    live = said()
    assert {len(p["speech"]) for _, p in live} == {400, 900}
    ws.events_path.write_bytes(before)
    execute_project_session(ws, session_id="s", rounds=2, replay=True)
    assert said() == live
