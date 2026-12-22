"""信息在场次之间不丢：条款、分组发言、公开消息、离场名单、少数意见、平票与知行口径。"""
import json

import pytest

from mirosim import ROOT
from mirosim.core.gateway import Gateway
from mirosim.engines.panel import load_personas
from mirosim.project.bridge_sessions import run_diffusion_session, run_panel_session
from mirosim.project.report import project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.session_engine import (
    compute_three_layer_outcome,
    run_breakout_session,
    run_briefing_session,
    run_caucus_session,
    run_decision_session,
    run_discussion_round,
    run_discussion_session,
)
from mirosim.project.templates import TEMPLATES
from mirosim.project.workspace import ProjectWorkspace

LIB = ROOT / "examples/personas"
BASE = load_personas(LIB)
PEOPLE = [dict(BASE[i % len(BASE)], persona_id=f"p_{i:02d}") for i in range(12)]


class Backend:
    model_id = "scripted"
    key_params: dict = {}

    def __init__(self, **reply):
        self.reply, self.prompts = reply, []

    def complete(self, system, user, *, seed, spec=None):
        self.prompts.append(user)
        n = len(self.prompts)
        out = dict(attitude="support", private_attitude="support", public_attitude="support",
                   speech=f"发言{n}。", action_intent="adopt", mindshare_stage="aware", share=False)
        out.update({k: v(n) if callable(v) else v for k, v in self.reply.items()})
        return json.dumps(out, ensure_ascii=False)


def _ws(path, **kwargs):
    return ProjectWorkspace.init(path / "ws", project_id="p", title="议题",
                                 initial_proposal=kwargs.pop("initial_proposal", "条款一；条款二。"), **kwargs)


def _gw(path, backend):
    return Gateway(backend, path / "rec.jsonl")


def _ids(people):
    return [p["persona_id"] for p in people]


def _round(ws, tmp_path, people, **reply):
    return run_discussion_round(ws, session_id="s", round_num=1, participants=people,
                                gateway=_gw(tmp_path, Backend(**reply)), speaker_order=_ids(people))


def test_adopted_amendments_keep_existing_terms(tmp_path):
    ws = _ws(tmp_path)
    amendments = {1: "增加申诉。", 2: "条款一；条款二。\n【修订，与前文冲突处以此为准】增加申诉。\n试行半年。"}
    run_discussion_round(ws, session_id="s", round_num=1, participants=PEOPLE[:3], auto_adopt_amendments=True,
                         gateway=_gw(tmp_path, Backend(proposed_amendment=amendments.get)),
                         speaker_order=_ids(PEOPLE[:3]))
    assert [p["content"] for p in ws.proposals_for_branch()] == [
        "条款一；条款二。", "条款一；条款二。\n【修订，与前文冲突处以此为准】增加申诉。", amendments[2]]


def test_breakout_reaches_briefing_vote_and_report_but_caucus_stays_private(tmp_path):
    ws = _ws(tmp_path, resolution="vote")
    gw = _gw(tmp_path, Backend())
    out = run_breakout_session(ws, session_id="s", groups={"g1": PEOPLE[:3], "g2": PEOPLE[3:6]}, gateway=gw, rounds=1)
    spoken = {e["actor_id"] for e in ws.branch_events() if e["event_type"] == "speech"}
    assert out["outcome"]["coverage"]["public_n"] == len(spoken) >= 2
    dec = run_decision_session(ws, session_id="d", source_session_id="s")["outcome"]["public_outcome"]["resolution"]
    assert dec["winner"] == "support" and dec["vote_counts"]["support"] == len(spoken)
    consensus = compute_three_layer_outcome(ws, resolution="consensus")["public_outcome"]["resolution"]
    assert consensus["eligible_voters"] == 6
    brief = run_briefing_session(ws, session_id="b", from_session_id="s")
    assert {p["session_id"] for p in brief["points"]} == {"s__g1", "s__g2"}
    assert "发言" in project_report(ws).split("公开冲突演化")[1]

    run_caucus_session(ws, session_id="c", participants=PEOPLE[6:8], gateway=gw)
    assert run_briefing_session(ws, session_id="b2", from_session_id="c")["points"] == []
    assert compute_three_layer_outcome(ws, session_id="c")["coverage"]["public_n"] == 0


def test_breakout_with_prefixed_id_is_not_counted_as_child(tmp_path):
    ws = _ws(tmp_path)
    gw = _gw(tmp_path, Backend())
    run_breakout_session(ws, session_id="s__x", groups={"g1": PEOPLE[:3]}, gateway=gw, rounds=1)
    assert compute_three_layer_outcome(ws, session_id="s")["coverage"]["public_n"] == 0
    assert compute_three_layer_outcome(ws, session_id="s__x")["coverage"]["public_n"] > 0
    with pytest.raises(ValueError, match="小组编号"):
        run_breakout_session(ws, session_id="y", groups={"a__b": PEOPLE[:3]}, gateway=gw)


@pytest.mark.parametrize("template", [None, *TEMPLATES])
@pytest.mark.parametrize("run", [run_panel_session, run_diffusion_session])
def test_panel_and_diffusion_get_public_news_without_departed(tmp_path, template, run):
    ws = _ws(tmp_path, template=template)
    ws.inject_intervention("main", kind="news", content="突发消息")
    ws.inject_intervention("main", kind="news", content="内部备注", visibility="self")
    ws.inject_intervention("main", kind="remove_participant", content="p_00")
    backend = Backend()
    run(ws, session_id="x", participants=PEOPLE[:2], gateway=_gw(tmp_path, backend))
    assert len(backend.prompts) == 1 and "突发消息" in backend.prompts[0] and "内部备注" not in backend.prompts[0]
    assert "p_00" not in {e["actor_id"] for e in ws.branch_events()}


def test_rejoin_keeps_resolved_order_for_first_receiver(tmp_path):
    ws = _ws(tmp_path)
    for kind, pid in [("remove_participant", "p_00"), ("add_participant", "p_00"), ("add_participant", "p_01")]:
        ws.inject_intervention("main", kind=kind, content=pid)
    out = run_diffusion_session(ws, session_id="x", participants=PEOPLE[:2], gateway=_gw(tmp_path, Backend()))
    assert out["seed_persona_ids"] == ["p_00"]


def test_resumed_panel_keeps_opening_roster_and_news(tmp_path):
    ws = _ws(tmp_path)
    ws.append_event(branch_id="main", session_id="x", stage_type="panel", round_num=1, proposal_version="v0",
                    actor_id="p_00", actor_role="stakeholder", source="model", event_type="invalid_turn",
                    visibility="self", private_payload={"error": "x"})
    ws.inject_intervention("main", kind="remove_participant", content="p_01")
    ws.inject_intervention("main", kind="news", content="后来消息")
    backend = Backend()
    run_panel_session(ws, session_id="x", participants=PEOPLE[:2], gateway=_gw(tmp_path, backend))
    assert len(backend.prompts) == 1 and "后来消息" not in backend.prompts[0]


def test_estimate_and_named_sessions_follow_roster_changes(tmp_path):
    ws = _ws(tmp_path, personas_dir=str(LIB))
    a, b, c = _ids(BASE[:3])
    ws.save_roster({"members": [{"persona_id": a}, {"persona_id": b}]})
    ws.inject_intervention("main", kind="remove_participant", content=a)
    ws.inject_intervention("main", kind="add_participant", content=c)

    def plan(stage, ids=None):
        return execute_project_session(ws, stage_type=stage, participant_ids=ids, dry_run=True)

    for stage in ("panel", "breakout", "diffusion", "discussion"):
        assert {p["persona_id"] for p in plan(stage)["participants"]} == {b, c}
    assert plan("panel")["estimate"]["estimated_calls"] == 2
    assert [p["persona_id"] for p in plan("caucus", [a, b])["participants"]] == [b]
    with pytest.raises(ValueError, match="离场"):
        plan("panel", [a])


def test_long_discussion_keeps_news_briefing_and_last_two_rounds(tmp_path):
    ws = _ws(tmp_path)
    ws.inject_intervention("main", kind="news", content="会前消息")
    ws.append_event(branch_id="main", session_id="b", stage_type="briefing", round_num=0, proposal_version="v0",
                    actor_id="system", actor_role="moderator", source="briefing", event_type="briefing",
                    public_payload={"summary": "前场纪要"})
    backend = Backend()
    run_discussion_session(ws, session_id="s", participants=PEOPLE, gateway=_gw(tmp_path, backend), rounds=3)
    assert len(backend.prompts) == 36
    assert all("会前消息" in p and "前场纪要" in p for p in backend.prompts)
    second = [e["public_payload"]["speech"] for e in ws.branch_events() if e["event_type"] == "speech" and e["round"] == 2]
    assert second and all(s in backend.prompts[-1] for s in second)


def test_briefing_keeps_minority_and_latest_position(tmp_path):
    ws = _ws(tmp_path)
    _round(ws, tmp_path, PEOPLE, public_attitude=lambda n: "oppose" if n == 11 else "support")
    brief = run_briefing_session(ws, session_id="b", from_session_id="s")
    assert len(brief["points"]) == 6 and "p_10" in {p["actor_id"] for p in brief["points"]}
    assert "共 12 人发言" in brief["summary"] and "oppose 1 人" in brief["summary"]
    small = _ws(tmp_path / "small")
    for i, (pid, text) in enumerate([("a", "先反对"), ("b", "支持"), ("a", "改为有条件")], 1):
        small.append_event(branch_id="main", session_id="s", stage_type="discussion", round_num=i, proposal_version="v0",
                           actor_id=pid, actor_role="stakeholder", source="model", event_type="speech",
                           public_payload={"speech": text})
    pick = run_briefing_session(small, session_id="b", from_session_id="s", max_points=2)
    assert [p["speech"] for p in pick["points"]] == ["支持", "改为有条件"]


def test_tied_vote_has_no_winner(tmp_path):
    ws = _ws(tmp_path, resolution="vote")
    _round(ws, tmp_path, PEOPLE[:4], public_attitude=lambda n: "support" if n % 2 else "oppose")
    result = run_decision_session(ws, session_id="d")["outcome"]["public_outcome"]["resolution"]
    assert result["winner"] is None and result["tied"] == ["oppose", "support"]
    assert "tied" in project_report(ws)


@pytest.mark.parametrize("kwargs,attitude,action,gap", [
    ({}, "support", "watch", 1),
    ({}, "oppose", "watch", 0),
    ({"template": "brand"}, "A", "skip", 1),
    ({"template": "brand"}, "均不选", "skip", 0),
    ({"template": "crisis"}, 4, "avoid", 1),
    ({"template": "crisis"}, 2, "avoid", 0),
    ({"attitude_spec": {"kind": "choice_among_options", "options": ["甲", "乙"]}}, "甲", "watch", None),
    ({"template": "brand", "action_options": ["order", "leave"]}, "A", "leave", None),
])
def test_say_do_gap_uses_project_rule(tmp_path, kwargs, attitude, action, gap):
    ws = _ws(tmp_path, **kwargs)
    out = run_panel_session(ws, session_id="x", participants=PEOPLE[:1],
                            gateway=_gw(tmp_path, Backend(attitude=attitude, action_intent=action)))
    assert out["outcome"]["action_outcome"]["say_do_gap_count"] == gap
    assert ("未设判断口径" in project_report(ws)) is (gap is None)


def test_custom_say_do_rule(tmp_path):
    ws = _ws(tmp_path, attitude_spec={"kind": "choice_among_options", "options": ["甲", "乙"]})
    ws.config["say_do_rule"] = {"attitudes": ["甲"], "gap_actions": ["watch"]}
    out = run_panel_session(ws, session_id="x", participants=PEOPLE[:1],
                            gateway=_gw(tmp_path, Backend(attitude="甲", action_intent="watch")))
    assert out["outcome"]["action_outcome"]["say_do_gap_rate"] == 1.0
    ws.config["say_do_rule"] = {"attitudes": "甲"}
    with pytest.raises(ValueError, match="say_do_rule"):
        compute_three_layer_outcome(ws)


@pytest.mark.parametrize("template", TEMPLATES)
def test_template_stages_keep_information_end_to_end(tmp_path, monkeypatch, template):
    """按模板建议的环节顺序走完：消息、纪要、修订和离场都能传到后续场次。"""
    ws = _ws(tmp_path, template=template, personas_dir=str(LIB))
    ids = _ids(BASE[:3])
    ws.save_roster({"members": [{"persona_id": i} for i in ids]})
    ws.inject_intervention("main", kind="news", content="开场消息")
    prompts, original = [], SessionMockBackend.complete

    def capture(self, system, user, **kwargs):
        prompts.append(user)
        return original(self, system, user, **kwargs)

    monkeypatch.setattr(SessionMockBackend, "complete", capture)
    last_talk = brief = None
    injected = False
    for i, stage in enumerate(TEMPLATES[template]["stages"]):
        sid = f"s{i}"
        if stage == "inject":
            ws.inject_intervention("main", kind="proposal_revision", content="条款一；条款二；条款三。")
            ws.inject_intervention("main", kind="remove_participant", content=ids[0])
            injected = True
        elif stage == "briefing":
            assert run_briefing_session(ws, session_id=sid, from_session_id=last_talk)["points"]
            brief = sid
        elif stage == "decision":
            assert run_decision_session(ws, session_id=sid, source_session_id=last_talk)["outcome"]["coverage"]["public_n"]
        else:
            prompts.clear()
            execute_project_session(ws, stage_type=stage, session_id=sid, rounds=1, steps=1, groups_count=2,
                                    briefing_session_id=brief)
            assert prompts and all("开场消息" in p for p in prompts)
            actors = {e["actor_id"] for e in ws.branch_events() if e["session_id"].split("__")[0] == sid}
            assert (ids[0] not in actors) if injected else actors & set(ids)
            if injected:
                assert all("条款三" in p for p in prompts)
            if stage in ("discussion", "breakout"):
                last_talk = sid
    assert project_report(ws)


def test_answers_record_model_and_persona_card(tmp_path):
    ws = _ws(tmp_path)
    run_panel_session(ws, session_id="x", participants=PEOPLE[:2], gateway=_gw(tmp_path, Backend()))
    answers = [e for e in ws.branch_events() if e["event_type"] == "panel_response"]
    assert {e["model_id"] for e in answers} == {"scripted"}
    assert answers[0]["persona_version"] == PEOPLE[0]["version"] and len(answers[0]["persona_hash"]) == 16
    changed = [dict(PEOPLE[0], version=PEOPLE[0]["version"] + 1, extra="改过")]
    mock = Backend()
    mock.model_id = "mock:m1"
    run_panel_session(ws, session_id="y", participants=changed, gateway=Gateway(mock, tmp_path / "r2.jsonl"))
    prov = compute_three_layer_outcome(ws)["provenance"]
    assert prov == {"sources": {"real": 2, "mock": 1}, "models": {"scripted": 2, "mock:m1": 1},
                    "mixed_sources": True, "changed_personas": ["p_00"]}
    report = project_report(ws)
    assert "来源不一致" in report and "人物卡中途改过：p_00" in report


def test_ai_moderator_counts_as_model_source(tmp_path):
    ws = _ws(tmp_path)
    mod = Backend(prompt="请发言", call_on=None, focus_tension="x", proposed_compromise=None, recommend_decision=False)
    mod.model_id = "mod-model"
    run_discussion_round(ws, session_id="s", round_num=1, participants=PEOPLE[:1], moderator_mode="ai_moderator",
                         gateway=_gw(tmp_path, Backend()), moderator_gateway=Gateway(mod, tmp_path / "m.jsonl"))
    assert compute_three_layer_outcome(ws)["provenance"]["models"] == {"mod-model": 1, "scripted": 1}


def test_moderator_fallback_is_not_counted_as_model_output(tmp_path):
    ws = _ws(tmp_path)
    mod = Backend(prompt="")
    mod.model_id = "mod-model"
    run_discussion_round(ws, session_id="s", round_num=1, participants=PEOPLE[:1], moderator_mode="ai_moderator",
                         gateway=_gw(tmp_path, Backend()), moderator_gateway=Gateway(mod, tmp_path / "m.jsonl"))
    event = next(e for e in ws.branch_events() if e["event_type"] == "moderator")
    assert (event["source"], event["model_id"]) == ("scripted", "mod-model")
    assert compute_three_layer_outcome(ws)["provenance"]["models"] == {"scripted": 1}
