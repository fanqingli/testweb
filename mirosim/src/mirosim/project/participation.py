"""参与意愿：由人物自己回答想不想说、要不要离开，不看使用哪个模型。"""
from __future__ import annotations

from typing import Any

import yaml

from mirosim import ROOT
from mirosim.project.workspace import ProjectWorkspace

OPTIONS = ("speak", "if_asked", "listen", "leave")
_CONFIG = ROOT / "config" / "participation.yaml"
_ASK = (
    '\n\n在上述 JSON 对象中再加一个字段 "participation"，按你的性格和利害关系，如实选择接下来想怎样参与讨论：\n'
    '"speak"（想主动发言）、"if_asked"（点到我再说）、"listen"（只听不说）、"leave"（不再参加后面的讨论）。\n'
    "它只表示是否参与讨论，与 action_intent 无关；其他人看不到这项选择。\n"
)


def enabled(ws: ProjectWorkspace) -> bool:
    return ws.config.get("participation") is True


def ask(ws: ProjectWorkspace) -> str:
    return _ASK if enabled(ws) else ""


def answer(ws: ProjectWorkspace, reply: dict | None) -> dict[str, Any]:
    """写入 private_payload 的字段；漏答或无效记为 None，不补默认值。"""
    if not enabled(ws):
        return {}
    value = (reply or {}).get("participation")
    return {"participation": value if isinstance(value, str) and value in OPTIONS else None}


def latest(events: list[dict[str, Any]]) -> dict[str, str | None]:
    """每人最近一次回答；被重新邀请后，之前的意愿作废。"""
    current: dict[str, str | None] = {}
    for e in events:
        pub, priv = e.get("public_payload") or {}, e.get("private_payload") or {}
        if e.get("event_type") == "intervention" and pub.get("kind") == "add_participant":
            current.pop(str(pub.get("persona_id") or pub.get("content") or "").strip(), None)
        elif "participation" in priv:
            current[str(e["actor_id"])] = priv["participation"]
    return current


def adjust(probability: float, willingness: str | None) -> float:
    if willingness is None:
        return probability
    cfg = yaml.safe_load(_CONFIG.read_text(encoding="utf-8"))
    lo, hi = cfg["clamp"]
    return max(lo, min(hi, probability + cfg["adjust"].get(willingness, 0.0)))


def left(events: list[dict[str, Any]]) -> list[str]:
    return sorted(pid for pid, value in latest(events).items() if value == "leave")
