"""灵活场次引擎：同轮顺序交互、显式发言动作、可配置主持人、分组/私聊/纪要/决定与三层结果（docs/08）。"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from mirosim import NOTICE, ROOT
from mirosim.core.attitude import AttitudeSpec
from mirosim.core.gateway import Gateway, ReplayMiss
from mirosim.core.rng import u01
from mirosim.engines.deliberation import DEFAULT_MODERATOR_PROMPTS
from mirosim.engines.panel import _parse_reply, parse_cut_reply
from mirosim.persona.behavior import hard_params
from mirosim.persona.render import load_template, system_prompt
from mirosim.persona.tags import estimate_power
from mirosim.project import experts, facilitation, participation
from mirosim.project.archive import prior_context
from mirosim.project.continuity import call_participant, session_recall
from mirosim.project.provenance import origin, provenance
from mirosim.project.templates import TEMPLATES
from mirosim.project.workspace import (
    ProjectWorkspace,
    VALID_RESOLUTIONS,
)

VALID_SPEECH_ACTS = (
    "statement",
    "agree",
    "challenge",
    "question",
    "propose_condition",
    "propose_amendment",
    "pressure",
    "pass",
)

VALID_MODERATOR_MODES = (
    "scripted",
    "ai_moderator",
    "stakeholder_chair",
    "none",
)

_POSITIVE_ACTIONS = {"adopt", "buy_now", "try_or_keep", "comply", "recommend", "support_action"}
_PASSIVE_OR_NEGATIVE_ACTIONS = {"watch", "wait", "wait_deal", "workaround", "exit", "voice", "switch_away", "badmouth", "pass_on"}
_POSITIVE_ATTITUDES = {"support"}


def _session_events(ws: ProjectWorkspace, branch_id: str, session_id: str | None) -> list[dict[str, Any]]:
    """取一场的事件；分组讨论的父场次包含各小组子场次。"""
    if session_id is None:
        return ws.branch_events(branch_id)
    return [
        e for e in ws.branch_events(branch_id)
        if e["session_id"] == session_id
        or (e["stage_type"] == "breakout" and e["session_id"].rpartition("__")[0] == session_id)
    ]


_OLD_MODERATOR_SYSTEM = "你是客观专业、仅依据公开发言控场的讨论会主持人，严禁编造未说出口的内容。只输出 JSON。"  # 只用于回放旧录制


def is_open_speech(ev: dict[str, Any]) -> bool:
    """全场或小组内当众说的话；私下沟通不算。"""
    vis = str(ev.get("visibility") or "")
    return ev.get("event_type") == "speech" and (vis == "public" or vis.startswith("group:"))


def _say_do_test(ws: ProjectWorkspace):
    """返回判断“心里认可、行动没跟上”的函数；项目没有可用口径时返回 None。"""
    cfg, spec = ws.config, ws.attitude_spec
    rule = cfg.get("say_do_rule")
    preset = TEMPLATES.get(cfg.get("template"), {})
    if rule is None and all(cfg.get(k) == preset.get(k) for k in ("attitude_spec", "action_options")):
        rule = preset.get("say_do_rule")
    if rule is None:
        rule = {"attitudes": sorted(_POSITIVE_ATTITUDES), "gap_actions": sorted(_PASSIVE_OR_NEGATIVE_ACTIONS)}
        if not _POSITIVE_ATTITUDES & set(spec.options or []):
            return None
    if not isinstance(rule, dict) or not isinstance(rule.get("gap_actions"), list) or not (
        isinstance(rule.get("attitudes"), list) or isinstance(rule.get("attitude_min"), (int, float))
    ):
        raise ValueError("say_do_rule 须包含 gap_actions 列表，以及 attitudes 列表或 attitude_min 数值")
    gap_actions = set(rule["gap_actions"]) & set(ws.action_options)
    if not gap_actions:
        return None
    if "attitudes" in rule:
        liked = {str(x) for x in rule["attitudes"]}
        return lambda attitude, action: str(attitude) in liked and action in gap_actions
    if spec.is_discrete:
        raise ValueError("attitude_min 只适用于数值态度")
    return lambda attitude, action: attitude >= rule["attitude_min"] and action in gap_actions


def _format_visible_transcript(
    events: list[dict[str, Any]],
    name_by_pid: dict[str, str],
    *,
    max_items: int = 16,
) -> str:
    """仅格式化可见公开事件（绝不触碰 private_payload）。

    保留最近 max_items 条、最近两轮的全部发言，以及全部公开消息和纪要。
    """
    lines: list[str] = []
    last_round = max((int(e["round"]) for e in events if e.get("event_type") in ("speech", "moderator")), default=0)
    for i, ev in enumerate(events):
        pinned = ev.get("event_type") == "briefing" or (
            ev.get("event_type") == "intervention" and (ev.get("public_payload") or {}).get("kind") == "news"
        )
        recent = ev.get("event_type") in ("speech", "moderator") and int(ev["round"]) >= last_round - 1
        if i < len(events) - max_items and not pinned and not recent:
            continue
        et = ev.get("event_type")
        pub = ev.get("public_payload") or {}
        if et == "speech":
            speech = str(pub.get("speech") or "").strip()
            if not speech:
                continue
            actor = name_by_pid.get(ev["actor_id"], ev["actor_id"])
            act = "代表方案方答疑" if pub.get("answers_for_proposal") else pub.get("speech_act") or "statement"
            addr = f"（对{ev['addressed_to']}）" if ev.get("addressed_to") else ""
            lines.append(
                f"[{ev['event_id']} 第{ev['round']}轮 {actor}{addr} · {act}] {speech}{experts.source_note(pub.get('citations'))}"
            )
        elif et == "moderator":
            prompt = str(pub.get("prompt") or "").strip()
            if prompt:
                lines.append(f"[{ev['event_id']} 第{ev['round']}轮 主持人] {prompt}")
        elif et == "proposal_revision":
            ver = pub.get("version") or ev.get("proposal_version")
            note = pub.get("diff_note") or pub.get("title") or ""
            lines.append(f"[{ev['event_id']} 方案更新至 {ver}] {note}")
        elif et == "intervention":
            kind = pub.get("kind") or "news"
            content = str(pub.get("content") or "").strip()
            if content:
                lines.append(f"[{ev['event_id']} 场外介入/{kind}] {content}")
        elif et == "briefing":
            summary = str(pub.get("summary") or "").strip()
            if summary:
                lines.append(f"[{ev['event_id']} 公开纪要] {summary}")
    return "\n".join(lines) if lines else "（尚无公开发言）"


def _attitude_format_json(spec: AttitudeSpec) -> str:
    return json.dumps(spec.prompt_format(), ensure_ascii=False)


def _validate_participant_payload(
    raw_text: str,
    *,
    spec: AttitudeSpec,
    spoke_this_round: bool,
    action_options: list[str],
    max_chars: int | None = None,
    independent_layers: bool = False,
    answers_for_proposal: bool = False,
    finished: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """finished 为被切断的回答里已写完的字段；没写到公开表态时留空，不用内心态度代替。"""
    obj = finished if finished is not None else _parse_reply(raw_text)
    if obj is None:
        return None, "输出不是合法 JSON 对象"

    priv_raw = obj.get("private_attitude", obj.get("private_stance"))
    priv_val, err = spec.validate(priv_raw)
    if err and not independent_layers:
        return None, f"private_attitude 校验失败：{err}"

    priv_note = str(obj.get("private_note") or "").strip()
    try:
        tension = float(obj.get("emotion_tension", 0.4))
    except (TypeError, ValueError):
        tension = 0.4
    tension = round(max(0.0, min(1.0, tension)), 3)

    act_intent = str(obj.get("action_intent") or "").strip()
    if action_options and act_intent not in action_options:
        act_intent = None

    result: dict[str, Any] = {
        "private_attitude": priv_val,
        "private_note": priv_note,
        "emotion_tension": tension,
        "action_intent": act_intent,
    }

    if not spoke_this_round:
        return result, None

    pub_raw = obj.get("public_attitude", obj.get("public_stance", None if independent_layers else priv_val))
    pub_val, err = spec.validate(pub_raw)
    if answers_for_proposal or finished is not None and not {"public_attitude", "public_stance"} & finished.keys():
        pub_val = None
    elif err and not independent_layers:
        return None, f"public_attitude 校验失败：{err}"

    speech_act = str(obj.get("speech_act") or "statement").strip()
    if speech_act not in VALID_SPEECH_ACTS:
        speech_act = "statement"

    speech = str(obj.get("speech") or "").strip()
    if independent_layers and not isinstance(obj.get("speech"), str):
        speech = ""
    truncated = False
    if max_chars and len(speech) > max_chars:  # 只有旧录制或调用方指定时才切
        speech = speech[:max_chars]
        truncated = True
    if not speech and speech_act != "pass":
        speech_act = "pass"
    if independent_layers and speech_act == "pass":
        pub_val = None

    reply_to = obj.get("reply_to")
    if reply_to is not None:
        reply_to = str(reply_to).strip() or None
    addressed_to = obj.get("addressed_to")
    if addressed_to is not None:
        addressed_to = str(addressed_to).strip() or None
    condition = obj.get("condition")
    if condition is not None:
        condition = str(condition).strip() or None
    amendment = obj.get("proposed_amendment")
    if amendment is not None:
        amendment = str(amendment).strip() or None
    if answers_for_proposal:  # 代表方案方说的话不算本人立场，也不能当场改方案。
        condition = amendment = None

    result.update({
        "public_attitude": pub_val,
        "speech_act": speech_act,
        "speech": speech,
        "speech_truncated": truncated,
        "reply_to": reply_to,
        "addressed_to": addressed_to,
        "condition": condition,
        "proposed_amendment": amendment,
        "surface_compliance": pub_val is not None and priv_val is not None and spec.is_different(pub_val, priv_val),
    })
    return result, None


def _validate_moderator_payload(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    obj = _parse_reply(raw_text)
    if obj is None:
        return None, "主持人输出不是合法 JSON 对象"
    prompt = str(obj.get("prompt") or "").strip()
    if not prompt:
        return None, "主持人 prompt 不能为空"
    call_on = obj.get("call_on")
    call_on = [str(x).strip() for x in (call_on if isinstance(call_on, list) else [call_on]) if x and str(x).strip()]
    compromise = obj.get("proposed_compromise")
    if compromise is not None:
        compromise = str(compromise).strip() or None
    return {
        "prompt": prompt,
        "call_on": call_on,
        "focus_tension": str(obj.get("focus_tension") or "").strip(),
        "proposed_compromise": compromise,
        "recommend_decision": bool(obj.get("recommend_decision", False)),
    }, None


def events_before_run(ws: ProjectWorkspace, branch_id: str, session_id: str) -> list[dict[str, Any]]:
    """摸底、刷到广告或传播开始作答前的事件。"""
    events = ws.branch_events(branch_id)
    end = next((i for i, e in enumerate(events) if e["session_id"] == session_id
                and e["event_type"] in ("panel_response", "diffusion_step", "encounter_response", "invalid_turn")), len(events))
    return events[:end]


def _resolve_active_participants(
    workspace: ProjectWorkspace,
    branch_id: str,
    base_participants: list[dict[str, Any]],
    library_by_pid: dict[str, dict[str, Any]],
    *,
    before_session: str | None = None,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """读取中途干预（加人/离场/换主持风格/指定点名）和本人选择的离开，返回当前有效参会人与最新主持覆写。

    before_session 用于摸底和传播：续跑沿用该场开始时的名单。
    """
    active = {p["persona_id"]: p for p in base_participants}
    order = [p["persona_id"] for p in base_participants]
    style_override: str | None = None
    call_on_override: str | None = None

    events = (workspace.branch_events(branch_id) if before_session is None
              else events_before_run(workspace, branch_id, before_session))
    for ev in events:
        if (ev.get("private_payload") or {}).get("participation") == "leave":
            active.pop(ev["actor_id"], None)
            order = [x for x in order if x != ev["actor_id"]]
            continue
        if ev.get("event_type") != "intervention":
            continue
        pub = ev.get("public_payload") or {}
        kind = pub.get("kind")
        if kind == "add_participant":
            pid = str(pub.get("persona_id") or pub.get("content") or "").strip()
            if pid in library_by_pid and pid not in active:
                active[pid] = library_by_pid[pid]
                order.append(pid)
        elif kind == "remove_participant":
            pid = str(pub.get("persona_id") or pub.get("content") or "").strip()
            if pid in active:
                del active[pid]
                order = [x for x in order if x != pid]
        elif kind == "moderator_style":
            style_override = str(pub.get("style") or pub.get("content") or "").strip() or style_override
        elif kind == "moderator_call_on":
            call_on_override = str(pub.get("persona_id") or pub.get("content") or "").strip() or call_on_override

    return [active[pid] for pid in order if pid in active], style_override, call_on_override


def _resolve_member(
    persona_id: str,
    gateway: Gateway,
    model_assignments: dict[str, str] | None,
) -> str | None:
    if gateway.backends is None:
        return None
    if model_assignments and persona_id in model_assignments:
        m = model_assignments[persona_id]
        if m in gateway.backends:
            return m
    return next(iter(gateway.backends.keys()))


def _build_turn_order_and_speakers(
    participants: list[dict[str, Any]],
    *,
    behavior_cfg: dict[str, Any],
    seed: int,
    session_id: str,
    round_num: int,
    call_on_ids: set[str],
    chair_id: str | None,
    roles_by_pid: dict[str, str] | None = None,
    role_defs: dict[str, dict[str, Any]] | None = None,
    willingness: dict[str, str | None] | None = None,
    resting: set[str] = frozenset(),
) -> tuple[list[dict[str, Any]], set[str]]:
    """计算本轮发言顺序与谁公开发言（含权力差距 power_gap、参与意愿、角色发言权与主持人点名）。"""
    powers = {p["persona_id"]: estimate_power(p) for p in participants}
    if chair_id and chair_id in powers:
        powers[chair_id] = max(powers[chair_id], 0.85)
    max_power = max(powers.values(), default=0.5)

    scored: list[tuple[int, float, float, dict[str, Any]]] = []
    speakers: set[str] = set()
    prop_by_pid: dict[str, float] = {}
    eligible: list[dict[str, Any]] = []

    for p in participants:
        pid = p["persona_id"]
        role = "chair" if pid == chair_id else (roles_by_pid or {}).get(pid, "stakeholder")
        can_speak = True if role == "chair" else bool((role_defs or {}).get(role, {}).get("can_speak", True))
        can_speak = can_speak and pid not in resting
        power_gap = max(0.0, max_power - powers[pid])
        hp = hard_params(p, behavior_cfg)
        sp = max(0.05, float(hp.get("speak_propensity", 0.5)) - 0.3 * power_gap)
        sp = participation.adjust(sp, (willingness or {}).get(pid))
        prop_by_pid[pid] = sp
        if can_speak:
            eligible.append(p)
            roll = u01(seed, "session_speak", session_id, round_num, pid)
            if pid == chair_id or pid in call_on_ids or roll < sp:
                speakers.add(pid)
        priority = 0 if pid == chair_id else (1 if (pid in call_on_ids and can_speak) else 2)
        tie = u01(seed, "session_order", session_id, round_num, pid)
        scored.append((priority, -sp, tie, p))

    if not speakers and eligible:
        top = max(eligible, key=lambda p: (prop_by_pid[p["persona_id"]], p["persona_id"]))
        speakers.add(top["persona_id"])

    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return [x[3] for x in scored], speakers


def eligible_speakers(workspace, participants, roles_by_pid) -> list[str]:
    roles = workspace.config.get("roles") or {}
    return [
        p["persona_id"] for p in participants
        if roles.get(roles_by_pid.get(p["persona_id"], "stakeholder"), {}).get("can_speak", True)
    ]


def run_discussion_round(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    branch_id: str = "main",
    round_num: int,
    participants: list[dict[str, Any]],
    gateway: Gateway,
    stage_type: str = "discussion",
    channel: str = "public",
    moderator_mode: str = "scripted",
    moderator_style: str = "neutral",
    moderator_gateway: Gateway | None = None,
    moderator_member: str | None = None,
    moderator_prompts: list[str] | tuple[str, ...] = DEFAULT_MODERATOR_PROMPTS,
    chair_persona_id: str | None = None,
    roles_by_pid: dict[str, str] | None = None,
    model_assignments: dict[str, str] | None = None,
    library_by_pid: dict[str, dict[str, Any]] | None = None,
    briefing_summary: str = "",
    auto_adopt_amendments: bool = False,
    seed: int = 42,
    call_seed: int | None = None,
    max_chars: int | None = None,
    behavior_cfg: dict[str, Any] | None = None,
    speaker_order: list[str] | None = None,
    must_speak: set[str] = frozenset(),
    answerer_id: str | None = None,
) -> dict[str, Any]:
    """执行单轮顺序交互讨论（discussion / breakout / caucus 通用内核）。"""
    if moderator_mode not in VALID_MODERATOR_MODES:
        raise ValueError(f"不支持的主持人模式：{moderator_mode}")
    if behavior_cfg is None:
        behavior_cfg = yaml.safe_load((ROOT / "config" / "mbti_behavior_map.yaml").read_text(encoding="utf-8"))
    text_cfg = yaml.safe_load((ROOT / "config" / "persona_text.yaml").read_text(encoding="utf-8"))
    as_of_date = str(workspace.config.get("as_of_date", "2026-12-01"))
    sys_tpl = load_template(ROOT, "persona_system")

    lib_map = dict(library_by_pid or {})
    for p in participants:
        lib_map.setdefault(p["persona_id"], p)

    active_participants, style_override, call_on_override = _resolve_active_participants(
        workspace, branch_id, participants, lib_map
    )
    if not active_participants:
        return {
            "session_id": session_id, "branch_id": branch_id, "round": round_num,
            "proposal_version": workspace.latest_proposal(branch_id)["version"],
            "active_participants": [], "speakers": [], "events": [],
        }
    if style_override:
        moderator_style = style_override
    if speaker_order is not None:
        if moderator_mode != "scripted":
            raise ValueError("指定顺序仅支持固定主持词")
        eligible = set(eligible_speakers(workspace, active_participants, roles_by_pid or {}))
        if set(speaker_order) != eligible or len(speaker_order) != len(eligible):
            raise ValueError("指定顺序须恰好覆盖全部有发言权的参会者")

    spec = workspace.attitude_spec
    action_options = workspace.action_options
    name_by_pid = {p["persona_id"]: (p.get("identity") or {}).get("name") or p["persona_id"] for p in active_participants}
    pid_by_name = {v: k for k, v in name_by_pid.items()}
    if answerer_id not in name_by_pid:
        answerer_id = None
    attendee_list = "、".join(
        f"{name_by_pid[p['persona_id']]}（{((p.get('identity') or {}).get('occupation') or {}).get('title') or '参会者'}"
        f"{'，本场代表方案方答疑' if p['persona_id'] == answerer_id else ''}）"
        for p in active_participants
    )

    proposal = workspace.latest_proposal(branch_id)
    proposal_ver = proposal["version"]
    proposal_content = str(proposal.get("content") or workspace.title)

    # 1. 主持人开场/控场（严禁读取 private_payload）
    moderator_prompt = ""
    call_on_ids = (set(must_speak) | {answerer_id}) & set(name_by_pid)
    if call_on_override:
        if call_on_override in name_by_pid:
            call_on_ids.add(call_on_override)
        elif call_on_override in pid_by_name:
            call_on_ids.add(pid_by_name[call_on_override])

    chair_id = chair_persona_id if moderator_mode == "stakeholder_chair" else None
    if chair_id not in name_by_pid:
        chair_id = None
    if moderator_mode == "stakeholder_chair" and chair_id is None:
        chair_id = active_participants[0]["persona_id"]

    resting: list[str] = []
    moderator_event: dict[str, Any] | None = None
    if moderator_mode == "scripted":
        idx = min(max(0, round_num - 1), len(moderator_prompts) - 1)
        moderator_prompt = moderator_prompts[idx] if moderator_prompts else ""
        if moderator_prompt:
            moderator_event = workspace.append_event(
                branch_id=branch_id,
                session_id=session_id,
                stage_type=stage_type,
                round_num=round_num,
                proposal_version=proposal_ver,
                actor_id="moderator",
                actor_role="moderator",
                source="scripted",
                event_type="moderator",
                visibility=channel,
                public_payload={"prompt": moderator_prompt, "style": moderator_style},
            )
    elif moderator_mode == "ai_moderator":
        mod_tpl = load_template(ROOT, "session_moderator")
        charter = load_template(ROOT, "moderator_system").render()
        visible = workspace.visible_public_events(branch_id, channel=channel, session_id=session_id)
        can_call = [pid for pid in eligible_speakers(workspace, active_participants, roles_by_pid or {}) if pid != answerer_id]
        state = facilitation.situation(visible, name_by_pid, can_call, round_num)
        dissent = facilitation.dissenters(visible, state, name_by_pid, can_call, call_on_ids)
        mod_vars = dict(
            as_of_date=workspace.config.get("as_of_date", "2026-12-01"),
            project_title=workspace.title,
            round=round_num,
            moderator_style=moderator_style,
            attendee_list=attendee_list,
            proposal_version=proposal_ver,
            proposal_content=proposal_content,
            transcript_window=_format_visible_transcript(visible, name_by_pid),
            quiet="、".join(name_by_pid[pid] for pid in state["quiet"]),
            loop="；".join("与".join(name_by_pid.get(pid, pid) for pid in pair) for pair in state["loop"]),
            answerer=name_by_pid.get(answerer_id),
            questions=facilitation.open_questions(visible, name_by_pid, answerer_id) if answerer_id else [],
            long_dissent=any(facilitation.is_long(e["public_payload"]["speech"]) for e in dissent.values()),
            numbered=[f"{name_by_pid[pid]}（针对方案 {e['proposal_version']}）：{facilitation.numbered(e['public_payload']['speech'])}" for pid, e in dissent.items()],
            dissent=[f"{name_by_pid[pid]}（针对方案 {e['proposal_version']}）：{e['public_payload']['speech']}" for pid, e in dissent.items()],
        )
        m_gw = moderator_gateway or gateway
        m_member = moderator_member
        if m_gw.backends is not None and m_member is None:
            m_member = next(iter(m_gw.backends.keys()))
        call = dict(
            purpose="session_moderator",
            run_id=f"{workspace.project_id}:{branch_id}:{session_id}:r{round_num}:mod",
            ordinal=0,
            seed=seed,
            member=m_member,
        )
        # 回放旧录制时依次退回早先的提示词；0 为没有控场信息、单人点名的最早版本。
        for facilitated, system in ((4, charter), (3, charter), (2, charter), (2, _OLD_MODERATOR_SYSTEM), (1, _OLD_MODERATOR_SYSTEM), (0, _OLD_MODERATOR_SYSTEM)):
            try:
                res = m_gw.call(system=system, user=mod_tpl.render(**mod_vars, facilitate=facilitated), **call)
                break
            except ReplayMiss:
                if not m_gw.replay or not facilitated:
                    raise
        mod_payload, err = _validate_moderator_payload(res.text)
        if mod_payload is None:
            mod_payload = {
                "prompt": moderator_prompts[min(round_num - 1, len(moderator_prompts) - 1)],
                "call_on": [],
                "focus_tension": f"fallback:{err}",
                "proposed_compromise": None,
                "recommend_decision": False,
            }
        asked = mod_payload["call_on"]
        if facilitated < 3:
            dissent = {}
        if facilitated:
            called, resting = facilitation.choose(
                state, asked, name_by_pid, can_call, keep=call_on_ids, seed=seed, session_id=session_id, round_num=round_num,
                dissent=list(dissent),
            )
            mod_payload["prompt"] = facilitation.announce(
                mod_payload["prompt"], called, asked, resting, name_by_pid, call_on_ids, invite_dissent=facilitated >= 2,
                dissent=dissent,
                points=(_parse_reply(res.text) or {}).get("dissent_points") if facilitated >= 4 else None,
                full_quote=facilitated < 4,
            )
            mod_payload |= {"call_on": called, "resting": resting, **({"dissent": list(dissent)} if dissent else {})}
        else:
            raw = None if err else (_parse_reply(res.text) or {}).get("call_on")
            mod_payload["call_on"] = (str(raw).strip() or None) if raw is not None else None
            target = mod_payload["call_on"]
            called = [target if target in name_by_pid else pid_by_name[target]] if target in {*name_by_pid, *pid_by_name} else []
        call_on_ids |= set(called)
        moderator_prompt = mod_payload["prompt"]
        moderator_event = workspace.append_event(
            branch_id=branch_id,
            session_id=session_id,
            stage_type=stage_type,
            round_num=round_num,
            proposal_version=proposal_ver,
            actor_id="ai_moderator",
            actor_role="moderator",
            source="scripted" if err else "model",
            event_type="moderator",
            visibility=channel,
            public_payload=mod_payload,
            model_member=m_member,
            **origin(m_gw, m_member),
        )
    elif moderator_mode == "stakeholder_chair" and chair_id:
        chair_name = name_by_pid.get(chair_id, chair_id)
        moderator_prompt = f"本轮由 {chair_name} 主持，请围绕当前方案 {proposal_ver} 逐一表态并回应争议。"
        moderator_event = workspace.append_event(
            branch_id=branch_id,
            session_id=session_id,
            stage_type=stage_type,
            round_num=round_num,
            proposal_version=proposal_ver,
            actor_id=chair_id,
            actor_role="chair",
            source="stakeholder_chair",
            event_type="moderator",
            visibility=channel,
            public_payload={"prompt": moderator_prompt, "chair_id": chair_id},
        )

    # 2. 确定轮内顺序与公开发言名单
    if speaker_order is not None:
        speakers = set(speaker_order)
        rank = {pid: i for i, pid in enumerate(speaker_order)}
        ordered = sorted(active_participants, key=lambda p: rank.get(p["persona_id"], len(rank)))
    else:
        ordered, speakers = _build_turn_order_and_speakers(
            active_participants,
            behavior_cfg=behavior_cfg,
            seed=seed,
            session_id=session_id,
            round_num=round_num,
            call_on_ids=call_on_ids,
            chair_id=chair_id,
            roles_by_pid=roles_by_pid,
            role_defs=workspace.config.get("roles") or {},
            willingness=participation.latest(workspace.branch_events(branch_id)),
            resting=set(resting),
        )

    turn_tpl = load_template(ROOT, "session_discussion_turn")
    recall = session_recall(workspace, branch_id, session_id)
    stage_label = {
        "discussion": "同场讨论",
        "breakout": "分组讨论",
        "caucus": "私下沟通",
    }.get(stage_type, "讨论")

    round_events: list[dict[str, Any]] = []
    if moderator_event is not None:
        round_events.append(moderator_event)

    # 3. 轮内依次生成：先由全部发言者按序公开发言（后发言者立即可见前面人的原话），
    #    再在轮末统一执行旁听者的内心更新，确保旁听者看到本轮完整公开内容。
    #    答疑人最后发言，以便回应本轮刚提出的问题。
    execution_order = (
        sorted((p for p in ordered if p["persona_id"] in speakers), key=lambda p: p["persona_id"] == answerer_id)
        + [p for p in ordered if p["persona_id"] not in speakers]
    )
    for p in execution_order:
        pid = p["persona_id"]
        spoke = pid in speakers
        role = "chair" if pid == chair_id else (roles_by_pid or {}).get(pid, "stakeholder")

        # 实时读取可见公开事件（严格不包含 private_payload，包含本轮前面刚说的话）
        visible = workspace.visible_public_events(
            branch_id, channel=channel, actor_id=pid, session_id=session_id
        )
        # 场上表态人数（仅从公开事件提取，按 majority_visibility 抽签决定是否展示）
        stances = facilitation.stances(visible, name_by_pid)
        pub_attitudes = [
            (ev.get("public_payload") or {}).get("public_attitude")
            for ev in visible
            if ev.get("event_type") == "speech"
            and (ev.get("public_payload") or {}).get("public_attitude") is not None
        ]
        hp = hard_params(p, behavior_cfg)
        maj_vis = float(hp.get("majority_visibility", 0.5))
        room_hint = old_hint = None
        if pub_attitudes and u01(seed, "session_maj", session_id, round_num, pid) < maj_vis:
            old_hint = spec.majority_hint(pub_attitudes)
            latest = workspace.latest_proposal(branch_id)["version"]
            now, earlier = ([e["public_payload"]["public_attitude"] for e in stances.values()
                             if (e["proposal_version"] == latest) == current] for current in (True, False))
            room_hint = spec.room_hint(now, len(name_by_pid), earlier)
        own_stance = None
        if pid in stances and pid != answerer_id:
            own = stances[pid]
            own_stance = {"round": own["round"], "version": own["proposal_version"],
                          "label": spec.label_of(own["public_payload"]["public_attitude"])}

        # 读取本分支当前最新方案（若本轮前面有人提出并采纳修订，自动切到最新版）
        cur_prop = workspace.latest_proposal(branch_id)
        turn_vars = dict(
            as_of_date=workspace.config.get("as_of_date", "2026-12-01"),
            project_title=workspace.title,
            round=round_num,
            stage_label=stage_label,
            actor_role=role,
            attendee_list=attendee_list,
            background=workspace.config.get("background", ""),
            role_material=workspace.material_for((roles_by_pid or {}).get(pid, "stakeholder"), role),
            proposal_version=cur_prop["version"],
            proposal_content=cur_prop.get("content", ""),
            briefing_summary=briefing_summary,
            transcript_window=_format_visible_transcript(visible, name_by_pid),
            moderator_prompt=moderator_prompt,
            spoke_this_round=spoke,
            attitude_format_json=_attitude_format_json(spec),
            action_options_hint=" | ".join(action_options),
            answers_for_proposal=pid == answerer_id,
            questions=facilitation.open_questions(visible, name_by_pid, pid) if pid == answerer_id else [],
        )
        suffix = (participation.ask(workspace) if speaker_order is None else "") + prior_context(workspace, pid)
        materials = (experts.materials_for(workspace, pid, cur_prop.get("content", ""), visible)
                     if spoke and pid != answerer_id else None)
        suffix += experts.ask(materials)
        sys_prompt = system_prompt(sys_tpl, p, behavior_cfg, text_cfg, as_of_date)
        member_id = _resolve_member(pid, gateway, model_assignments)
        # 仅在回放时依次退回旧录制的提示词：先是没提说话习惯、发言会切断的，再是只说“多数人”、也不提醒本人立场的。
        variants = [(True, room_hint, own_stance), (False, room_hint, own_stance), (False, old_hint, None)]
        for own_pace, hint, own in variants[bool(max_chars) and not gateway.replay:]:
            try:
                res, recalled_ids = call_participant(
                    gateway, recall.get(pid, []),
                    system=sys_prompt,
                    user=turn_tpl.render(**turn_vars, majority_hint=hint, own_stance=own, own_pace=own_pace) + suffix,
                    purpose=f"session_{stage_type}",
                    run_id=f"{workspace.project_id}:{branch_id}:{session_id}:r{round_num}:{pid}",
                    ordinal=0,
                    seed=seed if call_seed is None else call_seed,
                    member=member_id,
                )
                break
            except ReplayMiss:
                if not gateway.replay or (own_pace, hint, own) == variants[-1]:
                    raise
        reply, finished = _parse_reply(res.text), None
        if reply is None and res.cut_off and spoke:
            fields = parse_cut_reply(res.text)
            if isinstance(fields.get("speech"), str) and fields["speech"].strip():
                reply = finished = fields
        parsed, err = _validate_participant_payload(
            res.text,
            spec=spec,
            spoke_this_round=spoke,
            action_options=action_options,
            max_chars=None if own_pace else max_chars,
            independent_layers=speaker_order is not None,
            answers_for_proposal=pid == answerer_id,
            finished=finished,
        )
        if parsed is None:
            ev = workspace.append_event(
                branch_id=branch_id,
                session_id=session_id,
                stage_type=stage_type,
                round_num=round_num,
                proposal_version=cur_prop["version"],
                actor_id=pid,
                actor_role=role,
                model_member=member_id, **origin(gateway, member_id, p),
                source="model",
                event_type="invalid_turn",
                visibility="self",
                public_payload={"answers_for_proposal": True} if pid == answerer_id else {},
                private_payload={"error": err, "raw_text": res.text[:500]},
            )
            round_events.append(ev)
            continue
        will = participation.answer(workspace, reply) if speaker_order is None else {}

        if spoke:
            cited, material_log = experts.answer(materials, reply, parsed["speech"],
                                                 by_title=own_pace)
            ev = workspace.append_event(
                branch_id=branch_id,
                session_id=session_id,
                stage_type=stage_type,
                round_num=round_num,
                proposal_version=cur_prop["version"],
                actor_id=pid,
                actor_role=role,
                model_member=member_id, **origin(gateway, member_id, p),
                source="model",
                event_type="speech",
                visibility=channel,
                reply_to=parsed["reply_to"],
                addressed_to=parsed["addressed_to"],
                public_payload={
                    "speech_act": parsed["speech_act"],
                    "speech": parsed["speech"],
                    "speech_truncated": parsed["speech_truncated"],
                    "public_attitude": parsed["public_attitude"],
                    "condition": parsed["condition"],
                    "proposed_amendment": parsed["proposed_amendment"],
                    **({"answers_for_proposal": True} if pid == answerer_id else {}),
                    **({"reply_cut_off": True} if finished is not None else {}),
                    **cited,
                },
                private_payload={
                    "private_attitude": parsed["private_attitude"],
                    "private_note": parsed["private_note"],
                    "recalled_event_ids": recalled_ids,
                    "emotion_tension": parsed["emotion_tension"],
                    "surface_compliance": parsed["surface_compliance"],
                    "action_intent": parsed["action_intent"],
                    **will,
                    **material_log,
                },
            )
            round_events.append(ev)

            if auto_adopt_amendments and parsed.get("proposed_amendment"):
                amendment = str(parsed["proposed_amendment"])
                current = str(cur_prop.get("content") or "").strip()
                workspace.add_proposal(
                    branch_id,
                    title=f"{workspace.title}（{name_by_pid[pid]} 修订）",
                    content=amendment if current in amendment else f"{current}\n【修订，与前文冲突处以此为准】{amendment}",
                    author_id=pid,
                    source="model",
                    diff_note=f"第 {round_num} 轮采纳 {name_by_pid[pid]} 提议",
                    session_id=session_id,
                    round_num=round_num,
                    record_event=True,
                )
        else:
            ev = workspace.append_event(
                branch_id=branch_id,
                session_id=session_id,
                stage_type=stage_type,
                round_num=round_num,
                proposal_version=cur_prop["version"],
                actor_id=pid,
                actor_role=role,
                model_member=member_id, **origin(gateway, member_id, p),
                source="model",
                event_type="observer_update",
                visibility="self",
                public_payload={},
                private_payload={
                    "private_attitude": parsed["private_attitude"],
                    "private_note": parsed["private_note"],
                    "recalled_event_ids": recalled_ids,
                    "emotion_tension": parsed["emotion_tension"],
                    "surface_compliance": False,
                    "action_intent": parsed["action_intent"],
                    **will,
                },
            )
            round_events.append(ev)

    return {
        "session_id": session_id,
        "branch_id": branch_id,
        "round": round_num,
        "proposal_version": workspace.latest_proposal(branch_id)["version"],
        "active_participants": [p["persona_id"] for p in active_participants],
        "speakers": sorted(speakers),
        "events": round_events,
    }


def compute_three_layer_outcome(
    workspace: ProjectWorkspace,
    *,
    branch_id: str = "main",
    session_id: str | None = None,
    resolution: str | None = None,
    decision_maker_id: str | None = None,
) -> dict[str, Any]:
    """计算公开层、内心层、行动层三层结果及表面服从率、知行背离率、冲突度（docs/08 §7.1）。"""
    res_mode = resolution or str(workspace.config.get("resolution") or "collect_only")
    if res_mode not in VALID_RESOLUTIONS:
        raise ValueError(f"不支持的结果机制：{res_mode}")

    spec = workspace.attitude_spec
    role_defs = workspace.config.get("roles") or {}
    latest_ver = workspace.latest_proposal(branch_id)["version"]
    evs = _session_events(workspace, branch_id, session_id)

    first_priv: dict[str, Any] = {}
    last_priv: dict[str, Any] = {}
    last_pub: dict[str, Any] = {}
    public_roles: dict[str, str] = {}
    last_act: dict[str, str] = {}
    invalid_actions = invalid_turns = 0
    allowed_actions = workspace.action_options
    current_sessions = {e["session_id"] for e in evs if e.get("proposal_version") == latest_ver
                        and e["event_type"] in ("speech", "observer_update", "invalid_turn")}
    public_arguments: list[dict[str, Any]] = []
    speech_acts: Counter = Counter()
    surface_comply_n = 0
    speech_n = 0
    adopted_proposals: list[dict[str, Any]] = []

    for ev in evs:
        et = ev.get("event_type")
        pub = ev.get("public_payload") or {}
        priv = ev.get("private_payload") or {}
        pid = ev.get("actor_id")
        if et == "proposal_revision":
            adopted_proposals.append({
                "event_id": ev["event_id"],
                "version": pub.get("version"),
                "diff_note": pub.get("diff_note", ""),
            })
        # 同场修订后，尚未重新表态的参会者仍是应答人，但旧回答不计入新版本。
        is_public = is_open_speech(ev)
        # 代表方案方答疑的那一轮不表态，也不因此占表决名额。
        if pid and ev["session_id"] in current_sessions and not pub.get("answers_for_proposal") and (
            is_public or (et in ("observer_update", "invalid_turn") and ev["stage_type"] in ("discussion", "breakout"))
        ):
            public_roles[pid] = str(ev.get("actor_role") or "stakeholder")
        if ev.get("proposal_version") != latest_ver:
            continue
        if et == "invalid_turn":
            invalid_turns += 1
        elif et in ("speech", "observer_update", "panel_response", "diffusion_step") and pid:
            if "private_attitude" in priv and priv["private_attitude"] is not None:
                if pid not in first_priv:
                    first_priv[pid] = priv["private_attitude"]
                last_priv[pid] = priv["private_attitude"]
            action = priv.get("action_intent")
            if action in allowed_actions:
                last_act[pid] = action
            else:
                invalid_actions += 1
                last_act.pop(pid, None)
            if is_public and pub.get("speech"):
                speech_n += 1
                act = str(pub.get("speech_act") or "statement")
                speech_acts[act] += 1
                if pub.get("public_attitude") is not None:
                    last_pub[pid] = pub["public_attitude"]
                if priv.get("surface_compliance"):
                    surface_comply_n += 1
                public_arguments.append({
                    "event_id": ev["event_id"],
                    "round": ev["round"],
                    "actor_id": pid,
                    "speech_act": act,
                    "public_attitude": pub.get("public_attitude"),
                    "speech": pub["speech"],
                })

    pub_summary = spec.summarize(list(last_pub.values()))
    priv_summary = spec.summarize(list(last_priv.values()))

    # 公开层收尾判定（尊重角色权限 can_vote / can_decide；仅将公开讨论参与者计入表决/共识分母）
    def _can_vote(pid: str) -> bool:
        role = public_roles.get(pid, "stakeholder")
        return True if role == "chair" else bool(role_defs.get(role, {}).get("can_vote", True))

    def _can_decide(pid: str) -> bool:
        role = public_roles.get(pid, "stakeholder")
        return True if role == "chair" else bool(role_defs.get(role, {}).get("can_decide", False))

    eligible_voters = {pid for pid in public_roles if _can_vote(pid)}
    votable_pub = {pid: val for pid, val in last_pub.items() if _can_vote(pid)}
    votable_summary = spec.summarize(list(votable_pub.values()))

    resolution_result: dict[str, Any] = {"mode": res_mode}
    individual_actions = res_mode == "individual_choice" and workspace.config.get("template") == "brand"
    if res_mode == "vote":
        counts = votable_summary if spec.is_discrete else {}
        top = sorted(k for k, n in counts.items() if n == max(counts.values()))
        resolution_result["winner"] = top[0] if len(top) == 1 else None
        if len(top) > 1:
            resolution_result["tied"] = top
        resolution_result["vote_counts"] = counts
    elif res_mode == "consensus":
        vals = list(votable_pub.values())
        all_responded = bool(eligible_voters) and set(votable_pub.keys()) == eligible_voters
        unanimous = all_responded and len(set(str(v) for v in vals)) == 1
        resolution_result["reached"] = unanimous
        resolution_result["consensus_value"] = vals[0] if unanimous and vals else None
        resolution_result["responded_voters"] = len(votable_pub)
        resolution_result["eligible_voters"] = len(eligible_voters)
    elif res_mode == "authority_decides":
        decider = decision_maker_id
        if decider is None:
            deciders = [pid for pid in last_pub if _can_decide(pid)]
            decider = deciders[0] if deciders else (next(iter(last_pub.keys())) if last_pub else None)
        resolution_result["decision_maker_id"] = decider
        resolution_result["decision"] = last_pub.get(decider) if decider else None
    elif individual_actions:
        # 购买选择只在行动层汇总，不能把私下意向附到公开决定上。
        resolution_result["choice_source"] = "action_outcome.individual_choices"
    elif res_mode == "individual_choice":
        resolution_result["choice_distribution"] = pub_summary
    else:
        resolution_result["collected_public_n"] = len(last_pub)

    # 内心层：开场 → 散场迁移
    shifts: list[dict[str, Any]] = []
    for pid, after in last_priv.items():
        before = first_priv.get(pid)
        if before != after:
            shifts.append({
                "actor_id": pid,
                "from": before,
                "to": after,
                "distance": spec.distance(before, after),
            })

    # 行动层：知行背离（心里认可但行动没跟上），没有适用口径时为 None 而不是 0
    paired = last_priv.keys() & last_act.keys()
    paired_n = len(paired)
    is_gap = _say_do_test(workspace)
    say_do_gap_n = sum(is_gap(last_priv[pid], last_act[pid]) for pid in paired) if is_gap else None
    say_do_gap_rate = None if say_do_gap_n is None else round(say_do_gap_n / paired_n, 4) if paired_n else 0.0

    conflict_n = speech_acts.get("challenge", 0) + speech_acts.get("pressure", 0)
    return {
        "notice": NOTICE,
        "project_id": workspace.project_id,
        "branch_id": branch_id,
        "session_id": session_id,
        "proposal_version": latest_ver,
        "coverage": {
            "public_n": len(last_pub), "private_n": len(last_priv), "action_n": len(last_act),
            "paired_n": paired_n, "invalid_actions": invalid_actions, "invalid_turns": invalid_turns,
        },
        "provenance": provenance(evs),
        "public_outcome": {
            "resolution": resolution_result,
            "public_attitude": pub_summary,
            "adopted_proposals": adopted_proposals,
            "speech_acts": dict(speech_acts),
            "conflict_rate": round(conflict_n / speech_n, 4) if speech_n else 0.0,
            "public_arguments": public_arguments,
        },
        "private_outcome": {
            "private_attitude": priv_summary,
            "attitude_shifts": shifts,
            "surface_compliance_rate": round(surface_comply_n / speech_n, 4) if speech_n else 0.0,
            "surface_compliance_count": surface_comply_n,
            "speech_count": speech_n,
        },
        "action_outcome": {
            **({"individual_choices": dict(Counter(last_act.values()))} if individual_actions else {}),
            "action_distribution": dict(Counter(last_act.values())),
            "say_do_gap_rate": say_do_gap_rate,
            "say_do_gap_count": say_do_gap_n,
        },
    }


def run_discussion_session(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    participants: list[dict[str, Any]],
    gateway: Gateway,
    branch_id: str = "main",
    rounds: int = 3,
    start_round: int = 1,
    moderator_mode: str = "scripted",
    moderator_style: str = "neutral",
    moderator_gateway: Gateway | None = None,
    moderator_member: str | None = None,
    moderator_prompts: list[str] | tuple[str, ...] = DEFAULT_MODERATOR_PROMPTS,
    chair_persona_id: str | None = None,
    roles_by_pid: dict[str, str] | None = None,
    model_assignments: dict[str, str] | None = None,
    library_by_pid: dict[str, dict[str, Any]] | None = None,
    briefing_summary: str = "",
    auto_adopt_amendments: bool = False,
    seed: int = 42,
    max_chars: int | None = None,
    behavior_cfg: dict[str, Any] | None = None,
    first_round_speakers: set[str] = frozenset(),
    answerer_id: str | None = None,
) -> dict[str, Any]:
    """执行多轮同场讨论（可设 rounds=1 逐轮推进，也可一次跑完多轮）。"""
    scale_advisory = None
    if len(participants) > 12:
        scale_advisory = (
            f"当前同场人数为 {len(participants)} 人（超过建议上限 12 人），"
            "建议改用 breakout 分组讨论或先 panel 摸底再选代表 discussion。"
        )

    round_results: list[dict[str, Any]] = []
    for r in range(start_round, start_round + rounds):
        rr = run_discussion_round(
            workspace,
            session_id=session_id,
            branch_id=branch_id,
            round_num=r,
            participants=participants,
            gateway=gateway,
            stage_type="discussion",
            channel="public",
            moderator_mode=moderator_mode,
            moderator_style=moderator_style,
            moderator_gateway=moderator_gateway,
            moderator_member=moderator_member,
            moderator_prompts=moderator_prompts,
            chair_persona_id=chair_persona_id,
            roles_by_pid=roles_by_pid,
            model_assignments=model_assignments,
            library_by_pid=library_by_pid,
            briefing_summary=briefing_summary,
            auto_adopt_amendments=auto_adopt_amendments,
            seed=seed,
            max_chars=max_chars,
            behavior_cfg=behavior_cfg,
            must_speak=first_round_speakers if r == 1 else frozenset(),
            answerer_id=answerer_id,
        )
        if not rr["active_participants"]:
            break
        round_results.append(rr)

    outcome = compute_three_layer_outcome(workspace, branch_id=branch_id, session_id=session_id)
    summary = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": "discussion",
        "branch_id": branch_id,
        "moderator_mode": moderator_mode,
        "rounds_executed": len(round_results),
        "start_round": start_round,
        "max_chars": max_chars,
        "scale_advisory": scale_advisory,
        "outcome": outcome,
    }
    workspace.save_session_summary(session_id, summary)
    return summary


def run_breakout_session(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    groups: dict[str, list[dict[str, Any]]],
    gateway: Gateway,
    branch_id: str = "main",
    rounds: int = 2,
    moderator_mode: str = "scripted",
    moderator_style: str = "neutral",
    moderator_gateway: Gateway | None = None,
    moderator_member: str | None = None,
    roles_by_pid: dict[str, str] | None = None,
    model_assignments: dict[str, str] | None = None,
    seed: int = 42,
    max_chars: int | None = None,
    behavior_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """分组讨论：各组使用独立 channel `group:<gid>`，组间发言严格不可见。"""
    if any("__" in gid for gid in groups):
        raise ValueError("小组编号不能包含 __")
    group_outcomes: dict[str, Any] = {}
    for gid, members in groups.items():
        channel = f"group:{gid}"
        sub_session_id = f"{session_id}__{gid}"
        for r in range(1, rounds + 1):
            run_discussion_round(
                workspace,
                session_id=sub_session_id,
                branch_id=branch_id,
                round_num=r,
                participants=members,
                gateway=gateway,
                stage_type="breakout",
                channel=channel,
                moderator_mode=moderator_mode,
                moderator_style=moderator_style,
                moderator_gateway=moderator_gateway,
                moderator_member=moderator_member,
                roles_by_pid=roles_by_pid,
                model_assignments=model_assignments,
                seed=seed,
                max_chars=max_chars,
                behavior_cfg=behavior_cfg,
            )
        group_outcomes[gid] = compute_three_layer_outcome(
            workspace, branch_id=branch_id, session_id=sub_session_id
        )

    summary = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": "breakout",
        "branch_id": branch_id,
        "max_chars": max_chars,
        "groups": {gid: [p["persona_id"] for p in members] for gid, members in groups.items()},
        "group_outcomes": group_outcomes,
        "outcome": compute_three_layer_outcome(workspace, branch_id=branch_id, session_id=session_id),
    }
    workspace.save_session_summary(session_id, summary)
    return summary


def run_caucus_session(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    participants: list[dict[str, Any]],
    gateway: Gateway,
    branch_id: str = "main",
    rounds: int = 1,
    roles_by_pid: dict[str, str] | None = None,
    model_assignments: dict[str, str] | None = None,
    seed: int = 42,
    max_chars: int | None = None,
    behavior_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """私下沟通：小范围 `private:<sorted_pids>` 通道，组外人物不可见。"""
    pids = sorted(p["persona_id"] for p in participants)
    channel = f"private:{','.join(pids)}"
    for r in range(1, rounds + 1):
        run_discussion_round(
            workspace,
            session_id=session_id,
            branch_id=branch_id,
            round_num=r,
            participants=participants,
            gateway=gateway,
            stage_type="caucus",
            channel=channel,
            moderator_mode="none",
            roles_by_pid=roles_by_pid,
            model_assignments=model_assignments,
            seed=seed,
            max_chars=max_chars,
            behavior_cfg=behavior_cfg,
        )
    outcome = compute_three_layer_outcome(workspace, branch_id=branch_id, session_id=session_id)
    summary = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": "caucus",
        "branch_id": branch_id,
        "visibility": channel,
        "max_chars": max_chars,
        "participants": pids,
        "outcome": outcome,
    }
    workspace.save_session_summary(session_id, summary)
    return summary


def _select_briefing_points(points: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """先给每人留最近一条；放不下时各种表态轮流入选，人少的表态先选，并兼顾各小组。"""
    latest = {pt["actor_id"]: pt for pt in points}
    chosen = list(latest.values())
    if len(chosen) > limit:
        pools: dict[str, list[dict[str, Any]]] = {}
        for pt in chosen:
            pools.setdefault(str(pt["public_attitude"]), []).append(pt)
        order = sorted(pools.values(), key=len)
        chosen, taken = [], Counter()
        while len(chosen) < limit:
            for pool in order:
                if pool and len(chosen) < limit:
                    pick = min(reversed(pool), key=lambda pt: taken[pt["session_id"]])
                    pool.remove(pick)
                    taken[pick["session_id"]] += 1
                    chosen.append(pick)
    else:
        ids = {pt["event_id"] for pt in chosen}
        spare = [pt for pt in points if pt["event_id"] not in ids]
        chosen += spare[max(0, len(spare) - (limit - len(chosen))):]
    return sorted(chosen, key=lambda pt: points.index(pt))


def run_briefing_session(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    from_session_id: str,
    branch_id: str = "main",
    max_points: int = 6,
) -> dict[str, Any]:
    """纪要回传：仅从源场次当众发言提炼纪要（严禁泄露 private_payload），供下一场引用。"""
    if max_points < 1:
        raise ValueError("纪要条数至少为 1")
    points: list[dict[str, Any]] = []
    for ev in _session_events(workspace, branch_id, from_session_id):
        if not is_open_speech(ev):
            continue
        pub = ev.get("public_payload") or {}
        speech = str(pub.get("speech") or "").strip()
        if not speech:
            continue
        points.append({
            "event_id": ev["event_id"],
            "actor_id": ev["actor_id"],
            "session_id": ev["session_id"],
            "speech_act": pub.get("speech_act", "statement"),
            "public_attitude": pub.get("public_attitude"),
            "speech": speech,
        })
    selected = _select_briefing_points(points, max_points)
    lines = [
        f"- [{pt['event_id']}] {pt['actor_id']}（{pt['speech_act']}）：{pt['speech']}"
        for pt in selected
    ]
    speakers = {pt["actor_id"]: pt["public_attitude"] for pt in points}
    if len(speakers) > len(selected):
        stances = Counter(str(v) if v is not None else "未表态" for v in speakers.values())
        lines.insert(0, f"（共 {len(speakers)} 人发言，末次表态：" + "、".join(f"{k} {n} 人" for k, n in stances.items())
                     + f"；以下为 {len(selected)} 人的最近发言）")
    summary_text = "\n".join(lines) if lines else "（源场次无公开发言）"
    ev = workspace.append_event(
        branch_id=branch_id,
        session_id=session_id,
        stage_type="briefing",
        round_num=0,
        proposal_version=workspace.latest_proposal(branch_id)["version"],
        actor_id="system",
        actor_role="moderator",
        source="briefing",
        event_type="briefing",
        visibility="public",
        public_payload={
            "from_session_id": from_session_id,
            "summary": summary_text,
            "points": selected,
        },
    )
    out = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": "briefing",
        "branch_id": branch_id,
        "from_session_id": from_session_id,
        "event_id": ev["event_id"],
        "summary": summary_text,
        "points": selected,
    }
    workspace.save_session_summary(session_id, out)
    return out


def run_decision_session(
    workspace: ProjectWorkspace,
    *,
    session_id: str,
    branch_id: str = "main",
    source_session_id: str | None = None,
    resolution: str | None = None,
    decision_maker_id: str | None = None,
) -> dict[str, Any]:
    """形成决定：根据公开结果机制汇总并写入 decision 事件与三层结果。"""
    outcome = compute_three_layer_outcome(
        workspace,
        branch_id=branch_id,
        session_id=source_session_id,
        resolution=resolution,
        decision_maker_id=decision_maker_id,
    )
    ev = workspace.append_event(
        branch_id=branch_id,
        session_id=session_id,
        stage_type="decision",
        round_num=0,
        proposal_version=outcome["proposal_version"],
        actor_id=decision_maker_id or "system",
        actor_role="decision_maker" if decision_maker_id else "system",
        source="decision",
        event_type="decision",
        visibility="public",
        public_payload=outcome["public_outcome"],
    )
    summary = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": "decision",
        "branch_id": branch_id,
        "source_session_id": source_session_id,
        "event_id": ev["event_id"],
        "outcome": outcome,
    }
    workspace.save_session_summary(session_id, summary)
    return summary
