"""把各类运行记录整理成“人物 × 轮次”，供议事厅席位图、议事记录和实况共用。只整理已有记录，不推断。"""
from __future__ import annotations

from typing import Any

_ANSWERS = {"speech", "observer_update", "panel_response", "encounter_response", "diffusion_step", "invalid_turn"}
_STAGE_NAMES = {
    "discussion": "同场讨论", "breakout": "分组讨论", "caucus": "私下沟通",
    "panel": "单独摸底", "encounter": "日常刷到", "diffusion": "口碑传播",
}
_SETTINGS = {"discussion": "together", "breakout": "together", "caucus": "private"}


def _heard_by(visibility: str) -> str | None:
    if visibility.startswith("group:"):
        return "只有本组听到"
    if visibility.startswith("private:"):
        return "只有对方听到"
    return None


def _event_record(ev: dict[str, Any]) -> dict[str, Any]:
    pub, priv = ev.get("public_payload") or {}, ev.get("private_payload") or {}
    kind = ev["event_type"]
    return {
        "event_id": ev.get("event_id"),
        "kind": kind,
        "version": ev.get("proposal_version"),
        "speech": pub.get("speech") or priv.get("quote"),
        "speech_act": pub.get("speech_act") if kind == "speech" else None,
        "heard_by": _heard_by(str(ev.get("visibility") or "")),
        "confidential": str(ev.get("visibility") or "").startswith("private:"),
        "addressed_to": ev.get("addressed_to"),
        "public": pub.get("public_attitude"),
        "condition": pub.get("condition") if kind == "speech" else None,
        "amendment": pub.get("proposed_amendment"),
        "citations": pub.get("citations") or [],
        "cut_off": bool(pub.get("reply_cut_off") or pub.get("speech_truncated")),
        "private": priv.get("private_attitude"),
        "note": priv.get("private_note"),
        "unsent": priv.get("unsent_draft"),
        "unsent_condition": priv.get("unsent_condition"),
        "compliance": bool(priv.get("surface_compliance")),
        "tension": priv.get("emotion_tension"),
        "action": priv.get("action_intent"),
        "participation": priv.get("participation"),
        "moment": priv.get("moment"),
        "reaction": priv.get("reaction"),
        "understanding": priv.get("understanding"),
        "stage": priv.get("mindshare_stage") or pub.get("mindshare_stage"),
        "error": priv.get("error") if kind == "invalid_turn" else None,
    }


def _response_record(row: dict[str, Any], stance: Any) -> dict[str, Any]:
    payload = row.get("payload") or {}
    valid = row.get("valid", True)
    kind = "invalid_turn" if not valid else ("panel_response" if payload else "unreached")
    return {
        "event_id": row.get("response_id"),
        "kind": kind,
        "version": row.get("variant_id"),
        "speech": payload.get("quote"),
        "public": None,
        "private": stance,
        "note": payload.get("inner_reaction"),
        "action": payload.get("behavior"),
        "understanding": payload.get("takeaway"),
        "stage": row.get("post_stage"),
        "citations": [],
        "error": (row.get("invalid_reason") or "未注明原因") if not valid else None,
    }


def _person(pid: str, traj: dict[str, Any]) -> dict[str, Any]:
    prof = traj.get("profile") or {}
    return {
        "id": pid,
        "name": traj.get("name") or pid,
        "role": traj.get("role"),
        "model": traj.get("model_member"),
        "age": prof.get("age"),
        "gender": prof.get("gender"),
        "city": prof.get("city"),
        "occupation": prof.get("occupation_title"),
        "mbti": prof.get("mbti_type"),
        "stakes": prof.get("stakes"),
    }


def _mark_shifts(columns: list[dict[str, Any]], records: dict[str, dict[str, list[dict[str, Any]]]]) -> None:
    """同一人在同一条线上前后表态不同时记下原值；平行版本之间不比较。"""
    last: dict[tuple[str, str, str], Any] = {}
    for col in columns:
        for pid, recs in records[col["key"]].items():
            for rec in recs:
                for layer in ("public", "private"):
                    value = rec.get(layer)
                    if value is None:
                        continue
                    key = (col["line"], pid, "confidential" if layer == "public" and rec.get("confidential") else layer)
                    if key in last and last[key] != value:
                        rec[f"{layer}_from"] = last[key]
                    last[key] = value


def build_chamber(detail: dict[str, Any], responses: list[tuple[dict[str, Any], Any]] | None = None) -> dict[str, Any]:
    """detail 为 load_target_detail 的结果；responses 为旧摸底、传播目录的 (原始行, 立场) 列表。"""
    trajectories = {t["actor_id"]: t for t in detail.get("trajectories") or []}
    people: dict[str, dict[str, Any]] = {}
    columns: dict[str, dict[str, Any]] = {}
    records: dict[str, dict[str, list[dict[str, Any]]]] = {}

    def column(key: str, **meta: Any) -> dict[str, Any]:
        if key not in columns:
            columns[key] = {"key": key, "host": [], **meta}
            records[key] = {}
        return columns[key]

    def add(key: str, pid: str, rec: dict[str, Any]) -> None:
        people.setdefault(pid, _person(pid, trajectories.get(pid) or {}))
        records[key].setdefault(pid, []).append(rec)

    for ev in detail.get("events") or []:
        kind = ev.get("event_type")
        if kind not in _ANSWERS and kind != "moderator":
            continue
        stage, rnd = str(ev.get("stage_type") or ""), ev.get("round") or 1
        sid = str(ev.get("session_id") or "")
        # 一轮中途采纳修订后，前后的人看的是不同方案，分列统计
        version = ev.get("proposal_version")
        key = f"{sid}|{stage}|{rnd}|{version}"
        col = column(key, session=sid, stage=stage, stage_name=_STAGE_NAMES.get(stage, stage), round=rnd,
                     line="main", setting=_SETTINGS.get(stage, "alone"), version=version)
        if kind == "moderator":
            text = (ev.get("public_payload") or {}).get("prompt")
            if text:
                col["host"].append({"event_id": ev.get("event_id"), "text": text,
                                    "scripted": ev.get("source") == "scripted",
                                    "heard_by": _heard_by(str(ev.get("visibility") or ""))})
        elif ev.get("actor_id"):
            add(key, str(ev["actor_id"]), _event_record(ev))

    for row, stance in responses or []:
        pid = str(row.get("persona_id") or "")
        if not pid:
            continue
        variant, rep, step = str(row.get("variant_id") or ""), row.get("replicate") or 1, row.get("step")
        diffusion = step is not None
        key = f"{variant}|{rep}|{step if diffusion else ''}"
        column(key, session=f"版本 {variant}" + (f"（第 {rep} 次重复）" if rep != 1 else ""),
               stage="diffusion" if diffusion else "panel",
               stage_name=_STAGE_NAMES["diffusion" if diffusion else "panel"],
               round=step if diffusion else 1, line=f"{variant}|{rep}", setting="alone", version=variant)
        add(key, pid, _response_record(row, stance))

    cols = list(columns.values())
    if responses:
        cols.sort(key=lambda c: (c["line"], c["round"]))
    _mark_shifts(cols, records)
    turns: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for col in cols:
        turns.setdefault((col["session"], col["stage"], col["round"]), []).append(col)
    for same in turns.values():
        heard: list[dict[str, Any]] = []
        for col in same:
            col["split"] = len(same) > 1
            heard = col["host"] = heard + col["host"]
    if not records:
        for m in (detail.get("roster") or {}).get("members") or []:
            people.setdefault(m["persona_id"], {
                **_person(m["persona_id"], {"name": m.get("name"), "role": m.get("role"), "model_member": m.get("model_member")}),
                "occupation": m.get("occupation"),
            })
    return {"people": list(people.values()), "columns": cols, "records": records}
