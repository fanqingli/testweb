"""为每个 persona 按分群稳定、均衡地分配一个思考模型。"""
from __future__ import annotations

from collections import Counter, defaultdict
from fractions import Fraction
import math
from pathlib import Path

import yaml

from mirosim.core.rng import u01
from mirosim.experiment.sampling import segment_of


def _parse_weights(members: list[str], weights: dict[str, float] | None) -> dict[str, Fraction]:
    if weights is None:
        return {member: Fraction(1) for member in members}
    parsed: dict[str, Fraction] = {}
    for member in members:
        raw = weights.get(member, 1)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
            raise ValueError(f"persona_pool 成员 {member} 的 weight 必须为正数：{raw!r}")
        parsed[member] = Fraction(str(raw))
    return parsed


def paused_personas(assignments: dict[str, str] | None, models: Path) -> set[str]:
    """所用模型已不在 persona_pool 的人物：保留档案，暂停受邀。"""
    config = yaml.safe_load(models.read_text(encoding="utf-8")) or {}
    if "persona_pool" not in config:
        return set()
    members = {item["member"] for item in config["persona_pool"] or []}
    return {pid for pid, member in (assignments or {}).items() if member and member not in members}


def assign_models(personas: list[dict], frame: dict, members: list[str], existing: dict[str, str],
                  seed: int, *, weights: dict[str, float] | None = None) -> dict[str, str]:
    """只给新人物分配；已有分配一律保留，模型停用时也不改派。"""
    if len(set(members)) != len(members):
        raise ValueError("persona_pool 的 member 编号不能重复")
    if not members and personas:
        raise ValueError("persona_pool 至少需要一个 member")
    weight_map = _parse_weights(members, weights)

    groups: dict[str, list[dict]] = defaultdict(list)
    counts: dict[str, Counter] = defaultdict(Counter)
    assignments = {}
    seen = set()
    for persona in personas:
        persona_id = persona["persona_id"]
        if persona_id in seen:
            raise ValueError(f"人物编号重复：{persona_id}")
        seen.add(persona_id)
        segment_id = segment_of(persona, frame)
        if segment_id is None:
            segment_id = "_unassigned"
        member = existing.get(persona_id)
        if member:
            assignments[persona_id] = member
            counts[segment_id][member] += 1
        else:
            groups[segment_id].append(persona)

    for segment_id, group in groups.items():
        for persona in sorted(group, key=lambda item: item["persona_id"]):
            persona_id = persona["persona_id"]
            member = min(
                members,
                key=lambda candidate: (
                    Fraction(counts[segment_id][candidate] + 1) / weight_map[candidate],
                    u01(seed, "model_pool", persona_id, candidate),
                    candidate,
                ),
            )
            assignments[persona_id] = member
            counts[segment_id][member] += 1

    return {persona_id: assignments[persona_id] for persona_id in sorted(assignments)}
