import json

import pytest
import yaml

from mirosim import ROOT
from mirosim.cli import main as cli_main
from mirosim.core.gateway import Gateway, MockBackend
from mirosim.engines.diffusion import _summarize_diffusion, run_diffusion
from mirosim.persona.memory import BASE_WORLD, MemoryStore, object_key_for_pack, render_mindshare_context

EX = ROOT / "examples"


class _ScriptedCausalBackend:
    """确定性可控后端：
    - Step 0（原文曝光）：留下心智印象并愿意转述，但不直接转化（behavior=learn_more / watch）；
    - Step 1（听别人转述）：形成心智/考虑；
    - Step 2（触发事件）：若提示词里带了既有心智/印象则转化（comply），否则观望（wait）。
    """

    model_id = "scripted-causal"
    provider = "mock"

    def complete(self, system: str, user: str, *, seed: int, spec: dict | None = None) -> str:
        is_trigger = "正式落地" in user or "限时优惠" in user
        has_mindshare = ("已经有了一定印象" in user) or ("正在心里掂量" in user) or ("记住的主要印象" in user)
        if is_trigger:
            behavior = "comply" if has_mindshare else "wait"
            fair = 4 if has_mindshare else 2
            stance = "support" if has_mindshare else "conditional"
            takeaway = "之前心里就有底了，现在正式落地就照着办" if has_mindshare else "突然生效，先观望一下"
            would_share = False
            share_what = None
        else:
            behavior = "wait"
            fair = 4
            stance = "conditional"
            takeaway = "新规有过渡期，先记心里看看"
            would_share = True
            share_what = "听说新规要给过渡期了，咱们群里都留意下"

        answers = {}
        for mid, m in spec["measures"].items():
            if mid == "pol_stance":
                answers[mid] = stance
            elif "min" in m:
                answers[mid] = max(m["min"], min(m["max"], fair))
            elif "options" in m:
                answers[mid] = m["options"][0]
            else:
                answers[mid] = "看后续细则"

        payload = {
            "noticed": True,
            "takeaway": takeaway,
            "inner_reaction": "先看看对自己影响大不大",
            "answers": answers,
            "behavior": behavior,
            "reasons": ["前期有印象" if has_mindshare else "初次听说"],
            "share": {
                "would_share": would_share,
                "to_whom": "同行群友" if would_share else None,
                "what": share_what,
            },
            "quote": "这事得结合前面听说的慢慢看。",
        }
        return json.dumps(payload, ensure_ascii=False)


def _small_policy_experiment(tmp_path, *, triggers=None, steps=3):
    exp = yaml.safe_load((EX / "experiment.policy.yaml").read_text(encoding="utf-8"))
    exp["design"]["mode"] = "diffusion"
    exp["design"]["variants"] = ["A"]
    exp["design"]["replicates"] = 1
    exp["design"]["steps"] = steps
    exp["design"]["fanout"] = 2
    exp["design"]["exposure"] = "forced"
    if triggers is not None:
        exp["design"]["triggers"] = triggers
    exp["memory"]["read"] = True
    exp["budget"]["max_calls"] = 200
    p = tmp_path / "exp_diff.yaml"
    p.write_text(yaml.safe_dump(exp, allow_unicode=True), encoding="utf-8")
    return p


def test_mindshare_store_branch_and_date_isolation(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.record_mindshare(
        persona_id="p_0a31f7", world_id=BASE_WORLD, obj="brand:s_tea", object_label="某茶饮品牌",
        stage="aware", familiarity=0.35, trust=0.1, occurred_on="2026-06-01",
        impressions=["刷到过联名广告"], causes=[{"type": "exposure", "step": 0}], step=0,
    )
    store.fork_world("w_campaign_A", parent=BASE_WORLD)
    store.fork_world("w_campaign_B", parent=BASE_WORLD)

    store.record_mindshare(
        persona_id="p_0a31f7", world_id="w_campaign_A", obj="brand:s_tea", object_label="某茶饮品牌",
        stage="consideration", familiarity=0.65, trust=0.45, occurred_on="2026-06-10",
        impressions=["刷到过联名广告", "朋友说原料新鲜"], causes=[{"type": "peer_share", "step": 1}], step=1,
    )
    # 未来日期的心智在回测时不可见
    store.record_mindshare(
        persona_id="p_0a31f7", world_id=BASE_WORLD, obj="brand:s_tea", object_label="某茶饮品牌",
        stage="converted", familiarity=0.9, trust=0.7, occurred_on="2026-12-01",
    )

    ms_a = store.get_mindshare("p_0a31f7", "w_campaign_A", "brand:s_tea", as_of_date="2026-11-01")
    ms_b = store.get_mindshare("p_0a31f7", "w_campaign_B", "brand:s_tea", as_of_date="2026-11-01")
    assert ms_a["stage"] == "consideration"
    assert ms_b["stage"] == "aware"
    assert "朋友说原料新鲜" in render_mindshare_context(ms_a)

    committed = store.commit_branch("w_campaign_A", occurred_on="2026-06-15")
    assert len(committed["mindshare"]) == 1
    assert store.get_mindshare("p_0a31f7", BASE_WORLD, "brand:s_tea", as_of_date="2026-11-01")["stage"] == "consideration"


def test_diffusion_causal_chain_peer_only_and_trigger_conversion(tmp_path):
    """验证：Step 0 种心智 → Step 1 口碑转述（不给原文）→ Step 2 触发事件促成转化，并记录完整因果图。"""
    triggers = [
        {
            "step": 2,
            "trigger_id": "tr_effective",
            "label": "新规正式落地",
            "content": "新规今日正式落地执行，首批补贴通道开放。",
            "exposure": "all",
            "channel": "workplace_notice",
        }
    ]
    exp_path = _small_policy_experiment(tmp_path, triggers=triggers, steps=3)
    mem_dir = tmp_path / "base_mem"
    store = MemoryStore(mem_dir)
    store.append_memory(
        persona_id="p_0a31f7", world_id=BASE_WORLD, kind="experience",
        occurred_on="2026-05-01", content="去年雨季超时被扣过钱。",
        valence=-1, importance=7, objects=["policy:s_delivery_time_limit"],
    )
    seq_before = store.current_seq()

    out = tmp_path / "run_causal"
    gw = Gateway(_ScriptedCausalBackend(), out / "recording.jsonl", max_calls=200)
    summary = run_diffusion(exp_path, EX / "personas", out, gw, memory_dir=mem_dir)

    # 外部 memory_dir 严格保持只读不被污染
    assert store.current_seq() == seq_before

    rows = [json.loads(line) for line in (out / "responses.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    events = [json.loads(line) for line in (out / "causal_graph.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]

    # Step 0 全体直接曝光并进入 consideration（behavior=wait）
    step0 = [r for r in rows if r["step"] == 0]
    assert len(step0) == 3
    assert all(r["source_kind"] == "direct" and r["post_stage"] == "consideration" for r in step0)

    # Step 2 触发事件：前期已建立心智的 3 人全部转化（converted），且因果链指向前序事件
    step2 = [r for r in rows if r["step"] == 2]
    assert len(step2) == 3
    assert all(r["trigger_id"] == "tr_effective" for r in step2)
    assert all(r["prior_stage"] == "consideration" and r["post_stage"] == "converted" for r in step2)
    assert all(len(r["causal_parents"]) >= 1 for r in step2)

    # 汇总中正确输出触发步的 conversion_by_prior_stage
    cell = summary["cells"][0]
    tr_step = cell["steps"][2]
    assert tr_step["trigger_id"] == "tr_effective"
    assert tr_step["conversion_by_prior_stage"]["consideration"]["converted_n"] == 3
    assert tr_step["conversion_by_prior_stage"]["consideration"]["rate"] == 1.0

    # 因果图包含 mindshare_transition 事件
    ms_events = [e for e in events if e["event_type"] == "mindshare_transition"]
    assert len(ms_events) >= 6

    # 检查录制里 Step 1 纯转述者确实没有收到刺激物原文，只收到转述提示
    rec_lines = [json.loads(line) for line in (out / "recording.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    peer_calls = [c for c in rec_lines if "你没有看到原文" in c["request"]["user"]]
    for call in peer_calls:
        assert "【你还听到】" in call["request"]["user"]
        assert "听说新规要给过渡期了" in call["request"]["user"]


def test_diffusion_replay_and_concurrency_byte_identical(tmp_path):
    """回放与并发产物均须与串行首次运行逐字节一致。"""
    exp_path = _small_policy_experiment(tmp_path, steps=2)
    out1 = tmp_path / "serial"
    gw1 = Gateway(MockBackend(), out1 / "recording.jsonl", max_calls=200)
    run_diffusion(exp_path, EX / "personas", out1, gw1, concurrency=1)

    snap_resp = (out1 / "responses.jsonl").read_bytes()
    snap_causal = (out1 / "causal_graph.jsonl").read_bytes()
    snap_sum = (out1 / "diffusion_summary.json").read_bytes()

    # 回放不发调用且产物逐字节一致
    gw_rep = Gateway(MockBackend(), out1 / "recording.jsonl", replay=True, max_calls=200)
    run_diffusion(exp_path, EX / "personas", out1, gw_rep, concurrency=1)
    assert gw_rep.live_calls == 0
    assert (out1 / "responses.jsonl").read_bytes() == snap_resp
    assert (out1 / "causal_graph.jsonl").read_bytes() == snap_causal
    assert (out1 / "diffusion_summary.json").read_bytes() == snap_sum

    # 并发=2 与串行逐字节一致
    out2 = tmp_path / "parallel"
    gw2 = Gateway(MockBackend(), out2 / "recording.jsonl", max_calls=200)
    run_diffusion(exp_path, EX / "personas", out2, gw2, concurrency=2)
    assert (out2 / "responses.jsonl").read_bytes() == snap_resp
    assert (out2 / "causal_graph.jsonl").read_bytes() == snap_causal
    assert (out2 / "diffusion_summary.json").read_bytes() == snap_sum


def test_cli_run_diffusion_and_replay(tmp_path):
    exp_path = _small_policy_experiment(tmp_path, steps=2)
    tr_path = tmp_path / "triggers.yaml"
    tr_path.write_text(
        yaml.safe_dump([{"step": 1, "trigger_id": "tr_1", "content": "限时优惠上线", "exposure": "all"}], allow_unicode=True),
        encoding="utf-8",
    )
    out = tmp_path / "cli_diff"
    rc = cli_main([
        "run-diffusion",
        "--experiment", str(exp_path),
        "--personas", str(EX / "personas"),
        "--out", str(out),
        "--triggers", str(tr_path),
    ])
    assert rc == 0
    assert (out / "diffusion_summary.json").is_file()
    assert (out / "causal_graph.jsonl").is_file()

    rc_replay = cli_main([
        "run-diffusion",
        "--experiment", str(exp_path),
        "--personas", str(EX / "personas"),
        "--out", str(out),
        "--triggers", str(tr_path),
        "--replay",
    ])
    assert rc_replay == 0


def test_diffusion_trigger_conversion_contrasts_seeded_vs_unaware(tmp_path):
    """自然曝光下，Step 0 仅部分人被种下心智；Step 1 触发全员时，已种心智者转化而未触达者保持观望。"""
    exp = yaml.safe_load((EX / "experiment.policy.yaml").read_text(encoding="utf-8"))
    exp["design"]["mode"] = "diffusion"
    exp["design"]["variants"] = ["A"]
    exp["design"]["replicates"] = 1
    exp["design"]["steps"] = 2
    exp["design"]["fanout"] = 1
    exp["design"]["exposure"] = "natural"
    exp["design"]["triggers"] = [
        {"step": 1, "trigger_id": "tr_launch", "content": "新规今日正式落地执行。", "exposure": "all"}
    ]
    exp["budget"]["max_calls"] = 100
    exp_path = tmp_path / "exp_natural.yaml"
    exp_path.write_text(yaml.safe_dump(exp, allow_unicode=True), encoding="utf-8")

    # 预先给其中 1 人种下心智，另 2 人在 Step 0 即使未曝光也形成对照
    mem_dir = tmp_path / "mem"
    store = MemoryStore(mem_dir)
    store.record_mindshare(
        persona_id="p_0a31f7", world_id=BASE_WORLD, obj="policy:s_delivery_time_limit",
        object_label="配送时限新规", stage="mindshare", familiarity=0.5, trust=0.3,
        occurred_on="2026-10-01", impressions=["前期宣传提到过渡期保障"],
    )

    out = tmp_path / "run_contrast"
    gw = Gateway(_ScriptedCausalBackend(), out / "recording.jsonl", max_calls=100)
    summary = run_diffusion(exp_path, EX / "personas", out, gw, memory_dir=mem_dir)
    tr_step = summary["cells"][0]["steps"][1]
    by_prior = tr_step["conversion_by_prior_stage"]
    assert any(st != "unaware" and v["rate"] == 1.0 for st, v in by_prior.items())
    if "unaware" in by_prior:
        assert by_prior["unaware"]["rate"] == 0.0


def test_marketing_pack_diffusion_uses_valid_memory_object_key(tmp_path):
    """marketing 包的记忆对象键映射为 product:*，不触发 memory_item schema 报错。"""
    assert object_key_for_pack("marketing", "s_drink") == "product:s_drink"
    exp = yaml.safe_load((EX / "experiment.marketing.yaml").read_text(encoding="utf-8"))
    exp["design"]["mode"] = "diffusion"
    exp["design"]["variants"] = [exp["design"].get("variants", ["A"])[0]] if exp["design"].get("variants") else ["A"]
    exp["design"]["replicates"] = 1
    exp["design"]["steps"] = 2
    exp["design"]["exposure"] = "forced"
    exp["budget"]["max_calls"] = 100
    exp_path = tmp_path / "exp_mkt.yaml"
    exp_path.write_text(yaml.safe_dump(exp, allow_unicode=True), encoding="utf-8")

    out = tmp_path / "run_mkt"
    gw = Gateway(MockBackend(), out / "recording.jsonl", max_calls=100)
    summary = run_diffusion(exp_path, EX / "personas", out, gw)
    assert summary["steps"] == 2


def test_diffusion_rejects_out_of_range_trigger_and_overlapping_sandbox(tmp_path):
    exp_path = _small_policy_experiment(
        tmp_path,
        triggers=[{"step": 3, "trigger_id": "tr_oob", "content": "越界触发", "exposure": "all"}],
        steps=3,
    )
    gw = Gateway(MockBackend(), tmp_path / "rec1.jsonl", max_calls=50)
    with pytest.raises(ValueError, match="超出有效范围"):
        run_diffusion(exp_path, EX / "personas", tmp_path / "out1", gw)

    exp_ok = _small_policy_experiment(tmp_path, steps=2)
    out2 = tmp_path / "out2"
    gw2 = Gateway(MockBackend(), out2 / "rec2.jsonl", max_calls=50)
    with pytest.raises(ValueError, match="不能与沙盒目录"):
        run_diffusion(exp_ok, EX / "personas", out2, gw2, memory_dir=out2 / "sandbox_memory")


def test_trigger_summary_excludes_peer_only_and_prior_conversions():
    """受限 trigger 不统计仅收到 peer 的人物，也不把触发前已转化者计入新增转化。"""
    rows = [
        # 收到 trigger 且从 mindshare 新转化 -> 计入分母和分子
        {
            "variant_id": "A", "replicate": 1, "step": 1, "persona_id": "p1",
            "source_kind": "trigger", "trigger_id": "tr1", "valid": True,
            "exposure": {"exposed": True}, "prior_stage": "mindshare", "post_stage": "converted",
            "payload": {"noticed": True, "behavior": "comply", "answers": {}},
        },
        # 同一步仅收到 peer 转述，未收到 trigger -> 不应计入 trigger 统计
        {
            "variant_id": "A", "replicate": 1, "step": 1, "persona_id": "p2",
            "source_kind": "peer", "trigger_id": None, "valid": True,
            "exposure": {"exposed": True}, "prior_stage": "unaware", "post_stage": "converted",
            "payload": {"noticed": True, "behavior": "comply", "answers": {}},
        },
        # 触发前已转化，当步未注意 trigger -> 计入分母但不算新增转化
        {
            "variant_id": "A", "replicate": 1, "step": 1, "persona_id": "p3",
            "source_kind": "trigger", "trigger_id": "tr1", "valid": True,
            "exposure": {"exposed": True}, "prior_stage": "converted", "post_stage": "converted",
            "payload": {"noticed": False, "behavior": "none", "answers": {}},
        },
    ]
    summary = _summarize_diffusion(
        rows,
        [],
        variant_ids=["A"],
        replicates=1,
        steps=2,
        total_personas=3,
        primary_measure="pol_fair",
        triggers_by_step={1: {"trigger_id": "tr1"}},
    )
    by_prior = summary["cells"][0]["steps"][1]["conversion_by_prior_stage"]
    assert "unaware" not in by_prior
    assert by_prior["mindshare"] == {"n": 1, "converted_n": 1, "rate": 1.0}
    assert by_prior["converted"] == {"n": 1, "converted_n": 0, "rate": 0.0}
