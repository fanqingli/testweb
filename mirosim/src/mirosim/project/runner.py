"""项目场次估算、参会人解析与统一执行入口（供 CLI 与 Web 控制台共用）。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from mirosim.core.attitude import AttitudeSpec
from mirosim.core.gateway import Gateway
from mirosim.core.openai_backend import from_tier
from mirosim.core.rng import u01
from mirosim.engines.panel import load_personas
from mirosim.project import experts, participation
from mirosim.project.bridge_sessions import (
    VALID_ACTIVE_STAGES,
    run_diffusion_session,
    run_panel_session,
)
from mirosim.project.encounter import REACTIONS, run_encounter_session
from mirosim.project.roles import pick_representatives, recorded_representatives, representatives_note
from mirosim.project.provenance import event_source
from mirosim.project.session_engine import (
    VALID_MODERATOR_MODES,
    _resolve_active_participants,
    eligible_speakers,
    run_breakout_session,
    run_caucus_session,
    run_discussion_session,
)
from mirosim.project.workspace import ProjectWorkspace

ROOT = Path(__file__).resolve().parents[3]
VALID_RUNNABLE_STAGES = ("panel", "encounter", "discussion", "breakout", "caucus", "diffusion")


def estimate_session_calls(
    *,
    stage_type: str,
    participant_count: int,
    rounds: int = 2,
    moderator_mode: str = "scripted",
    groups_count: int = 2,
    steps: int = 3,
    fanout: int = 2,
) -> dict[str, Any]:
    """开跑前估算模型调用次数与规模建议，不发出任何请求。"""
    if stage_type not in VALID_RUNNABLE_STAGES:
        raise ValueError(f"不支持的场次类型：{stage_type}，可选 {VALID_RUNNABLE_STAGES}")
    if participant_count < 1:
        raise ValueError("参会人数至少为 1")
    if rounds < 1:
        raise ValueError("轮数至少为 1")
    if steps < 1:
        raise ValueError("步数至少为 1")
    if fanout < 0:
        raise ValueError("fanout 不能为负数")
    if moderator_mode not in VALID_MODERATOR_MODES:
        raise ValueError(f"非法主持人模式：{moderator_mode}")

    effective_groups = 1
    if stage_type == "breakout":
        effective_groups = max(1, min(int(groups_count), participant_count))

    moderator_calls = 0
    if stage_type in ("panel", "encounter"):
        participant_calls = participant_count
    elif stage_type == "diffusion":
        # 传播按触达队列调用：给出上限估算（全员每步触达）
        participant_calls = participant_count * steps
    else:
        participant_calls = participant_count * rounds
        if stage_type in ("discussion", "breakout") and moderator_mode == "ai_moderator":
            moderator_calls = rounds * effective_groups

    scale_advisory = None
    if stage_type == "discussion" and participant_count > 12:
        scale_advisory = (
            f"当前同场人数为 {participant_count} 人（超过建议上限 12 人），"
            "建议改用 breakout 分组讨论或先 panel 摸底再选代表 discussion。"
        )
    elif stage_type == "caucus" and participant_count > 6:
        scale_advisory = (
            f"当前私下沟通人数为 {participant_count} 人（建议 2–6 人小范围串联）。"
        )
    elif stage_type == "diffusion":
        scale_advisory = (
            f"传播场次按每步实际触达人数计费，{participant_calls} 次为 {steps} 步全员触达上限（fanout={fanout}）。"
        )

    return {
        "stage_type": stage_type,
        "participant_count": participant_count,
        "rounds": 1 if stage_type in ("panel", "encounter") else (steps if stage_type == "diffusion" else rounds),
        "moderator_mode": moderator_mode,
        "groups_count": effective_groups,
        "participant_calls": participant_calls,
        "moderator_calls": moderator_calls,
        "estimated_calls": participant_calls + moderator_calls,
        "scale_advisory": scale_advisory,
    }


class SessionMockBackend:
    """确定性离线 Mock 后端：按 AttitudeSpec 产出合法的主持人与参会人 JSON（仅用于离线验收，绝非真实推演）。"""

    model_id = "mock:session-stub-v1"
    key_params: dict[str, Any] = {}

    def __init__(self, attitude_spec: AttitudeSpec, *, model_id: str | None = None,
                 actions: list[str] | None = None) -> None:
        self.spec = attitude_spec
        self.actions = actions or ["adopt", "wait", "voice", "none", "resist"]
        if model_id:
            self.model_id = model_id

    def _pick_attitude(self, key: str, seed: int) -> Any:
        r = u01("mock_att", key, seed)
        if self.spec.options:
            opts = list(self.spec.options)
            return opts[min(len(opts) - 1, int(r * len(opts)))]
        if self.spec.kind == "numeric_threshold":
            lo = float(self.spec.min_value if self.spec.min_value is not None else 0.0)
            hi = float(self.spec.max_value if self.spec.max_value is not None else 100.0)
            return round(lo + r * (hi - lo), 1)
        if self.spec.kind == "likert_scale":
            lo = int(self.spec.min_value if self.spec.min_value is not None else 1)
            hi = int(self.spec.max_value if self.spec.max_value is not None else 5)
            return min(hi, max(lo, lo + int(r * (hi - lo + 1))))
        return self.spec.default_mock_value("neutral")

    def complete(self, system: str, user: str, *, seed: int, spec: dict | None = None) -> str:
        # 1. 主持人提示词
        if "focus_tension" in user and "proposed_compromise" in user:
            return json.dumps({
                "prompt": "请各方围绕当前分歧点说明最看重的底线，并提出可落地的补充条件。",
                "call_on": [],
                "focus_tension": "执行责任与成本分担",
                "proposed_compromise": None,
                "recommend_decision": False,
            }, ensure_ascii=False)

        key = f"{system[:160]}|{user[:160]}"
        priv_val = self._pick_attitude(key + ":priv", seed)
        actions = self.actions
        action_intent = actions[min(len(actions) - 1, int(u01("mock_intent", key, seed) * len(actions)))]
        # 离线占位只在三种参与意愿间抽取，不替人物决定离开。
        will = ({"participation": participation.OPTIONS[int(u01("mock_will", key, seed) * 3)]}
                if '"participation"' in user else {})
        m_name = re.search(r"你是([^\n，。]{1,12})", system)
        who = m_name.group(1) if m_name else "参会人"

        # 2. 传播提示词
        if "mindshare_stage" in user and "share_text" in user:
            st_idx = min(len(VALID_ACTIVE_STAGES) - 1, int(u01("mock_stage", key, seed) * len(VALID_ACTIVE_STAGES)))
            do_share = u01("mock_share", key, seed) < 0.75
            return json.dumps({
                "private_thought": f"（离线占位内心）{who}听到这条消息后正在评估与自身的利害关系。",
                "attitude": priv_val,
                "mindshare_stage": VALID_ACTIVE_STAGES[st_idx],
                "share": do_share,
                "share_text": f"（离线占位转述）听说这个新方案要调整细则，大家最好关注下兜底条款。" if do_share else "",
                "action_intent": action_intent,
            }, ensure_ascii=False)

        if "【你刷到的广告】" in user:
            return json.dumps({
                "moment": "（离线占位）休息时看手机",
                "first_thought": f"（离线占位内心）{who}看到了这条广告。",
                "reaction": list(REACTIONS)[int(u01("mock_reaction", key, seed) * len(REACTIONS))],
                "understanding": "（离线占位）没细看，说不上来。",
            }, ensure_ascii=False)

        # 3. 独立摸底提示词
        if "匿名独立摸底" in user:
            return json.dumps({
                "private_thought": f"（离线占位内心）{who}认为该方案方向可行但执行细则还需观察。",
                "attitude": priv_val,
                "quote": f"（离线占位表态）先看第一批落地能不能真兑现，再决定下一步。",
                "action_intent": action_intent,
                **will,
            }, ensure_ascii=False)

        # 4. 讨论/分组/私下串联提示词
        # 约 25% 概率模拟表面服从（公开与私下态度不同）
        if u01("mock_sc", key, seed) < 0.25:
            pub_val = self._pick_attitude(key + ":pub", seed + 17)
        else:
            pub_val = priv_val

        acts = ["statement", "agree", "challenge", "negotiate", "question"]
        act = acts[min(len(acts) - 1, int(u01("mock_act", key, seed) * len(acts)))]

        return json.dumps({
            "private_thought": f"（离线占位内心）{who}认为当前方案需要看落地细则与自身成本。",
            "private_attitude": priv_val,
            "public_attitude": pub_val,
            "speech_act": act,
            "speech": f"（离线占位发言）从{who}的角度看，建议明确执行边界与申诉兜底条款。",
            "reply_to": None,
            "addressed_to": None,
            "condition": "需明确兜底责任" if act == "negotiate" else None,
            "proposed_amendment": None,
            "action_intent": action_intent,
            **will,
        }, ensure_ascii=False)


def _next_session_id(ws: ProjectWorkspace, stage_type: str) -> str:
    prefix = f"s_{stage_type}_"
    idx = 1
    while True:
        cand = f"{prefix}{idx:02d}"
        if not (ws.sessions_dir / cand).exists():
            return cand
        idx += 1


def load_project_participants(
    ws: ProjectWorkspace,
    *,
    personas_dir: Path | None = None,
    participant_ids: list[str] | None = None,
    strict_assignments: bool = False,
    with_experts: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
    """解析项目参会人列表、角色映射、模型池分配及完整人物库索引。with_experts 时名单之外再请上项目配置的专家。"""
    pdir = personas_dir
    if pdir is None and ws.config.get("personas_dir"):
        pdir = Path(str(ws.config["personas_dir"]))
    if pdir is None or not pdir.is_dir():
        raise ValueError("缺少有效的人物库目录（请传 --personas 或在 project.yaml 中设置 personas_dir）")

    all_personas = load_personas(pdir)
    library_by_pid = {str(p["persona_id"]): p for p in all_personas}
    expert_people, expert_models = experts.load_experts(ws)
    clash = sorted(set(library_by_pid) & set(expert_people))
    if clash:
        raise ValueError(f"专家与人物库的 persona_id 重复：{', '.join(clash)}")
    library_by_pid.update(expert_people)

    roles_by_pid: dict[str, str] = {}
    selected_ids: list[str] = []
    if participant_ids:
        selected_ids = [pid.strip() for pid in participant_ids if pid.strip()]
        if ws.config.get("role_materials"):  # 点名时也按名单角色发材料；没设材料的项目不变，旧录制仍可回放
            roles_by_pid = {str(m["persona_id"]): str(m["role"]) for m in (ws.load_roster() or {}).get("members", [])
                            if m.get("role") and str(m["persona_id"]) in selected_ids}
    else:
        roster = ws.load_roster()
        if not roster or not roster.get("members"):
            raise ValueError("项目尚未生成邀请名单（roster.json），请先运行 project invite 或显式指定 --participants")
        for m in roster["members"]:
            pid = str(m["persona_id"])
            selected_ids.append(pid)
            if m.get("role"):
                roles_by_pid[pid] = str(m["role"])
        if with_experts:
            selected_ids += [pid for pid in expert_people if pid not in selected_ids]
    roles_by_pid.update({pid: experts.ROLE for pid in expert_people})  # 中途加入的专家也不表决

    missing = [pid for pid in selected_ids if pid not in library_by_pid]
    if missing:
        raise ValueError(f"人物库中找不到以下 persona_id：{', '.join(missing)}")

    participants = [library_by_pid[pid] for pid in selected_ids]

    model_assignments: dict[str, str] = {}
    assign_path = pdir / "model_assignment.json"
    if assign_path.is_file():
        doc = json.loads(assign_path.read_text(encoding="utf-8"))
        raw = doc.get("assignments") if isinstance(doc, dict) else None
        if strict_assignments and (
            not isinstance(raw, dict) or not raw or any(not isinstance(v, str) or not v.strip() for v in raw.values())
        ):
            raise ValueError("模型分配文件为空或格式无效")
        if isinstance(raw, dict):
            model_assignments = {str(k): str(v) for k, v in raw.items()}
    model_assignments.update(expert_models)

    return participants, roles_by_pid, model_assignments, library_by_pid


def _default_moderator_tier(models_path: Path, recording: Path, events: list[dict[str, Any]], session_id: str) -> str | None:
    """未指定时用配置里的主持人档位；续开或回放由参会者模型主持的旧场次时，不中途换主持人。"""
    # 分叉后续开时本分支没有录制，要看继承来的主持事件；Mock 主持不算。
    hosted = [e.get("model_member") for e in events
              if e["event_type"] == "moderator" and e["actor_id"] == "ai_moderator" and event_source(e) != "mock"
              and (e["session_id"] == session_id or str(e["session_id"]).startswith(f"{session_id}__"))]
    if recording.is_file():
        hosted += [rec.get("model_member") for rec in map(json.loads, recording.read_text(encoding="utf-8").splitlines())
                   if rec.get("purpose") == "session_moderator" and not rec["model_id"].startswith(("mock:", "mock-"))]
    if hosted and "__moderator__" not in hosted:
        return None
    cfg = yaml.safe_load(models_path.read_text(encoding="utf-8")) if models_path.is_file() else {}
    if not cfg.get("moderator_tier"):
        raise ValueError(f"{models_path.name} 没有设置 moderator_tier；AI 主持人不借用参会者的模型，请在配置中填写或传 --moderator-tier")
    return cfg["moderator_tier"]


def _build_session_gateways(
    *,
    ws: ProjectWorkspace,
    recording_path: Path,
    backend: str,
    use_pool: bool,
    tier: str | None,
    moderator_tier: str | None,
    models_path: Path,
    model_assignments: dict[str, str],
    participants: list[dict[str, Any]],
    max_calls: int | None,
    rpm: float | None,
    replay: bool,
) -> tuple[Gateway, Gateway | None, str | None, dict[str, str] | None]:
    spec = ws.attitude_spec
    models_cfg = yaml.safe_load(models_path.read_text(encoding="utf-8")) if models_path.is_file() else {}

    if backend == "mock":
        if use_pool and model_assignments:
            members = sorted({model_assignments[p["persona_id"]] for p in participants if p["persona_id"] in model_assignments})
            if members:
                backends = {m: SessionMockBackend(spec, model_id=f"mock:{m}", actions=ws.action_options)
                            for m in members}
                gw = Gateway(
                    recording=recording_path,
                    backends=backends,
                    tiers_by={m: m for m in members},
                    replay=replay,
                    max_calls=max_calls,
                    requests_per_minute=rpm,
                )
                return gw, gw, members[0], model_assignments
        stub = SessionMockBackend(spec, actions=ws.action_options)
        gw = Gateway(
            stub,
            recording_path,
            replay=replay,
            max_calls=max_calls,
            requests_per_minute=rpm,
        )
        return gw, gw, None, None

    if backend != "openai":
        raise ValueError(f"不支持的 backend：{backend}，可选 mock / openai")

    mod_member: str | None = None
    effective_assignments: dict[str, str] | None = model_assignments if use_pool else None

    if use_pool:
        configured = {item["member"]: item["tier"] for item in models_cfg.get("persona_pool", [])}
        needed_members = sorted({model_assignments.get(p["persona_id"], "") for p in participants} - {""})
        if not needed_members:
            raise ValueError("启用 --pool 需要人物库包含 model_assignment.json 且覆盖参会人物")
        missing_members = [m for m in needed_members if m not in configured]
        if missing_members:
            paused = [p["persona_id"] for p in participants if model_assignments.get(p["persona_id"]) in missing_members]
            raise ValueError(
                f"model_tiers.yaml persona_pool 缺少 member：{', '.join(missing_members)}；"
                f"使用这些模型的人物暂停参会，不会改用其他模型，请先请其离场：{', '.join(paused)}"
            )
        unassigned = [p["persona_id"] for p in participants if not model_assignments.get(p["persona_id"])]
        if unassigned and not replay:
            raise ValueError(f"以下人物尚未分配模型，请先运行 assign-models：{', '.join(unassigned)}")
        backends = {
            m: from_tier(models_cfg, configured[m], require_key=not replay)
            for m in needed_members
        }
        tiers_by = {m: configured[m] for m in needed_members}
        if moderator_tier:
            backends["__moderator__"] = from_tier(models_cfg, moderator_tier, require_key=not replay)
            tiers_by["__moderator__"] = moderator_tier
            mod_member = "__moderator__"
        else:
            mod_member = needed_members[0]
        gw = Gateway(
            recording=recording_path,
            backends=backends,
            params_by={m: getattr(b, "key_params", {}) for m, b in backends.items()},
            tiers_by=tiers_by,
            replay=replay,
            max_calls=max_calls,
            requests_per_minute=rpm,
        )
        return gw, gw, mod_member, effective_assignments

    chosen_tier = tier or "tier-economy"
    b = from_tier(models_cfg, chosen_tier, require_key=not replay)
    if moderator_tier:
        mb = from_tier(models_cfg, moderator_tier, require_key=not replay)
        backends = {"__default__": b, "__moderator__": mb}
        gw = Gateway(
            recording=recording_path,
            backends=backends,
            params_by={m: getattr(item, "key_params", {}) for m, item in backends.items()},
            tiers_by={"__default__": chosen_tier, "__moderator__": moderator_tier},
            replay=replay,
            max_calls=max_calls,
            requests_per_minute=rpm,
        )
        effective_assignments = {p["persona_id"]: "__default__" for p in participants}
        return gw, gw, "__moderator__", effective_assignments

    gw = Gateway(
        b,
        recording_path,
        replay=replay,
        params=getattr(b, "key_params", None),
        max_calls=max_calls,
        requests_per_minute=rpm,
    )
    return gw, gw, None, None


def _load_briefing_text(ws: ProjectWorkspace, briefing_session_id: str | None, branch_id: str) -> str:
    if not briefing_session_id:
        return ""
    sdir = ws.sessions_dir / briefing_session_id
    candidates = [sdir / f"summary.{branch_id}.json", sdir / "summary.json"]
    for p in candidates:
        if p.is_file():
            doc = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and doc.get("summary"):
                return str(doc["summary"])
    raise ValueError(f"找不到纪要场次 {briefing_session_id} 的 summary 文件")


def _resolve_session_max_chars(session_dir: Path, *, branch_id: str, replay: bool) -> int | None:
    """新运行不限字数；replay 旧录制时沿用对应分支 summary 记录的 max_chars，旧版缺失时回退 200 保持录制哈希兼容。"""
    if not replay:
        return None
    candidates = [session_dir / f"summary.{branch_id}.json"] + [
        p for p in sorted(session_dir.glob("summary*.json"))
        if p.name != f"summary.{branch_id}.json"
    ]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            if data.get("max_chars", 0) is None:
                return None
            if isinstance(data.get("max_chars"), int) and data["max_chars"] > 0:
                return int(data["max_chars"])
            return 200
    return 200


def execute_project_session(
    ws: ProjectWorkspace,
    *,
    stage_type: str = "discussion",
    session_id: str | None = None,
    branch_id: str = "main",
    personas_dir: Path | None = None,
    participant_ids: list[str] | None = None,
    rounds: int = 2,
    start_round: int = 1,
    moderator_mode: str = "scripted",
    moderator_style: str = "neutral",
    chair_persona_id: str | None = None,
    groups_count: int = 2,
    steps: int = 3,
    fanout: int = 2,
    seed_persona_ids: list[str] | None = None,
    briefing_session_id: str | None = None,
    representatives_of: str | None = None,
    answerer_id: str | None = None,
    auto_adopt_amendments: bool = False,
    backend: str = "mock",
    use_pool: bool = False,
    tier: str | None = None,
    moderator_tier: str | None = None,
    models_path: Path | None = None,
    max_calls: int | None = None,
    rpm: float | None = None,
    replay: bool = False,
    dry_run: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    """统一执行项目场次（支持 dry_run 估算、mock 离线试跑与 openai 真实运行）。"""
    ws.branch_meta(branch_id)
    if replay and not (session_id and session_id.strip()):
        raise ValueError("回放模式（--replay）必须通过 --session-id 指定既有场次")

    sid = session_id.strip() if session_id and session_id.strip() else _next_session_id(ws, stage_type)
    # 代表会的后续轮次沿用开场时的代表，不重新选。
    recorded = recorded_representatives(ws.branch_events(branch_id), sid)
    reps = recorded
    if representatives_of:
        if stage_type != "discussion" or participant_ids:
            raise ValueError("选代表只用于同场讨论，且不能同时指定参会人")
        if recorded and recorded["from_session_id"] != representatives_of:
            raise ValueError(f"场次 {sid} 的代表来自 {recorded['from_session_id']}，请换用新的场次编号")
        reps = recorded or pick_representatives(ws, branch_id=branch_id, source=representatives_of, seed=seed)
    if reps:
        participant_ids = [g["representative"] for g in reps["groups"].values() if g["representative"]]
        if not participant_ids:
            raise ValueError("各小组都无人愿意代表，未开代表会")
    participants, roles_by_pid, model_assignments, library_by_pid = load_project_participants(
        ws, personas_dir=personas_dir, participant_ids=participant_ids,
        with_experts=stage_type == "discussion",
    )
    names = {pid: (p.get("identity") or {}).get("name") or pid for pid, p in library_by_pid.items()}
    if reps:
        roles_by_pid |= {m["persona_id"]: m["role"] for m in (ws.load_roster() or {}).get("members", [])
                         if m.get("role") and m["persona_id"] in participant_ids}
        library_by_pid = {pid: library_by_pid[pid] for pid in participant_ids}

    # 点名参会的场次只处理离场，不把临时加入项目的人拉进来；同场讨论沿用逐轮加人。
    named_only = bool(participant_ids) and stage_type != "discussion"
    participants, _, _ = _resolve_active_participants(
        ws, branch_id, participants,
        {p["persona_id"]: p for p in participants} if named_only else library_by_pid,
        before_session=sid if stage_type in ("panel", "encounter", "diffusion") else None,
    )
    if not participants:
        raise ValueError("参会人数至少为 1（名单为空或已全部离场）")
    chair = chair_persona_id or participants[0]["persona_id"]
    if moderator_mode == "stakeholder_chair" and roles_by_pid.get(chair) == experts.ROLE and chair in experts.load_experts(ws)[0]:
        raise ValueError("行业专家不参与表决，不能担任主持；请用 --chair-id 另选一位参会人")
    if answerer_id:
        if stage_type != "discussion":
            raise ValueError("方案方答疑只用于同场讨论")
        if answerer_id not in eligible_speakers(ws, participants, roles_by_pid):
            raise ValueError(f"答疑人 {answerer_id} 须在场且有发言权")
        if moderator_mode == "stakeholder_chair" and answerer_id == (chair_persona_id or participants[0]["persona_id"]):
            raise ValueError("答疑人不能同时主持")
    elif stage_type == "discussion":
        # 后续轮次沿用本场已指定的答疑人。
        answerer_id = next((e["actor_id"] for e in reversed(ws.branch_events(branch_id)) if e["session_id"] == sid
                            and (e.get("public_payload") or {}).get("answers_for_proposal")), None)
    if stage_type == "encounter" and briefing_session_id:
        raise ValueError("刷到广告的场次不带前序纪要，否则人物会事先知道会上的讨论")
    estimate = estimate_session_calls(
        stage_type=stage_type,
        participant_count=len(participants),
        rounds=rounds,
        moderator_mode=moderator_mode,
        groups_count=groups_count,
        steps=steps,
        fanout=fanout,
    )

    if dry_run:
        return {
            "dry_run": True,
            "project_id": ws.project_id,
            "branch_id": branch_id,
            "session_id": sid,
            "backend": backend,
            "participants": [
                {
                    "persona_id": p["persona_id"],
                    "name": (p.get("identity") or {}).get("name") or p.get("name") or p["persona_id"],
                    "role": roles_by_pid.get(p["persona_id"], "participant"),
                    "model_member": model_assignments.get(p["persona_id"]),
                }
                for p in participants
            ],
            "estimate": estimate,
            **({"representatives": reps} if reps else {}),
        }

    # 防止在已有同场次同轮次执行事件的分支上重复执行，避免旧事件混入 prompt 导致录制失效或重复计费；
    # 仅 discussion 支持 --start-round，其余环节均从第 1 轮/步开始，且不将事前注入误判为已执行轮次；
    # panel / diffusion 若因预算中断（尚未生成场次 summary），允许用同一 --session-id 续跑并复用已录制调用
    executed_event_types = {
        "moderator",
        "speech",
        "observer_update",
        "invalid_turn",
        "panel_response",
        "encounter_response",
        "diffusion_step",
        "share_edge",
    }
    if stage_type in ("panel", "encounter", "diffusion"):
        if (ws.sessions_dir / sid / f"summary.{branch_id}.json").is_file():
            raise ValueError(
                f"分支 {branch_id} 上场次 {sid} 已完整执行；"
                "若要重跑或回放请从场次前分叉新分支或使用新 --session-id。"
            )
        inherited_from = sorted({
            str(ev.get("branch_id") or "")
            for ev in ws.branch_events(branch_id)
            if ev.get("session_id") == sid
            and ev.get("event_type") in ("panel_response", "encounter_response", "diffusion_step", "share_edge", "invalid_turn")
            and str(ev.get("branch_id") or "") not in ("", branch_id)
        })
        if inherited_from:
            raise ValueError(
                f"分支 {branch_id} 已继承祖先分支 {inherited_from} 的场次 {sid} 事件（且无本地录制）；"
                "请使用新的 --session-id，或回到原分支继续。"
            )
    else:
        effective_start = start_round if stage_type == "discussion" else 1
        target_rounds = set(range(effective_start, effective_start + rounds))
        existing_overlap = sorted({
            int(ev.get("round") or 0)
            for ev in ws.branch_events(branch_id)
            if ev.get("event_type") in executed_event_types
            and (
                ev.get("session_id") == sid
                or str(ev.get("session_id") or "").startswith(f"{sid}__")
            )
            and int(ev.get("round") or 0) in target_rounds
        })
        if existing_overlap:
            raise ValueError(
                f"分支 {branch_id} 上场次 {sid} 的第 {existing_overlap} 轮已写入时间线；"
                "若要继续下一轮请设置 --start-round，若要重跑或回放请从场次前分叉新分支或使用新 --session-id。"
            )

    briefing_summary = _load_briefing_text(ws, briefing_session_id, branch_id)
    rec_path = ws.sessions_dir / sid / f"recording.{branch_id}.jsonl"
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    mpath = models_path or (ROOT / "config" / "model_tiers.yaml")

    if backend == "openai" and moderator_mode == "ai_moderator" and stage_type in ("discussion", "breakout"):
        moderator_tier = moderator_tier or _default_moderator_tier(mpath, rec_path, ws.branch_events(branch_id), sid)

    gw, mod_gw, mod_member, effective_assignments = _build_session_gateways(
        ws=ws,
        recording_path=rec_path,
        backend=backend,
        use_pool=use_pool,
        tier=tier,
        moderator_tier=moderator_tier,
        models_path=mpath,
        model_assignments=model_assignments,
        participants=participants,
        max_calls=max_calls,
        rpm=rpm,
        replay=replay,
    )

    if reps:
        if not recorded:
            ws.append_event(
                branch_id=branch_id, session_id=sid, stage_type="discussion", round_num=0,
                proposal_version=ws.latest_proposal(branch_id)["version"], actor_id="system", actor_role="system",
                source="representatives", event_type="representatives", public_payload=reps,
            )
        note = representatives_note(reps, names, lambda d: json.dumps(d, ensure_ascii=False))
        briefing_summary = f"{note}\n{briefing_summary}".strip()

    effective_max_chars = _resolve_session_max_chars(
        ws.sessions_dir / sid, branch_id=branch_id, replay=replay
    )
    # 续开旧场次时，新一轮不限字数，但要保留前几轮的旧上限，否则整场无法回放。
    continued = not replay and (ws.sessions_dir / sid / f"summary.{branch_id}.json").is_file()
    recorded_cap = _resolve_session_max_chars(ws.sessions_dir / sid, branch_id=branch_id, replay=True) if continued else None

    if stage_type == "panel":
        summary = run_panel_session(
            ws,
            session_id=sid,
            participants=participants,
            gateway=gw,
            branch_id=branch_id,
            roles_by_pid=roles_by_pid,
            model_assignments=effective_assignments,
            briefing_summary=briefing_summary,
            seed=seed,
        )
    elif stage_type == "encounter":
        summary = run_encounter_session(
            ws,
            session_id=sid,
            participants=participants,
            gateway=gw,
            branch_id=branch_id,
            roles_by_pid=roles_by_pid,
            model_assignments=effective_assignments,
            seed=seed,
        )
    elif stage_type == "diffusion":
        summary = run_diffusion_session(
            ws,
            session_id=sid,
            participants=participants,
            gateway=gw,
            branch_id=branch_id,
            steps=steps,
            fanout=fanout,
            seed_persona_ids=seed_persona_ids,
            roles_by_pid=roles_by_pid,
            model_assignments=effective_assignments,
            briefing_summary=briefing_summary,
            seed=seed,
        )
    elif stage_type == "discussion":
        summary = run_discussion_session(
            ws,
            session_id=sid,
            participants=participants,
            gateway=gw,
            branch_id=branch_id,
            rounds=rounds,
            start_round=start_round,
            moderator_mode=moderator_mode,
            moderator_style=moderator_style,
            moderator_gateway=mod_gw,
            moderator_member=mod_member,
            chair_persona_id=chair_persona_id,
            roles_by_pid=roles_by_pid,
            model_assignments=effective_assignments,
            library_by_pid=library_by_pid,
            briefing_summary=briefing_summary,
            auto_adopt_amendments=auto_adopt_amendments,
            answerer_id=answerer_id,
            first_round_speakers=set(participant_ids) if reps else frozenset(),
            max_chars=effective_max_chars,
            seed=seed,
        )
    elif stage_type == "breakout":
        k = max(1, min(int(groups_count), len(participants)))
        groups: dict[str, list[dict[str, Any]]] = {f"g{i + 1}": [] for i in range(k)}
        for idx, p in enumerate(participants):
            groups[f"g{(idx % k) + 1}"].append(p)
        summary = run_breakout_session(
            ws,
            session_id=sid,
            groups=groups,
            gateway=gw,
            branch_id=branch_id,
            rounds=rounds,
            moderator_mode=moderator_mode,
            moderator_style=moderator_style,
            moderator_gateway=mod_gw,
            moderator_member=mod_member,
            roles_by_pid=roles_by_pid,
            model_assignments=effective_assignments,
            max_chars=effective_max_chars,
            seed=seed,
        )
    elif stage_type == "caucus":
        summary = run_caucus_session(
            ws,
            session_id=sid,
            participants=participants,
            gateway=gw,
            branch_id=branch_id,
            rounds=rounds,
            roles_by_pid=roles_by_pid,
            model_assignments=effective_assignments,
            max_chars=effective_max_chars,
            seed=seed,
        )
    else:
        raise ValueError(f"不支持的场次类型：{stage_type}")

    if recorded_cap and "max_chars" in summary:
        summary["max_chars"] = recorded_cap
        ws.save_session_summary(sid, summary)

    return {
        "dry_run": False,
        "backend": backend,
        "estimate": estimate,
        "recorded_calls": gw.recorded_calls,
        "summary": summary,
    }
