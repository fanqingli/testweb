"""角色分工：发起者、代表、传话人和沉默者都从实际行为得出，不贴永久标签，不看使用哪个模型。"""
from __future__ import annotations

from collections import Counter, defaultdict
from statistics import median
from typing import Any

from mirosim.core.rng import u01
from mirosim.project import participation
from mirosim.project.session_engine import is_open_speech
from mirosim.project.workspace import ProjectWorkspace

_TURNS = {"speech", "observer_update"}


def _spoken(event: dict[str, Any]) -> bool:
    return is_open_speech(event) and bool((event.get("public_payload") or {}).get("speech"))


def _absent(events: list[dict[str, Any]]) -> set[str]:
    """被人工请离场、且没有重新加入的人。"""
    gone: set[str] = set()
    for e in events:
        pub = e.get("public_payload") or {}
        pid = str(pub.get("persona_id") or pub.get("content") or "").strip()
        if e["event_type"] == "intervention" and pub.get("kind") == "remove_participant":
            gone.add(pid)
        elif e["event_type"] == "intervention" and pub.get("kind") == "add_participant":
            gone.discard(pid)
    return gone


def recorded_representatives(events: list[dict[str, Any]], session_id: str) -> dict[str, Any] | None:
    return next((e["public_payload"] for e in events
                 if e["event_type"] == "representatives" and e["session_id"] == session_id), None)


def pick_representatives(ws: ProjectWorkspace, *, branch_id: str, source: str, seed: int) -> dict[str, Any]:
    """各组从愿意发言的人里选一名代表：先看是否与组内多数公开立场一致，再看意愿和发言次数。

    只读公开表态和参与意愿，不读内心态度；无人愿意时代表为 None。
    """
    if not participation.enabled(ws):
        raise ValueError("选代表需要参与意愿，请在 project.yaml 设置 participation: true 后重新分组讨论")
    events = ws.branch_events(branch_id)
    grouped = defaultdict(list)
    for e in events:
        parent, _, gid = e["session_id"].rpartition("__")
        if e["stage_type"] == "breakout" and parent == source and e["event_type"] in _TURNS | {"invalid_turn"}:
            grouped[gid].append(e)
    if not grouped:
        raise ValueError(f"分支 {branch_id} 上没有分组讨论场次 {source}")

    spec, role_defs = ws.attitude_spec, ws.config.get("roles") or {}
    willing, absent = participation.latest(events), _absent(events)
    groups = {}
    for gid, turns in grouped.items():
        roles = {e["actor_id"]: e["actor_role"] for e in turns}
        speeches = Counter(e["actor_id"] for e in turns if _spoken(e))
        stance = {e["actor_id"]: e["public_payload"]["public_attitude"] for e in turns
                  if _spoken(e) and e["public_payload"].get("public_attitude") is not None}
        if spec.is_discrete:
            counts = Counter(stance.values())
            major = {v for v, n in counts.items() if n == max(counts.values())}
            gap = {pid: float(v not in major) for pid, v in stance.items()}
        else:
            middle = median(stance.values()) if stance else None
            gap = {pid: spec.distance(middle, v) for pid, v in stance.items()}
        candidates = [pid for pid, role in roles.items()
                      if willing.get(pid) in ("speak", "if_asked") and pid not in absent
                      and role_defs.get(role, {}).get("can_speak", True)]
        chosen = min(candidates, default=None, key=lambda pid: (
            gap.get(pid, float("inf")), willing[pid] != "speak", -speeches[pid],
            u01(seed, "representative", source, gid, pid), pid))
        groups[gid] = {
            "representative": chosen, "members": sorted(roles), "public_attitude": spec.summarize(list(stance.values())),
            "expressed": len(stance),
        }
    return {"from_session_id": source, "groups": groups}


def representatives_note(record: dict[str, Any], names: dict[str, str], summarize) -> str:
    """写进代表会提示词的公开说明，让所有人知道谁代表哪一组。"""
    lines = ["本场是代表会。代表应转达组内公开意见，也可以说明自己的不同看法。"]
    for gid, g in record["groups"].items():
        pid = g["representative"]
        who = f"由 {names.get(pid, pid)} 代表" if pid else "无人愿意代表"
        lines.append(f"- {gid} 组（{len(g['members'])} 人）{who}；{g['expressed']} 人当众表态：{summarize(g['public_attitude'])}")
    return "\n".join(lines)


def role_summary(ws: ProjectWorkspace, branch_id: str = "main") -> dict[str, Any]:
    """汇总各场角色、台上台下差距，以及沉默者听到发言后的态度变化（只是先后关系）。"""
    events = ws.branch_events(branch_id)
    spec = ws.attitude_spec
    sessions: dict[str, list[dict[str, Any]]] = {}
    messengers: dict[str, dict[str, Any]] = {}
    history: dict[str, list[tuple[int, str, str, Any]]] = defaultdict(list)
    for e in events:
        if e["stage_type"] in ("discussion", "breakout") and e["event_type"] in _TURNS:
            sessions.setdefault(e["session_id"], []).append(e)
        if e["event_type"] == "share_edge":
            item = messengers.setdefault(e["actor_id"], {"events": [], "reached": set()})
            item["events"].append(e["event_id"])
            item["reached"].add(e["addressed_to"])
        value = (e.get("private_payload") or {}).get("private_attitude")
        if value is not None and spec.validate(value)[1] is None:
            history[e["actor_id"]].append((e["seq"], e["session_id"], e["proposal_version"], value))

    out: dict[str, Any] = {
        "sessions": {}, "messengers": messengers, "followed": {}, "silent_shifts": 0, "unexplained_shifts": 0,
        "representatives": [e for e in events if e["event_type"] == "representatives"],
    }
    for sid, turns in sessions.items():
        spoke = [e for e in turns if _spoken(e)]
        present, speakers = {e["actor_id"] for e in turns}, {e["actor_id"] for e in spoke}
        silent = present - speakers
        version = turns[-1]["proposal_version"]
        now = [e for e in turns if e["proposal_version"] == version]
        public = {e["actor_id"]: e["public_payload"].get("public_attitude") for e in now if _spoken(e)}
        private = {pid: v for pid in present for _, s, ver, v in history[pid] if s == sid and ver == version}
        first = {}
        for kind, test in (
            ("question", lambda p: p.get("speech_act") == "question"),
            ("amendment", lambda p: p.get("proposed_amendment") or p.get("speech_act") == "propose_amendment"),
        ):
            hit = next((e for e in spoke if test(e["public_payload"])), None)
            if hit:
                first[kind] = (hit["actor_id"], hit["event_id"])
        out["sessions"][sid] = {
            "version": version, "first": first, "speakers": sorted(speakers), "silent": sorted(silent),
            "public": [v for v in public.values() if v is not None], "private": list(private.values()),
            "silent_private": [private[pid] for pid in silent if pid in private],
        }
        if len(silent) < 2:
            continue
        for pid in silent:
            for before, after in zip(history[pid], history[pid][1:]):
                if after[1] != sid or before[2] != after[2] or not spec.is_different(before[3], after[3]):
                    continue
                out["silent_shifts"] += 1
                heard = {}
                for e in spoke:
                    said = e["public_payload"].get("public_attitude")
                    if (before[0] < e["seq"] < after[0] and e["proposal_version"] == after[2] and said is not None
                            and spec.distance(after[3], said) < spec.distance(before[3], said)):
                        heard[e["actor_id"]] = e["event_id"]
                out["unexplained_shifts"] += not heard
                for speaker, event_id in heard.items():
                    item = out["followed"].setdefault(speaker, {"n": 0, "events": set()})
                    item["n"] += 1
                    item["events"].add(event_id)
    return out
