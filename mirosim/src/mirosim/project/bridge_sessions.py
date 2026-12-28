"""将 panel（独立反应）与 diffusion（多步传播）桥接进项目统一事件时间线（P0-2）。"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from mirosim import NOTICE, ROOT
from mirosim.core.attitude import AttitudeSpec
from mirosim.core.gateway import Gateway
from mirosim.core.rng import u01
from mirosim.persona.behavior import hard_params
from mirosim.persona.render import load_template, system_prompt
from mirosim.project import participation
from mirosim.project.archive import prior_context
from mirosim.project.continuity import call_participant, session_recall
from mirosim.project.provenance import origin
from mirosim.project.session_engine import (
    _attitude_format_json,
    _parse_reply,
    _resolve_active_participants,
    _resolve_member,
    compute_three_layer_outcome,
    events_before_run,
)
from mirosim.project.workspace import ProjectWorkspace

VALID_MINDSHARE_STAGES = (
    "unaware",
    "aware",
    "mindshare",
    "consideration",
    "converted",
    "advocate",
    "resistant",
)
VALID_ACTIVE_STAGES = VALID_MINDSHARE_STAGES[1:]


def _public_news(ws: ProjectWorkspace, branch: str, session_id: str) -> str:
    news = []
    for event in events_before_run(ws, branch, session_id):  # 续跑沿用场次开始时的消息
        if event["event_type"] == "intervention" and event["visibility"] == "public":
            payload = event["public_payload"]
            if payload.get("kind") == "news" and payload.get("content"):
                news.append(str(payload["content"]))
    return "\n【公开消息】\n" + "\n".join(news) if news else ""


def _panel_user_prompt(
    *,
    as_of_date: str,
    title: str,
    background: str,
    proposal_version: str,
    proposal_content: str,
    briefing_summary: str,
    spec: AttitudeSpec,
    action_options: list[str],
) -> str:
    brief_block = f"\n【前序纪要】\n{briefing_summary}\n" if briefing_summary.strip() else ""
    bg_block = f"背景：{background}\n" if background.strip() else ""
    return (
        f"今天是{as_of_date}。这是一次匿名独立摸底（其他参会人看不到你的回答）。\n"
        f"项目主题：{title}\n"
        f"{bg_block}"
        f"【当前评估方案（版本 {proposal_version}）】\n{proposal_content}\n"
        f"{brief_block}\n"
        "请站在你自己的处境、利益和性格，独立给出你的真实内心判断与行动意向。只输出一个合法 JSON 对象：\n"
        "{\n"
        '  "private_thought": "内心真实想法（1-3句）",\n'
        f'  "attitude": {_attitude_format_json(spec)},\n'
        '  "quote": "你会私下脱口而出的一句真实评价（不超过80字）",\n'
        f'  "action_intent": "{" | ".join(action_options)}"\n'
        "}\n"
    )


def _diffusion_user_prompt(
    *,
    as_of_date: str,
    title: str,
    proposal_version: str,
    proposal_content: str,
    briefing_summary: str,
    step: int,
    exposures: list[dict[str, Any]],
    current_stage: str,
    spec: AttitudeSpec,
    action_options: list[str],
) -> str:
    lines: list[str] = []
    for ex in exposures:
        if ex.get("source_kind") == "direct":
            lines.append(f"- [官方/直接渠道] {ex.get('text', '')}")
        else:
            lines.append(f"- [熟人/同行转述 · 来自 {ex.get('from_name', '某人')}] {ex.get('text', '')}")
    exp_text = "\n".join(lines) or "- 无新信息"
    brief_block = f"\n【前序纪要摘要】\n{briefing_summary}\n" if briefing_summary.strip() else ""
    return (
        f"今天是{as_of_date}。现在是项目「{title}」（方案版本 {proposal_version}）的第 {step} 步信息传播。\n"
        f"你之前对该议题的心智阶段是：{current_stage}。\n"
        f"【本步你听到的信息】\n{exp_text}\n"
        f"{brief_block}\n"
        "请判断你听到后的真实想法、最新心智阶段、以及你会不会主动转述给身边的人（share=true 时给出你的转述原话）。只输出一个合法 JSON 对象：\n"
        "{\n"
        '  "private_thought": "内心真实想法",\n'
        f'  "attitude": {_attitude_format_json(spec)},\n'
        f'  "mindshare_stage": "{" | ".join(VALID_ACTIVE_STAGES)}",\n'
        '  "share": true,\n'
        '  "share_text": "若 share 为 true，用你自己的口吻转述（不超过80字）；否则为空字符串",\n'
        f'  "action_intent": "{" | ".join(action_options)}"\n'
        "}\n"
    )


def _parse_panel_payload(raw: str, spec: AttitudeSpec, action_options: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    obj = _parse_reply(raw)
    if obj is None:
        return None, "不是合法 JSON 对象"
    val, err = spec.validate(obj.get("attitude"))
    if err is not None:
        return None, f"attitude 无效：{err}"
    thought = str(obj.get("private_thought") or "").strip()
    quote = str(obj.get("quote") or "").strip()
    action = str(obj.get("action_intent") or "").strip()
    if action not in action_options:
        action = None
    return {
        "private_thought": thought,
        "attitude": val,
        "quote": quote,
        "action_intent": action,
    }, None


def _parse_diffusion_payload(raw: str, spec: AttitudeSpec, action_options: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    obj = _parse_reply(raw)
    if obj is None:
        return None, "不是合法 JSON 对象"
    val, err = spec.validate(obj.get("attitude"))
    if err is not None:
        return None, f"attitude 无效：{err}"
    stage = str(obj.get("mindshare_stage") or "aware").strip()
    if stage not in VALID_ACTIVE_STAGES:
        stage = "aware"
    share = bool(obj.get("share", False))
    share_text = str(obj.get("share_text") or "").strip()
    if not share_text:
        share = False
    action = str(obj.get("action_intent") or "").strip()
    if action not in action_options:
        action = None
    return {
        "private_thought": str(obj.get("private_thought") or "").strip(),
        "attitude": val,
        "mindshare_stage": stage,
        "share": share,
        "share_text": share_text,
        "action_intent": action,
    }, None


def _present(ws: ProjectWorkspace, branch: str, session_id: str, people: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """去掉开场前已离场的人，保持传入顺序。"""
    active, _, _ = _resolve_active_participants(
        ws, branch, people, {p["persona_id"]: p for p in people}, before_session=session_id
    )
    if not active:
        raise ValueError("参会人数至少为 1（名单为空或已全部离场）")
    present = {p["persona_id"] for p in active}
    return [p for p in people if p["persona_id"] in present]


def run_panel_session(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    participants: list[dict[str, Any]],
    gateway: Gateway,
    branch_id: str = "main",
    roles_by_pid: dict[str, str] | None = None,
    model_assignments: dict[str, str] | None = None,
    briefing_summary: str = "",
    seed: int = 42,
    behavior_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在项目时间线上执行匿名独立摸底（panel）：参会人互不可见，结果写入私下事件并生成汇总。"""
    workspace.branch_meta(branch_id)
    participants = _present(workspace, branch_id, session_id, participants)
    spec = workspace.attitude_spec
    proposal = workspace.latest_proposal(branch_id)
    as_of_date = str(workspace.config.get("as_of_date") or "2026-12-01")
    title = str(workspace.config.get("title") or workspace.project_id)
    background = str(workspace.config.get("background") or "") + _public_news(workspace, branch_id, session_id)
    action_options = list(workspace.config.get("action_options") or ["adopt", "wait", "voice", "none", "resist"])

    if behavior_cfg is None:
        behavior_cfg = yaml.safe_load((ROOT / "config" / "mbti_behavior_map.yaml").read_text(encoding="utf-8"))
    text_cfg = yaml.safe_load((ROOT / "config" / "persona_text.yaml").read_text(encoding="utf-8"))
    sys_tpl = load_template(ROOT, "persona_system")

    attitudes: list[Any] = []
    errors: list[dict[str, Any]] = []

    # 续跑兼容：跳过本分支本场次已写入的 panel_response，但若中断期间方案版本已变更则拒绝混拼
    existing_panel_by_pid: dict[str, dict[str, Any]] = {}
    for ev in workspace.branch_events(branch_id):
        if ev.get("session_id") == session_id and ev.get("event_type") in ("panel_response", "invalid_turn"):
            ev_ver = str(ev.get("proposal_version") or "")
            if ev_ver and ev_ver != str(proposal["version"]):
                raise ValueError(
                    f"场次 {session_id} 已有方案版本 {ev_ver} 的记录，与当前版本 {proposal['version']} 不一致；"
                    "请使用新的 --session-id 对新版本重新摸底。"
                )
            aid = str(ev.get("actor_id") or "")
            if aid:
                existing_panel_by_pid[aid] = ev

    recall = session_recall(workspace, branch_id, session_id)
    if not existing_panel_by_pid and gateway.recorded_calls and not gateway.replay:
        # 旧场次若只有失败录制，没有可还原的起点；沿用当时不含回忆的提示。
        recall = {}
    for p in participants:
        pid = str(p["persona_id"])
        if pid in existing_panel_by_pid:
            priv = existing_panel_by_pid[pid].get("private_payload") or {}
            if priv.get("private_attitude") is not None:
                attitudes.append(priv["private_attitude"])
            if priv.get("error"):
                errors.append({"persona_id": pid, "error": priv["error"]})
            continue
        role = (roles_by_pid or {}).get(pid, "stakeholder")
        user_prompt = _panel_user_prompt(
            as_of_date=as_of_date,
            title=title,
            background="\n".join(filter(None, (background, workspace.material_for(role)))),
            proposal_version=proposal["version"],
            proposal_content=proposal["content"],
            briefing_summary=briefing_summary,
            spec=spec,
            action_options=action_options,
        )
        user_prompt += participation.ask(workspace)
        user_prompt += prior_context(workspace, pid)
        sys_prompt = system_prompt(sys_tpl, p, behavior_cfg, text_cfg, as_of_date)
        member_id = _resolve_member(pid, gateway, model_assignments)
        res, recalled_ids = call_participant(
            gateway, recall.get(pid, []),
            system=sys_prompt,
            user=user_prompt,
            purpose="session_panel",
            run_id=f"{workspace.project_id}:{branch_id}:{session_id}:{pid}",
            ordinal=0,
            seed=seed,
            member=member_id,
        )
        parsed, err = _parse_panel_payload(res.text, spec, action_options)
        if parsed is None:
            errors.append({"persona_id": pid, "error": err or "解析失败"})
            workspace.append_event(
                branch_id=branch_id, session_id=session_id, stage_type="panel", round_num=1,
                proposal_version=proposal["version"], actor_id=pid, actor_role=role, model_member=member_id, **origin(gateway, member_id, p),
                source="model", event_type="invalid_turn", visibility="self", private_payload={"error": err},
            )
            continue

        attitudes.append(parsed["attitude"])
        workspace.append_event(
            branch_id=branch_id,
            session_id=session_id,
            stage_type="panel",
            round_num=1,
            proposal_version=proposal["version"],
            actor_id=pid,
            actor_role=role,
            source="model",
            event_type="panel_response",
            visibility="private",
            public_payload={
                "speaker_name": p.get("name", pid),
                "speech_act": "panel_response",
            },
            private_payload={
                "quote": parsed["quote"],
                "private_note": parsed["private_thought"],
                "recalled_event_ids": recalled_ids,
                "private_attitude": parsed["attitude"],
                "action_intent": parsed["action_intent"],
                "surface_compliance": False,
                **participation.answer(workspace, _parse_reply(res.text)),
            },
            model_member=member_id, **origin(gateway, member_id, p),
        )

    outcome = compute_three_layer_outcome(workspace, branch_id=branch_id, session_id=session_id)
    summary = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": "panel",
        "branch_id": branch_id,
        "proposal_version": proposal["version"],
        "participant_count": len(participants),
        "valid_responses": len(attitudes),
        "errors": errors,
        "attitude_summary": spec.summarize(attitudes),
        "action_distribution": outcome["action_outcome"]["action_distribution"],
        "outcome": outcome,
    }
    workspace.save_session_summary(session_id, summary)
    return summary


def run_diffusion_session(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    participants: list[dict[str, Any]],
    gateway: Gateway,
    branch_id: str = "main",
    steps: int = 3,
    fanout: int = 2,
    seed_persona_ids: list[str] | None = None,
    roles_by_pid: dict[str, str] | None = None,
    model_assignments: dict[str, str] | None = None,
    briefing_summary: str = "",
    seed: int = 42,
    behavior_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在项目时间线上执行多步口碑传播与心智演化（diffusion），完整记录每步漏斗（含 unaware）与 share_edge 归因边。"""
    workspace.branch_meta(branch_id)
    if steps < 1:
        raise ValueError("steps 至少为 1")
    if fanout < 0:
        raise ValueError("fanout 不能为负数")
    participants = _present(workspace, branch_id, session_id, participants)

    spec = workspace.attitude_spec
    proposal = workspace.latest_proposal(branch_id)
    as_of_date = str(workspace.config.get("as_of_date") or "2026-12-01")
    title = str(workspace.config.get("title") or workspace.project_id)
    action_options = list(workspace.config.get("action_options") or ["adopt", "wait", "voice", "none", "resist"])

    if behavior_cfg is None:
        behavior_cfg = yaml.safe_load((ROOT / "config" / "mbti_behavior_map.yaml").read_text(encoding="utf-8"))
    text_cfg = yaml.safe_load((ROOT / "config" / "persona_text.yaml").read_text(encoding="utf-8"))
    sys_tpl = load_template(ROOT, "persona_system")

    by_pid = {str(p["persona_id"]): p for p in participants}
    all_pids = list(by_pid.keys())

    if seed_persona_ids:
        seeds = [pid for pid in seed_persona_ids if pid in by_pid]
    else:
        n_seed = max(1, round(len(all_pids) * 0.2))
        seeds = all_pids[:n_seed]
    if not seeds:
        seeds = [all_pids[0]]

    stage_by_pid: dict[str, str] = {pid: "unaware" for pid in all_pids}
    ever_reached: set[str] = set()
    initial_msg = proposal["content"] + _public_news(workspace, branch_id, session_id)

    current_inbox: dict[str, list[dict[str, Any]]] = {
        pid: [{"source_kind": "direct", "from_persona_id": None, "from_name": "官方发布", "text": initial_msg}]
        for pid in seeds
    }

    funnel_by_step: dict[str, dict[str, int]] = {}
    share_edges_count = 0
    errors: list[dict[str, Any]] = []

    # 续跑兼容：记录本分支本场次已写入的 diffusion_step 与 share_edge，若方案版本已变更则拒绝混拼
    existing_diff_steps: set[tuple[int, str]] = set()
    existing_share_edges: set[tuple[int, str, str]] = set()
    for ev in workspace.branch_events(branch_id):
        if ev.get("session_id") != session_id:
            continue
        if ev.get("event_type") in ("diffusion_step", "share_edge", "invalid_turn"):
            ev_ver = str(ev.get("proposal_version") or "")
            if ev_ver and ev_ver != str(proposal["version"]):
                raise ValueError(
                    f"场次 {session_id} 已有方案版本 {ev_ver} 的传播记录，与当前版本 {proposal['version']} 不一致；"
                    "请使用新的 --session-id 对新版本重新传播。"
                )
        r = int(ev.get("round") or 0)
        aid = str(ev.get("actor_id") or "")
        if ev.get("event_type") in ("diffusion_step", "invalid_turn"):
            existing_diff_steps.add((r, aid))
        elif ev.get("event_type") == "share_edge":
            dst_id = str(ev.get("addressed_to") or (ev.get("public_payload") or {}).get("to_persona_id") or "")
            existing_share_edges.add((r, aid, dst_id))

    recall = session_recall(workspace, branch_id, session_id)
    for step in range(1, steps + 1):
        next_inbox: dict[str, list[dict[str, Any]]] = {}
        active_pids = [pid for pid in all_pids if pid in current_inbox]

        for pid in active_pids:
            p = by_pid[pid]
            exposures = current_inbox[pid]
            ever_reached.add(pid)
            role = (roles_by_pid or {}).get(pid, "stakeholder")
            user_prompt = _diffusion_user_prompt(
                as_of_date=as_of_date,
                title=title,
                proposal_version=proposal["version"],
                proposal_content=proposal["content"],
                briefing_summary=briefing_summary,
                step=step,
                exposures=exposures,
                current_stage=stage_by_pid[pid],
                spec=spec,
                action_options=action_options,
            )
            user_prompt += prior_context(workspace, pid)
            sys_prompt = system_prompt(sys_tpl, p, behavior_cfg, text_cfg, as_of_date)
            member_id = _resolve_member(pid, gateway, model_assignments)
            res, recalled_ids = call_participant(
                gateway, recall.get(pid, []),
                system=sys_prompt,
                user=user_prompt,
                purpose="session_diffusion",
                run_id=f"{workspace.project_id}:{branch_id}:{session_id}:s{step}:{pid}",
                ordinal=0,
                seed=seed,
                member=member_id,
            )
            parsed, err = _parse_diffusion_payload(res.text, spec, action_options)
            if parsed is None:
                errors.append({"step": step, "persona_id": pid, "error": err or "解析失败"})
                if (step, pid) not in existing_diff_steps:
                    workspace.append_event(
                        branch_id=branch_id, session_id=session_id, stage_type="diffusion", round_num=step,
                        proposal_version=proposal["version"], actor_id=pid, actor_role=role, model_member=member_id, **origin(gateway, member_id, p),
                        source="model", event_type="invalid_turn", visibility="self", private_payload={"error": err},
                    )
                    existing_diff_steps.add((step, pid))
                continue

            # 想转发的人再按转述倾向抽签；旧项目没有参与意愿设置，沿用“想转就转”。
            can_send = fanout > 0 and step < steps and len(all_pids) > 1
            passed_on = can_send and parsed["share"] and (
                not participation.enabled(workspace)
                or u01(seed, "session_share", session_id, step, pid) < hard_params(p, behavior_cfg)["share_propensity"]
            )
            prev_stage = stage_by_pid[pid]
            stage_by_pid[pid] = parsed["mindshare_stage"]
            primary_src = exposures[0]

            if (step, pid) not in existing_diff_steps:
                workspace.append_event(
                    branch_id=branch_id,
                    session_id=session_id,
                    stage_type="diffusion",
                    round_num=step,
                    proposal_version=proposal["version"],
                    actor_id=pid,
                    actor_role=role,
                    source="model",
                    event_type="diffusion_step",
                    visibility="private",
                    public_payload={
                        "speaker_name": p.get("name", pid),
                        "speech_act": "diffusion_step",
                        "prev_stage": prev_stage,
                        "mindshare_stage": parsed["mindshare_stage"],
                        "source_kind": primary_src.get("source_kind"),
                        "from_persona_id": primary_src.get("from_persona_id"),
                        "share": parsed["share"],
                        "passed_on": bool(passed_on),
                    },
                    private_payload={
                        "private_note": parsed["private_thought"],
                        "recalled_event_ids": recalled_ids,
                        "private_attitude": parsed["attitude"],
                        "action_intent": parsed["action_intent"],
                        "mindshare_stage": parsed["mindshare_stage"],
                        "share_text": parsed["share_text"] if parsed["share"] else "",
                        "surface_compliance": False,
                    },
                    model_member=member_id, **origin(gateway, member_id, p),
                )
                existing_diff_steps.add((step, pid))

            # 若选择转发且还有下一步，向未触达（优先）或其余同行发送口碑边
            if passed_on:
                unreached = [x for x in all_pids if x != pid and x not in ever_reached and x not in next_inbox]
                others = [x for x in all_pids if x != pid and x not in unreached]
                ranked_unreached = sorted(unreached, key=lambda x: u01("diff_fanout", session_id, step, pid, x, seed))
                ranked_others = sorted(others, key=lambda x: u01("diff_fanout_o", session_id, step, pid, x, seed))
                targets = (ranked_unreached + ranked_others)[:fanout]
                for dst in targets:
                    share_edges_count += 1
                    if (step, pid, dst) not in existing_share_edges:
                        workspace.append_event(
                            branch_id=branch_id,
                            session_id=session_id,
                            stage_type="diffusion",
                            round_num=step,
                            proposal_version=proposal["version"],
                            actor_id=pid,
                            actor_role=role,
                            source="model",
                            event_type="share_edge",
                            visibility="public",
                            addressed_to=dst,
                            public_payload={
                                "speaker_name": p.get("name", pid),
                                "from_persona_id": pid,
                                "to_persona_id": dst,
                                "to_name": by_pid[dst].get("name", dst),
                                "channel": "word_of_mouth",
                                "share_text": parsed["share_text"],
                            },
                            model_member=member_id, **origin(gateway, member_id, p),
                        )
                        existing_share_edges.add((step, pid, dst))
                    next_inbox.setdefault(dst, []).append({
                        "source_kind": "word_of_mouth",
                        "from_persona_id": pid,
                        "from_name": p.get("name", pid),
                        "text": parsed["share_text"],
                    })

        # 每步统计完整漏斗（覆盖所有参会人，包括 unaware）
        counts = Counter(stage_by_pid.values())
        funnel_by_step[f"{session_id}_s{step}"] = {
            st: int(counts.get(st, 0)) for st in VALID_MINDSHARE_STAGES if counts.get(st, 0) > 0
        }
        current_inbox = next_inbox

    outcome = compute_three_layer_outcome(workspace, branch_id=branch_id, session_id=session_id)
    summary = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": "diffusion",
        "branch_id": branch_id,
        "proposal_version": proposal["version"],
        "steps_executed": steps,
        "fanout": fanout,
        "seed_persona_ids": seeds,
        "total_participants": len(all_pids),
        "reached_count": len(ever_reached),
        "share_edges_count": share_edges_count,
        "mindshare_funnel_by_step": funnel_by_step,
        "errors": errors,
        "outcome": outcome,
    }
    workspace.save_session_summary(session_id, summary)
    return summary
