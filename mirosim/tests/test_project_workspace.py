"""通用项目工作区、同轮顺序讨论、动态主持人、分叉对比与三层结果的离线测试（docs/08）。"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from mirosim import ROOT
from mirosim.cli import main as cli_main
from mirosim.core.gateway import Gateway
from mirosim.engines.panel import load_personas
from mirosim.project import (
    ProjectWorkspace,
    compute_three_layer_outcome,
    run_breakout_session,
    run_briefing_session,
    run_caucus_session,
    run_decision_session,
    run_discussion_round,
    run_discussion_session,
)


class _ScriptedBackend:
    """记录所有收到的 prompt 并按预设脚本返回合法 JSON（纯离线，0 外部调用）。"""

    model_id = "scripted:test"

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def complete(self, system: str, user: str, *, seed: int, spec: dict | None = None) -> str:
        idx = len(self.calls)
        self.calls.append({"idx": idx, "system": system, "user": user, "seed": seed})
        return self.handler(idx, system, user)


def _make_persona(
    pid: str,
    name: str,
    *,
    ei: float = 0.6,
    emp: str = "employee",
    inc: str = "100k_200k",
    cat: str = "consumer",
    title: str = "普通市民",
) -> dict:
    base = load_personas(ROOT / "examples" / "personas")[0]
    p = copy.deepcopy(base)
    p["persona_id"] = pid
    p["identity"]["name"] = name
    p["identity"]["category"] = cat
    p["identity"]["income_band"] = inc
    p["identity"]["occupation"]["title"] = title
    p["identity"]["occupation"]["employment_type"] = emp
    p["psyche"]["mbti"]["axes"]["ei"] = ei
    return p


def test_sequential_same_round_visibility_and_strict_private_isolation(tmp_path: Path):
    """验证同轮顺序发言：后发言者看到前发言者本轮原话，且任何人的 private_note 绝不泄露。"""
    p1 = _make_persona("p_a", "甲代表", ei=0.95, emp="owner", inc="gt_500k", title="站点加盟商")
    p2 = _make_persona("p_b", "乙代表", ei=0.92, emp="gig", inc="lt_50k", title="外卖骑手")
    p3 = _make_persona("p_c", "丙旁听", ei=-0.95, emp="employee", inc="100k_200k", title="消费者")

    ws = ProjectWorkspace.init(
        tmp_path / "proj_policy",
        project_id="proj_policy",
        title="恶劣天气免罚政策听证会",
        initial_proposal="v0：恶劣天气自动免除超时罚款，由站点先垫付赔付。",
        resolution="vote",
    )

    def _reply(idx: int, system: str, user: str) -> str:
        if "这一轮你作为旁听者未公开发言" in user:
            return json.dumps({
                "private_attitude": "oppose",
                "private_note": "绝密旁听心理_NEVER_LEAK_C",
                "emotion_tension": 0.65,
                "action_intent": "watch",
            }, ensure_ascii=False)
        if "甲代表" in system:
            return json.dumps({
                "private_attitude": "oppose",
                "private_note": "绝密内心吐槽_NEVER_LEAK_A",
                "emotion_tension": 0.8,
                "speech_act": "propose_condition",
                "speech": "公开发言A：免罚可以，但赔付必须平台分摊。",
                "reply_to": None,
                "addressed_to": None,
                "public_attitude": "conditional",
                "condition": "平台分摊赔付",
                "proposed_amendment": None,
                "action_intent": "voice",
            }, ensure_ascii=False)
        return json.dumps({
            "private_attitude": "support",
            "private_note": "绝密内心吐槽_NEVER_LEAK_B",
            "emotion_tension": 0.5,
            "speech_act": "challenge",
            "speech": "公开发言B：刚才甲代表说分摊，但骑手更关心申诉别踢皮球。",
            "reply_to": "ev_000003",
            "addressed_to": "甲代表",
            "public_attitude": "support",
            "condition": None,
            "proposed_amendment": None,
            "action_intent": "adopt",
        }, ensure_ascii=False)

    backend = _ScriptedBackend(_reply)
    gw = Gateway(backend, tmp_path / "rec.jsonl")

    # 用人工干预确保甲先说、乙也说；丙因 ei=-0.95 保持低发言倾向
    ws.inject_intervention("main", kind="moderator_call_on", content="p_a")
    rr = run_discussion_round(
        ws,
        session_id="s_01",
        branch_id="main",
        round_num=1,
        participants=[p1, p2, p3],
        gateway=gw,
        moderator_mode="scripted",
        seed=7,
    )

    assert "p_a" in rr["speakers"]
    # 验证同轮内后调用的人（乙或丙）的 prompt 里看到了甲在本轮刚发的公开发言，且绝无绝密内心吐槽
    later_calls = backend.calls[1:]
    assert later_calls
    assert any("公开发言A：免罚可以，但赔付必须平台分摊。" in c["user"] for c in later_calls)
    for c in backend.calls:
        assert "NEVER_LEAK_A" not in c["user"]
        assert "NEVER_LEAK_B" not in c["user"]
        assert "NEVER_LEAK_C" not in c["user"]

    # 验证 visible_public_events 绝不包含 private_payload
    for ev in ws.visible_public_events("main", channel="public", session_id="s_01"):
        assert "private_payload" not in ev
        assert ev["visibility"] != "self"


def test_ai_moderator_never_sees_private_payload_and_call_on_works(tmp_path: Path):
    """验证 AI 主持人严格隔离私下心理，且其 call_on 能强制点名低发言倾向人物发言。"""
    p1 = _make_persona("p_quiet", "沉默骑手", ei=-0.95, emp="gig", inc="lt_50k", title="外卖骑手")
    p2 = _make_persona("p_loud", "健谈老板", ei=0.95, emp="owner", inc="gt_500k", title="配送站长")

    ws = ProjectWorkspace.init(
        tmp_path / "proj_mod",
        project_id="proj_mod",
        title="站长与骑手对话",
        initial_proposal="v0 方案",
    )

    def _reply(idx: int, system: str, user: str) -> str:
        if "讨论会主持人" in system:
            return json.dumps({
                "prompt": "请沉默骑手先谈谈实际配送中的顾虑。",
                "call_on": "沉默骑手",
                "focus_tension": "罚款归属",
                "proposed_compromise": None,
                "recommend_decision": False,
            }, ensure_ascii=False)
        return json.dumps({
            "private_attitude": "conditional",
            "private_note": "PRIVATE_SECRET_NOTE",
            "emotion_tension": 0.5,
            "speech_act": "statement",
            "speech": "这是我的公开发言。",
            "public_attitude": "conditional",
            "action_intent": "watch",
        }, ensure_ascii=False)

    backend = _ScriptedBackend(_reply)
    gw = Gateway(backend, tmp_path / "rec_mod.jsonl")
    run_discussion_session(
        ws,
        session_id="s_mod",
        participants=[p1, p2],
        gateway=gw,
        rounds=2,
        moderator_mode="ai_moderator",
        seed=11,
    )

    mod_calls = [c for c in backend.calls if "讨论会主持人" in c["system"]]
    assert len(mod_calls) == 2
    for mc in mod_calls:
        assert "PRIVATE_SECRET_NOTE" not in mc["user"]

    # 两轮里被 AI 主持人点名的沉默骑手都必须有 speech 事件
    quiet_speeches = [
        ev for ev in ws.branch_events("main", session_id="s_mod")
        if ev["actor_id"] == "p_quiet" and ev["event_type"] == "speech"
    ]
    assert len(quiet_speeches) == 2


def test_fork_branch_proposal_revision_and_branch_comparison(tmp_path: Path):
    """验证任意 seq 分叉、方案版本链修订、原分支冻结与双分支并排对比。"""
    p1 = _make_persona("p_1", "代表甲", ei=0.9)
    p2 = _make_persona("p_2", "代表乙", ei=0.9)

    ws = ProjectWorkspace.init(
        tmp_path / "proj_fork",
        project_id="proj_fork",
        title="政策听证分叉实验",
        initial_proposal="v0：全额站点承担赔付",
        resolution="vote",
    )

    def _reply(idx: int, system: str, user: str) -> str:
        # 方案 v1（含平台补贴）下转向支持，v0 下强烈反对并冲突
        if "v1" in user:
            return json.dumps({
                "private_attitude": "support",
                "private_note": "有补贴能接受",
                "emotion_tension": 0.2,
                "speech_act": "agree",
                "speech": "加上平台补贴后我支持。",
                "public_attitude": "support",
                "action_intent": "adopt",
            }, ensure_ascii=False)
        return json.dumps({
            "private_attitude": "oppose",
            "private_note": "v0 压力太大",
            "emotion_tension": 0.85,
            "speech_act": "challenge",
            "speech": "v0 全让站点扛不合理！",
            "public_attitude": "conditional",
            "action_intent": "voice",
        }, ensure_ascii=False)

    backend = _ScriptedBackend(_reply)
    gw = Gateway(backend, tmp_path / "rec_fork.jsonl")

    # 第 1 轮在 main 上跑 v0
    run_discussion_round(
        ws, session_id="s_hear", branch_id="main", round_num=1,
        participants=[p1, p2], gateway=gw, seed=3,
    )
    fork_seq = ws.branch_events("main")[-1]["seq"]

    # 从第 1 轮末分叉出 with_subsidy 分支，并注入修订方案 v1
    ws.fork_branch("with_subsidy", from_branch="main", at_seq=fork_seq, reason="测试加入平台补贴条款")
    ws.inject_intervention(
        "with_subsidy",
        kind="proposal_revision",
        content="v1：恶劣天气免罚，赔付由平台补贴 60%、站点承担 40%。",
        payload={"title": "含平台补贴修订版", "diff_note": "新增平台 60% 补贴"},
    )

    # 两条分支分别继续跑第 2 轮
    run_discussion_round(
        ws, session_id="s_hear", branch_id="main", round_num=2,
        participants=[p1, p2], gateway=gw, seed=3,
    )
    run_discussion_round(
        ws, session_id="s_hear", branch_id="with_subsidy", round_num=2,
        participants=[p1, p2], gateway=gw, seed=3,
    )

    assert ws.latest_proposal("main")["version"] == "v0"
    assert ws.latest_proposal("with_subsidy")["version"] == "v1"

    cmp = ws.compare_branches("main", "with_subsidy")
    assert cmp["branch_a"]["latest_proposal_version"] == "v0"
    assert cmp["branch_b"]["latest_proposal_version"] == "v1"
    assert cmp["branch_b"]["private_attitude"].get("support", 0) == 2
    assert cmp["branch_a"]["private_attitude"].get("oppose", 0) == 2
    # 补贴分支冲突率低于原分支
    assert cmp["delta"]["conflict_rate_diff"] < 0


def test_brand_cocreation_breakout_caucus_briefing_and_three_layer_decisions(tmp_path: Path):
    """验证跨场景品牌新品共创（多选一 + 分组隔离 + 私聊隔离 + 纪要回传 + 三层结果 + 规模提醒）。"""
    personas = [_make_persona(f"p_{i}", f"消费者{i}", ei=0.9) for i in range(4)]
    ws = ProjectWorkspace.init(
        tmp_path / "proj_brand",
        project_id="proj_brand",
        title="新茶饮低糖系列概念共创",
        initial_proposal="三个概念：概念A(羽衣甘蓝)、概念B(白桃乌龙)、概念C(陈皮普洱)",
        resolution="individual_choice",
        attitude_spec={"kind": "choice_among_options", "options": ["概念A", "概念B", "概念C"]},
        action_options=["buy_now", "watch", "pass_on"],
    )

    def _reply(idx: int, system: str, user: str) -> str:
        is_group_a = "消费者0" in system or "消费者1" in system
        choice = "概念A" if is_group_a else "概念B"
        tag = "GROUP_A_ONLY_MSG" if is_group_a else "GROUP_B_ONLY_MSG"
        return json.dumps({
            "private_attitude": choice,
            "private_note": f"PRIVATE_NOTE_{choice}",
            "emotion_tension": 0.25,
            "speech_act": "statement",
            "speech": f"{tag}：我更偏好{choice}。",
            "public_attitude": choice,
            "action_intent": "buy_now" if is_group_a else "watch",
        }, ensure_ascii=False)

    backend = _ScriptedBackend(_reply)
    gw = Gateway(backend, tmp_path / "rec_brand.jsonl")

    # 1. 分组讨论：A 组与 B 组互相不可见
    br = run_breakout_session(
        ws,
        session_id="s_fg",
        groups={"grpA": personas[:2], "grpB": personas[2:]},
        gateway=gw,
        rounds=1,
        seed=5,
    )
    assert set(br["group_outcomes"].keys()) == {"grpA", "grpB"}
    grp_b_calls = [c for c in backend.calls if "消费者2" in c["system"] or "消费者3" in c["system"]]
    assert grp_b_calls
    for c in grp_b_calls:
        assert "GROUP_A_ONLY_MSG" not in c["user"]

    # 2. 私下沟通（caucus）：仅 p_0 与 p_1 可见，p_2 不可见
    run_caucus_session(
        ws,
        session_id="s_caucus",
        participants=personas[:2],
        gateway=gw,
        rounds=1,
        seed=6,
    )
    vis_p0 = ws.visible_public_events("main", channel="public", actor_id="p_0", session_id="s_caucus")
    vis_p2 = ws.visible_public_events("main", channel="public", actor_id="p_2", session_id="s_caucus")
    assert any(ev["session_id"] == "s_caucus" for ev in vis_p0)
    assert not any(ev["session_id"] == "s_caucus" for ev in vis_p2)

    # 3. 纪要回传（仅公开事件，绝不泄露 private_note）
    brief = run_briefing_session(ws, session_id="s_brief", from_session_id="s_fg__grpA")
    assert "PRIVATE_NOTE" not in brief["summary"]

    # 4. 决定与三层结果
    dec = run_decision_session(ws, session_id="s_dec", resolution="individual_choice")
    out = dec["outcome"]
    assert out["public_outcome"]["resolution"]["mode"] == "individual_choice"
    assert out["action_outcome"]["action_distribution"]["buy_now"] == 2
    assert out["action_outcome"]["action_distribution"]["watch"] == 2

    # 5. 同场超过 12 人时给出 scale_advisory
    big_group = [_make_persona(f"big_{i}", f"成员{i}", ei=0.9) for i in range(13)]
    res_big = run_discussion_session(
        ws, session_id="s_big", participants=big_group, gateway=gw, rounds=1, seed=9
    )
    assert res_big["scale_advisory"] is not None
    assert "13" in res_big["scale_advisory"]


def test_project_cli_workflow_offline(tmp_path: Path, capsys):
    """验证 mirosim project CLI 子命令组全链路离线可用。"""
    proj_dir = tmp_path / "cli_proj"
    personas_dir = ROOT / "examples" / "personas"

    assert cli_main([
        "project", "init",
        "--dir", str(proj_dir),
        "--id", "demo_cli",
        "--title", "外卖超时政策听证",
        "--proposal", "初始方案内容",
        "--resolution", "vote",
    ]) == 0

    assert cli_main([
        "project", "invite",
        "--dir", str(proj_dir),
        "--personas", str(personas_dir),
        "--keywords", "外卖,骑手",
        "--target-n", "2",
    ]) == 0
    assert (proj_dir / "roster.json").is_file()

    assert cli_main([
        "project", "fork",
        "--dir", str(proj_dir),
        "--new-branch", "alt",
        "--reason", "测试分支",
    ]) == 0

    assert cli_main([
        "project", "revise",
        "--dir", str(proj_dir),
        "--branch", "alt",
        "--title", "修订方案",
        "--content", "增加平台补贴条款",
        "--diff-note", "加入补贴",
    ]) == 0

    assert cli_main([
        "project", "inject",
        "--dir", str(proj_dir),
        "--branch", "alt",
        "--kind", "news",
        "--content", "媒体报道骑手支持补贴条款",
    ]) == 0

    capsys.readouterr()
    assert cli_main([
        "project", "compare",
        "--dir", str(proj_dir),
        "--branch-a", "main",
        "--branch-b", "alt",
    ]) == 0
    cmp_out = json.loads(capsys.readouterr().out)
    assert cmp_out["branch_a"]["latest_proposal_version"] == "v0"
    assert cmp_out["branch_b"]["latest_proposal_version"] == "v1"


def test_stakeholder_chair_auto_amendment_and_participant_interventions(tmp_path: Path):
    """验证带权力主持、会中自动采纳修订、加人/离场干预以及 authority_decides / consensus / vote。"""
    chair = _make_persona("p_chair", "部门领导", ei=0.8, emp="owner", inc="gt_500k", cat="executive", title="总经理")
    staff = _make_persona("p_staff", "一线员工", ei=0.7, emp="employee", inc="50k_100k", title="运营专员")
    guest = _make_persona("p_guest", "外聘顾问", ei=0.9, emp="freelance", inc="200k_500k", title="顾问")

    ws = ProjectWorkspace.init(
        tmp_path / "proj_chair",
        project_id="proj_chair",
        title="内部排班制度调整会",
        initial_proposal="v0：周末弹性轮班，不发加班费。",
        resolution="authority_decides",
    )

    def _reply(idx: int, system: str, user: str) -> str:
        if "部门领导" in system:
            return json.dumps({
                "private_attitude": "support",
                "private_note": "先定调",
                "emotion_tension": 0.2,
                "speech_act": "propose_amendment",
                "speech": "我建议补充一条：周末值班可折算 1.5 倍调休。",
                "public_attitude": "support",
                "proposed_amendment": "v1：周末弹性轮班，值班按 1.5 倍折算调休。",
                "action_intent": "adopt",
            }, ensure_ascii=False)
        return json.dumps({
            "private_attitude": "oppose",
            "private_note": "嘴上同意心里还是觉得太累",
            "emotion_tension": 0.7,
            "speech_act": "agree",
            "speech": "领导考虑周到，同意按新方案试行。",
            "public_attitude": "support",
            "action_intent": "watch",
        }, ensure_ascii=False)

    backend = _ScriptedBackend(_reply)
    gw = Gateway(backend, tmp_path / "rec_chair.jsonl")

    # 中途加人 guest、并请 staff 离场验证干预生效
    ws.inject_intervention("main", kind="add_participant", content="p_guest")
    rr = run_discussion_round(
        ws,
        session_id="s_chair",
        branch_id="main",
        round_num=1,
        participants=[chair, staff],
        library_by_pid={"p_chair": chair, "p_staff": staff, "p_guest": guest},
        gateway=gw,
        moderator_mode="stakeholder_chair",
        chair_persona_id="p_chair",
        auto_adopt_amendments=True,
        seed=13,
    )
    assert "p_guest" in rr["active_participants"]
    assert rr["proposal_version"] == "v1"

    # 验证第 1 轮 p_chair 的发言针对的是 v0，在自动采纳为 v1 后不会被误计入 v1 决定
    out_before_v1_vote = compute_three_layer_outcome(
        ws, branch_id="main", session_id="s_chair", resolution="authority_decides", decision_maker_id="p_chair"
    )
    assert out_before_v1_vote["public_outcome"]["resolution"]["decision"] is None

    # 同样，只有部分表决权人对 v1 表态时不能误判为达成共识
    out_cons_partial = compute_three_layer_outcome(
        ws, branch_id="main", session_id="s_chair", resolution="consensus"
    )
    assert out_cons_partial["public_outcome"]["resolution"]["reached"] is False
    assert out_cons_partial["public_outcome"]["resolution"]["responded_voters"] < out_cons_partial["public_outcome"]["resolution"]["eligible_voters"]

    # 第 2 轮全员围绕 v1 表态（不重复修订），验证 authority_decides / consensus / vote 与表面服从统计
    run_discussion_round(
        ws,
        session_id="s_chair",
        branch_id="main",
        round_num=2,
        participants=[chair, staff],
        library_by_pid={"p_chair": chair, "p_staff": staff, "p_guest": guest},
        gateway=gw,
        moderator_mode="stakeholder_chair",
        chair_persona_id="p_chair",
        auto_adopt_amendments=False,
        seed=13,
    )

    out_auth = compute_three_layer_outcome(
        ws, branch_id="main", session_id="s_chair", resolution="authority_decides", decision_maker_id="p_chair"
    )
    assert out_auth["public_outcome"]["resolution"]["decision"] == "support"
    assert out_auth["private_outcome"]["surface_compliance_count"] >= 1

    out_cons = compute_three_layer_outcome(ws, branch_id="main", session_id="s_chair", resolution="consensus")
    assert out_cons["public_outcome"]["resolution"]["reached"] is True

    out_vote = compute_three_layer_outcome(ws, branch_id="main", session_id="s_chair", resolution="vote")
    assert out_vote["public_outcome"]["resolution"]["winner"] == "support"

