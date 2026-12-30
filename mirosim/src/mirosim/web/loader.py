"""统一只读数据发现与加载层：兼容项目工作区与历史 panel / diffusion / deliberation 运行目录。"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import yaml

from mirosim.persona.tags import build_tag_index
from mirosim.project import experts
from mirosim.project.session_engine import compute_three_layer_outcome
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.chamber import build_chamber

SIMULATION_NOTICE = "模拟结果仅用于定性探索与方案对照，未经真实数据校准前不代表现实民意或市场预测。"


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return rows


def detect_dir_kind(directory: Path) -> str | None:
    """识别目录类型：project / deliberation / diffusion / panel / None。"""
    if not directory.is_dir():
        return None
    if (directory / "project.yaml").is_file():
        return "project"
    if (directory / "transcript.jsonl").is_file() or (directory / "deliberation_summary.json").is_file():
        return "deliberation"
    if (directory / "causal_graph.jsonl").is_file() or (directory / "diffusion_summary.json").is_file():
        return "diffusion"
    if (directory / "responses.jsonl").is_file() or (directory / "summary.json").is_file():
        return "panel"
    return None


def _target_label(directory: Path, kind: str) -> str:
    if kind == "project":
        try:
            cfg = yaml.safe_load((directory / "project.yaml").read_text(encoding="utf-8")) or {}
            title = str(cfg.get("title") or "").strip()
            if title:
                return f"{title} ({directory.name})"
        except OSError:
            pass
    return directory.name


_SCAN_DEPTH = 3
_INNER_DIRS = {"sessions", "branches", "sandbox_memory"}


def discover_targets(root_dir: Path) -> list[dict[str, Any]]:
    """列出根目录自身（若为有效目标）及其下最多三层的项目与运行产物；目标内部不再往下找。"""
    root = root_dir.resolve()
    found: list[dict[str, Any]] = []

    def add(directory: Path, rel: str, kind: str) -> None:
        label = _target_label(directory, kind)
        if "/" in rel:
            label = rel if label == directory.name else f"{label.removesuffix(f' ({directory.name})')} ({rel})"
        found.append({"rel_path": rel, "name": directory.name, "label": label, "kind": kind})

    def scan(directory: Path, prefix: str, depth: int) -> None:
        try:
            children = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for child in children:
            if not child.is_dir() or child.name.startswith(".") or child.name in _INNER_DIRS:
                continue
            if depth > 1 and child.is_symlink():
                continue
            rel = f"{prefix}{child.name}"
            kind = detect_dir_kind(child)
            if kind:
                add(child, rel, kind)
            elif depth < max_depth and not child.is_symlink():
                scan(child, f"{rel}/", depth + 1)

    root_kind = detect_dir_kind(root)
    max_depth = 2 if root_kind else _SCAN_DEPTH
    if root_kind:
        add(root, ".", root_kind)
    if root.is_dir():
        scan(root, "", 1)
    return found


def resolve_safe_subdir(root_dir: Path, rel_path: str | None) -> Path:
    """将相对路径安全解析到 root_dir 之下，禁止目录穿越。"""
    root = root_dir.resolve()
    if not rel_path or rel_path in (".", "/"):
        return root
    # 禁止绝对路径或包含 .. 的路径
    raw = Path(rel_path)
    if raw.is_absolute() or ".." in raw.parts:
        raise ValueError("非法路径：不允许绝对路径或上级目录穿越")
    candidate = (root / raw).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("非法路径：超出工作根目录范围") from exc
    return candidate


def load_personas_index(personas_dir: Path | None) -> dict[str, dict[str, Any]]:
    """加载人物库并提取四类标签，返回 {persona_id: summary_dict}。"""
    if not personas_dir or not personas_dir.is_dir():
        return {}
    model_assign = _read_json(personas_dir / "model_assignment.json") or {}
    assignments = model_assign.get("assignments") if isinstance(model_assign, dict) else {}
    if not isinstance(assignments, dict):
        assignments = {}

    raw_personas: list[dict[str, Any]] = []
    for fp in sorted(personas_dir.glob("*.json")):
        if fp.name in ("tags.json", "model_assignment.json", "manifest.json"):
            continue
        p = _read_json(fp)
        if isinstance(p, dict) and p.get("persona_id"):
            raw_personas.append(p)

    tag_index = build_tag_index(raw_personas, personas_dir=personas_dir) if raw_personas else {}
    index: dict[str, dict[str, Any]] = {}
    for p in raw_personas:
        pid = str(p["persona_id"])
        ident = p.get("identity") or {}
        demo = p.get("demographics") or ident
        occ = ident.get("occupation") or p.get("occupation") or {}
        mbti = (p.get("psyche") or {}).get("mbti") or p.get("mbti") or {}
        index[pid] = {
            "persona_id": pid,
            "name": p.get("name") or ident.get("name") or pid,
            "age": demo.get("age") if demo.get("age") is not None else ident.get("age"),
            "gender": demo.get("gender") or ident.get("gender"),
            "city": demo.get("city") or ident.get("city"),
            "province": demo.get("province") or ident.get("province"),
            "region": ident.get("residence_region") or demo.get("residence_region"),
            "city_tier": demo.get("city_tier") or ident.get("city_tier") or ident.get("region_tier"),
            "occupation_title": occ.get("title"),
            "occupation_category": occ.get("category"),
            "employment": occ.get("employment"),
            "income_band": demo.get("income_band") or ident.get("income_band"),
            "mbti_type": mbti.get("type"),
            "model_member": assignments.get(pid),
            "tags": tag_index.get(pid, {}),
            "stakes": (p.get("situation") or {}).get("stakes", ""),
        }
    return index


def _load_project_detail(
    target_dir: Path,
    *,
    branch_id: str | None = None,
    personas_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ws = ProjectWorkspace.open(target_dir)
    branches = ws.list_branches()
    branch_ids = [b["branch_id"] for b in branches]
    active_branch = branch_id if (branch_id and branch_id in branch_ids) else (branch_ids[0] if branch_ids else "main")

    events = ws.branch_events(active_branch)
    proposals = ws.proposals_for_branch(active_branch)
    roster = ws.load_roster()

    # 若当前分支已有决定事件，优先复用最近一次决定的已保存三层结果（保留覆写的结果机制）
    latest_decision_ev = next(
        (ev for ev in reversed(events) if ev.get("event_type") == "decision"),
        None,
    )
    outcome = None
    decision_choices = None
    if latest_decision_ev and latest_decision_ev.get("proposal_version") == ws.latest_proposal(active_branch)["version"]:
        dec_sid = str(latest_decision_ev.get("session_id") or "")
        ev_branch = str(latest_decision_ev.get("branch_id") or active_branch)
        if dec_sid:
            dec_dir = ws.sessions_dir / dec_sid
            if ev_branch == "main":
                saved = _read_json(dec_dir / "summary.main.json") or _read_json(dec_dir / "summary.json")
            else:
                saved = _read_json(dec_dir / f"summary.{ev_branch}.json")
            if (
                isinstance(saved, dict)
                and isinstance(saved.get("outcome"), dict)
                and saved.get("branch_id") in (None, ev_branch)
                and saved.get("event_id") == latest_decision_ev.get("event_id")
            ):
                outcome = saved["outcome"]
                decision_choices = (outcome.get("action_outcome") or {}).get("individual_choices")
        if outcome is None:
            res_info = (latest_decision_ev.get("public_payload") or {}).get("resolution") or {}
            outcome = compute_three_layer_outcome(
                ws,
                branch_id=active_branch,
                resolution=res_info.get("mode") or None,
                decision_maker_id=res_info.get("decision_maker_id") or None,
            )
    current = compute_three_layer_outcome(ws, branch_id=active_branch)

    # 读取所有场次 summary
    sessions: list[dict[str, Any]] = []
    if ws.sessions_dir.is_dir():
        for sdir in sorted(ws.sessions_dir.iterdir(), key=lambda p: p.name):
            if not sdir.is_dir():
                continue
            summary = _read_json(sdir / f"summary.{active_branch}.json") or _read_json(sdir / "summary.json")
            sessions.append({
                "session_id": sdir.name,
                "summary": summary,
            })

    # 构建个人轨迹
    expert_dir = experts.directory(ws)
    pidx = {**(personas_index or {}), **load_personas_index(expert_dir / "personas" if expert_dir else None)}
    for m in (roster or {}).get("members") or []:
        pidx.setdefault(m["persona_id"], {"name": m.get("name"), "occupation_title": m.get("occupation"),
                                          "model_member": m.get("model_member")})
    trajectories: dict[str, dict[str, Any]] = {}
    for ev in events:
        aid = ev.get("actor_id")
        if not aid or aid in ("moderator", "system"):
            continue
        if aid not in trajectories:
            meta = pidx.get(aid, {})
            trajectories[aid] = {
                "actor_id": aid,
                "name": meta.get("name") or (ev.get("public_payload") or {}).get("speaker_name") or aid,
                "role": ev.get("actor_role") or "stakeholder",
                "model_member": ev.get("model_member") or meta.get("model_member"),
                "profile": meta,
                "steps": [],
            }
        pub = ev.get("public_payload") or {}
        priv = ev.get("private_payload") or {}
        trajectories[aid]["steps"].append({
            "event_id": ev.get("event_id"),
            "seq": ev.get("seq"),
            "session_id": ev.get("session_id"),
            "stage_type": ev.get("stage_type"),
            "round": ev.get("round"),
            "proposal_version": ev.get("proposal_version"),
            "event_type": ev.get("event_type"),
            "speech_act": pub.get("speech_act"),
            "speech": pub.get("speech"),
            "public_attitude": pub.get("public_attitude"),
            "private_attitude": priv.get("private_attitude"),
            "private_note": priv.get("private_note"),
            "recalled_event_ids": priv.get("recalled_event_ids", []),
            "emotion_tension": priv.get("emotion_tension"),
            "surface_compliance": priv.get("surface_compliance"),
            "action_intent": priv.get("action_intent"),
            "reaction": priv.get("reaction"),
            "understanding": priv.get("understanding"),
            "participation": priv.get("participation"),
            "addressed_to": ev.get("addressed_to"),
        })

    # 丰富事件中的发言人姓名
    enriched_events: list[dict[str, Any]] = []
    for ev in events:
        aid = ev.get("actor_id")
        meta = pidx.get(str(aid), {}) if aid else {}
        item = dict(ev)
        item["actor_name"] = meta.get("name") or (ev.get("public_payload") or {}).get("speaker_name") or aid
        enriched_events.append(item)

    # 提取项目内的传播归因边与心智漏斗（严格按当前分支的有效事件截断，供「传播与心智」视图直接渲染）
    branch_diff_steps: set[tuple[str, int]] = {
        (str(ev.get("session_id") or ""), int(ev.get("round") or 0))
        for ev in events
        if ev.get("event_type") == "diffusion_step"
    }
    diff_stage_counts: dict[str, dict[str, int]] = {}
    for s in sessions:
        sm = s.get("summary") or {}
        sid = str(sm.get("session_id") or s.get("session_id") or "")
        if sm.get("stage_type") == "diffusion" and isinstance(sm.get("mindshare_funnel_by_step"), dict):
            prefix = f"{sid}_s"
            for k, v in sm["mindshare_funnel_by_step"].items():
                k_str = str(k)
                step_num: int | None = None
                if k_str.startswith(prefix):
                    try:
                        step_num = int(k_str[len(prefix):])
                    except ValueError:
                        step_num = None
                if step_num is not None and (sid, step_num) in branch_diff_steps and isinstance(v, dict):
                    diff_stage_counts[k_str] = {str(st): int(cnt) for st, cnt in v.items()}

    diff_edges: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("event_type") == "share_edge":
            pub = ev.get("public_payload") or {}
            src = str(pub.get("from_persona_id") or ev.get("actor_id") or "")
            dst = str(pub.get("to_persona_id") or ev.get("addressed_to") or "")
            diff_edges.append({
                "event_id": ev.get("event_id"),
                "variant_id": ev.get("session_id"),
                "step": ev.get("round"),
                "from_id": src,
                "from_name": pidx.get(src, {}).get("name") or pub.get("speaker_name") or src,
                "to_id": dst,
                "to_name": pidx.get(dst, {}).get("name") or pub.get("to_name") or dst,
                "channel": pub.get("channel") or "word_of_mouth",
                "message": pub.get("share_text") or "",
            })

    return {
        "kind": "project",
        "notice": SIMULATION_NOTICE,
        "project_id": ws.project_id,
        "config": ws.config,
        "active_branch": active_branch,
        "branches": branches,
        "proposals": proposals,
        "roster": roster,
        "sessions": sessions,
        "outcome": outcome or current,
        "current_outcome": current,
        "decision_choices": decision_choices,
        "events": enriched_events,
        "trajectories": list(trajectories.values()),
        "diffusion": {
            "stage_counts": diff_stage_counts,
            "edges": diff_edges,
        },
    }


def _load_deliberation_detail(
    target_dir: Path,
    *,
    personas_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    summary = _read_json(target_dir / "deliberation_summary.json") or {}
    rows = _read_jsonl(target_dir / "transcript.jsonl")
    pidx = dict(personas_index or {})
    for m in summary.get("participants") or []:
        if isinstance(m, dict) and m.get("persona_id"):
            pidx.setdefault(m["persona_id"], {"name": m.get("name"), "occupation_title": m.get("occupation")})

    events: list[dict[str, Any]] = []
    trajectories: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(rows, 1):
        pid = str(row.get("persona_id") or "")
        payload = row.get("payload") or {}
        name = row.get("speaker_name") or pidx.get(pid, {}).get("name") or pid
        spoke = bool(row.get("spoke"))
        ev = {
            "event_id": f"tr_{idx:04d}",
            "seq": idx,
            "session_id": row.get("run_id") or target_dir.name,
            "stage_type": "discussion",
            "round": row.get("round", 1),
            "proposal_version": row.get("variant_id", "v0"),
            "actor_id": pid,
            "actor_name": name,
            "actor_role": "stakeholder",
            "event_type": "speech" if spoke else "observer_update",
            "visibility": "public" if spoke else "private",
            "addressed_to": payload.get("addressed_to"),
            "public_payload": {
                "speech_act": "statement" if spoke else "pass",
                "speech": payload.get("speech") if spoke else "",
                "public_attitude": payload.get("public_stance") if spoke else None,
                "condition": payload.get("condition") if spoke else None,
            },
            "private_payload": {
                "private_attitude": payload.get("private_stance"),
                "private_note": payload.get("private_note"),
                "surface_compliance": bool(row.get("surface_compliance")),
                "want_to_speak": payload.get("want_to_speak"),
                "unsent_draft": payload.get("speech") if not spoke else None,
                "unsent_condition": payload.get("condition") if not spoke else None,
            },
        }
        events.append(ev)
        if pid not in trajectories:
            trajectories[pid] = {
                "actor_id": pid,
                "name": name,
                "role": "stakeholder",
                "model_member": pidx.get(pid, {}).get("model_member"),
                "profile": pidx.get(pid, {}),
                "steps": [],
            }
        trajectories[pid]["steps"].append({
            "event_id": ev["event_id"],
            "seq": idx,
            "round": ev["round"],
            "event_type": ev["event_type"],
            "speech": ev["public_payload"]["speech"],
            "public_attitude": ev["public_payload"]["public_attitude"],
            "private_attitude": ev["private_payload"]["private_attitude"],
            "private_note": ev["private_payload"]["private_note"],
            "surface_compliance": ev["private_payload"]["surface_compliance"],
            "addressed_to": ev["addressed_to"],
        })

    return {
        "kind": "deliberation",
        "notice": SIMULATION_NOTICE,
        "name": target_dir.name,
        "summary": summary,
        "events": events,
        "trajectories": list(trajectories.values()),
    }


def _load_diffusion_detail(
    target_dir: Path,
    *,
    personas_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    summary = _read_json(target_dir / "diffusion_summary.json") or {}
    graph_rows = _read_jsonl(target_dir / "causal_graph.jsonl")
    responses = _read_jsonl(target_dir / "responses.jsonl")
    pidx = personas_index or {}

    summary_stage_counts: dict[str, dict[str, int]] = {}
    if isinstance(summary, dict) and isinstance(summary.get("cells"), list):
        for cell in summary["cells"]:
            if not isinstance(cell, dict):
                continue
            vid = str(cell.get("variant_id") or "")
            rep = cell.get("replicate")
            for st_obj in cell.get("steps") or []:
                if not isinstance(st_obj, dict):
                    continue
                funnel = st_obj.get("mindshare_funnel")
                if not isinstance(funnel, dict):
                    continue
                step_num = st_obj.get("step", 0)
                key = f"{vid}_r{rep}_s{step_num}" if rep is not None else f"{vid}_s{step_num}"
                summary_stage_counts[key] = {
                    stage: int(info["n"])
                    for stage, info in funnel.items()
                    if isinstance(info, dict) and isinstance(info.get("n"), (int, float))
                }

    stage_counts: dict[str, dict[str, int]] = defaultdict(lambda: Counter())
    edges: list[dict[str, Any]] = []
    trajectories: dict[str, dict[str, Any]] = {}

    for row in graph_rows:
        et = row.get("event_type")
        pid = str(row.get("persona_id") or "")
        if et == "mindshare_transition":
            if not summary_stage_counts:
                step_key = f"{row.get('variant_id', '')}_s{row.get('step', 0)}"
                stage_counts[step_key][str(row.get("to_stage") or "unknown")] += 1
            if pid:
                if pid not in trajectories:
                    trajectories[pid] = {
                        "actor_id": pid,
                        "name": pidx.get(pid, {}).get("name") or pid,
                        "role": "audience",
                        "model_member": pidx.get(pid, {}).get("model_member"),
                        "profile": pidx.get(pid, {}),
                        "steps": [],
                    }
                trajectories[pid]["steps"].append({
                    "event_id": row.get("event_id"),
                    "variant_id": row.get("variant_id"),
                    "round": row.get("step"),
                    "source_kind": row.get("source_kind"),
                    "from_stage": row.get("from_stage"),
                    "to_stage": row.get("to_stage"),
                    "familiarity": row.get("familiarity"),
                    "trust": row.get("trust"),
                    "action_intent": row.get("behavior"),
                })
        elif et in ("share_edge", "peer_share", "word_of_mouth", "exposure_edge"):
            src = str(row.get("from_persona_id") or row.get("source_persona_id") or "")
            dst = str(row.get("to_persona_id") or row.get("persona_id") or "")
            edges.append({
                "event_id": row.get("event_id"),
                "variant_id": row.get("variant_id"),
                "step": row.get("step"),
                "from_id": src,
                "from_name": pidx.get(src, {}).get("name") or src,
                "to_id": dst,
                "to_name": pidx.get(dst, {}).get("name") or dst,
                "channel": row.get("channel") or row.get("rtype") or row.get("source_kind"),
                "message": row.get("share_text") or row.get("message") or row.get("quote") or "",
            })

    # 将 responses 里的内心反应补充进 trajectories 便于查看
    resp_preview: list[dict[str, Any]] = []
    for r in responses[:200]:
        pid = str(r.get("persona_id") or "")
        payload = r.get("payload") or {}
        resp_preview.append({
            "response_id": r.get("response_id"),
            "variant_id": r.get("variant_id"),
            "step": r.get("step"),
            "persona_id": pid,
            "name": pidx.get(pid, {}).get("name") or pid,
            "model_member": r.get("model_member") or pidx.get(pid, {}).get("model_member"),
            "stance": _extract_response_stance(payload),
            "behavior": payload.get("behavior"),
            "inner_reaction": payload.get("inner_reaction"),
            "quote": payload.get("quote"),
        })

    return {
        "kind": "diffusion",
        "notice": SIMULATION_NOTICE,
        "name": target_dir.name,
        "summary": summary,
        "stage_counts": summary_stage_counts if summary_stage_counts else {k: dict(v) for k, v in stage_counts.items()},
        "causal_graph_count": len(graph_rows),
        "edges": edges,
        "responses_preview": resp_preview,
        "trajectories": list(trajectories.values()),
    }


def _extract_response_stance(payload: dict[str, Any]) -> Any:
    """从 panel/diffusion 响应 payload 中提取外显立场（兼容顶层 stance/attitude 与 answers.pol_stance）。"""
    if payload.get("stance") is not None:
        return payload.get("stance")
    if payload.get("attitude") is not None:
        return payload.get("attitude")
    answers = payload.get("answers")
    if isinstance(answers, dict):
        for key in ("pol_stance", "stance", "attitude", "choice"):
            if answers.get(key) is not None:
                return answers.get(key)
        for key, val in answers.items():
            if val is not None and (
                key.endswith("_stance") or key.endswith("_attitude") or key.endswith("_choice")
            ):
                return val
    return None


def _load_panel_detail(
    target_dir: Path,
    *,
    personas_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    summary = _read_json(target_dir / "summary.json") or {}
    responses = _read_jsonl(target_dir / "responses.jsonl")
    report_md = ""
    report_path = target_dir / "report.md"
    if report_path.is_file():
        report_md = report_path.read_text(encoding="utf-8")
    pidx = personas_index or {}

    items: list[dict[str, Any]] = []
    trajectories: dict[str, dict[str, Any]] = {}
    for r in responses:
        pid = str(r.get("persona_id") or "")
        payload = r.get("payload") or {}
        name = pidx.get(pid, {}).get("name") or pid
        stance_val = _extract_response_stance(payload)
        entry = {
            "response_id": r.get("response_id"),
            "variant_id": r.get("variant_id"),
            "persona_id": pid,
            "name": name,
            "model_member": r.get("model_member") or pidx.get(pid, {}).get("model_member"),
            "valid": r.get("valid", True),
            "stance": stance_val,
            "behavior": payload.get("behavior"),
            "inner_reaction": payload.get("inner_reaction"),
            "quote": payload.get("quote"),
        }
        items.append(entry)
        if pid:
            if pid not in trajectories:
                trajectories[pid] = {
                    "actor_id": pid,
                    "name": name,
                    "role": "panelist",
                    "model_member": entry["model_member"],
                    "profile": pidx.get(pid, {}),
                    "steps": [],
                }
            trajectories[pid]["steps"].append({
                "event_id": r.get("response_id"),
                "round": r.get("replicate", 1),
                "proposal_version": r.get("variant_id"),
                "public_attitude": stance_val,
                "private_attitude": stance_val,
                "private_note": payload.get("inner_reaction"),
                "speech": payload.get("quote"),
                "action_intent": payload.get("behavior"),
            })

    return {
        "kind": "panel",
        "notice": SIMULATION_NOTICE,
        "name": target_dir.name,
        "summary": summary,
        "report_md": report_md,
        "responses": items[:300],
        "trajectories": list(trajectories.values()),
    }


def load_target_detail(
    target_dir: Path,
    kind: str,
    *,
    branch_id: str | None = None,
    personas_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if kind == "project":
        detail = _load_project_detail(target_dir, branch_id=branch_id, personas_index=personas_index)
    elif kind == "deliberation":
        detail = _load_deliberation_detail(target_dir, personas_index=personas_index)
    elif kind == "diffusion":
        detail = _load_diffusion_detail(target_dir, personas_index=personas_index)
    elif kind == "panel":
        detail = _load_panel_detail(target_dir, personas_index=personas_index)
    else:
        raise ValueError(f"不支持的目录类型: {kind}")
    responses = None
    if kind in ("panel", "diffusion"):
        responses = [(r, _extract_response_stance(r.get("payload") or {})) for r in _read_jsonl(target_dir / "responses.jsonl")]
        for r, _ in responses:
            pid = str(r.get("persona_id") or "")
            if pid and not any(t["actor_id"] == pid for t in detail["trajectories"]):
                prof = (personas_index or {}).get(pid, {})
                detail["trajectories"].append({"actor_id": pid, "name": prof.get("name") or pid, "role": "audience",
                                               "model_member": r.get("model_member"), "profile": prof, "steps": []})
    detail["chamber"] = build_chamber(detail, responses)
    detail["reports"] = _saved_reports(target_dir)
    return detail


def _saved_reports(target_dir: Path) -> list[dict[str, str]]:
    """目录里已存的 Markdown 报告，原样返回。"""
    root = target_dir.resolve()
    reports = []
    for fp in sorted(target_dir.glob("*.md")):
        if not (fp.name == "report.md" or fp.name.startswith("审计报告")) or fp.resolve().parent != root:
            continue
        try:
            reports.append({"name": fp.name, "markdown": fp.read_text(encoding="utf-8")})
        except (OSError, UnicodeDecodeError):
            continue
    return reports
