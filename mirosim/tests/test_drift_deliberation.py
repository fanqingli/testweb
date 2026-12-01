import json
from copy import deepcopy

import yaml

from mirosim import ROOT
from mirosim.analysis.drift import check_library_drift, check_response_realism
from mirosim.cli import main as cli_main
from mirosim.core.gateway import Gateway, MockBackend
from mirosim.engines.deliberation import run_deliberation, select_deliberation_participants
from mirosim.engines.panel import load_personas

EX = ROOT / "examples"


class _ScriptedDelibBackend:
    model_id = "scripted:delib-v1"

    def __init__(self):
        self.seen_users: list[str] = []

    def complete(self, system: str, user: str, **kwargs) -> str:
        self.seen_users.append(user)
        # 故意把一个非常明显的私下暗号写进 private_note，验证它永不进入下一轮任何人的 transcript_window
        return json.dumps({
            "private_stance": "oppose",
            "private_note": "SECRET_PRIVATE_THOUGHT_DO_NOT_LEAK",
            "want_to_speak": True,
            "speech": "我公开说一句稳妥的话，建议先试点再推开。",
            "addressed_to": None,
            "public_stance": "conditional",
            "condition": "先试点",
        }, ensure_ascii=False)


def test_library_drift_detects_shortfall_homogeneity_and_similarity():
    personas = load_personas(EX / "personas")
    frame = yaml.safe_load((EX / "frame.delivery_policy.yaml").read_text(encoding="utf-8"))
    rep = check_library_drift(personas, frame=frame)
    # 样例库只有 3 人，远少于 frame 的 300 人目标，应检出覆盖缺口
    assert rep["passed"] is False
    assert any("缺少" in w for w in rep["warnings"])

    # 复制 4 个几乎一样的人物，应触发脸谱化组合超上限、单一倾向与高相似度告警
    clones = []
    for i in range(4):
        c = deepcopy(personas[0])
        c["persona_id"] = f"p_clone_{i}"
        clones.append(c)
    rep_clone = check_library_drift(clones, stereotype_cap=3, sim_threshold=0.80)
    assert rep_clone["passed"] is False
    assert any("只有 1 档" in w for w in rep_clone["warnings"])
    assert any("脸谱化组合" in w for w in rep_clone["warnings"])
    assert any("雷同风险" in w for w in rep_clone["warnings"])


def test_response_realism_catches_model_speak_and_over_rational():
    responses = [
        {
            "response_id": "r1", "persona_id": "p1", "valid": True,
            "payload": {"noticed": True, "quote": "作为一名配送员，首先我认为要平衡各方利益，其次要综合考虑。"},
        },
        {
            "response_id": "r2", "persona_id": "p2", "valid": True,
            "payload": {"noticed": True, "quote": "这个办法太麻烦了，跑单本来就赶。"},
        },
    ]
    res = check_response_realism(responses)
    assert res["over_rational_rate"] == 0.5
    assert res["model_speak_rate"] == 0.5
    assert res["passed"] is False
    assert len(res["warnings"]) >= 2


def test_deliberation_isolates_private_stance_and_measures_surface_compliance(tmp_path):
    backend = _ScriptedDelibBackend()
    out = tmp_path / "delib"
    gw = Gateway(backend, out / "recording.jsonl", max_calls=50)
    summary = run_deliberation(
        EX / "experiment.policy.yaml",
        EX / "personas",
        out,
        gw,
        rounds=2,
        participants_n=3,
    )
    assert summary["rounds"] == 2
    assert summary["valid_turns"] == 6
    assert summary["public_speeches_n"] >= 2
    # 私下 oppose vs 公开 conditional => 100% 表面服从
    assert summary["surface_compliance_rate"] == 1.0
    # 最核心的不变量：private_note 绝不能出现在任何一轮发给模型的 user prompt 里！
    assert all("SECRET_PRIVATE_THOUGHT_DO_NOT_LEAK" not in u for u in backend.seen_users)
    assert (out / "transcript.jsonl").is_file()
    assert (out / "deliberation_summary.json").is_file()


def test_select_participants_from_panel_and_cli_commands(tmp_path):
    personas = load_personas(EX / "personas")
    fake_responses = [
        {"persona_id": personas[0]["persona_id"], "variant_id": "A", "valid": True, "payload": {"answers": {"pol_stance": "support"}}},
        {"persona_id": personas[1]["persona_id"], "variant_id": "A", "valid": True, "payload": {"answers": {"pol_stance": "oppose"}}},
        {"persona_id": personas[2]["persona_id"], "variant_id": "A", "valid": True, "payload": {"answers": {"pol_stance": "conditional"}}},
    ]
    picked = select_deliberation_participants(personas, responses=fake_responses, variant_id="A", n=3, seed=42)
    assert len(picked) == 3

    drift_out = tmp_path / "drift.json"
    assert cli_main(["check-drift", "--personas", str(EX / "personas"), "--frame", str(EX / "frame.delivery_policy.yaml"), "--out", str(drift_out)]) == 0
    assert json.loads(drift_out.read_text(encoding="utf-8"))["library_drift"]["total_personas"] == 3

    delib_out = tmp_path / "cli_delib"
    assert cli_main([
        "run-deliberation",
        "--experiment", str(EX / "experiment.policy.yaml"),
        "--personas", str(EX / "personas"),
        "--out", str(delib_out),
        "--rounds", "2",
        "--participants", "3",
        "--backend", "mock",
    ]) == 0
    assert (delib_out / "deliberation_summary.json").is_file()
    assert (delib_out / "recording.jsonl").is_file()
    before_bytes = (delib_out / "transcript.jsonl").read_bytes()

    # 默认 mock 运行支持 --replay 且回放逐字节一致
    assert cli_main([
        "run-deliberation",
        "--experiment", str(EX / "experiment.policy.yaml"),
        "--personas", str(EX / "personas"),
        "--out", str(delib_out),
        "--rounds", "2",
        "--participants", "3",
        "--backend", "mock",
        "--replay",
    ]) == 0
    assert (delib_out / "transcript.jsonl").read_bytes() == before_bytes

    # 复用同一输出目录跑不同版本应被输入锁拒绝，避免覆盖旧结果
    assert cli_main([
        "run-deliberation",
        "--experiment", str(EX / "experiment.policy.yaml"),
        "--personas", str(EX / "personas"),
        "--out", str(delib_out),
        "--variant", "A",
        "--rounds", "2",
        "--participants", "3",
        "--backend", "mock",
    ]) == 2


def test_drift_uses_institutional_trust_when_initial_leaning_absent():
    personas = load_personas(EX / "personas")
    # 正式人物卡无 initial_leaning，3 张样例卡 institutional_trust 跨多档，不应误报「只有 1 档」
    rep = check_library_drift(personas)
    assert not any("只有 1 档" in w for w in rep["warnings"])


def test_deliberation_supports_persona_pool_and_normalizes_zero_entropy(tmp_path):
    import math
    import shutil
    from mirosim.engines.deliberation import _normalized_entropy

    h = _normalized_entropy(["conditional", "conditional", "conditional"])
    assert h == 0.0 and math.copysign(1.0, h) == 1.0

    # 复制人物库并写 model_assignment.json
    lib = tmp_path / "lib"
    shutil.copytree(EX / "personas", lib)
    personas = load_personas(lib)
    assign = {
        "version": 1,
        "assignments": {p["persona_id"]: ("ds_flash" if i % 2 == 0 else "kimi") for i, p in enumerate(personas)},
    }
    (lib / "model_assignment.json").write_text(json.dumps(assign), encoding="utf-8")

    exp = yaml.safe_load((EX / "experiment.policy.yaml").read_text(encoding="utf-8"))
    exp["models"]["persona_pool"] = ["ds_flash", "kimi"]
    exp_path = tmp_path / "exp_pool.yaml"
    exp_path.write_text(yaml.safe_dump(exp, allow_unicode=True), encoding="utf-8")

    out = tmp_path / "delib_pool"
    assert cli_main([
        "run-deliberation",
        "--experiment", str(exp_path),
        "--personas", str(lib),
        "--out", str(out),
        "--rounds", "2",
        "--participants", "3",
        "--backend", "mock",
    ]) == 0
    summary = json.loads((out / "deliberation_summary.json").read_text(encoding="utf-8"))
    assert set(summary["models"]) == {"ds_flash", "kimi"}
    turns = [json.loads(line) for line in (out / "transcript.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert all(t["model_member"] in ("ds_flash", "kimi") for t in turns)

    # replay 同样支持 persona_pool
    before = (out / "transcript.jsonl").read_bytes()
    assert cli_main([
        "run-deliberation",
        "--experiment", str(exp_path),
        "--personas", str(lib),
        "--out", str(out),
        "--rounds", "2",
        "--participants", "3",
        "--backend", "mock",
        "--replay",
    ]) == 0
    assert (out / "transcript.jsonl").read_bytes() == before

    # 修改参会人模型分配后复用同一输出目录应被输入锁拒绝
    flipped = {
        "version": 1,
        "assignments": {pid: ("kimi" if m == "ds_flash" else "ds_flash") for pid, m in assign["assignments"].items()},
    }
    (lib / "model_assignment.json").write_text(json.dumps(flipped), encoding="utf-8")
    assert cli_main([
        "run-deliberation",
        "--experiment", str(exp_path),
        "--personas", str(lib),
        "--out", str(out),
        "--rounds", "2",
        "--participants", "3",
        "--backend", "mock",
    ]) == 2

    # 兼容旧版无模型字段的 deliberation_lock.json，不阻塞 --replay
    (lib / "model_assignment.json").write_text(json.dumps(assign), encoding="utf-8")
    lock_file = out / "deliberation_lock.json"
    legacy_lock = json.loads(lock_file.read_text(encoding="utf-8"))
    legacy_lock.pop("participant_models", None)
    legacy_lock.pop("model_id", None)
    lock_file.write_text(json.dumps(legacy_lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert cli_main([
        "run-deliberation",
        "--experiment", str(exp_path),
        "--personas", str(lib),
        "--out", str(out),
        "--rounds", "2",
        "--participants", "3",
        "--backend", "mock",
        "--replay",
    ]) == 0


def test_diffusion_trigger_only_exposure_not_counted_as_peer_only():
    from mirosim.engines.diffusion import _summarize_diffusion

    rows = [
        {
            "variant_id": "A", "replicate": 1, "step": 0, "persona_id": "p_1",
            "exposure": {"exposed": False, "channel": None}, "source_kind": "direct",
            "valid": True, "payload": None, "post_stage": "unaware",
        },
        {
            "variant_id": "A", "replicate": 1, "step": 1, "persona_id": "p_1",
            "exposure": {"exposed": True, "channel": "workplace_notice"}, "source_kind": "trigger",
            "trigger_id": "tr_1", "prior_stage": "unaware", "post_stage": "consideration",
            "valid": True, "payload": {"noticed": True, "behavior": "wait", "answers": {"pol_impact": 1}},
        },
    ]
    summary = _summarize_diffusion(
        rows=rows,
        causal_events=[],
        variant_ids=["A"],
        replicates=1,
        steps=2,
        total_personas=1,
        primary_measure="pol_impact",
        triggers_by_step={1: {"trigger_id": "tr_1"}},
    )
    step1 = summary["cells"][0]["steps"][1]
    assert step1["direct_mean"] is None
    assert step1["peer_only_mean"] is None
