"""MiroSim 本地 Web 观察与操作服务离线测试。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.chamber import build_chamber
from mirosim.web.loader import discover_targets, load_target_detail
from mirosim.web.server import create_server

ROOT = Path(__file__).resolve().parents[1]


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
        headers["X-MiroSim-Request"] = "1"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


@pytest.fixture()
def web_env(tmp_path: Path):
    """创建包含 project / deliberation / diffusion / panel 四类目录的测试环境并启动本地服务。"""
    # 1. project 工作区
    ws = ProjectWorkspace.init(
        tmp_path / "proj_demo",
        project_id="proj_demo",
        title="外卖超时新规听证",
        initial_proposal="v0：恶劣天气免罚。",
        resolution="vote",
    )
    ws.append_event(
        branch_id="main",
        session_id="s_01",
        stage_type="discussion",
        round_num=1,
        proposal_version="v0",
        actor_id="p_0a31f7",
        actor_role="stakeholder",
        source="model",
        event_type="speech",
        visibility="public",
        public_payload={
            "speech_act": "challenge",
            "speech": "免罚标准要写清。",
            "public_attitude": "conditional",
        },
        private_payload={
            "private_attitude": "oppose",
            "private_note": "担心平台暗中扣站点的钱。",
            "emotion_tension": 0.72,
            "surface_compliance": True,
            "action_intent": "watch",
        },
    )

    # 2. deliberation 历史目录
    delib_dir = tmp_path / "delib_old"
    delib_dir.mkdir()
    (delib_dir / "deliberation_summary.json").write_text(
        json.dumps({"rounds": 1, "surface_compliance_rate": 0.5}, ensure_ascii=False),
        encoding="utf-8",
    )
    (delib_dir / "transcript.jsonl").write_text(
        json.dumps({
            "run_id": "r1",
            "variant_id": "B",
            "round": 1,
            "persona_id": "p_0a31f7",
            "speaker_name": "测试骑手",
            "spoke": True,
            "surface_compliance": True,
            "payload": {
                "private_stance": "oppose",
                "private_note": "心里不同意",
                "public_stance": "conditional",
                "speech": "有条件同意",
                "addressed_to": "主持人",
            },
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # 3. diffusion 历史目录（使用真实 run_diffusion 产出的 share_edge 与 mindshare_funnel 结构）
    diff_dir = tmp_path / "diff_old"
    diff_dir.mkdir()
    (diff_dir / "diffusion_summary.json").write_text(
        json.dumps({
            "cells": [{
                "variant_id": "A",
                "replicate": 1,
                "steps": [{
                    "step": 0,
                    "mindshare_funnel": {
                        "unaware": {"n": 9, "rate": 0.9},
                        "consideration": {"n": 1, "rate": 0.1},
                    },
                }],
            }],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (diff_dir / "causal_graph.jsonl").write_text(
        "\n".join([
            json.dumps({
                "event_id": "me_1",
                "event_type": "mindshare_transition",
                "variant_id": "A",
                "step": 0,
                "persona_id": "p_0a31f7",
                "source_kind": "direct",
                "from_stage": "unaware",
                "to_stage": "consideration",
                "behavior": "wait",
            }, ensure_ascii=False),
            json.dumps({
                "event_id": "ce_1",
                "event_type": "share_edge",
                "variant_id": "A",
                "step": 1,
                "from_persona_id": "p_0a31f7",
                "to_persona_id": "p_7c20de",
                "rtype": "coworker",
                "share_text": "听说要免罚了",
            }, ensure_ascii=False),
        ]) + "\n",
        encoding="utf-8",
    )

    # 4. panel 历史目录
    panel_dir = tmp_path / "panel_old"
    panel_dir.mkdir()
    (panel_dir / "summary.json").write_text(json.dumps({"exposed": 1}), encoding="utf-8")
    (panel_dir / "report.md").write_text("# 测试报告\n定性结论。", encoding="utf-8")
    (panel_dir / "responses.jsonl").write_text(
        "\n".join([
            json.dumps({
                "response_id": "resp_1",
                "variant_id": "A",
                "persona_id": "p_0a31f7",
                "valid": True,
                "payload": {"stance": "support", "behavior": "adopt", "inner_reaction": "还行", "quote": "赞成"},
            }, ensure_ascii=False),
            json.dumps({
                "response_id": "resp_2",
                "variant_id": "B",
                "persona_id": "p_0a31f7",
                "valid": True,
                "payload": {
                    "answers": {"pol_stance": "conditional"},
                    "behavior": "wait",
                    "inner_reaction": "先看看",
                    "quote": "看细则",
                },
            }, ensure_ascii=False),
        ]) + "\n",
        encoding="utf-8",
    )

    personas_dir = ROOT / "examples" / "personas"
    server = create_server(tmp_path, personas_dir=personas_dir, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", tmp_path
    finally:
        server.shutdown()
        server.server_close()


def test_web_template_and_internal_report(web_env):
    base, root = web_env
    assert set(_http_json(base + "/api/targets")[1]["templates"]) == {"policy", "brand", "crisis"}
    code, _ = _http_json(base + "/api/project/init", method="POST",
                         body={"project_id": "new", "title": "新品", "template": "brand",
                               "initial_proposal": "红或蓝",
                               "attitude_spec": {"kind": "choice_among_options", "options": ["红", "蓝"]}})
    assert code == 201
    assert ProjectWorkspace.open(root / "new").config["resolution"] == "individual_choice"
    assert ProjectWorkspace.open(root / "new").attitude_spec.options == ("红", "蓝")
    ws = ProjectWorkspace.open(root / "proj_demo")
    ws.fork_branch("alt")
    for branch, visibility, speech in [("main", "public", "主线后续"), ("alt", "private:x,y", "私聊原文")]:
        ws.append_event(branch_id=branch, session_id="next", stage_type="caucus",
                        round_num=1, proposal_version="v0", actor_id="x", actor_role="stakeholder",
                        source="model", event_type="speech", visibility=visibility,
                        public_payload={"speech": speech, "public_attitude": "support"})
    code, doc = _http_json(base + "/api/project/report", method="POST",
                           body={"path": "proj_demo", "branch": "alt"})
    assert code == 200
    text = doc["markdown"]
    assert "ev_000002" in text and "免罚标准要写清。" in text and "1 / 1" in text
    assert not any(s in text for s in ("主线后续", "私聊原文", "support", "担心平台暗中"))


def test_web_discovery_and_readonly_views(web_env):
    base_url, _ = web_env

    # 首页 HTML 可正常返回
    with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "MiroSim" in html

    # 目标发现包含全部四类产物
    code, data = _http_json(f"{base_url}/api/targets")
    assert code == 200
    by_rel = {t["rel_path"]: t["kind"] for t in data["targets"]}
    assert by_rel["proj_demo"] == "project"
    assert by_rel["delib_old"] == "deliberation"
    assert by_rel["diff_old"] == "diffusion"
    assert by_rel["panel_old"] == "panel"

    # 项目详情包含公开/内心事件与三层结果（v0 初始方案事件 + 1 条发言事件）
    code, proj = _http_json(f"{base_url}/api/target?path=proj_demo")
    assert code == 200
    assert proj["kind"] == "project"
    assert len(proj["events"]) == 2
    assert any(ev["event_type"] == "speech" for ev in proj["events"])
    assert proj["outcome"]["private_outcome"]["surface_compliance_count"] == 1
    assert len(proj["trajectories"]) == 1

    # 历史 deliberation / diffusion / panel 均可兼容加载
    code, delib = _http_json(f"{base_url}/api/target?path=delib_old")
    assert code == 200 and delib["kind"] == "deliberation" and len(delib["events"]) == 1

    code, diff = _http_json(f"{base_url}/api/target?path=diff_old")
    assert code == 200 and diff["kind"] == "diffusion"
    assert len(diff["edges"]) == 1 and diff["edges"][0]["message"] == "听说要免罚了"
    assert diff["stage_counts"]["A_r1_s0"]["unaware"] == 9

    code, panel = _http_json(f"{base_url}/api/target?path=panel_old")
    assert code == 200 and panel["kind"] == "panel" and "测试报告" in panel["report_md"]
    assert panel["trajectories"][0]["steps"][0]["public_attitude"] == "support"
    assert panel["trajectories"][0]["steps"][1]["public_attitude"] == "conditional"

    # /favicon.ico 不返回 404
    with urllib.request.urlopen(f"{base_url}/favicon.ico") as resp:
        assert resp.status == 204

    # 人物库接口与搜索（兼容 identity 嵌套字段）
    code, plist = _http_json(f"{base_url}/api/personas")
    assert code == 200 and plist["total"] >= 3
    assert any(p.get("occupation_title") and p.get("income_band") for p in plist["personas"])


def test_web_project_offline_operations_and_security(web_env):
    base_url, tmp_path = web_env

    # 1. 新建项目
    code, created = _http_json(
        f"{base_url}/api/project/init",
        method="POST",
        body={
            "project_id": "proj_web_new",
            "title": "品牌新品命名共创",
            "initial_proposal": "备选 A 与 B",
            "resolution": "vote",
        },
    )
    assert code == 201 and created["rel_path"] == "proj_web_new"
    assert (tmp_path / "proj_web_new" / "project.yaml").is_file()

    # 2. 按标签推荐邀请 + 带过滤条件时严格遵守标签与人数上限
    code, inv = _http_json(
        f"{base_url}/api/project/invite",
        method="POST",
        body={"path": "proj_web_new", "keywords": "外卖,骑手", "target_n": 2},
    )
    assert code == 200 and len(inv["roster"]["members"]) == 2
    assert (tmp_path / "proj_web_new" / "roster.json").is_file()

    code, inv_filtered = _http_json(
        f"{base_url}/api/project/invite",
        method="POST",
        body={"path": "proj_web_new", "include_tags": "nonexistent:tag_xyz", "target_n": 2},
    )
    assert code == 200 and len(inv_filtered["roster"]["members"]) == 0

    # 3. 分叉分支 + 修订方案 + 注入事件 + 分支对比
    code, forked = _http_json(
        f"{base_url}/api/project/fork",
        method="POST",
        body={"path": "proj_web_new", "parent_branch": "main", "new_branch": "alt_v1", "reason": "测试修订"},
    )
    assert code == 201 and forked["branch"]["branch_id"] == "alt_v1"

    code, rev = _http_json(
        f"{base_url}/api/project/revise",
        method="POST",
        body={
            "path": "proj_web_new",
            "branch": "alt_v1",
            "title": "修订版",
            "content": "加入备选 C",
            "diff_note": "新增选项 C",
        },
    )
    assert code == 200 and rev["proposal"]["version"] == "v1"

    code, inj = _http_json(
        f"{base_url}/api/project/inject",
        method="POST",
        body={"path": "proj_web_new", "branch": "alt_v1", "kind": "news", "content": "竞品降价"},
    )
    assert code == 200 and inj["event"]["event_type"] == "intervention"

    code, cmp_res = _http_json(
        f"{base_url}/api/project/compare?path=proj_web_new&branch_a=main&branch_b=alt_v1"
    )
    assert code == 200
    assert cmp_res["branch_a"]["latest_proposal_version"] == "v0"
    assert cmp_res["branch_b"]["latest_proposal_version"] == "v1"

    # 4. 公开纪要与决定
    code, brf = _http_json(
        f"{base_url}/api/project/briefing",
        method="POST",
        body={"path": "proj_demo", "branch": "main", "session_id": "s_brief", "from_session": "s_01"},
    )
    assert code == 200 and "免罚标准" in brf["briefing"]["summary"]
    assert "扣站点的钱" not in brf["briefing"]["summary"]

    code, dec = _http_json(
        f"{base_url}/api/project/decide",
        method="POST",
        body={"path": "proj_demo", "branch": "main"},
    )
    assert code == 200 and dec["decision"]["outcome"]["public_outcome"]["resolution"]["winner"] == "conditional"
    first_dec_sid = dec["decision"]["session_id"]

    # 再次用覆写机制（consensus）决定：应生成新 session_id 不覆盖旧 summary，且总览反映最新机制
    code, dec2 = _http_json(
        f"{base_url}/api/project/decide",
        method="POST",
        body={"path": "proj_demo", "branch": "main", "resolution": "consensus"},
    )
    assert code == 200 and dec2["decision"]["session_id"] != first_dec_sid
    assert (tmp_path / "proj_demo" / "sessions" / first_dec_sid / "summary.main.json").is_file()
    code, proj_after = _http_json(f"{base_url}/api/target?path=proj_demo")
    assert code == 200 and proj_after["outcome"]["public_outcome"]["resolution"]["mode"] == "consensus"

    # 后代分支继承非 main 分支的 decision 时，不得误读 main 的同名 session summary
    code, _ = _http_json(
        f"{base_url}/api/project/fork",
        method="POST",
        body={"path": "proj_demo", "parent_branch": "main", "new_branch": "branch_b"},
    )
    assert code == 201
    code, dec_b1 = _http_json(
        f"{base_url}/api/project/decide",
        method="POST",
        body={
            "path": "proj_demo",
            "branch": "branch_b",
            "session_id": first_dec_sid,
            "resolution": "collect_only",
        },
    )
    assert code == 200
    code, fork_child = _http_json(
        f"{base_url}/api/project/fork",
        method="POST",
        body={"path": "proj_demo", "parent_branch": "branch_b", "new_branch": "pilot.v2"},
    )
    assert code == 201
    code, child_detail = _http_json(f"{base_url}/api/target?path=proj_demo&branch=pilot.v2")
    assert code == 200
    assert child_detail["outcome"]["public_outcome"]["resolution"]["mode"] == "collect_only"

    # 父分支在 fork 之后重用相同 session_id 覆盖决定时，子分支仍保持 fork 时的原决定
    code, _ = _http_json(
        f"{base_url}/api/project/decide",
        method="POST",
        body={
            "path": "proj_demo",
            "branch": "branch_b",
            "session_id": first_dec_sid,
            "resolution": "consensus",
        },
    )
    assert code == 200
    code, child_after_parent_overwrite = _http_json(f"{base_url}/api/target?path=proj_demo&branch=pilot.v2")
    assert code == 200
    assert child_after_parent_overwrite["outcome"]["public_outcome"]["resolution"]["mode"] == "collect_only"
    code, cmp_dot = _http_json(
        f"{base_url}/api/project/compare?path=proj_demo&branch_a=main&branch_b=pilot.v2"
    )
    assert code == 200 and cmp_dot["branch_b"]["branch_id"] == "pilot.v2"

    # 5. 安全校验：禁止目录穿越、非法 ID、跨站写请求与非回环绑定
    code, _ = _http_json(f"{base_url}/api/target?path={urllib.parse.quote('../etc')}")
    assert code == 400

    code, _ = _http_json(
        f"{base_url}/api/project/compare?path=proj_demo&branch_a=../evil&branch_b=main"
    )
    assert code == 400

    code, _ = _http_json(
        f"{base_url}/api/project/compare?path=proj_demo&branch_a=a..b&branch_b=main"
    )
    assert code == 400

    code, _ = _http_json(
        f"{base_url}/api/project/decide",
        method="POST",
        body={"path": "proj_demo", "branch": "main", "session_id": "../escape"},
    )
    assert code == 400

    code, _ = _http_json(
        f"{base_url}/api/project/decide",
        method="POST",
        body={"path": "proj_demo", "branch": "main", "session_id": "review."},
    )
    assert code == 400

    code, _ = _http_json(
        f"{base_url}/api/project/init",
        method="POST",
        body={"project_id": "../evil", "title": "x", "initial_proposal": "y"},
    )
    assert code == 400

    # 跨站 Origin 必须被 403 拒绝
    code, _ = _http_json(
        f"{base_url}/api/project/inject",
        method="POST",
        body={"path": "proj_demo", "branch": "main", "kind": "news", "content": "csrf"},
        extra_headers={"Origin": "https://evil.example.com"},
    )
    assert code == 403

    # 非回环监听必须拒绝
    with pytest.raises(ValueError, match="回环"):
        create_server(tmp_path, host="0.0.0.0", port=0)


def test_nested_targets_are_listed_without_session_internals(tmp_path: Path):
    nested = tmp_path / "16-ad" / "with-fine-print"
    ProjectWorkspace.init(nested, project_id="p", title="广告", initial_proposal="39 元")
    inner = nested / "sessions" / "e1"
    inner.mkdir(parents=True, exist_ok=True)
    (inner / "summary.json").write_text("{}", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}_outside"
    ProjectWorkspace.init(outside, project_id="o", title="外部", initial_proposal="x")
    (tmp_path / "16-ad" / "link").symlink_to(outside)

    found = discover_targets(tmp_path)
    assert [t["rel_path"] for t in found] == ["16-ad/with-fine-print"]
    assert found[0]["label"] == "广告 (16-ad/with-fine-print)"
    assert [t["rel_path"] for t in discover_targets(nested)] == ["."]


def test_chamber_records_from_archived_trials():
    encounter = load_target_detail(ROOT / "trials/16-ad-encounter-daily-facts/with-fine-print", "project")
    ch = encounter["chamber"]
    assert len(ch["people"]) == 15 and len(ch["columns"]) == 1
    assert ch["columns"][0]["setting"] == "alone"
    recs = [r for rs in ch["records"][ch["columns"][0]["key"]].values() for r in rs]
    assert all(r["moment"] and r["note"] and r["understanding"] for r in recs)
    assert sum(r["reaction"] == "look_closer" for r in recs) == 4
    assert encounter["reports"][0]["name"] == "审计报告.md"

    meeting = load_target_detail(ROOT / "trials/13-expert-discussion-no-fine-print", "project")["chamber"]
    assert [c["round"] for c in meeting["columns"]] == [1, 2]
    assert all(c["setting"] == "together" and c["host"] for c in meeting["columns"])
    ids = {p["name"]: p["id"] for p in meeting["people"]}
    second = meeting["records"][meeting["columns"][1]["key"]]
    assert second[ids["梁启帆"]][0]["public_from"] == "conditional"
    assert second[ids["林幼薇"]][0]["private_from"] == "oppose"

    panel = load_target_detail(ROOT / "trials/14-ad-panel-fine-print/with-fine-print", "project")["chamber"]
    invalid = [r for rs in panel["records"][panel["columns"][0]["key"]].values() for r in rs if r["error"]]
    assert len(invalid) == 1 and invalid[0]["private"] is None


def test_chamber_keeps_parallel_versions_apart():
    detail = load_target_detail(ROOT / "trials/04-diffusion", "diffusion")
    ch = detail["chamber"]
    assert [(c["version"], c["round"]) for c in ch["columns"]] == [("A", 0), ("A", 2), ("B", 0), ("B", 2)]
    first_b = ch["records"][ch["columns"][2]["key"]]
    assert not any("private_from" in r for rs in first_b.values() for r in rs)
    assert any(r["kind"] == "unreached" for rs in first_b.values() for r in rs)


def test_silent_drafts_are_not_public_remarks():
    detail = load_target_detail(ROOT / "trials/05-deliberation", "deliberation")
    recs = [r for col in detail["chamber"]["records"].values() for rs in col.values() for r in rs]
    silent = [r for r in recs if r["kind"] == "observer_update"]
    assert any(r["unsent_condition"] for r in silent)
    assert not any(r["condition"] or r["speech"] for r in silent)
    assert any(r["condition"] for r in recs if r["kind"] == "speech")


def test_chamber_separates_versions_groups_and_private_talk():
    def said(sid, stage, pid, attitude, version="v0", visibility="public"):
        return {"event_id": f"{sid}{pid}{version}", "event_type": "speech", "session_id": sid, "stage_type": stage,
                "round": 1, "actor_id": pid, "proposal_version": version, "visibility": visibility,
                "public_payload": {"speech": "话", "public_attitude": attitude}, "private_payload": {}}

    ch = build_chamber({"events": [
        {"event_id": "m", "event_type": "moderator", "session_id": "d", "stage_type": "discussion", "round": 1,
         "proposal_version": "v0", "visibility": "public", "public_payload": {"prompt": "请各位发言"}},
        said("d", "discussion", "a", "support"), said("d", "discussion", "b", "oppose", "v1"),
        said("g__1", "breakout", "a", "support", "v1", "group:1"),
        said("g__2", "breakout", "b", "oppose", "v1", "group:2"),
        said("c", "caucus", "a", "oppose", "v1", "private:a,b"),
        said("e", "discussion", "a", "support", "v1"),
    ]})
    cols = {(c["session"], c["version"]): c for c in ch["columns"]}
    assert cols[("d", "v0")]["split"] and cols[("d", "v1")]["split"] and not cols[("e", "v1")]["split"]
    assert [[h["text"] for h in cols[k]["host"]] for k in (("d", "v0"), ("d", "v1"), ("e", "v1"))] == [
        ["请各位发言"], ["请各位发言"], []]
    seated = {k: set(ch["records"][c["key"]]) for k, c in cols.items()}
    assert seated[("d", "v0")] == {"a"} and seated[("d", "v1")] == {"b"}
    assert seated[("g__1", "v1")] == {"a"} and seated[("g__2", "v1")] == {"b"}
    recs = [r for col in ch["records"].values() for rs in col.values() for r in rs]
    assert [r["event_id"] for r in recs if r["confidential"]] == ["cav1"]
    assert not any("public_from" in r for r in recs)
