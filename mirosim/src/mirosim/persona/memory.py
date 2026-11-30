"""长期档案的记忆、平行世界分支与态度存储（docs/02 §5）。

核心不变量：
- 记忆只追加、不修改；更正通过 supersedes 指向旧条目。
- 平行世界分支通过 (parent, fork_seq) 继承父世界记忆；同级分支互不可见。
- 回测隔离：任何 occurred_on 晚于 as_of_date 的记忆或态度均不可见。
- 写回基准世界只能通过显式 commit_branch，且提交后原分支自动封存。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path

from jsonschema import Draft202012Validator

from mirosim import ROOT

BASE_WORLD = "w_base"
_PACK_OBJECT_PREFIX = {
    "policy": "policy",
    "brand": "brand",
    "marketing": "product",
}


def object_key_for_pack(pack: str, stimulus_id: str) -> str:
    """将场景包与刺激物编号映射为符合 memory_item.schema.json 的对象键。"""
    prefix = _PACK_OBJECT_PREFIX.get(pack, "topic")
    return f"{prefix}:{stimulus_id}"


MINDSHARE_STAGES = (
    "unaware",
    "aware",
    "mindshare",
    "consideration",
    "converted",
    "advocate",
    "resistant",
)
_STAGE_TEXT = {
    "unaware": "你之前没怎么听说过它",
    "aware": "你之前见过或听说过它，但还没多想",
    "mindshare": "你心里对它已经有了一定印象",
    "consideration": "你之前留意过它，正在心里掂量要不要进一步行动",
    "converted": "你之前已经决定接受、尝试或采取了正向行动",
    "advocate": "你之前对它挺认可，甚至愿意推荐给身边人",
    "resistant": "你之前对它已经有明显抵触或反感",
}
_VALENCE_TEXT = {
    -2: "你原本对它很反感",
    -1: "你原本对它有些不满或怀疑",
    0: "你原本对它没什么特别的好恶",
    1: "你原本对它印象还不错",
    2: "你原本对它很有好感、很信任",
}


def _parse_date(value: str) -> date:
    return date.fromisoformat(str(value)[:10])


def _memory_id(seq: int, persona_id: str, world_id: str, content: str) -> str:
    digest = hashlib.sha256(f"{seq}|{persona_id}|{world_id}|{content}".encode("utf-8")).hexdigest()[:12]
    return f"m_{digest}"


def render_prior_attitude(att: dict | None) -> dict | None:
    """把态度记录转成 prompts/panel_reaction.md 的 prior_attitude 结构。"""
    if att is None:
        return None
    val = int(round(att["valence"]))
    val = max(-2, min(2, val))
    base = _VALENCE_TEXT[val]
    conf = att.get("confidence", 0.5)
    suffix = "（只是初步印象，还没怎么深了解）" if conf < 0.4 else ("（这个看法你挺笃定）" if conf >= 0.75 else "")
    note = f"；{att['summary']}" if att.get("summary") else ""
    return {
        "object_label": att.get("object_label") or att["object"].split(":", 1)[-1],
        "text": f"{base}{suffix}{note}。",
    }


def render_mindshare_context(ms: dict | None) -> str | None:
    """把对象级心智状态转成自然的口语提示，用于后续波次或触发时刻的因果延续。"""
    if ms is None or ms.get("stage") == "unaware":
        return None
    stage = ms["stage"]
    parts = [_STAGE_TEXT.get(stage, "你之前听说过它")]
    fam = float(ms.get("familiarity", 0.0))
    if fam >= 0.7:
        parts.append("对它已经比较熟悉")
    elif fam >= 0.35:
        parts.append("对它有点印象")
    trust = float(ms.get("trust", 0.0))
    if trust >= 0.4:
        parts.append("整体比较信得过")
    elif trust <= -0.4:
        parts.append("整体不太信任")
    imps = [str(x).strip() for x in (ms.get("impressions") or []) if str(x).strip()]
    if imps:
        parts.append("记住的主要印象是：" + "；".join(imps[-3:]))
    return "，".join(parts) + "。"


class MemoryStore:
    """基于本地目录的只追加记忆与世界线存储。"""

    def __init__(self, directory: Path, root: Path = ROOT):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._worlds_path = self.dir / "worlds.json"
        self._memories_path = self.dir / "memories.jsonl"
        self._attitudes_path = self.dir / "attitudes.jsonl"
        self._mindshare_path = self.dir / "mindshare.jsonl"
        schema = json.loads((root / "schemas" / "memory_item.schema.json").read_text(encoding="utf-8"))
        self._validator = Draft202012Validator(schema)
        if not self._worlds_path.is_file():
            self._save_worlds({
                "next_seq": 1,
                "worlds": {BASE_WORLD: {"parent": None, "fork_seq": None, "status": "active"}},
            })

    def _load_worlds(self) -> dict:
        return json.loads(self._worlds_path.read_text(encoding="utf-8"))

    def _save_worlds(self, doc: dict) -> None:
        self._worlds_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    def _alloc_seq(self) -> int:
        doc = self._load_worlds()
        seq = int(doc["next_seq"])
        doc["next_seq"] = seq + 1
        self._save_worlds(doc)
        return seq

    def current_seq(self) -> int:
        return int(self._load_worlds()["next_seq"]) - 1

    def world_info(self, world_id: str) -> dict:
        worlds = self._load_worlds()["worlds"]
        if world_id not in worlds:
            raise KeyError(f"世界线不存在：{world_id}")
        return worlds[world_id]

    def fork_world(self, world_id: str, parent: str = BASE_WORLD) -> dict:
        doc = self._load_worlds()
        if world_id in doc["worlds"]:
            raise ValueError(f"世界线已存在：{world_id}")
        if parent not in doc["worlds"]:
            raise KeyError(f"父世界不存在：{parent}")
        entry = {"parent": parent, "fork_seq": int(doc["next_seq"]) - 1, "status": "active"}
        doc["worlds"][world_id] = entry
        self._save_worlds(doc)
        return entry

    def archive_world(self, world_id: str) -> None:
        if world_id == BASE_WORLD:
            raise ValueError("不能封存基准世界 w_base")
        doc = self._load_worlds()
        if world_id not in doc["worlds"]:
            raise KeyError(f"世界线不存在：{world_id}")
        doc["worlds"][world_id]["status"] = "archived"
        self._save_worlds(doc)

    def _lineage(self, world_id: str, at_seq: int | None = None) -> dict[str, int | None]:
        """返回从 world_id 向上到根世界的所有可见祖先及各自的 seq 上界。"""
        worlds = self._load_worlds()["worlds"]
        if world_id not in worlds:
            raise KeyError(f"世界线不存在：{world_id}")
        bounds: dict[str, int | None] = {}
        cur: str | None = world_id
        cap: int | None = at_seq
        while cur is not None:
            if cur in bounds:
                raise ValueError(f"世界线存在环：{cur}")
            bounds[cur] = cap
            info = worlds[cur]
            parent, fork_seq = info["parent"], info["fork_seq"]
            if parent is not None:
                cap = fork_seq if cap is None else min(cap, fork_seq)
            cur = parent
        return bounds

    def _read_jsonl(self, path: Path) -> list[dict]:
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _append_jsonl(self, path: Path, row: dict) -> None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def append_memory(
        self,
        *,
        persona_id: str,
        world_id: str,
        kind: str,
        occurred_on: str,
        content: str,
        valence: int,
        importance: int,
        objects: list[str] | None = None,
        source: dict | None = None,
        supersedes: str | None = None,
    ) -> dict:
        info = self.world_info(world_id)
        if info["status"] != "active":
            raise ValueError(f"世界线 {world_id} 已封存，不能写入")
        if supersedes is not None:
            visible_ids = {m["memory_id"] for m in self.visible_memories(persona_id, world_id)}
            if supersedes not in visible_ids:
                raise ValueError(f"supersedes 指向的记忆在世界线 {world_id} 不可见：{supersedes}")
        seq = self._alloc_seq()
        item = {
            "memory_id": _memory_id(seq, persona_id, world_id, content),
            "persona_id": persona_id,
            "world_id": world_id,
            "seq": seq,
            "kind": kind,
            "occurred_on": str(occurred_on)[:10],
            "content": content,
            "valence": int(valence),
            "importance": int(importance),
            "objects": list(objects or []),
            "source": source or {"type": "authored"},
            "supersedes": supersedes,
        }
        errors = list(self._validator.iter_errors(item))
        if errors:
            raise ValueError(f"记忆条目不符合 schema：{errors[0].message}")
        self._append_jsonl(self._memories_path, item)
        return item

    def visible_memories(
        self,
        persona_id: str,
        world_id: str,
        *,
        as_of_date: str | None = None,
        at_seq: int | None = None,
    ) -> list[dict]:
        bounds = self._lineage(world_id, at_seq=at_seq)
        cutoff = _parse_date(as_of_date) if as_of_date is not None else None
        rows = []
        for item in self._read_jsonl(self._memories_path):
            if item["persona_id"] != persona_id:
                continue
            wid = item["world_id"]
            if wid not in bounds:
                continue
            limit = bounds[wid]
            if limit is not None and item["seq"] > limit:
                continue
            if cutoff is not None and _parse_date(item["occurred_on"]) > cutoff:
                continue
            rows.append(item)
        superseded = {r["supersedes"] for r in rows if r.get("supersedes")}
        return sorted((r for r in rows if r["memory_id"] not in superseded), key=lambda r: (r["occurred_on"], r["seq"]))

    def retrieve(
        self,
        persona_id: str,
        world_id: str,
        *,
        as_of_date: str,
        query_objects: list[str] | tuple[str, ...] = (),
        query_text: str = "",
        top_k: int = 5,
        at_seq: int | None = None,
    ) -> list[dict]:
        """按 docs/02 §5.4 检索：相关度 × 新近度 × 重要度，取 top_k 后按时间先后排列。"""
        if top_k <= 0:
            return []
        cutoff = _parse_date(as_of_date)
        q_objs = set(query_objects)
        tokens = [t for t in re.split(r"[\s,，。、；;：:？?！!（）()「」\"']+", query_text) if len(t) >= 2]
        scored: list[tuple[float, dict]] = []
        for item in self.visible_memories(persona_id, world_id, as_of_date=as_of_date, at_seq=at_seq):
            item_objs = set(item.get("objects") or [])
            overlap = len(q_objs & item_objs) if q_objs else 0
            if overlap > 0:
                relevance = overlap / len(q_objs)
            elif tokens and any(tok in item["content"] for tok in tokens):
                relevance = 0.3
            else:
                continue
            days = max(0, (cutoff - _parse_date(item["occurred_on"])).days)
            recency = 0.5 ** (days / 365.0)
            importance = item["importance"] / 10.0
            scored.append((relevance * recency * importance, item))
        scored.sort(key=lambda pair: (-pair[0], -pair[1]["seq"]))
        top = [item for _, item in scored[:top_k]]
        top.sort(key=lambda r: (r["occurred_on"], r["seq"]))
        return top

    def record_attitude(
        self,
        *,
        persona_id: str,
        world_id: str,
        obj: str,
        valence: float,
        confidence: float,
        occurred_on: str,
        object_label: str | None = None,
        basis: list[str] | None = None,
        summary: str | None = None,
        shift_cap: float | None = None,
    ) -> dict:
        info = self.world_info(world_id)
        if info["status"] != "active":
            raise ValueError(f"世界线 {world_id} 已封存，不能写入态度")
        val = max(-2.0, min(2.0, float(valence)))
        clipped = False
        if shift_cap is not None:
            prev = self.get_attitude(persona_id, world_id, obj, as_of_date=occurred_on)
            if prev is not None:
                delta = val - float(prev["valence"])
                if abs(delta) > shift_cap:
                    val = float(prev["valence"]) + (shift_cap if delta > 0 else -shift_cap)
                    val = max(-2.0, min(2.0, round(val, 4)))
                    clipped = True
        seq = self._alloc_seq()
        row = {
            "persona_id": persona_id,
            "world_id": world_id,
            "seq": seq,
            "object": obj,
            "object_label": object_label or obj.split(":", 1)[-1],
            "valence": round(val, 4),
            "confidence": max(0.0, min(1.0, float(confidence))),
            "occurred_on": str(occurred_on)[:10],
            "basis": list(basis or []),
            "summary": summary or "",
            "clipped": clipped,
        }
        self._append_jsonl(self._attitudes_path, row)
        return row

    def get_attitude(
        self,
        persona_id: str,
        world_id: str,
        obj: str,
        *,
        as_of_date: str | None = None,
        at_seq: int | None = None,
    ) -> dict | None:
        bounds = self._lineage(world_id, at_seq=at_seq)
        cutoff = _parse_date(as_of_date) if as_of_date is not None else None
        matches = []
        for row in self._read_jsonl(self._attitudes_path):
            if row["persona_id"] != persona_id or row["object"] != obj:
                continue
            wid = row["world_id"]
            if wid not in bounds:
                continue
            limit = bounds[wid]
            if limit is not None and row["seq"] > limit:
                continue
            if cutoff is not None and _parse_date(row["occurred_on"]) > cutoff:
                continue
            matches.append(row)
        if not matches:
            return None
        matches.sort(key=lambda r: (r["occurred_on"], r["seq"]))
        return matches[-1]

    def record_mindshare(
        self,
        *,
        persona_id: str,
        world_id: str,
        obj: str,
        stage: str,
        familiarity: float,
        trust: float,
        occurred_on: str,
        object_label: str | None = None,
        impressions: list[str] | None = None,
        causes: list[dict] | None = None,
        step: int | None = None,
    ) -> dict:
        info = self.world_info(world_id)
        if info["status"] != "active":
            raise ValueError(f"世界线 {world_id} 已封存，不能写入心智状态")
        if stage not in MINDSHARE_STAGES:
            raise ValueError(f"未知心智阶段：{stage}，允许值：{MINDSHARE_STAGES}")
        dedup_imps: list[str] = []
        for imp in impressions or []:
            s = str(imp).strip()
            if s and s not in dedup_imps:
                dedup_imps.append(s)
        seq = self._alloc_seq()
        row = {
            "persona_id": persona_id,
            "world_id": world_id,
            "seq": seq,
            "object": obj,
            "object_label": object_label or obj.split(":", 1)[-1],
            "stage": stage,
            "familiarity": round(max(0.0, min(1.0, float(familiarity))), 4),
            "trust": round(max(-1.0, min(1.0, float(trust))), 4),
            "occurred_on": str(occurred_on)[:10],
            "impressions": dedup_imps[-5:],
            "causes": list(causes or []),
            "step": step,
        }
        self._append_jsonl(self._mindshare_path, row)
        return row

    def mindshare_history(
        self,
        persona_id: str,
        world_id: str,
        obj: str,
        *,
        as_of_date: str | None = None,
        at_seq: int | None = None,
    ) -> list[dict]:
        bounds = self._lineage(world_id, at_seq=at_seq)
        cutoff = _parse_date(as_of_date) if as_of_date is not None else None
        matches = []
        for row in self._read_jsonl(self._mindshare_path):
            if row["persona_id"] != persona_id or row["object"] != obj:
                continue
            wid = row["world_id"]
            if wid not in bounds:
                continue
            limit = bounds[wid]
            if limit is not None and row["seq"] > limit:
                continue
            if cutoff is not None and _parse_date(row["occurred_on"]) > cutoff:
                continue
            matches.append(row)
        matches.sort(key=lambda r: (r["occurred_on"], r["seq"]))
        return matches

    def get_mindshare(
        self,
        persona_id: str,
        world_id: str,
        obj: str,
        *,
        as_of_date: str | None = None,
        at_seq: int | None = None,
    ) -> dict | None:
        hist = self.mindshare_history(persona_id, world_id, obj, as_of_date=as_of_date, at_seq=at_seq)
        return hist[-1] if hist else None

    def commit_branch(
        self,
        branch_id: str,
        *,
        target_world: str = BASE_WORLD,
        occurred_on: str | None = None,
        run_id: str | None = None,
        shift_caps: dict[str, float] | None = None,
    ) -> dict:
        """把分支中新增的有效记忆与态度显式提交到目标世界，并封存该分支。"""
        if branch_id == target_world:
            raise ValueError("源分支与目标世界不能相同")
        info = self.world_info(branch_id)
        if info["status"] != "active":
            raise ValueError(f"分支 {branch_id} 已封存，不能重复提交")
        self.world_info(target_world)

        branch_mems = [m for m in self._read_jsonl(self._memories_path) if m["world_id"] == branch_id]
        by_id = {m["memory_id"]: m for m in branch_mems}
        superseded = {m["supersedes"] for m in branch_mems if m.get("supersedes")}

        # 先构造全部待提交条目并完成前置校验，避免中途失败留下部分写入
        pending: list[tuple[dict, dict, str | None]] = []
        visible_cache: dict[str, set[str]] = {}
        for m in branch_mems:
            if m["memory_id"] in superseded:
                continue
            src = {"type": "committed_run", "derived_from": [m["memory_id"]]}
            if run_id or m.get("source", {}).get("run_id"):
                src["run_id"] = run_id or m["source"]["run_id"]
            if m.get("source", {}).get("response_id"):
                src["response_id"] = m["source"]["response_id"]
            # 沿分支内 supersedes 链向上追溯；若最终指向目标世界中的旧记忆，提交时保留该更正链接
            cur_sup = m.get("supersedes")
            seen_sup: set[str] = set()
            while cur_sup and cur_sup in by_id and cur_sup not in seen_sup:
                seen_sup.add(cur_sup)
                cur_sup = by_id[cur_sup].get("supersedes")
            keep_sup = cur_sup if (cur_sup and cur_sup not in by_id) else None
            if keep_sup is not None:
                pid = m["persona_id"]
                if pid not in visible_cache:
                    visible_cache[pid] = {x["memory_id"] for x in self.visible_memories(pid, target_world)}
                if keep_sup not in visible_cache[pid]:
                    raise ValueError(f"supersedes 指向的记忆在目标世界 {target_world} 不可见或已被取代：{keep_sup}")
            pending.append((m, src, keep_sup))

        committed_memories = []
        for m, src, keep_sup in pending:
            committed_memories.append(
                self.append_memory(
                    persona_id=m["persona_id"],
                    world_id=target_world,
                    kind=m["kind"],
                    occurred_on=occurred_on or m["occurred_on"],
                    content=m["content"],
                    valence=m["valence"],
                    importance=m["importance"],
                    objects=m.get("objects"),
                    source=src,
                    supersedes=keep_sup,
                )
            )

        branch_atts = [a for a in self._read_jsonl(self._attitudes_path) if a["world_id"] == branch_id]
        latest_att: dict[tuple[str, str], dict] = {}
        for a in branch_atts:
            latest_att[(a["persona_id"], a["object"])] = a
        committed_attitudes = []
        for (pid, obj), a in sorted(latest_att.items()):
            cap = shift_caps.get(pid) if shift_caps else None
            committed_attitudes.append(
                self.record_attitude(
                    persona_id=pid,
                    world_id=target_world,
                    obj=obj,
                    object_label=a.get("object_label"),
                    valence=a["valence"],
                    confidence=a["confidence"],
                    occurred_on=occurred_on or a["occurred_on"],
                    basis=a.get("basis"),
                    summary=a.get("summary"),
                    shift_cap=cap,
                )
            )

        branch_ms = [m for m in self._read_jsonl(self._mindshare_path) if m["world_id"] == branch_id]
        latest_ms: dict[tuple[str, str], dict] = {}
        for m in branch_ms:
            latest_ms[(m["persona_id"], m["object"])] = m
        committed_mindshare = []
        for (pid, obj), m in sorted(latest_ms.items()):
            committed_mindshare.append(
                self.record_mindshare(
                    persona_id=pid,
                    world_id=target_world,
                    obj=obj,
                    object_label=m.get("object_label"),
                    stage=m["stage"],
                    familiarity=m["familiarity"],
                    trust=m["trust"],
                    occurred_on=occurred_on or m["occurred_on"],
                    impressions=m.get("impressions"),
                    causes=[{"type": "committed_branch", "branch_id": branch_id, "source_seq": m["seq"]}],
                    step=m.get("step"),
                )
            )

        self.archive_world(branch_id)
        return {"memories": committed_memories, "attitudes": committed_attitudes, "mindshare": committed_mindshare}
