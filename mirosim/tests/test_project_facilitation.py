import json
import shutil
from types import SimpleNamespace

import pytest

from mirosim import ROOT
from mirosim.core.attitude import AttitudeSpec
from mirosim.engines.panel import load_personas
from mirosim.project import facilitation, session_engine
from mirosim.project.report import _moderation, project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.workspace import ProjectWorkspace

NAMES = {"a": "甲", "b": "乙", "c": "丙", "d": "丁"}
ALL = list(NAMES)


def speech(i, pid, rnd, act="statement", **kw):
    return {"event_id": f"ev_{i}", "event_type": "speech", "actor_id": pid, "round": rnd,
            "public_payload": {"speech": "话", "speech_act": act}, **kw}


def pick(state, asked, eligible=ALL, keep=()):
    return facilitation.choose(state, asked, NAMES, eligible, keep=set(keep), seed=1, session_id="s", round_num=3)


def test_quiet_people_are_invited_first_and_filled_in():
    state = facilitation.situation([speech(1, "a", 1)], NAMES, ALL, 2)
    assert state["quiet"] == ["b", "c", "d"]
    called, resting = pick(state, ["甲"])
    assert len(called) == 3 and called[-1] == "a" and not resting
    called, _ = pick(state, ["甲", "丙", "d", "乙"])
    assert called == ["c", "d", "b"]
    text = facilitation.announce("请说", called, ["丙", "d"], [], NAMES)
    assert "也请乙说说" in text and "丙" not in text
    assert "下一轮" not in facilitation.announce("请说", called, ["甲", "丙"], [], NAMES, {"a"})
    assert "甲可以留到下一轮" in facilitation.announce("请说", called, ["甲", "丙"], [], NAMES)


def test_mutual_rebuttals_rest_for_a_round_then_return():
    events = [speech(1, "a", 1, "challenge", addressed_to="乙"), speech(2, "b", 1, "pressure", reply_to="ev_1"),
              speech(3, "a", 2, "challenge", addressed_to="b"), speech(4, "c", 2, "challenge", addressed_to="甲")]
    assert facilitation.situation(events[:2], NAMES, ALL, 2)["loop"] == []
    state = facilitation.situation(events, NAMES, ALL, 3)
    assert state["loop"] == [("a", "b")]
    called, resting = pick(state, ["甲", "丙"])
    assert resting == ["a", "b"] and called == ["d", "c"]
    assert pick(state, [], keep=["a"])[1] == ["b"]
    assert pick(state, [], eligible=["a", "b"])[1] == []
    assert facilitation.situation(events, NAMES, ALL, 4)["loop"] == []
    without_b = {pid: name for pid, name in NAMES.items() if pid != "b"}
    assert facilitation.situation(events, without_b, list(without_b), 3)["loop"] == []


def test_one_sided_criticism_is_not_a_loop():
    events = [speech(i, "a", 1 + i // 2, "challenge", addressed_to="乙") for i in range(4)]
    assert facilitation.situation(events, NAMES, ALL, 3)["loop"] == []


@pytest.fixture
def ws(tmp_path):
    lib = ROOT / "examples/personas"
    ws = ProjectWorkspace.init(tmp_path / "p", project_id="p", title="听证", personas_dir=lib)
    ws.save_roster({"members": [{"persona_id": p["persona_id"]} for p in load_personas(lib)]})
    return ws


def test_everyone_gets_a_turn_and_loop_pair_rests(ws, monkeypatch):
    ids = [m["persona_id"] for m in ws.load_roster()["members"]]
    a, b, c = ids
    names = {p["persona_id"]: p["identity"]["name"] for p in load_personas(ROOT / "examples/personas")}
    real, sent = SessionMockBackend.complete, []

    def complete(self, system, user, **kwargs):
        if "讨论会主持人" in system:
            sent.append(user)
            return real(self, system, user, **kwargs)
        reply = json.loads(real(self, system, user, **kwargs))
        me = next(pid for pid in ids if names[pid] in system)
        return json.dumps(reply | {
            "speech": "公开的话", "public_attitude": "support", "private_note": "私密", "participation": "speak",
            "speech_act": "challenge" if me != c else "statement",
            "addressed_to": {a: names[b], b: names[a]}.get(me)}, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    monkeypatch.setattr("mirosim.project.participation.adjust", lambda *args: 1.0)
    execute_project_session(ws, session_id="d", rounds=3, moderator_mode="ai_moderator")
    events = [e for e in ws.branch_events("main") if e["session_id"] == "d"]

    def spoke(rnd):
        return {e["actor_id"] for e in events if e["event_type"] == "speech" and e["round"] == rnd}

    mods = [e["public_payload"] for e in events if e["event_type"] == "moderator"]
    assert len(mods[0]["call_on"]) == 2 and all(names[pid] in mods[0]["prompt"] for pid in mods[0]["call_on"])
    assert spoke(2) == set(ids) and spoke(3) == {c}
    assert mods[2]["resting"] == sorted((a, b)) and "本轮先听" in mods[2]["prompt"]
    assert {e["actor_id"] for e in events if e["round"] == 3 and e["event_type"] == "observer_update"} == {a, b}
    assert len(sent) == 3 and not any("私密" in user or "participation" in user for user in sent)


@pytest.mark.parametrize("version,charter", [(0, False), (1, False), (2, False), (2, True)])
def test_old_recordings_still_replay(ws, tmp_path, monkeypatch, version, charter):
    before = shutil.copytree(ws.root, tmp_path / "copy")
    real = session_engine.load_template
    with monkeypatch.context() as patch:
        # 模拟旧版：提示词不含控场信息，也不补点名。
        def old_template(root, name):
            template = real(root, name)
            if name == "session_discussion_turn":
                return SimpleNamespace(render=lambda own_stance, **kw: template.render(**kw, own_stance=None))
            if name == "moderator_system" and not charter:
                return SimpleNamespace(render=lambda: session_engine._OLD_MODERATOR_SYSTEM)
            if name != "session_moderator":
                return template
            return SimpleNamespace(render=lambda facilitate, **kw: template.render(**kw, facilitate=version))

        patch.setattr(session_engine, "load_template", old_template)
        patch.setattr(AttitudeSpec, "room_hint", lambda self, *args: "旧版多数")
        patch.setattr(facilitation, "dissenters", lambda *args: {})
        if version == 1:
            announce = facilitation.announce
            patch.setattr(facilitation, "announce", lambda *a, **kw: announce(*a, **kw | {"invite_dissent": False}))
        elif version == 0:
            patch.setattr(facilitation, "choose", lambda *args, **kwargs: ([], []))
            patch.setattr(facilitation, "announce", lambda prompt, *args, **kwargs: prompt)
        execute_project_session(ws, session_id="d", rounds=2, moderator_mode="ai_moderator")
    monkeypatch.setattr(AttitudeSpec, "majority_hint", lambda self, *args: "旧版多数")
    shutil.copytree(ws.sessions_dir / "d", before / "sessions" / "d", dirs_exist_ok=True)
    replayed = ProjectWorkspace.open(before)
    execute_project_session(replayed, session_id="d", rounds=2, moderator_mode="ai_moderator", replay=True)

    mods = [e["public_payload"]["call_on"] for e in replayed.branch_events("main") if e["event_type"] == "moderator"]
    assert all(mods) if version else mods == ["[]", "[]"]

    def turns(project):
        return [(e["actor_id"], e["event_type"], e["private_payload"]) for e in project.branch_events("main")]

    assert turns(replayed) == turns(ws)


def test_template_without_facilitation_is_unchanged():
    from mirosim.persona.render import load_template

    template = load_template(ROOT, "session_moderator")
    base = dict(as_of_date="d", project_title="t", round=1, moderator_style="s", attendee_list="x",
                proposal_version="v0", proposal_content="c", transcript_window="w")
    old = template.render(**base, facilitate=False)
    assert old.endswith('【截至目前的公开发言记录】\nw\n\n你只能基于上述公开记录控场。请只输出一个 JSON 对象：\n{\n  "prompt": "",\n'
                        '  "call_on": null,\n  "focus_tension": "",\n  "proposed_compromise": null,\n  "recommend_decision": false\n}')
    assert "尚未发言：甲" in template.render(**base, facilitate=True, quiet="甲", loop="")


def test_answerer_speaks_last_and_is_not_counted_as_a_stance(ws, monkeypatch):
    ids = [m["persona_id"] for m in ws.load_roster()["members"]]
    names = {p["persona_id"]: p["identity"]["name"] for p in load_personas(ROOT / "examples/personas")}
    real, answering, moderating = SessionMockBackend.complete, [], []

    def complete(self, system, user, **kwargs):
        if "讨论会主持人" in system:
            moderating.append(user)
            return real(self, system, user, **kwargs)
        if "【方案方答疑】" in user:
            answering.append((system, user))
            reply = json.loads(real(self, system, user, **kwargs))
            return json.dumps(reply | {"speech": "方案里没写，尚未确定。", "public_attitude": None,
                                       "private_attitude": "oppose", "proposed_amendment": "改成 30%"}, ensure_ascii=False)
        reply = json.loads(real(self, system, user, **kwargs))
        return json.dumps(reply | {"speech": "先说一句。25%怎么算？", "public_attitude": "support",
                                   "private_attitude": "oppose", "proposed_amendment": "改成 30%"}, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    run = dict(session_id="d", rounds=1, moderator_mode="ai_moderator", auto_adopt_amendments=True)
    execute_project_session(ws, answerer_id=ids[0], **run)
    execute_project_session(ws, start_round=2, **run)

    assert len(answering) == 2 and all(names[ids[0]] in system for system, _ in answering)
    assert all(f"代表方案方答疑：{names[ids[0]]}" in user for user in moderating)
    events = ws.branch_events("main")
    for rnd in (1, 2):
        spoken = [e for e in events if e["event_type"] == "speech" and e["round"] == rnd]
        assert spoken[-1]["actor_id"] == ids[0] and len(spoken) > 1
        assert all(f"{names[e['actor_id']]}：25%怎么算？" in answering[rnd - 1][1] for e in spoken[:-1])
        assert spoken[-1]["public_payload"]["public_attitude"] is None
        assert spoken[-1]["public_payload"]["proposed_amendment"] is None
        assert spoken[-1]["private_payload"]["private_attitude"] == "oppose"
    mods = [e["public_payload"] for e in events if e["event_type"] == "moderator"]
    assert all(ids[0] not in m["call_on"] and "不同意" in m["prompt"] for m in mods)


def test_answerer_must_be_present_in_a_discussion(ws):
    pid = ws.load_roster()["members"][0]["persona_id"]
    for kwargs in ({"answerer_id": "nobody"}, {"answerer_id": pid, "stage_type": "panel"},
                   {"answerer_id": pid, "moderator_mode": "stakeholder_chair"}):
        with pytest.raises(ValueError, match="答疑"):
            execute_project_session(ws, dry_run=True, **kwargs)


def test_unescaped_quotes_are_recovered_but_broken_json_is_not():
    parse = session_engine._parse_reply
    raw = '```json\n{\n "private_note": "怎么界定"稳定兼职"、还有\\"众包\\"", \n "speech": "", "participation": "if_asked"\n}\n```'
    assert parse(raw) == {"private_note": '怎么界定"稳定兼职"、还有"众包"', "speech": "", "participation": "if_asked"}
    assert parse('{"speech": "他说"好", 然后"走了""}') == {"speech": '他说"好", 然后"走了"'}
    assert parse('{"speech": "说到一半"稳定') is None
    assert parse('{"speech": "好" "act": "watch"}') is None


def test_only_answering_turns_are_left_out_of_the_vote(ws, monkeypatch):
    ids = [m["persona_id"] for m in ws.load_roster()["members"]]
    real = SessionMockBackend.complete

    def complete(self, system, user, **kwargs):
        reply = json.loads(real(self, system, user, **kwargs))
        return json.dumps(reply | {"speech": "同意。", "speech_act": "agree", "public_attitude": "support",
                                   "private_attitude": "support"}, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    execute_project_session(ws, session_id="d", rounds=2, moderator_mode="ai_moderator", answerer_id=ids[0])
    result = session_engine.compute_three_layer_outcome(
        ws, branch_id="main", session_id="d", resolution="consensus")["public_outcome"]["resolution"]
    assert result["reached"] and result["eligible_voters"] == len(ids) - 1
    # 同一场换人答疑，或换一场以本人身份表态，都照常计票。
    ws.inject_intervention("main", kind="moderator_call_on", content=ids[0])
    execute_project_session(ws, session_id="d", rounds=1, start_round=3, moderator_mode="ai_moderator", answerer_id=ids[1])
    execute_project_session(ws, session_id="e", rounds=2, moderator_mode="ai_moderator")
    for sid in ("d", None):
        result = session_engine.compute_three_layer_outcome(
            ws, branch_id="main", session_id=sid, resolution="consensus")["public_outcome"]["resolution"]
        assert result["reached"] and result["eligible_voters"] == len(ids)


def test_answerer_is_kept_after_an_invalid_first_answer(ws, monkeypatch):
    pid = ws.load_roster()["members"][0]["persona_id"]
    real = SessionMockBackend.complete
    with monkeypatch.context() as patch:
        patch.setattr(SessionMockBackend, "complete", lambda self, system, user, **kw:
                      "说到一半" if "【方案方答疑】" in user else real(self, system, user, **kw))
        execute_project_session(ws, session_id="d", rounds=1, answerer_id=pid)
    execute_project_session(ws, session_id="d", rounds=1, start_round=2)
    marked = [e for e in ws.branch_events("main") if e["actor_id"] == pid and e["public_payload"].get("answers_for_proposal")]
    assert [(e["round"], e["event_type"]) for e in marked] == [(1, "invalid_turn"), (2, "speech")]


@pytest.fixture
def live(ws, tmp_path, monkeypatch):
    """用脚本后端代替真实模型，记下每次建后端用的档位。"""
    models = tmp_path / "models.yaml"
    models.write_text("moderator_tier: strong\ntiers: {}\n", encoding="utf-8")
    tiers = []

    def backend(cfg, tier, **kwargs):
        tiers.append(tier)
        return SessionMockBackend(ws.attitude_spec, model_id=tier, actions=ws.action_options)

    monkeypatch.setattr("mirosim.project.runner.from_tier", backend)

    def run(**kwargs):
        execute_project_session(ws, **dict(session_id="d", rounds=1, moderator_mode="ai_moderator", backend="openai",
                                           tier="people", models_path=models) | kwargs)
        return [e["model_id"] for e in ws.branch_events("main") if e["event_type"] == "moderator"]

    return SimpleNamespace(run=run, tiers=tiers, models=models)


def test_real_moderator_uses_its_own_model_by_default(ws, live):
    assert live.run() == ["strong"]
    assert live.run(session_id="e", moderator_tier="other") == ["strong", "other"]
    live.tiers.clear()
    live.run(session_id="f", moderator_mode="scripted")
    assert live.tiers == ["people"]
    live.models.write_text("tiers: {}")
    with pytest.raises(ValueError, match="moderator_tier"):
        live.run(session_id="g")


def test_continuing_an_old_session_keeps_its_moderator(ws, live, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("mirosim.project.runner._default_moderator_tier", lambda *args: None)
        assert live.run() == ["people"]
    ws.fork_branch("fork", from_branch="main")
    assert live.run(start_round=2) == ["people", "people"]
    live.run(start_round=2, branch_id="fork")
    assert [e["model_id"] for e in ws.branch_events("fork") if e["event_type"] == "moderator"] == ["people", "people"]


def test_report_lists_moderator_words_and_who_was_called(ws):
    execute_project_session(ws, session_id="d", rounds=2, moderator_mode="ai_moderator")
    mods = [e for e in ws.branch_events("main") if e["event_type"] == "moderator"]
    section = project_report(ws).split("## 主持人控场")[1].split("\n## ")[0]
    assert all(f"- {e['event_id']} · d 第 {e['round']} 轮" in section for e in mods)
    assert f"| {mods[0]['public_payload']['call_on'][0]} |" in section


def test_report_without_ai_moderator_has_no_moderation_section(ws):
    execute_project_session(ws, session_id="d", rounds=1)
    assert "主持人控场" not in project_report(ws)


def test_report_counts_a_single_name_from_old_records():
    event = {"event_id": "ev_1", "event_type": "moderator", "actor_id": "ai_moderator", "visibility": "public",
             "session_id": "d", "round": 1, "source": "model"}
    lines = _moderation([event | {"public_payload": {"prompt": "请说", "call_on": x}} for x in ("甲", "a", "[]", None)], NAMES)
    assert "| 甲 | 未表态 | 2 | 0 |" in lines


def test_room_hint_reports_head_counts_not_a_majority():
    spec = AttitudeSpec()
    assert spec.room_hint([], 6) is None
    assert spec.room_hint(["conditional"], 6) == "在场 6 人，1 人当众表过态：有条件支持 1 人。"
    assert spec.room_hint(["conditional", "oppose", "conditional"], 6) == "在场 6 人，3 人当众表过态：有条件支持 2 人，反对 1 人。"
    assert spec.room_hint(["support"], 6, ["oppose"]) == "在场 6 人，1 人对现行方案当众表过态：支持 1 人；另有 1 人只对修订前的方案表过态：反对 1 人。"
    assert "还没有人对现行方案当众表态" in spec.room_hint([], 6, ["oppose"])
    price = AttitudeSpec.from_config({"kind": "numeric_threshold", "min": 0, "max": 100, "unit": "元"})
    assert price.room_hint([10, 30], 6) == "在场 6 人，2 人当众表过态：中位值约 20.0元。"


def stance(i, pid, rnd, attitude, text="话"):
    e = speech(i, pid, rnd)
    return e | {"proposal_version": "v0", "public_payload": e["public_payload"] | {"public_attitude": attitude, "speech": text}}


def test_public_objection_is_followed_up_once():
    events = [stance(1, "a", 1, "oppose", "太贵"), stance(2, "b", 1, "support"), stance(3, "c", 1, "oppose", "不公平")]

    def pending(events, eligible=ALL, keep=()):
        state = facilitation.situation(events, NAMES, eligible, 2)
        found = facilitation.dissenters(events, state, NAMES, eligible, set(keep))
        return {pid: e["public_payload"]["speech"] for pid, e in found.items()}

    assert pending(events) == {"a": "太贵", "c": "不公平"}
    five = {**NAMES, "e": "戊"}
    state = facilitation.situation(events, five, list(five), 2)
    assert list(facilitation.dissenters(events, state, five, list(five), set())) == ["a"]
    called, _ = facilitation.choose(state, ["丁", "戊", "乙"], five, list(five), keep=set(), seed=1, session_id="s",
                                    round_num=2, dissent=["a"])
    assert called == ["d", "e", "a"]
    done = {"event_type": "moderator", "round": 2, "actor_id": "ai_moderator", "public_payload": {"dissent": ["a"]}}
    assert pending([*events, done]) == {"c": "不公平"}
    assert pending([*events, stance(4, "c", 2, "conditional")]) == {"a": "太贵"}
    # 没开口的一轮不算当众表态，不能盖掉之前的反对。
    assert pending([*events, stance(4, "c", 2, "support", "")]) == {"a": "太贵", "c": "不公平"}
    assert pending(events, eligible=["b", "c", "d"]) == {"c": "不公平"}


def test_moderator_words_quote_an_objection_it_skipped():
    said = facilitation.announce("甲反对，因为太贵。有没有人不同意？", ["a"], ["甲"], [], NAMES, dissent={"a": stance(1, "a", 1, "oppose", "太贵")})
    assert said == "甲反对，因为太贵。有没有人不同意？"
    for skipped in ("甲提了个疑问。有没有人不同意？", "甲，您有没有不同意的地方？", "甲，您反对吗？", "甲，您对方案 v0 反对吗？", "甲不反对。", "甲，您不同意哪一条？"):
        said = facilitation.announce(skipped, ["a"], [], [], NAMES, dissent={"a": stance(1, "a", 1, "oppose", "太贵")})
        assert "甲当众对方案 v0 表示反对，原话是：「太贵」" in said and "仍然反对也可以" in said and "也请甲" not in said
    for stated in ("甲刚才明确表示反对，理由是太贵。什么情况下会改变看法？", "甲说不同意，因为太贵。", "甲对方案 v0 表示反对，理由是太贵。", "甲刚才针对修订前的方案v0明确反对。"):
        assert "原话是" not in facilitation.announce(stated, ["a"], ["甲"], [], NAMES, dissent={"a": stance(1, "a", 1, "oppose", "太贵")})


def test_objection_is_answered_next_round_and_people_see_their_own_stance(ws, monkeypatch):
    ids = [m["persona_id"] for m in ws.load_roster()["members"]]
    names = {p["persona_id"]: p["identity"]["name"] for p in load_personas(ROOT / "examples/personas")}
    real, turns, moderating = SessionMockBackend.complete, [], []

    def complete(self, system, user, **kwargs):
        if "讨论会主持人" in system:
            moderating.append(user)
            return real(self, system, user, **kwargs)
        me = next(pid for pid in ids if names[pid] in system)
        turns.append((me, user))
        reply = json.loads(real(self, system, user, **kwargs))
        return json.dumps(reply | {"speech": "分摊不公平。", "speech_act": "statement", "private_attitude": "oppose",
                                   "public_attitude": "oppose" if me == ids[0] else "support"}, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    monkeypatch.setattr("mirosim.project.participation.adjust", lambda *args: 1.0)
    monkeypatch.setattr(session_engine, "hard_params", lambda *args: {"majority_visibility": 1.1})
    execute_project_session(ws, session_id="d", rounds=3, moderator_mode="ai_moderator")

    mods = [e["public_payload"] for e in ws.branch_events("main") if e["event_type"] == "moderator"]
    assert [m.get("dissent") for m in mods] == [None, [ids[0]], None]
    assert ids[0] in mods[1]["call_on"] and f"{names[ids[0]]}当众对方案 v0 表示反对" in mods[1]["prompt"]
    assert f"（原话）：{names[ids[0]]}（针对方案 v0）：分摊不公平。" in moderating[1] and "（原话）" not in moderating[2]
    n = len(ids)
    assert all("【你在本场的立场】" not in user for _, user in turns[:n])
    for me, user in turns[n:]:
        assert f"的立场是「{'反对' if me == ids[0] else '支持'}」" in user
        assert f"在场 {n} 人，{n} 人当众表过态：" in user and "反对 1 人" in user and "多数人" not in user


def test_revised_proposal_keeps_old_stances_apart(ws, monkeypatch):
    ids = [m["persona_id"] for m in ws.load_roster()["members"]]
    real, turns, moderating = SessionMockBackend.complete, [], []

    def complete(self, system, user, **kwargs):
        if "讨论会主持人" in system:
            moderating.append(user)
            return real(self, system, user, **kwargs)
        turns.append(user)
        reply = json.loads(real(self, system, user, **kwargs))
        return json.dumps(reply | {"speech": "不公平。", "speech_act": "statement", "public_attitude": "oppose"}, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    monkeypatch.setattr("mirosim.project.participation.adjust", lambda *args: 1.0)
    monkeypatch.setattr(session_engine, "hard_params", lambda *args: {"majority_visibility": 1.1})
    execute_project_session(ws, session_id="d", rounds=1, moderator_mode="ai_moderator")
    ws.add_proposal("main", title="修订", content="新方案")
    execute_project_session(ws, session_id="d", rounds=1, start_round=2, moderator_mode="ai_moderator")
    n = len(ids)
    assert f"还没有人对现行方案当众表态；另有 {n} 人只对修订前的方案表过态：反对 {n} 人" in turns[n]
    assert f"1 人对现行方案当众表过态：反对 1 人；另有 {n - 1} 人" in turns[n + 1]
    assert "（针对方案 v0）：不公平。" in moderating[1]
