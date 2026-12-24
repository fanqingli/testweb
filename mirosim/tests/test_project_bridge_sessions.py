"""测试 P0-2：panel 与 diffusion 桥接进项目统一事件时间线及 Web 观察台加载（全离线）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mirosim.cli import main as cli_main
from mirosim.project.runner import estimate_session_calls
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.loader import load_target_detail

EXAMPLES_PERSONAS = Path(__file__).resolve().parents[1] / "examples" / "personas"


def test_estimate_panel_and_diffusion() -> None:
    est_p = estimate_session_calls(stage_type="panel", participant_count=10)
    assert est_p["estimated_calls"] == 10
    assert est_p["moderator_calls"] == 0
    assert est_p["rounds"] == 1

    est_d = estimate_session_calls(stage_type="diffusion", participant_count=10, steps=3, fanout=2)
    assert est_d["estimated_calls"] == 30
    assert est_d["rounds"] == 3
    assert est_d["scale_advisory"] is not None


def test_full_pipeline_panel_discussion_briefing_diffusion_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = tmp_path / "proj_full"
    assert cli_main([
        "project", "init",
        "--dir", str(proj),
        "--id", "proj_full",
        "--title", "全流程桥接验证",
        "--proposal", "方案v0：建立透明申诉与补贴池",
        "--personas", str(EXAMPLES_PERSONAS),
    ]) == 0
    assert cli_main([
        "project", "invite",
        "--dir", str(proj),
        "--personas", str(EXAMPLES_PERSONAS),
        "--target-n", "3",
    ]) == 0
    capsys.readouterr()

    # 1. panel 匿名独立摸底
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_panel_01",
        "--stage-type", "panel",
        "--backend", "mock",
    ]) == 0
    p_out = json.loads(capsys.readouterr().out)
    assert p_out["recorded_calls"] == 3
    assert p_out["summary"]["stage_type"] == "panel"
    assert p_out["summary"]["valid_responses"] == 3

    # 验证 panel_response 为 private，不会泄露进公开可见事件
    ws = ProjectWorkspace.open(proj)
    pub_events = ws.visible_public_events("main")
    assert all(ev.get("event_type") != "panel_response" for ev in pub_events)

    # 2. discussion 同场讨论
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_disc_01",
        "--stage-type", "discussion",
        "--rounds", "1",
        "--backend", "mock",
    ]) == 0
    capsys.readouterr()

    # 3. briefing 公开纪要回传
    assert cli_main([
        "project", "briefing",
        "--dir", str(proj),
        "--session-id", "s_brf_01",
        "--from-session", "s_disc_01",
    ]) == 0
    capsys.readouterr()

    # 4. diffusion 基于纪要多步传播
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_diff_01",
        "--stage-type", "diffusion",
        "--steps", "3",
        "--fanout", "2",
        "--briefing-session", "s_brf_01",
        "--backend", "mock",
    ]) == 0
    d_out = json.loads(capsys.readouterr().out)
    sm = d_out["summary"]
    assert sm["stage_type"] == "diffusion"
    assert sm["steps_executed"] == 3
    assert sm["total_participants"] == 3
    assert sm["reached_count"] >= 1
    assert "s_diff_01_s1" in sm["mindshare_funnel_by_step"]
    # 第 1 步仅 1 名 seed 被触达，其余 2 人处于 unaware
    assert sm["mindshare_funnel_by_step"]["s_diff_01_s1"].get("unaware") == 2

    # 5. decide 三层最终结果
    assert cli_main([
        "project", "decide",
        "--dir", str(proj),
        "--session-id", "s_dec_01",
        "--resolution", "vote",
    ]) == 0
    dec_out = json.loads(capsys.readouterr().out)
    assert sum(dec_out["outcome"]["private_outcome"]["private_attitude"].values()) == 3

    # 6. Web loader 直接加载项目内 diffusion 漏斗与轨迹
    detail = load_target_detail(proj, "project")
    assert detail["kind"] == "project"
    assert "s_diff_01_s1" in detail["diffusion"]["stage_counts"]
    assert isinstance(detail["diffusion"]["edges"], list)
    assert len(detail["trajectories"]) == 3


def test_private_panel_does_not_block_public_consensus(tmp_path: Path) -> None:
    proj = tmp_path / "proj_cons"
    ws = ProjectWorkspace.init(
        proj,
        project_id="proj_cons",
        title="共识判定隔离验证",
        initial_proposal="方案v0",
        resolution="consensus",
        personas_dir=str(EXAMPLES_PERSONAS),
    )
    # p3 仅做了私下 panel 反应，p1/p2 参加了公开讨论且一致支持
    ws.append_event(
        branch_id="main",
        session_id="s_panel",
        stage_type="panel",
        round_num=1,
        proposal_version="v0",
        actor_id="p3",
        actor_role="stakeholder",
        source="model",
        event_type="panel_response",
        visibility="private",
        public_payload={"speaker_name": "P3", "speech_act": "panel_response"},
        private_payload={"private_attitude": "oppose", "action_intent": "resist"},
    )
    for pid in ("p1", "p2"):
        ws.append_event(
            branch_id="main",
            session_id="s_disc",
            stage_type="discussion",
            round_num=1,
            proposal_version="v0",
            actor_id=pid,
            actor_role="stakeholder",
            source="model",
            event_type="speech",
            visibility="public",
            public_payload={"speaker_name": pid, "public_attitude": "support", "speech": "赞成", "speech_act": "agree"},
            private_payload={"private_attitude": "support", "action_intent": "adopt", "surface_compliance": False},
        )

    from mirosim.project.session_engine import compute_three_layer_outcome
    out = compute_three_layer_outcome(ws, branch_id="main")
    res = out["public_outcome"]["resolution"]
    assert res["mode"] == "consensus"
    assert res["eligible_voters"] == 2
    assert res["responded_voters"] == 2
    assert res["reached"] is True
    assert res["consensus_value"] == "support"


def test_interrupted_panel_and_diffusion_resume_without_duplicates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mirosim.project.bridge_sessions.hard_params", lambda *a: {"share_propensity": 1.0})
    proj = tmp_path / "proj_resume"
    assert cli_main([
        "project", "init",
        "--dir", str(proj),
        "--id", "proj_resume",
        "--title", "中断续跑验证",
        "--proposal", "方案v0",
        "--personas", str(EXAMPLES_PERSONAS),
    ]) == 0
    assert cli_main([
        "project", "invite",
        "--dir", str(proj),
        "--personas", str(EXAMPLES_PERSONAS),
        "--target-n", "3",
    ]) == 0
    capsys.readouterr()

    # 1. panel 预算不足中断（仅完成 1 人）
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_panel_res",
        "--stage-type", "panel",
        "--max-calls", "1",
        "--backend", "mock",
    ]) == 1
    capsys.readouterr()

    # 提高预算用同一 session-id 续跑，完成后总计恰好 3 条 panel_response、无重复事件
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_panel_res",
        "--stage-type", "panel",
        "--max-calls", "5",
        "--backend", "mock",
    ]) == 0
    p_res = json.loads(capsys.readouterr().out)
    assert p_res["summary"]["valid_responses"] == 3
    ws = ProjectWorkspace.open(proj)
    panel_evs = [ev for ev in ws.branch_events("main", session_id="s_panel_res") if ev["event_type"] == "panel_response"]
    assert len(panel_evs) == 3

    # 已完整完成的 panel 再跑同 session-id 仍被拒绝
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_panel_res",
        "--stage-type", "panel",
        "--backend", "mock",
    ]) == 2
    capsys.readouterr()

    # 2. 在 diffusion 前分叉一个干净分支 pre_diff
    ws.fork_branch("pre_diff", from_branch="main", reason="传播前分叉")

    # 3. main 上 diffusion 预算不足中断再续跑
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_diff_res",
        "--stage-type", "diffusion",
        "--steps", "3",
        "--fanout", "2",
        "--max-calls", "1",
        "--backend", "mock",
    ]) == 1
    capsys.readouterr()
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_diff_res",
        "--stage-type", "diffusion",
        "--steps", "3",
        "--fanout", "2",
        "--max-calls", "10",
        "--backend", "mock",
    ]) == 0
    capsys.readouterr()
    diff_evs = [ev for ev in ws.branch_events("main", session_id="s_diff_res") if ev["event_type"] == "diffusion_step"]
    assert len({(ev["round"], ev["actor_id"]) for ev in diff_evs}) == len(diff_evs)

    # 4. Web loader 在 pre_diff 分支上不应显示 main 后续跑出的 diffusion 漏斗
    detail_main = load_target_detail(proj, "project", branch_id="main")
    detail_pre = load_target_detail(proj, "project", branch_id="pre_diff")
    assert "s_diff_res_s1" in detail_main["diffusion"]["stage_counts"]
    assert detail_pre["diffusion"]["stage_counts"] == {}
    assert detail_pre["diffusion"]["edges"] == []

    # 5. 从已完成 diffusion 之后分叉出的子分支不能再用同一 session-id 重跑该已完成场次
    ws.fork_branch("post_diff", from_branch="main", reason="传播后分叉")
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--branch", "post_diff",
        "--session-id", "s_diff_res",
        "--stage-type", "diffusion",
        "--steps", "3",
        "--fanout", "2",
        "--backend", "mock",
    ]) == 2
    capsys.readouterr()

    # 6. panel 中断后若方案被修订，用同一 session-id 续跑必须拒绝混拼版本
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--branch", "pre_diff",
        "--session-id", "s_panel_ver",
        "--stage-type", "panel",
        "--max-calls", "1",
        "--backend", "mock",
    ]) == 1
    capsys.readouterr()
    assert cli_main([
        "project", "revise",
        "--dir", str(proj),
        "--branch", "pre_diff",
        "--title", "修订版",
        "--content", "方案v1：修订后版本",
        "--diff-note", "修订版本",
    ]) == 0
    capsys.readouterr()
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--branch", "pre_diff",
        "--session-id", "s_panel_ver",
        "--stage-type", "panel",
        "--max-calls", "5",
        "--backend", "mock",
    ]) == 2
    capsys.readouterr()
