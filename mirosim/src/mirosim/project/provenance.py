"""回答来自哪个模型、哪一版人物卡。"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any

from mirosim.core.gateway import Gateway

_ANSWERS = ("speech", "observer_update", "panel_response", "diffusion_step", "encounter_response", "invalid_turn")
SOURCE_LABELS = {"mock": "Mock", "real": "真实模型", "unknown": "未标明来源"}


def persona_ref(persona: dict[str, Any]) -> dict[str, Any]:
    """版本号可能忘了改，内容哈希才能确认是不是同一张卡。"""
    blob = json.dumps(persona, ensure_ascii=False, sort_keys=True)
    return {"persona_version": persona.get("version"), "persona_hash": hashlib.sha256(blob.encode()).hexdigest()[:16]}


def origin(gateway: Gateway, member: str | None, persona: dict[str, Any] | None = None) -> dict[str, Any]:
    backend = gateway.backend if gateway.backends is None else gateway.backends[member]
    return {"model_id": backend.model_id, **(persona_ref(persona) if persona else {})}


def event_source(event: dict[str, Any]) -> str:
    model_id = event.get("model_id")
    if not model_id:
        return "unknown"
    return "mock" if model_id.startswith(("mock:", "mock-")) else "real"


def provenance(events: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总人物回答和 AI 主持人的来源；旧记录没有标记时列为 unknown，不推定。"""
    answers = [e for e in events if e["event_type"] in _ANSWERS
               or (e["event_type"] == "moderator" and e["source"] == "model")]
    sources = Counter(event_source(e) for e in answers)
    cards: dict[str, set[str]] = {}
    for e in answers:
        if e.get("persona_hash"):
            cards.setdefault(e["actor_id"], set()).add(e["persona_hash"])
    return {
        "sources": dict(sources),
        "models": dict(Counter(e["model_id"] for e in answers if e.get("model_id"))),
        "mixed_sources": len(sources) > 1,
        "changed_personas": sorted(pid for pid, hashes in cards.items() if len(hashes) > 1),
    }
