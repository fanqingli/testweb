"""行业专家参加同场讨论：由 project.yaml 的 experts 指定行业目录和地区，发言时可引用资料并留下出处。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from mirosim import ROOT
from mirosim.engines.panel import load_personas
from mirosim.persona.expertise import load_domain, retrieve
from mirosim.persona.render import load_template
from mirosim.project.workspace import ProjectWorkspace

ROLE = "expert"
_RECENT = 6  # 只按最近几条公开发言判断眼下在争什么


def directory(ws: ProjectWorkspace) -> Path | None:
    config = ws.config.get("experts")
    if not config:
        return None
    path = Path(str(config["dir"]))
    return path if path.is_absolute() or path.is_dir() else ROOT / path


def load_experts(ws: ProjectWorkspace) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """返回专家档案与各自的固定模型；没有配置专家时都为空。"""
    root = directory(ws)
    if root is None:
        return {}, {}
    people = {p["persona_id"]: p for p in load_personas(root / "personas")}
    document = json.loads((root / "personas" / "model_assignment.json").read_text(encoding="utf-8"))
    return people, {pid: document["assignments"][pid] for pid in people}


def materials_for(ws: ProjectWorkspace, pid: str, proposal: str, visible: list[dict[str, Any]]) -> list[dict] | None:
    """这位专家此刻能查到的资料；不是专家时返回 None。"""
    root = directory(ws)
    if root is None:
        return None
    domain = load_domain(root)
    if pid not in domain["readers"]:
        return None
    speeches = [str((e.get("public_payload") or {}).get("speech") or "") for e in visible if e["event_type"] == "speech"]
    return retrieve(domain, pid, {
        "jurisdiction": ws.config["experts"]["jurisdiction"], "as_of": str(ws.config.get("as_of_date", "2026-12-01")),
        "focus": "\n".join(speeches[-_RECENT:]), "ad": proposal, "facts": f"{ws.config.get('background') or ''}\n{ws.material_for(ROLE)}".strip()})


def ask(materials: list[dict] | None) -> str:
    if materials is None:
        return ""
    return load_template(ROOT, "session_expert_materials").render(materials=materials)


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text)


def _by_title(materials: list[dict]) -> dict[str, str]:
    """出处写成标题、标题加日期，或前面带着编号时，对回资料编号；同名资料须带日期或编号。"""
    forms: dict[str, set[str]] = {}
    for m in materials:
        for text in (m["title"], m["title"] + m["date"], m["id"] + m["title"], m["id"] + m["title"] + m["date"]):
            forms.setdefault(_key(text), set()).add(m["id"])
    return {key: ids.pop() for key, ids in forms.items() if len(ids) == 1}


def answer(materials: list[dict] | None, reply: dict | None, speech: str, *, by_title: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    """分别写入 public_payload 和 private_payload 的字段；对不上的出处只留在私下记录，不展示给在场的人。by_title=False 只用于回放旧录制。"""
    if materials is None:
        return {}, {}
    raw = (reply or {}).get("citations")
    given = {m["id"]: m for m in materials}
    titles = _by_title(materials) if by_title else {}
    names = [str(c).strip("[] ") for c in raw] if isinstance(raw, list) and speech else []
    cited = list(dict.fromkeys(c if c in given else titles.get(_key(c), c) for c in names))
    return (
        {"citations": [{k: given[c][k] for k in ("id", "title", "date", "url")} for c in cited if c in given]},
        {"material_ids": list(given), "unknown_citations": [c for c in cited if c not in given]},
    )


def source_note(citations: list[dict[str, Any]] | None) -> str:
    return "（出处：" + "；".join(f"{c['title']}，{c['date']}" for c in citations) + "）" if citations else ""
