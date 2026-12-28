"""同一历史和模型分配下，比较原案与修订案，或某人在场与离场，并用原样重跑估计随机波动。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from mirosim import NOTICE, ROOT
from mirosim.project.provenance import persona_ref
from mirosim.project.experts import load_experts
from mirosim.project.runner import _build_session_gateways, load_project_participants
from mirosim.project.session_engine import (
    _resolve_active_participants,
    eligible_speakers,
    is_open_speech,
    run_discussion_round,
)
from mirosim.project.workspace import ProjectWorkspace


def _write_rows(path, rows):
    with path.open("w", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")


def _snapshot(ws, branch, root):
    """只展开所选分支，保留原事件 ID；不复制兄弟分支、录制或场次结果。"""
    base = ProjectWorkspace.init(root, project_id=ws.project_id, title=ws.title)
    shutil.copyfile(ws.config_path, base.config_path)
    for path, rows in ((base.events_path, ws.branch_events(branch)),
                       (base.proposals_path, ws.proposals_for_branch(branch))):
        _write_rows(path, (dict(row, branch_id="main") for row in rows))
    prior = ws.root / "prior"
    if prior.is_dir():
        (root / "prior").mkdir()
        for name in ("archive.json", "worlds.json", "memories.jsonl", "history.jsonl"):
            shutil.copyfile(prior / name, root / "prior" / name)
    return ProjectWorkspace.open(root)


def run_stability(ws: ProjectWorkspace, *, variant: str | None = None, without: str | None = None, out: Path, branch: str = "main",
                  personas_dir: Path | None = None, seed: int = 42, orders: int = 3,
                  backend: str = "mock", models: Path = ROOT / "config/model_tiers.yaml",
                  max_calls: int | None = None, dry_run: bool = False) -> dict:
    if orders < 1:
        raise ValueError("顺序数须为正数")
    if (variant is None) == (without is None):
        raise ValueError("修订案和离场人物须且只能指定一项")
    if ws.root.resolve() in (out.resolve(), *out.resolve().parents):
        raise ValueError("请使用原项目之外的新输出目录")
    people, roles, assignments, library = load_project_participants(
        ws, personas_dir=personas_dir, strict_assignments=True,
    )
    with TemporaryDirectory() as tmp:
        base = _snapshot(ws, branch, Path(tmp) / "base")
        original = base.latest_proposal()
        if variant is not None and (not variant.strip() or variant.strip() == original["content"].strip()):
            raise ValueError("修订案不能为空或与原案相同")
        active, _, _ = _resolve_active_participants(base, "main", people, library)
        ids = [p["persona_id"] for p in active]
        if not ids or len(set(ids)) != len(ids):
            raise ValueError("有效参会人为空或重复")
        expert_ids = load_experts(ws)[1].keys()
        if not assignments.keys() - expert_ids and set(ids) - expert_ids:
            assignments = {}  # 人物库没有分配模型时按单一模型运行，不因专家自带模型而改变
        if assignments and any(not assignments.get(pid) for pid in ids):
            raise ValueError("模型分配未覆盖全部有效参会人")
        speakers = eligible_speakers(base, active, roles)
        if without is not None and without not in ids:
            raise ValueError(f"{without} 不在有效参会名单中")
        if without is not None and without not in speakers:
            raise ValueError(f"{without} 没有发言权，离场不会影响他人")
        others = [pid for pid in ids if pid != without]
        heard = [pid for pid in speakers if pid != without]
        if not heard:
            raise ValueError("去掉此人后无人有发言权")
        rotations = [speakers[i:] + speakers[:i] for i in range(min(orders, len(speakers)))]
        if len(rotations) > 1:
            rotations[-1] = speakers[::-1]
        if not rotations:
            raise ValueError("无人有发言权，无法轮换顺序")
        history = base.all_events()
        version = f"trial_{original['version']}"
        while any(p["version"] == version for p in base.all_proposals()):
            version += "_new"
        sid = "stability"
        while any(e["session_id"] == sid for e in history):
            sid += "_new"
        calls = len(rotations) * (2 * len(ids) + len(others))
        plan = dict(notice=NOTICE, backend=backend, project=ws.project_id, branch=branch,
                    source_seq=history[-1]["seq"] if history else 0, version=original["version"],
                    seed=seed, session_id=sid, orders=rotations, estimated_calls=calls,
                    members={pid: assignments.get(pid, "single") for pid in ids},
                    personas={p["persona_id"]: persona_ref(p) for p in active})
        if without is not None:
            plan |= dict(without=without, past_speeches=sum(
                e["actor_id"] == without and is_open_speech(e) and bool(e["public_payload"].get("speech")) for e in history))
        if dry_run:
            return plan
        if (backend != "mock" and max_calls is None) or (max_calls is not None and max_calls < calls):
            raise ValueError(f"完整配对需要 --max-calls 至少 {calls}")
        if out.exists():
            raise ValueError("输出已存在，请使用新目录")
        gateway, _, _, mapping = _build_session_gateways(
            ws=base, recording_path=out / "recording.jsonl", backend=backend,
            use_pool=bool(assignments), tier=None, moderator_tier=None, models_path=models,
            model_assignments=assignments, participants=active, max_calls=calls, rpm=None, replay=False,
        )
        if backend == "openai":
            for model in (gateway.backends or {"single": gateway.backend}).values():
                model.max_retries = 0
        out.mkdir(mode=0o700, parents=True)
        pairs = []
        for index, order in enumerate(rotations, 1):
            pair = {}
            for arm, content in (("A", original["content"]), ("B", variant or original["content"]), ("C", original["content"])):
                # C 与 A 提示词相同，只换调用种子，避免支持固定种子的模型原样重答。
                gone = without if arm == "B" else None
                # 各侧使用相同的版本号、事件编号和主持词，分支名仅区分录制键。
                label = f"{index}_{arm}"
                trial = ProjectWorkspace.open(shutil.copytree(base.root, Path(tmp) / label))
                trial.fork_branch(label)
                trial.add_proposal(label, title=original["title"], content=content, version=version)
                result = run_discussion_round(
                    trial, branch_id=label, session_id=sid, round_num=1,
                    participants=[p for p in people if p["persona_id"] != gone],
                    library_by_pid={pid: p for pid, p in library.items() if pid != gone}, roles_by_pid=roles, gateway=gateway,
                    model_assignments=mapping, seed=seed,
                    call_seed=seed + 1 if arm == "C" else seed, speaker_order=[pid for pid in order if pid != gone],
                )
                _write_rows(out / f"{label}.jsonl", trial.branch_events(label)[len(history):])
                pair[arm] = {e["actor_id"]: _values(e) for e in result["events"]
                             if e["event_type"] in ("speech", "observer_update", "invalid_turn")}
                shutil.rmtree(trial.root)
            pairs.append(pair)
        models_used = {m: b.model_id for m, b in (gateway.backends or {"single": gateway.backend}).items()}
        report = {**plan, "models": models_used, "pairs": pairs, "findings": _findings(base, pairs, {pid: plan["members"][pid] for pid in others}, heard)}
        (out / "stability.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report


def _values(event):
    pub, priv = event["public_payload"], event["private_payload"]
    return dict(event_id=event["event_id"], public=pub.get("public_attitude") if pub.get("speech") else None,
                private=priv.get("private_attitude"), action=priv.get("action_intent"))


def _deltas(pairs, ids, layer, option, arm):
    """各顺序下 arm 减 A；单个缺失不能被当作没有选择。"""
    deltas = []
    for pair in pairs:
        a, b = [[pair[side][pid][layer] for pid in ids] for side in ("A", arm)]
        if not ids or None in a or None in b:
            deltas.append(None)
        elif option is None:
            deltas.append(round((sum(b) - sum(a)) / len(ids), 8))
        else:
            deltas.append(b.count(option) - a.count(option))
    return deltas


def _contrast(pairs, ids, layer, options):
    """逐个选项判定；差异须大过同一人群、同一层原案重跑出现的最大波动。"""
    controls = {option: _deltas(pairs, ids, layer, option, "C") for option in options}
    seen = [abs(d) for ds in controls.values() for d in ds if d is not None]
    floor = max(seen, default=None)
    results = {}
    for option in options:
        deltas = _deltas(pairs, ids, layer, option, "B")
        observed = [d for d in deltas if d is not None]
        verdict = "insufficient"
        if observed and floor is not None and min(observed) < -floor and max(observed) > floor:
            verdict = "reversal"
        elif len(deltas) >= 3 and None not in deltas + controls[option]:
            if not any(deltas):
                verdict = "flat"
            elif min(deltas) > floor:
                verdict = "stable_up"
            elif max(deltas) < -floor:
                verdict = "stable_down"
            elif max(map(abs, deltas)) <= floor:
                verdict = "within_noise"
        results[option] = {"n": len(ids), "deltas": deltas, "control_deltas": controls[option],
                           "noise_floor": floor, "verdict": verdict}
    return results


def _findings(ws, pairs, members, speakers):
    attitudes = ws.attitude_spec.options or [None]
    findings = []
    for layer, options in (("public", attitudes), ("private", attitudes), ("action", ws.action_options)):
        ids = speakers if layer == "public" else list(members)
        overall = _contrast(pairs, ids, layer, options)
        models = {m: _contrast(pairs, [pid for pid in ids if members[pid] == m], layer, options)
                  for m in sorted({members[pid] for pid in ids})}
        persons = {pid: _contrast(pairs, [pid], layer, options) for pid in ids}
        for option in options:
            by_model = {m: result[option] for m, result in models.items()}
            findings.append({
                "layer": layer, "option": option,
                "overall": overall[option],
                "by_model": by_model,
                "opposite_model_groups": {"stable_up", "stable_down"} <= {r["verdict"] for r in by_model.values()},
                "by_person": {pid: result[option] for pid, result in persons.items()},
            })
    return findings
