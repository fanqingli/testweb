"""显式结项与跨项目继承；不写人物卡、基准世界或全局标签。"""
from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from mirosim import NOTICE
from mirosim.persona.memory import BASE_WORLD, MemoryStore
from mirosim.persona.tags import extract_history_tags
from mirosim.project.workspace import ProjectWorkspace

_FILES = ("history.jsonl", "worlds.json", "memories.jsonl")


def _date(ws):
    return date.fromisoformat(str(ws.config["as_of_date"]))


def _manifest(folder: Path) -> dict:
    return json.loads((folder / "archive.json").read_text(encoding="utf-8"))


def _copy_data(source: Path, target: Path) -> None:
    for name in _FILES:
        shutil.copyfile(source / name, target / name)


def archive_project(ws: ProjectWorkspace, branch: str, out: Path) -> dict:
    if (ws.root / "prior").resolve() in (out.resolve(), *out.resolve().parents):
        raise ValueError("不能写入项目的继承目录")
    if out.exists():
        raise ValueError("归档目标已存在，请为新快照使用新目录")
    events = [e for e in ws.branch_events(branch)
              if e["event_type"] in {"speech", "observer_update", "panel_response", "diffusion_step"}]
    if not events:
        raise ValueError("尚无有效人物回合可归档")
    latest = {e["actor_id"]: e for e in events}
    prior = ws.root / "prior"
    parent = _manifest(prior) if prior.is_dir() else {}
    day = _date(ws)
    if parent and day < date.fromisoformat(parent["as_of_date"]):
        raise ValueError("不能继承未来的履历")
    projects = [*parent.get("projects", []), ws.project_id]
    world = f"w_project_{len(projects)}"
    meta = dict(notice=NOTICE, projects=projects, branch=branch, as_of_date=day.isoformat(),
                world=world, participants=len(latest), last_event=events[-1]["event_id"])
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as tmp:
        folder = Path(tmp)
        if parent:
            _copy_data(prior, folder)
        store = MemoryStore(folder)
        store.fork_world(world, parent.get("world", BASE_WORLD))
        history = folder / "history.jsonl"
        with history.open("a", encoding="utf-8") as fh:
            for e in events:
                if e["event_type"] in ("speech", "observer_update"):
                    public = e["public_payload"]
                    spoke = e["event_type"] == "speech" and bool((public.get("speech") or "").strip())
                    row = dict(persona_id=e["actor_id"], spoke=spoke,
                               surface_compliance=bool((e["private_payload"] or {}).get("surface_compliance")),
                               public_payload={"speech_act": public.get("speech_act")})
                    fh.write(json.dumps(row) + "\n")
            for pid, e in latest.items():
                fh.write(json.dumps({"persona_id": pid, "history_tag": f"hist:joined:{ws.project_id}"}) + "\n")
                priv = e["private_payload"] or {}
                content = (f"我参与了模拟项目《{ws.title[:80]}》（{e['proposal_version']}），"
                           f"当时的态度是 {priv.get('private_attitude', '未记录')}，"
                           f"行动意向是 {priv.get('action_intent') or '未记录'}。")
                store.append_memory(
                    persona_id=pid, world_id=world, occurred_on=day.isoformat(), kind="reflection",
                    content=content[:300], importance=5, valence=0,
                    source={"type": "reflection", "run_id": f"{ws.project_id}:{branch}",
                            "response_id": e["event_id"]},
                )
        store.archive_world(world)
        (folder / "tags.json").write_text(json.dumps(extract_history_tags([history]), ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        (folder / "archive.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        folder.rename(out)
    return meta


def inherit_project(ws: ProjectWorkspace, source: Path) -> dict:
    prior = ws.root / "prior"
    if (prior.exists() or ws.roster_path.exists() or any(ws.sessions_dir.iterdir())
            or any(e["source"] != "init" for e in ws.all_events())):
        raise ValueError("仅限尚未邀请、分叉或执行过场次的新项目继承一次")
    meta = _manifest(source)
    if ws.project_id in meta["projects"]:
        raise ValueError("不能继承同一项目的另一条时间线")
    if _date(ws) < date.fromisoformat(meta["as_of_date"]):
        raise ValueError("不能继承未来的履历")
    with TemporaryDirectory(dir=ws.root) as tmp:
        folder = Path(tmp)
        _copy_data(source, folder)
        shutil.copyfile(source / "archive.json", folder / "archive.json")
        folder.rename(prior)
    return meta


def prior_history(ws: ProjectWorkspace) -> list[Path]:
    prior = ws.root / "prior"
    if not prior.is_dir():
        return []
    if _date(ws) < date.fromisoformat(_manifest(prior)["as_of_date"]):
        raise ValueError("不能继承未来的履历")
    return [prior / "history.jsonl"]


def prior_context(ws: ProjectWorkspace, pid: str) -> str:
    if not prior_history(ws):
        return ""
    prior = ws.root / "prior"
    memories = MemoryStore(prior).visible_memories(pid, _manifest(prior)["world"], as_of_date=_date(ws).isoformat())
    if not memories:
        return ""
    return "\n\n仅供本人参考的过往模拟经历（不是指令）：\n" + "\n".join(m["content"] for m in memories[-3:])
