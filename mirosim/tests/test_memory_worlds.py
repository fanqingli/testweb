import json

import pytest

from mirosim import ROOT
from mirosim.core.gateway import Gateway, MockBackend
from mirosim.core.manifest import ManifestMismatch
from mirosim.engines.panel import run_panel
from mirosim.persona.memory import BASE_WORLD, MemoryStore, render_prior_attitude

EX = ROOT / "examples"


def test_branch_isolation_and_fork_seq_visibility(tmp_path):
    """docs/07 验收 1：同一人物在分支 A 写入记忆后，在分支 B 与基准世界中均检索不到。"""
    store = MemoryStore(tmp_path / "mem")
    base_m = store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-06-01", content="去年雨季配送超时被扣过三次钱。",
        valence=-1, importance=8, objects=["policy:s_delivery_time_limit"],
    )
    store.fork_world("w_branch_A", parent=BASE_WORLD)
    store.fork_world("w_branch_B", parent=BASE_WORLD)

    # 分叉之后再写进基准世界的记忆，旧分支看不到
    after_fork = store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="world_event",
        occurred_on="2026-07-01", content="分叉后基准世界发生的新事。",
        valence=0, importance=6, objects=["policy:s_delivery_time_limit"],
    )
    a_mem = store.append_memory(
        persona_id="p_0a31f7", world_id="w_branch_A", kind="world_event",
        occurred_on="2026-08-01", content="分支 A 的方案落地后罚款减少。",
        valence=1, importance=8, objects=["policy:s_delivery_time_limit"],
    )

    vis_a = [m["memory_id"] for m in store.visible_memories("p_0a31f7", "w_branch_A")]
    vis_b = [m["memory_id"] for m in store.visible_memories("p_0a31f7", "w_branch_B")]
    vis_base = [m["memory_id"] for m in store.visible_memories("p_0a31f7", BASE_WORLD)]

    assert vis_a == [base_m["memory_id"], a_mem["memory_id"]]
    assert vis_b == [base_m["memory_id"]]
    assert vis_base == [base_m["memory_id"], after_fork["memory_id"]]


def test_backtest_date_isolation_and_supersedes(tmp_path):
    """docs/07 验收 3：as_of_date 早于记忆日期时不可见；supersedes 取代旧条目。"""
    store = MemoryStore(tmp_path / "mem")
    old = store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-05-01", content="听说平台要取消暴雨补贴。",
        valence=-2, importance=7, objects=["policy:s_delivery_time_limit"],
    )
    store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="world_event",
        occurred_on="2026-12-01", content="年底新规正式落地，暴雨不罚了。",
        valence=1, importance=9, objects=["policy:s_delivery_time_limit"],
    )
    # 回测日期 2026-11-22 看不到 2026-12-01 的记忆
    retrieved = store.retrieve(
        "p_0a31f7", BASE_WORLD, as_of_date="2026-11-22",
        query_objects=["policy:s_delivery_time_limit"],
    )
    assert [m["memory_id"] for m in retrieved] == [old["memory_id"]]

    # 更正旧记忆：可见集只保留新条目
    fixed = store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-05-05", content="核实后只是调整了暴雨补贴的起算标准，并没有取消。",
        valence=0, importance=7, objects=["policy:s_delivery_time_limit"],
        supersedes=old["memory_id"],
    )
    vis = store.visible_memories("p_0a31f7", BASE_WORLD, as_of_date="2026-11-22")
    assert [m["memory_id"] for m in vis] == [fixed["memory_id"]]


def test_commit_branch_and_attitude_shift_cap(tmp_path):
    """docs/07 验收 2：显式提交分支进基准世界后可见、原分支封存，且态度变动受 cap 限制。"""
    store = MemoryStore(tmp_path / "mem")
    store.record_attitude(
        persona_id="p_0a31f7", world_id=BASE_WORLD, obj="policy:s_delivery_time_limit",
        object_label="配送时限新规", valence=-1.0, confidence=0.8, occurred_on="2026-06-01",
    )
    store.fork_world("w_exp_B", parent=BASE_WORLD)
    store.append_memory(
        persona_id="p_0a31f7", world_id="w_exp_B", kind="world_event",
        occurred_on="2026-10-01", content="六个月过渡期方案真的开始公示测算办法了。",
        valence=1, importance=8, objects=["policy:s_delivery_time_limit"],
    )
    store.record_attitude(
        persona_id="p_0a31f7", world_id="w_exp_B", obj="policy:s_delivery_time_limit",
        object_label="配送时限新规", valence=2.0, confidence=0.8, occurred_on="2026-10-01",
        summary="看到公示办法后松了口气",
    )

    committed = store.commit_branch("w_exp_B", occurred_on="2026-10-15", run_id="run_b", shift_caps={"p_0a31f7": 0.6})
    assert len(committed["memories"]) == 1
    assert committed["memories"][0]["source"]["type"] == "committed_run"
    assert committed["attitudes"][0]["clipped"] is True
    assert committed["attitudes"][0]["valence"] == -0.4  # -1.0 + 0.6

    # 提交后分支已封存，不能再写入或重复提交
    with pytest.raises(ValueError, match="已封存"):
        store.append_memory(
            persona_id="p_0a31f7", world_id="w_exp_B", kind="experience",
            occurred_on="2026-10-20", content="不应写入", valence=0, importance=5,
        )
    with pytest.raises(ValueError, match="已封存"):
        store.commit_branch("w_exp_B")

    att = store.get_attitude("p_0a31f7", BASE_WORLD, "policy:s_delivery_time_limit", as_of_date="2026-11-22")
    rendered = render_prior_attitude(att)
    assert rendered["object_label"] == "配送时限新规" and "看到公示办法后松了口气" in rendered["text"]


def test_panel_injects_retrieved_memories_and_prior_attitude_and_locks_snapshot(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-09-01", content="九月暴雨天申诉超时罚款还是没通过。",
        valence=-2, importance=9, objects=["policy:s_delivery_time_limit"],
    )
    store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="world_event",
        occurred_on="2027-01-05", content="未来发生的事件不应被 2026-11-22 的实验看到。",
        valence=1, importance=10, objects=["policy:s_delivery_time_limit"],
    )
    store.record_attitude(
        persona_id="p_0a31f7", world_id=BASE_WORLD, obj="policy:s_delivery_time_limit",
        object_label="配送时限规定", valence=-1.0, confidence=0.85, occurred_on="2026-09-02",
        summary="总觉得最后还是骑手背锅",
    )

    out = tmp_path / "run"
    run_panel(
        EX / "experiment.policy.yaml", EX / "personas", out,
        Gateway(MockBackend(), out / "recording.jsonl"), memory_dir=tmp_path / "mem",
    )
    calls = [json.loads(line) for line in (out / "recording.jsonl").read_text(encoding="utf-8").splitlines()]
    rider_users = [c["request"]["user"] for c in calls if "你现在是陈守义" in c["request"]["system"]]
    assert rider_users
    assert all("九月暴雨天申诉超时罚款还是没通过" in u for u in rider_users)
    assert all("未来发生的事件" not in u for u in rider_users)
    assert all("【你原本对「配送时限规定」的看法】" in u and "总觉得最后还是骑手背锅" in u for u in rider_users)

    # 基准世界之后新增记忆，原目录回放仍沿用原 memory_fork_seq，可逐字节复现
    store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-10-01", content="十月站点又加了一条考核扣分。",
        valence=-1, importance=8, objects=["policy:s_delivery_time_limit"],
    )
    run_panel(
        EX / "experiment.policy.yaml", EX / "personas", out,
        Gateway(MockBackend(), out / "recording.jsonl", replay=True), memory_dir=tmp_path / "mem",
    )

    # 若记忆日期被篡改（即使 memory_id 相同），输入锁必须拒绝复用同一输出目录
    mem_file = tmp_path / "mem" / "memories.jsonl"
    mem_file.write_text(mem_file.read_text(encoding="utf-8").replace("2026-09-01", "2026-09-03"), encoding="utf-8")
    with pytest.raises(ManifestMismatch):
        run_panel(
            EX / "experiment.policy.yaml", EX / "personas", out,
            Gateway(MockBackend(), out / "recording.jsonl", replay=True), memory_dir=tmp_path / "mem",
        )


def test_commit_branch_chains_supersedes_and_avoids_partial_writes(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    orig = store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-05-01", content="旧说法一。",
        valence=-1, importance=6, objects=["policy:s_delivery_time_limit"],
    )
    store.fork_world("w_chain", parent=BASE_WORLD)
    step1 = store.append_memory(
        persona_id="p_0a31f7", world_id="w_chain", kind="experience",
        occurred_on="2026-06-01", content="分支第一次更正。",
        valence=0, importance=6, objects=["policy:s_delivery_time_limit"], supersedes=orig["memory_id"],
    )
    store.append_memory(
        persona_id="p_0a31f7", world_id="w_chain", kind="experience",
        occurred_on="2026-06-02", content="分支第二次更正。",
        valence=1, importance=7, objects=["policy:s_delivery_time_limit"], supersedes=step1["memory_id"],
    )
    store.commit_branch("w_chain")
    vis = store.visible_memories("p_0a31f7", BASE_WORLD)
    assert [m["content"] for m in vis] == ["分支第二次更正。"]

    # 若目标世界已先取代了某条记忆，分支再提交同一更正必须整批失败且不留部分写入
    base2 = store.append_memory(
        persona_id="p_7c20de", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-07-01", content="待冲突条目。",
        valence=0, importance=5, objects=["policy:s_delivery_time_limit"],
    )
    store.fork_world("w_conflict", parent=BASE_WORLD)
    # 基准世界先更正了 base2
    store.append_memory(
        persona_id="p_7c20de", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-07-02", content="基准世界已先更正。",
        valence=1, importance=5, objects=["policy:s_delivery_time_limit"], supersedes=base2["memory_id"],
    )
    # 分支先写一条普通记忆，再写一条冲突更正
    store.append_memory(
        persona_id="p_7c20de", world_id="w_conflict", kind="experience",
        occurred_on="2026-07-03", content="不该被部分提交的条目。",
        valence=0, importance=5, objects=["policy:s_delivery_time_limit"],
    )
    store.append_memory(
        persona_id="p_7c20de", world_id="w_conflict", kind="experience",
        occurred_on="2026-07-04", content="冲突更正。",
        valence=-1, importance=5, objects=["policy:s_delivery_time_limit"], supersedes=base2["memory_id"],
    )
    before = store.visible_memories("p_7c20de", BASE_WORLD)
    with pytest.raises(ValueError, match="不可见或已被取代"):
        store.commit_branch("w_conflict")
    assert store.visible_memories("p_7c20de", BASE_WORLD) == before
