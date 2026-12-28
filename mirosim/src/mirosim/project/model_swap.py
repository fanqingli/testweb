"""同一批人物换不同模型重复回答同一方案，区分人物差异、模型差异和随机波动。"""
from __future__ import annotations

import json
import random
import shutil
from collections import Counter
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from mirosim import NOTICE, ROOT
from mirosim.core.manifest import sha_file
from mirosim.project.bridge_sessions import run_panel_session
from mirosim.project.provenance import persona_ref
from mirosim.project.runner import _build_session_gateways, load_project_participants
from mirosim.project.session_engine import _resolve_active_participants
from mirosim.project.stability import _snapshot, _write_rows
from mirosim.project.workspace import ProjectWorkspace

ALPHA = 0.05
SHUFFLES = 2000


def run_model_swap(ws: ProjectWorkspace, *, out: Path, branch: str = "main", personas_dir: Path | None = None,
                   participant_ids: list[str] | None = None, members: list[str] | None = None, repeats: int = 2,
                   seed: int = 42, backend: str = "mock", models: Path = ROOT / "config/model_tiers.yaml",
                   max_calls: int | None = None, dry_run: bool = False) -> dict:
    if repeats < 2:
        raise ValueError("每个模型至少重复 2 次，否则分不清模型差异和随机波动")
    if ws.root.resolve() in (out.resolve(), *out.resolve().parents):
        raise ValueError("请使用原项目之外的输出目录")
    people, roles, assignments, library = load_project_participants(ws, personas_dir=personas_dir)
    with TemporaryDirectory() as tmp:
        base = _snapshot(ws, branch, Path(tmp) / "base")
        active, _, _ = _resolve_active_participants(base, "main", people, library)
        if participant_ids:
            absent = set(participant_ids) - {p["persona_id"] for p in active}
            if absent:
                raise ValueError(f"不在当前有效名单中：{', '.join(sorted(absent))}")
            active = [p for p in active if p["persona_id"] in participant_ids]
        ids = [p["persona_id"] for p in active]
        if len(ids) < 2:
            raise ValueError("至少需要 2 名人物，才能比较人物差异")
        members = list(dict.fromkeys(members or sorted({assignments[pid] for pid in ids if pid in assignments})))
        if len(members) < 2:
            raise ValueError("至少需要 2 个模型，请用 --members 指定")
        pool = {item["member"] for item in yaml.safe_load(models.read_text(encoding="utf-8")).get("persona_pool", [])}
        if set(members) - pool:
            raise ValueError(f"模型池中没有：{', '.join(sorted(set(members) - pool))}")

        history = base.all_events()
        # 旧回答和继承记忆由原模型生成，带入会把各模型锚定到同一选择；只保留干预和方案修订（分叉按事件序号取方案）。
        _write_rows(base.events_path, [e for e in history if e["event_type"] in ("intervention", "proposal_revision")])
        shutil.rmtree(base.root / "prior", ignore_errors=True)
        session_id = "model_swap"
        while any(e["session_id"] == session_id for e in history):
            session_id += "_"
        calls = len(ids) * len(members) * repeats
        plan = dict(notice=NOTICE, backend=backend, project=ws.project_id, branch=branch,
                    source_seq=history[-1]["seq"] if history else 0, version=base.latest_proposal()["version"],
                    config_hash=sha_file(ws.config_path), seed=seed, repeats=repeats, members=members, estimated_calls=calls,
                    personas={p["persona_id"]: persona_ref(p) for p in active})
        if dry_run:
            return plan
        if (backend != "mock" and max_calls is None) or (max_calls is not None and max_calls < calls):
            raise ValueError(f"完整实验需要 --max-calls 至少 {calls}")
        plan_path, report_path = out / "plan.json", out / "model_swap.json"
        gateway, _, _, _ = _build_session_gateways(
            ws=base, recording_path=out / "recording.jsonl", backend=backend, use_pool=True, tier=None,
            moderator_tier=None, models_path=models, model_assignments={m: m for m in members},
            participants=[{"persona_id": m} for m in members], max_calls=calls, rpm=None, replay=False,
        )
        plan["models"] = {m: b.model_id for m, b in gateway.backends.items()}
        plan["model_params"] = gateway.params_by
        if out.exists() and (report_path.exists() or not plan_path.is_file()
                             or json.loads(plan_path.read_text(encoding="utf-8")) != plan):
            raise ValueError("输出目录已完成或与本次设置不同，请使用新目录")
        if backend == "openai":
            for model in gateway.backends.values():
                model.max_retries = 0
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

        answers = {m: {pid: [] for pid in ids} for m in members}
        for repeat in range(repeats):
            for member in members:
                label = f"{repeat + 1}_{member}"
                trial = ProjectWorkspace.open(shutil.copytree(base.root, Path(tmp) / label))
                trial.fork_branch(label)  # 分支名仅区分录制键，不进提示词
                run_panel_session(trial, branch_id=label, session_id=session_id, participants=active,
                                  gateway=gateway, roles_by_pid=roles,
                                  model_assignments=dict.fromkeys(ids, member), seed=seed + repeat)
                events = [e for e in trial.branch_events(label) if e["session_id"] == session_id]
                _write_rows(out / f"{label}.jsonl", events)
                for e in events:
                    priv = e["private_payload"]
                    answers[member][e["actor_id"]].append({
                        "event_id": e["event_id"], "private": priv.get("private_attitude"),
                        "action": priv.get("action_intent"),
                    })
                shutil.rmtree(trial.root)
        report = {**plan, "answers": answers,
                  "findings": {layer: compare({m: {pid: [a[layer] for a in rows] for pid, rows in by_pid.items()}
                                               for m, by_pid in answers.items()}, seed=seed)
                               for layer in ("private", "action")}}
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report


def _distance(a, b) -> float:
    """选项不同记 1，相同记 0；数值取差的绝对值。"""
    return float(a != b) if isinstance(a, str) else abs(a - b)


def _mean_distance(cells, same) -> float | None:
    pairs = [_distance(x[2], y[2]) for x, y in combinations(cells, 2) if same(x, y)]
    return sum(pairs) / len(pairs) if pairs else None


def _effect(cells, group: int, rng) -> dict:
    """换掉 group（0 模型、1 人物）后的差异减去原样重答的差异；在另一维度内打乱标签作置换检验。"""
    keep = 1 - group

    def excess(rows):
        noise = _mean_distance(rows, lambda x, y: x[:2] == y[:2])
        across = _mean_distance(rows, lambda x, y: x[keep] == y[keep] and x[group] != y[group])
        return across, None if noise is None or across is None else across - noise

    across, observed = excess(cells)
    if observed is None:
        return {"distance": across, "excess": None, "p": None, "verdict": "insufficient"}
    blocks: dict = {}
    for i, cell in enumerate(cells):
        blocks.setdefault(cell[keep], []).append(i)
    hits = 0
    for _ in range(SHUFFLES):
        shuffled = list(cells)
        for index in blocks.values():
            values = [cells[i][2] for i in index]
            rng.shuffle(values)
            for i, value in zip(index, values):
                shuffled[i] = (*cells[i][:2], value)
        hits += excess(shuffled)[1] >= observed - 1e-9
    p = (hits + 1) / (SHUFFLES + 1)
    return {"distance": round(across, 4), "excess": round(observed, 4), "p": round(p, 4),
            "verdict": "detected" if p <= ALPHA else "not_detected"}


def compare(answers: dict[str, dict[str, list]], *, seed: int = 42) -> dict:
    """answers[模型][人物] 为各次回答；缺失不补，只比较实际回答。"""
    cells = [(m, pid, value) for m, by_pid in answers.items() for pid, values in by_pid.items()
             for value in values if value is not None]
    noise = _mean_distance(cells, lambda x, y: x[:2] == y[:2])
    rng = random.Random(seed)
    return {
        "noise": None if noise is None else round(noise, 4),
        "model": _effect(cells, 0, rng),
        "person": _effect(cells, 1, rng),
        "by_model": {m: dict(Counter(str(v) for mm, _, v in cells if mm == m)) for m in answers},
        "missing": {m: sum(v is None for values in by_pid.values() for v in values) for m, by_pid in answers.items()},
    }
