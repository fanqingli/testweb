"""命令行（骨架）。

    python -m mirosim.cli run-panel --experiment examples/experiment.policy.yaml \\
        --personas examples/personas --out runs/demo [--replay] [--backend openai]
    python -m mirosim.cli contrast --run runs/demo --experiment examples/experiment.policy.yaml --measure pol_fair
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path

import yaml

from mirosim import NOTICE, ROOT
from mirosim.analysis.contrast import contrast_table
from mirosim.analysis.drift import check_library_drift, check_response_realism
from mirosim.analysis.report import VALIDITY_LEVELS, render_markdown_report
from mirosim.analysis.themes import assess_propagation_drift, code_responses
from mirosim.core.attitude import resolve_pack_measures
from mirosim.core.gateway import BudgetExceeded, Gateway, MockBackend, ReplayMiss, Stopped
from mirosim.core.manifest import ManifestMismatch
from mirosim.core.openai_backend import BackendError, from_tier
from mirosim.engines.deliberation import run_deliberation
from mirosim.experiment.invitation import build_roster
from mirosim.experiment.model_pool import assign_models, paused_personas
from mirosim.experiment.sampling import segment_of
from mirosim.engines.diffusion import run_diffusion
from mirosim.engines.panel import load_personas, run_panel
from mirosim.persona.daily_facts import plan_daily_facts, write_daily_facts
from mirosim.persona.factory import draw_skeletons, write_personas
from mirosim.persona.expertise import EXAM, exam_jobs, load_domain, run_exam, score_exam
from mirosim.persona.probe import load_probes, run_probes, score
from mirosim.project.archive import archive_project, inherit_project, prior_history
from mirosim.project.fill import fill_gaps
from mirosim.persona.tags import build_tag_index, update_manual_tags
from mirosim.project.templates import TEMPLATES
from mirosim.project.report import project_report
from mirosim.project.model_swap import run_model_swap
from mirosim.project.stability import run_stability
from mirosim.project.runner import (
    VALID_RUNNABLE_STAGES,
    execute_project_session,
)
from mirosim.project.session_engine import (
    VALID_MODERATOR_MODES,
    run_briefing_session,
    run_decision_session,
)
from mirosim.project.workspace import (
    ProjectWorkspace,
    VALID_INTERVENTION_KINDS,
    VALID_RESOLUTIONS,
)

MOCK_WARNING = "后端是 mock：答案是按种子生成的随机数，只说明流程走得通，不是模拟结果。"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mirosim")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run-panel", help="跑一次群体反应实验")
    run.add_argument("--experiment", required=True, type=Path)
    run.add_argument("--personas", required=True, type=Path)
    run.add_argument("--out", required=True, type=Path)
    run.add_argument("--replay", action="store_true", help="只读录制，不发调用")
    run.add_argument("--backend", choices=["mock", "openai"], default="mock",
                     help="openai：按模型配置调 OpenAI 兼容接口，会产生费用")
    run.add_argument("--concurrency", type=int, default=1, help="同时在途的调用数，缺省 1（串行）")
    run.add_argument("--rpm", type=float, default=None, help="每分钟最多发多少次调用，缺省不限")
    run.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml",
                     help="模型配置文件，缺省为 config/model_tiers.yaml")
    run.add_argument("--memory", type=Path, default=None, help="可选：长期记忆目录，按世界线与 as_of_date 只读检索")
    diff = sub.add_parser("run-diffusion", help="跑一次多步传播与因果心智推演实验")
    diff.add_argument("--experiment", required=True, type=Path)
    diff.add_argument("--personas", required=True, type=Path)
    diff.add_argument("--out", required=True, type=Path)
    diff.add_argument("--steps", type=int, default=None, help="覆盖实验配置中的传播步数")
    diff.add_argument("--fanout", type=int, default=None, help="覆盖单人单步最多转述人数")
    diff.add_argument("--triggers", type=Path, default=None, help="可选：YAML/JSON 触发事件文件（波次刺激或转化节点）")
    diff.add_argument("--replay", action="store_true", help="只读录制，不发调用")
    diff.add_argument("--backend", choices=["mock", "openai"], default="mock")
    diff.add_argument("--concurrency", type=int, default=1)
    diff.add_argument("--rpm", type=float, default=None)
    diff.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml")
    diff.add_argument("--memory", type=Path, default=None, help="可选：长期记忆目录（只读基线，分支演化写入沙盒）")
    con = sub.add_parser("contrast", help="对一次运行做配对比较")
    con.add_argument("--run", required=True, type=Path)
    con.add_argument("--experiment", required=True, type=Path)
    con.add_argument("--measure", required=True)
    con.add_argument("--by-model", action="store_true")
    rep = sub.add_parser("report", help="对一次群体反应运行产出质检与按效度等级裁剪的 Markdown 报告")
    rep.add_argument("--run", required=True, type=Path)
    rep.add_argument("--experiment", required=True, type=Path)
    rep.add_argument("--measure", required=True)
    rep.add_argument("--validity", choices=VALIDITY_LEVELS, default="L0")
    rep.add_argument("--out", type=Path, default=None, help="Markdown 报告输出路径；省略则打印到标准输出")
    rep.add_argument("--json-quality", type=Path, default=None, help="可选：把结构化质检结果写为 JSON")
    th = sub.add_parser("themes", help="对一次运行做主题编码、证据回查与传播说法变形分析")
    th.add_argument("--run", required=True, type=Path)
    th.add_argument("--experiment", required=True, type=Path)
    th.add_argument("--codebook", type=Path, default=None, help="可选：自定义主题词典 YAML/JSON")
    th.add_argument("--out", type=Path, default=None, help="可选：输出 JSON 路径；省略则打印到标准输出")
    dr = sub.add_parser("check-drift", help="检查人物库漂移/脸谱化/雷同以及运行反应拟真度")
    dr.add_argument("--personas", required=True, type=Path)
    dr.add_argument("--frame", type=Path, default=None)
    dr.add_argument("--run", type=Path, default=None, help="可选：同时检查一次运行的反应拟真度")
    dr.add_argument("--out", type=Path, default=None)
    delib = sub.add_parser("run-deliberation", help="运行多轮结构化研讨模式（私下立场与公开发言分离）")
    delib.add_argument("--experiment", required=True, type=Path)
    delib.add_argument("--personas", required=True, type=Path)
    delib.add_argument("--out", required=True, type=Path)
    delib.add_argument("--variant", default=None, help="指定讨论的版本编号；缺省取刺激物首个版本")
    delib.add_argument("--rounds", type=int, default=3)
    delib.add_argument("--participants", type=int, default=6)
    delib.add_argument("--panel-run", type=Path, default=None, help="可选：从既有 panel 运行挑代表")
    delib.add_argument("--memory", type=Path, default=None)
    delib.add_argument("--replay", action="store_true")
    delib.add_argument("--backend", choices=["mock", "openai"], default="mock")
    delib.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml")
    skeletons = sub.add_parser("skeletons", help="按人群框架抽取人物骨架")
    skeletons.add_argument("--frame", required=True, type=Path)
    skeletons.add_argument("--personas", required=True, type=Path)
    skeletons.add_argument("--seed", required=True, type=int)
    skeletons.add_argument("--out", required=True, type=Path)
    assign = sub.add_parser("assign-models", help="按分群均衡分配人物思考模型")
    assign.add_argument("--personas", required=True, type=Path)
    assign.add_argument("--frame", required=True, type=Path)
    assign.add_argument("--seed", required=True, type=int)
    assign.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml")
    factory = sub.add_parser("factory", help="把人物骨架写成完整人物卡")
    factory.add_argument("--frame", required=True, type=Path)
    factory.add_argument("--skeletons", required=True, type=Path)
    factory.add_argument("--into", required=True, type=Path)
    factory.add_argument("--out", required=True, type=Path)
    factory.add_argument("--per-segment", type=int, default=None)
    factory.add_argument("--backend", choices=["openai", "mock"], default="openai")
    factory.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml")
    factory.add_argument("--tier", required=True)
    factory.add_argument("--concurrency", type=int, default=1)
    factory.add_argument("--rpm", type=float, default=None)
    factory.add_argument("--max-calls", type=int, default=None)
    factory.add_argument("--replay", action="store_true", help="只读录制，不发调用")
    probe = sub.add_parser("probe", help="用 54 道情境题检验人物卡上的性格是否体现在选择里")
    probe.add_argument("--personas", required=True, type=Path)
    probe.add_argument("--out", required=True, type=Path)
    probe.add_argument("--max-calls", required=True, type=int, help="调用数上限；每人每遍 54 次，不合格的再加一次")
    probe.add_argument("--probes", type=Path, default=ROOT / "config" / "probes_v1.yaml")
    probe.add_argument("--frame", type=Path, default=None, help="给了就只在同一分群内比较人物之间的差异")
    probe.add_argument("--sessions", type=int, choices=[1, 2], default=1, help="2：整套题做两遍，算重测一致性")
    probe.add_argument("--limit", type=int, default=None, help="只测前 N 个人物")
    probe.add_argument("--seed", type=int, default=31)
    probe.add_argument("--as-of", default=str(date.today()), help="算年龄用的日期")
    probe.add_argument("--backend", choices=["mock", "openai"], default="mock")
    probe.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml")
    probe.add_argument("--tier", default=None)
    probe.add_argument("--pool", action="store_true", help="每个人物用 model_assignment.json 里分给他的模型")
    probe.add_argument("--concurrency", type=int, default=1)
    probe.add_argument("--rpm", type=float, default=None)
    probe.add_argument("--replay", action="store_true", help="只读录制，不发调用")

    exam = sub.add_parser("expert-exam", help="用有官方结论的考题，比较行业专家有无资料库时的判断")
    exam.add_argument("--domain", type=Path, default=ROOT / "experts" / "advertising", help="行业目录，含资料库、考题与专家")
    exam.add_argument("--exam", default=EXAM, help="行业目录里的考题文件名，不带 .yaml；exam 是首轮旧题，只用来查改坏没有")
    exam.add_argument("--out", type=Path, default=None)
    exam.add_argument("--estimate", action="store_true", help="只检查题库并报调用次数，不作答")
    exam.add_argument("--max-calls", type=int, default=None, help="真实调用必填；须不少于估算次数")
    exam.add_argument("--seed", type=int, default=31)
    exam.add_argument("--backend", choices=["mock", "openai"], default="mock",
                      help="openai：按专家各自的固定模型真实作答，会产生费用")
    exam.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml")
    exam.add_argument("--concurrency", type=int, default=1)
    exam.add_argument("--rpm", type=float, default=None)
    exam.add_argument("--replay", action="store_true", help="只读录制，不发调用")
    tags_cmd = sub.add_parser("tags", help="查看人物四类标签或增删手工标签")
    tags_cmd.add_argument("--personas", type=Path, required=True)
    tags_cmd.add_argument("--persona-id", default=None, help="只查看或修改指定人物")
    tags_cmd.add_argument("--add", action="append", default=[], help="新增手工标签（可重复传入）")
    tags_cmd.add_argument("--remove", action="append", default=[], help="移除手工标签（可重复传入）")
    tags_cmd.add_argument("--history", type=Path, action="append", default=[], help="可选：过往 transcript.jsonl/events.jsonl 路径")
    tags_cmd.add_argument("--out", type=Path, default=None)

    facts_cmd = sub.add_parser("daily-facts", help="核对日常事实草稿；加 --write 才写入人物库（先整库留底）")
    facts_cmd.add_argument("--personas", type=Path, required=True)
    facts_cmd.add_argument("--facts", type=Path, required=True, help="草稿 YAML，见 README")
    facts_cmd.add_argument("--write", action="store_true", help="写入人物库")

    invite_cmd = sub.add_parser("invite", help="按点名/标签条件/推荐补位/人群框架生成邀请名单与体检报告")
    invite_cmd.add_argument("--models", type=Path, default=ROOT / "config/model_tiers.yaml")
    invite_cmd.add_argument("--personas", type=Path, required=True)
    invite_cmd.add_argument("--topic", default="", help="议题标题")
    invite_cmd.add_argument("--keywords", default="", help="议题关键词，逗号分隔")
    invite_cmd.add_argument("--pin", action="append", default=[], help="点名锁定 persona_id（可重复）")
    invite_cmd.add_argument("--require", action="append", default=[], help="条件筛选必须包含的标签（可重复）")
    invite_cmd.add_argument("--any-of", action="append", default=[], help="条件筛选任一命中的标签（可重复）")
    invite_cmd.add_argument("--exclude", action="append", default=[], help="条件筛选排除的标签（可重复）")
    invite_cmd.add_argument("--filter-limit", type=int, default=None, help="条件筛选最多入选人数")
    invite_cmd.add_argument("--target-n", type=int, default=None, help="推荐补位目标总人数")
    invite_cmd.add_argument("--frame", type=Path, default=None, help="可选：按人群框架比例抽样")
    invite_cmd.add_argument("--history", type=Path, action="append", default=[], help="可选：过往履历文件路径")
    invite_cmd.add_argument("--seed", type=int, default=42)
    invite_cmd.add_argument("--out", type=Path, default=None)

    proj_cmd = sub.add_parser("project", help="管理通用项目工作区（init/invite/revise/inject/fork/briefing/decide/compare）")
    proj_sub = proj_cmd.add_subparsers(dest="proj_cmd", required=True)

    p_report = proj_sub.add_parser("report", help="导出分支内部审计报告（Markdown）")
    p_report.add_argument("--dir", required=True, type=Path)
    p_report.add_argument("--branch", default="main")
    p_report.add_argument("--out", type=Path)

    p_init = proj_sub.add_parser("init", help="初始化项目工作区")
    p_init.add_argument("--dir", required=True, type=Path)
    p_init.add_argument("--id", required=True, dest="project_id")
    p_init.add_argument("--title", required=True)
    p_init.add_argument("--background", default="")
    p_init.add_argument("--proposal", default="", help="初始方案 v0 内容")
    p_init.add_argument("--as-of", default="2026-12-01")
    p_init.add_argument("--template", choices=list(TEMPLATES))
    p_init.add_argument("--resolution", choices=list(VALID_RESOLUTIONS))
    p_init.add_argument("--actions", nargs="+", help="覆盖模板行动选项")
    p_init.add_argument("--attitude-spec", default=None, help="JSON 字符串，如 '{\"kind\":\"choice_among_options\",\"options\":[\"A\",\"B\"]}'")
    p_init.add_argument("--personas", type=Path, default=None)
    p_init.add_argument("--experts", default=None, help="行业专家目录，如 experts/advertising；专家会参加同场讨论，不表决")
    p_init.add_argument("--experts-region", choices=["cn", "uk"], default="cn", help="专家查哪个地区的资料")
    p_init.add_argument("--role-material", action="append", default=[], metavar="角色=内容",
                        help="只给某类角色看的材料，可重复，如 expert=用满100GB后限速；其他人看不到")

    p_inv = proj_sub.add_parser("invite", help="为项目生成并保存 roster.json")
    p_inv.add_argument("--dir", required=True, type=Path)
    p_inv.add_argument("--personas", required=True, type=Path)
    p_inv.add_argument("--keywords", default="")
    p_inv.add_argument("--pin", action="append", default=[])
    p_inv.add_argument("--require", action="append", default=[])
    p_inv.add_argument("--any-of", action="append", default=[])
    p_inv.add_argument("--exclude", action="append", default=[])
    p_inv.add_argument("--target-n", type=int, default=None)
    p_inv.add_argument("--frame", type=Path, default=None)
    p_inv.add_argument("--seed", type=int, default=42)
    p_inv.add_argument("--models", type=Path, default=ROOT / "config/model_tiers.yaml")

    p_rev = proj_sub.add_parser("revise", help="提交方案修订新版本")
    p_rev.add_argument("--dir", required=True, type=Path)
    p_rev.add_argument("--branch", default="main")
    p_rev.add_argument("--title", required=True)
    p_rev.add_argument("--content", required=True)
    p_rev.add_argument("--diff-note", default="")
    p_rev.add_argument("--author", default="human")

    p_inj = proj_sub.add_parser("inject", help="插入中途干预事件")
    p_inj.add_argument("--dir", required=True, type=Path)
    p_inj.add_argument("--branch", default="main")
    p_inj.add_argument("--kind", choices=list(VALID_INTERVENTION_KINDS), required=True)
    p_inj.add_argument("--content", required=True)
    p_inj.add_argument("--session-id", default="intervention")
    p_inj.add_argument("--round", type=int, default=0)

    p_fork = proj_sub.add_parser("fork", help="从指定分支与事件 seq 分叉")
    p_fork.add_argument("--dir", required=True, type=Path)
    p_fork.add_argument("--new-branch", required=True)
    p_fork.add_argument("--from-branch", default="main")
    p_fork.add_argument("--at-seq", type=int, default=None)
    p_fork.add_argument("--reason", default="")

    p_brf = proj_sub.add_parser("briefing", help="提取源场次公开纪要回传")
    p_brf.add_argument("--dir", required=True, type=Path)
    p_brf.add_argument("--session-id", required=True)
    p_brf.add_argument("--from-session", required=True)
    p_brf.add_argument("--branch", default="main")

    p_dec = proj_sub.add_parser("decide", help="汇总三层结果并写入决定事件")
    p_dec.add_argument("--dir", required=True, type=Path)
    p_dec.add_argument("--session-id", required=True)
    p_dec.add_argument("--branch", default="main")
    p_dec.add_argument("--source-session", default=None)
    p_dec.add_argument("--resolution", choices=list(VALID_RESOLUTIONS), default=None)
    p_dec.add_argument("--decision-maker", default=None)

    p_fill = proj_sub.add_parser("fill", help="按人群框架补人，默认只估算分群缺口")
    p_fill.add_argument("--dir", type=Path, required=True)
    p_fill.add_argument("--personas", type=Path, required=True)
    p_fill.add_argument("--frame", type=Path, required=True)
    p_fill.add_argument("--apply", action="store_true", help="明确授权调用模型生成并入库")
    p_fill.add_argument("--refresh", action="store_true", help="补齐后用纯框架抽样替换原名单")
    p_fill.add_argument("--limit", type=int, help="本批最多补多少人")
    p_fill.add_argument("--max-calls", type=int)
    p_fill.add_argument("--models", type=Path, default=ROOT / "config/model_tiers.yaml")
    p_fill.add_argument("--tier")
    p_fill.add_argument("--seed", type=int, default=42)

    p_archive = proj_sub.add_parser("archive", help="结项：按分支封存履历和模拟记忆")
    p_archive.add_argument("--dir", type=Path, required=True)
    p_archive.add_argument("--branch", default="main")
    p_archive.add_argument("--out", type=Path, required=True)

    p_inherit = proj_sub.add_parser("inherit", help="新项目继承一个已封存的模拟世界")
    p_inherit.add_argument("--dir", type=Path, required=True)
    p_inherit.add_argument("--from-archive", type=Path, required=True)

    p_cmp = proj_sub.add_parser("compare", help="并排对比两条分支的推演结果")
    p_cmp.add_argument("--dir", required=True, type=Path)
    p_cmp.add_argument("--branch-a", required=True)
    p_cmp.add_argument("--branch-b", required=True)

    p_stable = proj_sub.add_parser("stability", help="固定人员与模型，轮换发言顺序配对比较两案")
    p_stable.add_argument("--dir", type=Path, required=True)
    p_stable.add_argument("--branch", default="main")
    p_stable.add_argument("--personas", type=Path)
    arm = p_stable.add_mutually_exclusive_group(required=True)
    arm.add_argument("--variant", help="B 案完整正文；A 案为所选分支当前正文")
    arm.add_argument("--without", help="改为比较此人（persona_id）离场后其他人的选择，方案不变")
    p_stable.add_argument("--out", type=Path, required=True, help="项目外的新目录，含私密录制")
    p_stable.add_argument("--orders", type=int, default=3)
    p_stable.add_argument("--seed", type=int, default=42)
    p_stable.add_argument("--backend", choices=["mock", "openai"], default="mock")
    p_stable.add_argument("--models", type=Path, default=ROOT / "config/model_tiers.yaml")
    p_stable.add_argument("--max-calls", type=int)
    p_stable.add_argument("--dry-run", action="store_true")

    p_swap = proj_sub.add_parser("model-swap", help="同一批人物换不同模型重复摸底，区分人物差异与模型差异")
    p_swap.add_argument("--dir", type=Path, required=True)
    p_swap.add_argument("--branch", default="main")
    p_swap.add_argument("--personas", type=Path)
    p_swap.add_argument("--participants", help="逗号分隔的 persona_id，省略则为当前有效名单")
    p_swap.add_argument("--members", help="逗号分隔的模型池成员，省略则为参会人现有分配中的全部模型")
    p_swap.add_argument("--repeats", type=int, default=2)
    p_swap.add_argument("--out", type=Path, required=True, help="项目外的目录，含私密录制；中断后原样重跑可续")
    p_swap.add_argument("--seed", type=int, default=42)
    p_swap.add_argument("--backend", choices=["mock", "openai"], default="mock")
    p_swap.add_argument("--models", type=Path, default=ROOT / "config/model_tiers.yaml")
    p_swap.add_argument("--max-calls", type=int)
    p_swap.add_argument("--dry-run", action="store_true")

    p_run = proj_sub.add_parser("run-session", help="运行项目场次（同场讨论/分组/私下沟通）或估算调用量")
    p_run.add_argument("--dir", required=True, type=Path)
    p_run.add_argument("--personas", type=Path, default=None, help="人物库目录（省略则读 project.yaml）")
    p_run.add_argument("--stage-type", choices=list(VALID_RUNNABLE_STAGES), default="discussion")
    p_run.add_argument("--session-id", default=None, help="可选：场次 ID，省略则自动递增")
    p_run.add_argument("--branch", default="main")
    p_run.add_argument("--rounds", type=int, default=2)
    p_run.add_argument("--start-round", type=int, default=1)
    p_run.add_argument("--moderator-mode", choices=list(VALID_MODERATOR_MODES), default="scripted")
    p_run.add_argument("--moderator-style", default="neutral")
    p_run.add_argument("--chair-id", default=None, help="stakeholder_chair 模式下的主持人 persona_id")
    p_run.add_argument("--participants", default="", help="可选：逗号分隔 persona_id，省略则读 roster.json")
    p_run.add_argument("--groups", type=int, default=2, help="breakout 分组数（默认 2）")
    p_run.add_argument("--steps", type=int, default=3, help="diffusion 传播步数（默认 3）")
    p_run.add_argument("--fanout", type=int, default=2, help="diffusion 单人单步最大转发数（默认 2）")
    p_run.add_argument("--seed-ids", default="", help="可选：diffusion 初始直达触达的 persona_id（逗号分隔）")
    p_run.add_argument("--briefing-session", default=None, help="可选：引入某次 briefing 场次的公开纪要")
    p_run.add_argument("--representatives-of", help="从该分组讨论各组选一名愿意发言的代表开同场讨论")
    p_run.add_argument("--answerer", help="同场讨论中代表方案方答疑的参会人 persona_id")
    p_run.add_argument("--auto-adopt-amendments", action="store_true")
    p_run.add_argument("--backend", choices=["mock", "openai"], default="mock")
    p_run.add_argument("--pool", action="store_true", help="按 model_assignment.json 使用 persona_pool")
    p_run.add_argument("--tier", default=None, help="单模型档位（非 --pool 时生效，默认 tier-economy）")
    p_run.add_argument("--moderator-tier", default=None, help="AI 主持人的模型档位，默认取模型配置的 moderator_tier")
    p_run.add_argument("--models", type=Path, default=ROOT / "config" / "model_tiers.yaml")
    p_run.add_argument("--max-calls", type=int, default=None, help="单次场次硬预算调用上限")
    p_run.add_argument("--rpm", type=float, default=None, help="每分钟请求上限")
    p_run.add_argument("--replay", action="store_true", help="回放既有录制，不发新模型请求")
    p_run.add_argument("--dry-run", action="store_true", help="仅估算调用次数与规模建议，不执行")
    p_run.add_argument("--seed", type=int, default=42)

    serve_cmd = sub.add_parser("serve", help="启动本地 Web 观察与操作界面")
    serve_cmd.add_argument("--dir", required=True, type=Path, help="项目工作区、单次运行目录或包含多个目录的根目录")
    serve_cmd.add_argument("--personas", type=Path, default=None, help="可选：人物库目录（若省略则自动查找 <dir>/lib）")
    serve_cmd.add_argument("--models", type=Path, default=ROOT / "config/model_tiers.yaml", help="人物库使用的模型配置")
    serve_cmd.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    serve_cmd.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")

    args = ap.parse_args(argv)

    if args.cmd == "probe":
        if args.concurrency < 1 or (args.rpm is not None and args.rpm <= 0) or args.max_calls < 1:
            ap.error("--concurrency、--max-calls 至少为 1，--rpm 必须大于 0")
        if args.pool == (args.tier is not None) and args.backend == "openai":
            ap.error("--backend openai 时 --tier 与 --pool 必须且只能给一个")
        try:
            probes = load_probes(args.probes)
            personas = load_personas(args.personas)[:args.limit]
            assignments, common = None, dict(
                recording=args.out / "recording.jsonl", replay=args.replay, max_calls=args.max_calls,
                requests_per_minute=args.rpm)
            models_cfg = yaml.safe_load(args.models.read_text(encoding="utf-8"))
            if args.pool:
                document = json.loads((args.personas / "model_assignment.json").read_text(encoding="utf-8"))
                assignments = {p["persona_id"]: document["assignments"][p["persona_id"]] for p in personas}
                tiers_by = {item["member"]: item["tier"] for item in models_cfg["persona_pool"]
                            if item["member"] in set(assignments.values())}
                if set(tiers_by) != set(assignments.values()):
                    raise ValueError("model_assignment.json 里有不在 persona_pool 中的 member")
                backends = {}
                for member, tier in tiers_by.items():
                    if args.backend == "openai":
                        backends[member] = from_tier(models_cfg, tier, require_key=not args.replay)
                    else:
                        backends[member] = MockBackend()
                        backends[member].model_id = f"mock:{member}"
                gateway = Gateway(backends=backends, tiers_by=tiers_by, params_by={
                    member: getattr(backend, "key_params", {}) for member, backend in backends.items()}, **common)
            else:
                backend = (from_tier(models_cfg, args.tier, require_key=not args.replay)
                           if args.backend == "openai" else MockBackend())
                gateway = Gateway(backend, params=getattr(backend, "key_params", None), **common)
        except (ValueError, KeyError, FileNotFoundError) as error:
            print(f"错误：{error}", file=sys.stderr)
            return 2
        try:
            rows = run_probes(personas, probes, gateway, seed=args.seed, as_of_date=args.as_of, sessions=args.sessions,
                              assignments=assignments, concurrency=args.concurrency)
        except (BackendError, BudgetExceeded, Stopped) as error:
            print(f"中断：{error}\n已完成的 {gateway.recorded_calls} 次调用留在录制里，原样重跑会从断点接着做，不重复计费。",
                  file=sys.stderr)
            return 1
        groups = None
        if args.frame is not None:
            frame = yaml.safe_load(args.frame.read_text(encoding="utf-8"))
            groups = {p["persona_id"]: segment_of(p, frame) for p in personas}
        report = score(rows, personas, groups)
        report["notice"], report["live_calls"], report["usage"] = NOTICE, gateway.live_calls, gateway.usage
        (args.out / "probe_answers.jsonl").write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows), encoding="utf-8")
        (args.out / "probe_report.json").write_text(
            json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        print("persona_id\ttrait_recovery\tretest\tdistinct\tinvalid")
        for pid, entry in report["personas"].items():
            print(f"{pid}\t{entry['trait_recovery']}\t{entry.get('retest_consistency')}\t{entry['distinctiveness']}\t{entry['invalid']}")
        print("separability\t" + "\t".join(f"{dim}={value}" for dim, value in report["separability"].items()))
        print(f"usage\tlive_calls={gateway.live_calls}\trecorded_calls={gateway.recorded_calls}")
        return 0

    if args.cmd == "expert-exam":
        if args.concurrency < 1 or (args.rpm is not None and args.rpm <= 0):
            ap.error("--concurrency 至少为 1，--rpm 必须大于 0")
        if not args.estimate and args.out is None:
            ap.error("须给 --out，或用 --estimate 只看调用次数")
        out = args.out / args.exam if args.out else None  # 各套考题分开存，录制和上限互不影响
        try:
            domain, personas = load_domain(args.domain, args.exam), load_personas(args.domain / "personas")
            calls, bare = len(exam_jobs(domain, personas)), len(personas) * len(domain["questions"])
            print(f"{len(personas)} 位专家 × {len(domain['questions'])} 题：无资料 {bare} 次，"
                  f"查得到资料的再答 {calls - bare} 次，共 {calls} 次调用")
            if args.estimate:
                return 0
            live = args.backend == "openai" and not args.replay
            if live and args.max_calls is None or args.max_calls is not None and args.max_calls < calls:
                raise ValueError(f"--max-calls 须明确给出且不少于 {calls}")
            models_cfg = yaml.safe_load(args.models.read_text(encoding="utf-8"))
            document = json.loads((args.domain / "personas" / "model_assignment.json").read_text(encoding="utf-8"))
            assignments = {p["persona_id"]: document["assignments"][p["persona_id"]] for p in personas}
            tiers_by = {item["member"]: item["tier"] for item in models_cfg["persona_pool"]
                        if item["member"] in set(assignments.values())}
            if set(tiers_by) != set(assignments.values()):
                raise ValueError("model_assignment.json 里有不在 persona_pool 中的 member")
            backends = {}
            for member, tier in tiers_by.items():
                if args.backend == "openai":
                    backends[member] = from_tier(models_cfg, tier, require_key=live)
                    backends[member].max_retries = 0  # 重试也计费，会让实际请求数超过上限
                    backends[member].truncated_as_empty = True
                else:
                    backends[member] = MockBackend()
                    backends[member].model_id = f"mock:{member}"
            gateway = Gateway(backends=backends, tiers_by=tiers_by,
                              recording=out / f"recording.{args.backend}.jsonl",  # 离线演练不占真实调用的上限
                              replay=args.replay, max_calls=args.max_calls, requests_per_minute=args.rpm)
        except (ValueError, KeyError, FileNotFoundError) as error:
            print(f"错误：{error}", file=sys.stderr)
            return 2
        try:
            rows = run_exam(domain, personas, gateway, seed=args.seed, assignments=assignments,
                            concurrency=args.concurrency)
        except (BackendError, BudgetExceeded, Stopped, ReplayMiss) as error:
            print(f"中断：{error}\n已完成的 {gateway.recorded_calls} 次调用留在录制里，原样重跑会从断点接着做。",
                  file=sys.stderr)
            return 1
        report = score_exam(rows, domain)
        report.update(notice=NOTICE, backend=args.backend, live_calls=gateway.live_calls, usage=gateway.usage)
        out.mkdir(parents=True, exist_ok=True)
        (out / "exam_answers.jsonl").write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows), encoding="utf-8")
        (out / "exam_report.json").write_text(
            json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        if args.backend == "mock":
            print(MOCK_WARNING)
        print(f"全部答“有问题”也能判对 {report['always_problem_baseline']}/{report['questions']}")
        print("persona_id\t资料\t题数\t判断对\t类型也对\t误报\t漏报\t拿不准\t无效\t编造编号")
        for pid, entry in report["experts"].items():
            for condition, label in (("closed", "无"), ("open", "有")):
                t = entry[condition]
                print("\t".join(map(str, (pid, label, t["n"], t["verdict_right"], t["full"], t["false_alarm"], t["missed"],
                                          t["unsure"], t["invalid"], t["fake_citations"]))))
            print(f"{pid}\t有资料后变对 {entry['improved']}，变错 {entry['worsened']}")
        return 0

    if args.cmd == "assign-models":
        try:
            models_cfg = yaml.safe_load(args.models.read_text(encoding="utf-8"))
            pool = models_cfg.get("persona_pool")
            if not isinstance(pool, list) or not pool:
                raise ValueError("模型配置必须包含非空 persona_pool")
            members = [item["member"] for item in pool]
            weights = {item["member"]: item.get("weight", 1) for item in pool}
            personas = load_personas(args.personas)
            frame = yaml.safe_load(args.frame.read_text(encoding="utf-8"))
            assignment_path = args.personas / "model_assignment.json"
            previous = {}
            if assignment_path.exists():
                document = json.loads(assignment_path.read_text(encoding="utf-8"))
                if (not isinstance(document, dict) or document.get("version") != 1
                        or not isinstance(document.get("assignments"), dict)):
                    raise ValueError("model_assignment.json 格式无效")
                previous = document["assignments"]
                if any(
                    not isinstance(pid, str) or not isinstance(member, str)
                    for pid, member in previous.items()
                ):
                    raise ValueError("model_assignment.json 格式无效")
            assignments = assign_models(personas, frame, members, previous, args.seed, weights=weights)
        except (KeyError, TypeError, ValueError) as error:
            print(f"错误：{error}", file=sys.stderr)
            return 2

        assignment_json = json.dumps(
            {"version": 1, "assignments": assignments}, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=assignment_path.parent,
                prefix=f".{assignment_path.name}.", suffix=".tmp", delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_file.write(assignment_json)
            os.replace(temporary_path, assignment_path)
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink()
                except FileNotFoundError:
                    pass
        counts = Counter()
        for persona in personas:
            segment_id = segment_of(persona, frame)
            counts[(segment_id if segment_id is not None else "_unassigned",
                    assignments[persona["persona_id"]])] += 1
        segments = [segment["segment_id"] for segment in frame["segments"]]
        if any(segment_id == "_unassigned" for segment_id, _ in counts):
            segments.append("_unassigned")
        print("segment_id\tmember\tpersonas")
        for segment_id in segments:
            for member in members:
                print(f"{segment_id}\t{member}\t{counts[(segment_id, member)]}")
        kept = sum(pid in previous and previous[pid] in members for pid in assignments)
        paused = sum(pid in previous and previous[pid] not in members for pid in assignments)
        print(f"assignments\tkept={kept}\tnew={len(assignments) - kept - paused}\tpaused={paused}")
        return 0

    if args.cmd == "tags":
        personas = load_personas(args.personas)
        by_pid = {p["persona_id"]: p for p in personas}
        if args.add or args.remove:
            if not args.persona_id:
                print("错误：使用 --add 或 --remove 时必须指定 --persona-id", file=sys.stderr)
                return 2
            if args.persona_id not in by_pid:
                print(f"错误：人物 {args.persona_id} 不存在于 {args.personas}", file=sys.stderr)
                return 2
            update_manual_tags(args.personas, args.persona_id, add=args.add, remove=args.remove)
        idx = build_tag_index(personas, personas_dir=args.personas, history_paths=args.history)
        if args.persona_id:
            if args.persona_id not in idx:
                print(f"错误：人物 {args.persona_id} 不存在于 {args.personas}", file=sys.stderr)
                return 2
            out_doc = {"notice": NOTICE, "persona_id": args.persona_id, "tags": idx[args.persona_id]}
        else:
            out_doc = {"notice": NOTICE, "count": len(idx), "personas": idx}
        text = json.dumps(out_doc, ensure_ascii=False, indent=2)
        if args.out is not None:
            manual_tags_file = (args.personas / "tags.json").resolve()
            if args.out.resolve() == manual_tags_file:
                print(f"错误：--out 不能指向手工标签文件 {manual_tags_file}，否则会覆盖已保存的手工标签。", file=sys.stderr)
                return 2
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return 0

    if args.cmd == "daily-facts":
        try:
            cards = plan_daily_facts(args.personas, args.facts)
        except (OSError, ValueError, yaml.YAMLError) as e:
            print(f"错误：{e}", file=sys.stderr)
            return 2
        for card in cards:
            print(f"{card['identity']['name']} v{card['provenance']['parent_version']} → v{card['version']}")
        if not args.write or not cards:
            print(f"共 {len(cards)} 人有改动，未写入。")
            return 0
        print(f"已写入 {len(cards)} 人；写入前的人物库留底在 {write_daily_facts(args.personas, cards)}")
        return 0

    if args.cmd == "invite":
        personas = load_personas(args.personas)
        keywords = [k.strip() for k in args.keywords.split(",") if k.strip()] if args.keywords else []
        filters = []
        if args.require or args.any_of or args.exclude:
            filters.append({
                "require": args.require,
                "any_of": args.any_of,
                "exclude": args.exclude,
                "limit": args.filter_limit,
            })
        frame = yaml.safe_load(args.frame.read_text(encoding="utf-8")) if args.frame is not None else None
        assignments = None
        assign_path = args.personas / "model_assignment.json"
        if assign_path.is_file():
            assignments = json.loads(assign_path.read_text(encoding="utf-8")).get("assignments")
        try:
            roster = build_roster(
                personas,
                topic=args.topic,
                keywords=keywords,
                pin=args.pin,
                filters=filters,
                recommend_target_n=args.target_n,
                frame=frame,
                seed=args.seed,
                personas_dir=args.personas,
                history_paths=args.history,
                model_assignments=assignments,
                paused_ids=paused_personas(assignments, args.models),
            )
        except ValueError as e:
            print(f"错误：{e}", file=sys.stderr)
            return 2
        text = json.dumps(roster, ensure_ascii=False, indent=2)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return 0

    if args.cmd == "project":
        try:
            if args.proj_cmd == "init":
                att_spec = json.loads(args.attitude_spec) if args.attitude_spec else None
                role_materials = dict(item.partition("=")[::2] for item in args.role_material)
                if len(role_materials) < len(args.role_material) or not all(v.strip() for v in role_materials.values()):
                    raise ValueError("--role-material 须写成 角色=内容，每个角色只写一次")
                ws = ProjectWorkspace.init(
                    args.dir,
                    project_id=args.project_id,
                    title=args.title,
                    background=args.background,
                    initial_proposal=args.proposal,
                    template=args.template,
                    action_options=args.actions,
                    as_of_date=args.as_of,
                    resolution=args.resolution,
                    attitude_spec=att_spec,
                    personas_dir=str(args.personas) if args.personas else None,
                    experts={"dir": args.experts, "jurisdiction": args.experts_region} if args.experts else None,
                    role_materials=role_materials,
                )
                print(json.dumps({
                    "notice": NOTICE,
                    "project_id": ws.project_id,
                    "root": str(ws.root),
                    "latest_proposal": ws.latest_proposal("main"),
                    "suggested_stages": ws.config.get("suggested_stages", []),
                }, ensure_ascii=False, indent=2))
                return 0

            ws = ProjectWorkspace.open(args.dir)
            if args.proj_cmd == "report":
                text = project_report(ws, args.branch)
                if args.out:
                    if args.out.suffix.lower() != ".md":
                        raise ValueError("报告文件请使用 .md 后缀")
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(text, encoding="utf-8")
                else:
                    print(text)
                return 0
            if args.proj_cmd == "invite":
                personas = load_personas(args.personas)
                keywords = [k.strip() for k in args.keywords.split(",") if k.strip()] if args.keywords else []
                filters = []
                if args.require or args.any_of or args.exclude:
                    filters.append({"require": args.require, "any_of": args.any_of, "exclude": args.exclude})
                frame = yaml.safe_load(args.frame.read_text(encoding="utf-8")) if args.frame else None
                assign_path = args.personas / "model_assignment.json"
                assignments = (
                    json.loads(assign_path.read_text(encoding="utf-8")).get("assignments")
                    if assign_path.is_file() else None
                )
                roster = build_roster(
                    personas,
                    topic=ws.title,
                    history_paths=prior_history(ws),
                    keywords=keywords,
                    pin=args.pin,
                    filters=filters,
                    recommend_target_n=args.target_n,
                    frame=frame,
                    seed=args.seed,
                    personas_dir=args.personas,
                    model_assignments=assignments,
                    paused_ids=paused_personas(assignments, args.models),
                )
                ws.save_roster(roster)
                print(json.dumps(roster, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "fill":
                frame = yaml.safe_load(args.frame.read_text(encoding="utf-8"))
                result = fill_gaps(ws, args.personas, frame, apply=args.apply, refresh=args.refresh,
                                   limit=args.limit, seed=args.seed, max_calls=args.max_calls,
                                   tier=args.tier, models=args.models)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "archive":
                print(json.dumps(archive_project(ws, args.branch, args.out), ensure_ascii=False))
                return 0
            if args.proj_cmd == "inherit":
                print(json.dumps(inherit_project(ws, args.from_archive), ensure_ascii=False))
                return 0

            if args.proj_cmd == "revise":
                prop = ws.add_proposal(
                    args.branch,
                    title=args.title,
                    content=args.content,
                    author_id=args.author,
                    diff_note=args.diff_note,
                )
                print(json.dumps(prop, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "inject":
                res = ws.inject_intervention(
                    args.branch,
                    kind=args.kind,
                    content=args.content,
                    session_id=args.session_id,
                    round_num=args.round,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "fork":
                meta = ws.fork_branch(
                    args.new_branch,
                    from_branch=args.from_branch,
                    at_seq=args.at_seq,
                    reason=args.reason,
                )
                print(json.dumps(meta, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "briefing":
                out = run_briefing_session(
                    ws,
                    session_id=args.session_id,
                    from_session_id=args.from_session,
                    branch_id=args.branch,
                )
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "decide":
                out = run_decision_session(
                    ws,
                    session_id=args.session_id,
                    branch_id=args.branch,
                    source_session_id=args.source_session,
                    resolution=args.resolution,
                    decision_maker_id=args.decision_maker,
                )
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "compare":
                out = ws.compare_branches(args.branch_a, args.branch_b)
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "stability":
                report = run_stability(
                    ws, variant=args.variant, without=args.without, branch=args.branch, out=args.out, personas_dir=args.personas,
                    orders=args.orders, seed=args.seed, backend=args.backend, models=args.models,
                    max_calls=args.max_calls, dry_run=args.dry_run,
                )
                if not args.dry_run:
                    if args.backend == "mock":
                        print(MOCK_WARNING, file=sys.stderr)
                    report.pop("pairs")
                    for item in report["findings"]:
                        item.pop("by_person")
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "model-swap":
                pids, members = ([x.strip() for x in (value or "").split(",") if x.strip()]
                                 for value in (args.participants, args.members))
                report = run_model_swap(
                    ws, out=args.out, branch=args.branch, personas_dir=args.personas, participant_ids=pids,
                    members=members, repeats=args.repeats, seed=args.seed, backend=args.backend,
                    models=args.models, max_calls=args.max_calls, dry_run=args.dry_run,
                )
                if not args.dry_run:
                    if args.backend == "mock":
                        print(MOCK_WARNING, file=sys.stderr)
                    report.pop("answers")
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0

            if args.proj_cmd == "run-session":
                if args.rounds < 1 or args.start_round < 1 or args.groups < 1 or args.steps < 1:
                    raise ValueError("--rounds、--start-round、--groups、--steps 必须至少为 1")
                if args.fanout < 0:
                    raise ValueError("--fanout 不能为负数")
                if args.max_calls is not None and args.max_calls < 1:
                    raise ValueError("--max-calls 必须至少为 1")
                if args.rpm is not None and args.rpm <= 0:
                    raise ValueError("--rpm 必须大于 0")
                pids = [s.strip() for s in args.participants.split(",") if s.strip()] or None
                seed_pids = [s.strip() for s in args.seed_ids.split(",") if s.strip()] or None
                out = execute_project_session(
                    ws,
                    stage_type=args.stage_type,
                    session_id=args.session_id,
                    branch_id=args.branch,
                    personas_dir=args.personas,
                    participant_ids=pids,
                    rounds=args.rounds,
                    start_round=args.start_round,
                    moderator_mode=args.moderator_mode,
                    moderator_style=args.moderator_style,
                    chair_persona_id=args.chair_id,
                    groups_count=args.groups,
                    steps=args.steps,
                    fanout=args.fanout,
                    seed_persona_ids=seed_pids,
                    briefing_session_id=args.briefing_session,
                    representatives_of=args.representatives_of,
                    answerer_id=args.answerer,
                    auto_adopt_amendments=args.auto_adopt_amendments,
                    backend=args.backend,
                    use_pool=args.pool,
                    tier=args.tier,
                    moderator_tier=args.moderator_tier,
                    models_path=args.models,
                    max_calls=args.max_calls,
                    rpm=args.rpm,
                    replay=args.replay,
                    dry_run=args.dry_run,
                    seed=args.seed,
                )
                print(json.dumps(out, ensure_ascii=False, indent=2))
                if not args.dry_run and args.backend == "mock":
                    print(MOCK_WARNING, file=sys.stderr)
                return 0
        except (BackendError, BudgetExceeded, Stopped) as e:
            if args.proj_cmd == "stability":
                print(f"配对中断：{e}\n不能解读未完成的实验。重新运行须使用新目录并重新计费。", file=sys.stderr)
                return 1
            print(f"中断：{e}\n已完成的调用保留在场次录制里，原样重跑可从断点继续，不重复计费。", file=sys.stderr)
            return 1
        except (ValueError, OSError, KeyError, yaml.YAMLError) as e:
            print(f"错误：{e}", file=sys.stderr)
            return 2

    if args.cmd == "serve":
        from mirosim.web.server import serve as run_web_serve

        if not args.dir.is_dir():
            print(f"错误：目录不存在: {args.dir}", file=sys.stderr)
            return 2
        run_web_serve(args.dir, personas_dir=args.personas, host=args.host, port=args.port,
                      models_path=args.models)
        return 0

    if args.cmd == "check-drift":
        personas = load_personas(args.personas)
        frame = yaml.safe_load(args.frame.read_text(encoding="utf-8")) if args.frame is not None else None
        out_doc = {"notice": NOTICE, "library_drift": check_library_drift(personas, frame=frame)}
        if args.run is not None and (args.run / "responses.jsonl").is_file():
            responses = [json.loads(line) for line in (args.run / "responses.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
            members = (
                [json.loads(line) for line in (args.run / "sample.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
                if (args.run / "sample.jsonl").is_file()
                else None
            )
            out_doc["response_realism"] = check_response_realism(responses, sample_members=members)
        text = json.dumps(out_doc, ensure_ascii=False, indent=2)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return 0
    if args.cmd == "skeletons":
        frame = yaml.safe_load(args.frame.read_text(encoding="utf-8"))
        personas = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(args.personas.glob("p_*.json"))]
        behavior_map = yaml.safe_load((ROOT / "config" / "mbti_behavior_map.yaml").read_text(encoding="utf-8"))
        region_config = yaml.safe_load((ROOT / "config" / "region_trait_shift.yaml").read_text(encoding="utf-8"))
        skeletons = draw_skeletons(frame, personas, behavior_map, args.seed,
                                   region_shifts=region_config.get("shifts", []))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text("".join(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n"
                                    for item in skeletons), encoding="utf-8")
        print("segment_id\tn_target\texisting\tnew")
        for segment in frame["segments"]:
            segment_id = segment["segment_id"]
            existing = sum(segment_of(persona, frame) == segment_id for persona in personas)
            new = sum(skeleton["segment_id"] == segment_id for skeleton in skeletons)
            print(f"{segment_id}\t{segment['n']}\t{existing}\t{new}")
        return 0

    if args.cmd == "factory":
        if args.backend == "mock":
            print("错误：人物工厂不支持 --backend mock，请使用 --backend openai。", file=sys.stderr)
            return 2
        resolved_into = args.into.resolve()
        resolved_out = args.out.resolve()
        if (resolved_into == resolved_out or resolved_into in resolved_out.parents
                or resolved_out in resolved_into.parents):
            print("错误：--into 与 --out 不能相同或互相包含。", file=sys.stderr)
            return 2
        if args.concurrency < 1 or (args.rpm is not None and args.rpm <= 0):
            print("错误：--concurrency 至少为 1，--rpm 必须大于 0。", file=sys.stderr)
            return 2
        if args.max_calls is not None and args.max_calls < 1:
            print("错误：--max-calls 必须大于 0。", file=sys.stderr)
            return 2
        if args.per_segment is not None and args.per_segment < 0:
            print("错误：--per-segment 不能小于 0。", file=sys.stderr)
            return 2
        try:
            models_cfg = yaml.safe_load(args.models.read_text(encoding="utf-8"))
            backend = from_tier(models_cfg, args.tier, require_key=not args.replay)
        except ValueError as error:
            print(f"错误：{error}", file=sys.stderr)
            return 2

        frame = yaml.safe_load(args.frame.read_text(encoding="utf-8"))
        all_skeletons = [
            json.loads(line) for line in args.skeletons.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        if args.per_segment is not None:
            selected, segment_counts = [], Counter()
            for skeleton in all_skeletons:
                segment_id = skeleton["segment_id"]
                if segment_counts[segment_id] < args.per_segment:
                    selected.append(skeleton)
                    segment_counts[segment_id] += 1
            all_skeletons = selected

        args.into.mkdir(parents=True, exist_ok=True)
        args.out.mkdir(parents=True, exist_ok=True)
        factory_path = args.out / "factory.json"
        if factory_path.exists():
            factory_meta = json.loads(factory_path.read_text(encoding="utf-8"))
            created_at = factory_meta.get("created_at") if isinstance(factory_meta, dict) else None
            if not isinstance(created_at, str) or not created_at:
                print(f"错误：{factory_path} 缺少有效的 created_at。", file=sys.stderr)
                return 2
        else:
            created_at = date.today().isoformat()
            if args.replay:
                print("注意：回放目录没有 factory.json，创建日期使用今天，产物可能与原运行不同。",
                      file=sys.stderr)
            else:
                factory_path.write_text(
                    json.dumps({"created_at": created_at}, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                    encoding="utf-8",
                )
        try:
            library = load_personas(args.into)
        except FileNotFoundError:
            library = []
        skeletons_to_write = [
            skeleton for skeleton in all_skeletons
            if not (args.into / f"{skeleton['persona_id']}.json").exists()
        ]
        gateway = Gateway(
            backend,
            args.out / "recording.jsonl",
            replay=args.replay,
            params=getattr(backend, "key_params", None),
            max_calls=args.max_calls,
            requests_per_minute=args.rpm,
        )
        try:
            cards, failures = write_personas(
                skeletons_to_write,
                gateway,
                library=library,
                frame=frame,
                created_at=created_at,
                concurrency=args.concurrency,
            )
        except (BackendError, BudgetExceeded, Stopped) as error:
            print(f"中断：{error}\n已完成的 {gateway.recorded_calls} 次调用留在录制里，原样重跑会从断点接着做，不重复计费。",
                  file=sys.stderr)
            return 1

        for card in cards:
            (args.into / f"{card['persona_id']}.json").write_text(
                json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (args.out / "failures.jsonl").write_text(
            "".join(json.dumps(failure, ensure_ascii=False, sort_keys=True) + "\n" for failure in failures),
            encoding="utf-8",
        )
        segment_for_id = {skeleton["persona_id"]: skeleton["segment_id"] for skeleton in skeletons_to_write}
        accepted = Counter(segment_for_id[card["persona_id"]] for card in cards)
        failed = Counter(failure["segment_id"] for failure in failures)
        print("segment_id\taccepted\tfailed")
        for segment in frame["segments"]:
            segment_id = segment["segment_id"]
            print(f"{segment_id}\t{accepted[segment_id]}\t{failed[segment_id]}")
        print(f"usage\tlive_calls={gateway.live_calls}\trecorded_calls={gateway.recorded_calls}"
              f"\tinput_tokens={gateway.usage['input_tokens']}\toutput_tokens={gateway.usage['output_tokens']}")
        return 0

    x = yaml.safe_load(args.experiment.read_text(encoding="utf-8"))
    if args.cmd in ("run-panel", "run-diffusion"):
        if args.concurrency < 1 or (args.rpm is not None and args.rpm <= 0):
            ap.error("--concurrency 至少为 1，--rpm 必须大于 0")
        pool_members = x["models"].get("persona_pool")
        if pool_members is not None:
            models_cfg = yaml.safe_load(args.models.read_text(encoding="utf-8"))
            try:
                configured = {item["member"]: item["tier"] for item in models_cfg.get("persona_pool", [])}
                missing = [member for member in pool_members if member not in configured]
                if missing:
                    raise ValueError(f"model_tiers.yaml persona_pool 缺少 member：{', '.join(missing)}")
                if args.backend == "openai":
                    backends = {
                        member: from_tier(
                            models_cfg, configured[member], temperature=x["models"].get("temperature"),
                            require_key=not args.replay)
                        for member in pool_members
                    }
                    tiers_by = {member: configured[member] for member in pool_members}
                else:
                    backends = {}
                    for member in pool_members:
                        backend = MockBackend()
                        backend.model_id = f"mock:{member}"
                        backends[member] = backend
                    tiers_by = {member: member for member in pool_members}
            except ValueError as e:
                print(f"错误：{e}", file=sys.stderr)
                return 2
            gateway = Gateway(
                recording=args.out / "recording.jsonl",
                backends=backends,
                params_by={member: getattr(backend, "key_params", {}) for member, backend in backends.items()},
                tiers_by=tiers_by,
                replay=args.replay,
                max_calls=x["budget"]["max_calls"],
                max_input_tokens=x["budget"].get("max_input_tokens"),
                max_output_tokens=x["budget"].get("max_output_tokens"),
                requests_per_minute=args.rpm,
            )
        else:
            if args.backend == "openai":
                models_cfg = yaml.safe_load(args.models.read_text(encoding="utf-8"))
                try:
                    backend = from_tier(models_cfg, x["models"]["persona_tier"], temperature=x["models"].get("temperature"),
                                        require_key=not args.replay)
                except ValueError as e:
                    print(f"错误：{e}", file=sys.stderr)
                    return 2
            else:
                backend = MockBackend()
            budget = x["budget"]
            gateway = Gateway(backend, args.out / "recording.jsonl", replay=args.replay, params=getattr(backend, "key_params", None),
                              max_calls=budget["max_calls"], max_input_tokens=budget.get("max_input_tokens"),
                              max_output_tokens=budget.get("max_output_tokens"), requests_per_minute=args.rpm)
        try:
            if args.cmd == "run-panel":
                result = run_panel(args.experiment, args.personas, args.out, gateway, concurrency=args.concurrency,
                                   memory_dir=args.memory)
            else:
                triggers_override = None
                if args.triggers is not None:
                    raw_tr = yaml.safe_load(args.triggers.read_text(encoding="utf-8"))
                    triggers_override = raw_tr["triggers"] if isinstance(raw_tr, dict) and "triggers" in raw_tr else list(raw_tr)
                result = run_diffusion(
                    args.experiment,
                    args.personas,
                    args.out,
                    gateway,
                    concurrency=args.concurrency,
                    memory_dir=args.memory,
                    steps_override=args.steps,
                    fanout_override=args.fanout,
                    triggers_override=triggers_override,
                )
        except (ManifestMismatch, ValueError) as e:
            print(f"错误：{e}", file=sys.stderr)
            return 2
        except (BackendError, BudgetExceeded, Stopped) as e:
            print(f"中断：{e}\n已完成的 {gateway.recorded_calls} 次调用留在录制里，原样重跑会从断点接着做，不重复计费。", file=sys.stderr)
            return 1
        result["live_calls"], result["usage"] = gateway.live_calls, gateway.usage
    elif args.cmd == "report":
        responses = [json.loads(line) for line in (args.run / "responses.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        stimulus = yaml.safe_load((ROOT / x["stimulus"]).read_text(encoding="utf-8"))
        members = [json.loads(line) for line in (args.run / "sample.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        summary_path = args.run / "summary.json"
        if not summary_path.is_file() and (args.run / "diffusion_summary.json").is_file():
            summary_path = args.run / "diffusion_summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        measures_cfg = yaml.safe_load((ROOT / "config" / "measures.yaml").read_text(encoding="utf-8"))
        pack_measures = resolve_pack_measures(measures_cfg, x)
        if args.measure not in pack_measures["measures"]:
            print(f"错误：场景包 {x['pack']} 中没有量表项 {args.measure}", file=sys.stderr)
            return 2
        causal_path = args.run / "causal_graph.jsonl"
        causal_events = (
            [json.loads(line) for line in causal_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if causal_path.is_file()
            else None
        )
        md, quality = render_markdown_report(
            x, stimulus, summary, responses, members, measures_cfg,
            primary_measure=args.measure, validity_level=args.validity, causal_events=causal_events,
        )
        if args.json_quality is not None:
            args.json_quality.parent.mkdir(parents=True, exist_ok=True)
            args.json_quality.write_text(json.dumps({**quality, "notice": NOTICE}, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(md, encoding="utf-8")
        else:
            print(md)
        mock_models = [model["model_id"] for model in summary.get("models", {}).values()]
        if summary.get("model_id") == MockBackend.model_id or any(model.startswith("mock:") for model in mock_models):
            print(MOCK_WARNING, file=sys.stderr)
        return 0
    elif args.cmd == "run-deliberation":
        models_cfg = yaml.safe_load(args.models.read_text(encoding="utf-8"))
        budget = x.get("budget", {})
        pool_members = x.get("models", {}).get("persona_pool")
        if pool_members is not None:
            try:
                configured = {item["member"]: item["tier"] for item in models_cfg.get("persona_pool", [])}
                missing = [member for member in pool_members if member not in configured]
                if missing:
                    raise ValueError(f"model_tiers.yaml persona_pool 缺少 member：{', '.join(missing)}")
                if args.backend == "openai":
                    backends = {
                        member: from_tier(
                            models_cfg, configured[member], temperature=x["models"].get("temperature"),
                            require_key=not args.replay)
                        for member in pool_members
                    }
                    tiers_by = {member: configured[member] for member in pool_members}
                else:
                    backends = {}
                    for member in pool_members:
                        b = MockBackend()
                        b.model_id = f"mock:{member}"
                        backends[member] = b
                    tiers_by = {member: member for member in pool_members}
            except ValueError as e:
                print(f"错误：{e}", file=sys.stderr)
                return 2
            gw = Gateway(
                recording=args.out / "recording.jsonl",
                backends=backends,
                params_by={member: getattr(b, "key_params", {}) for member, b in backends.items()},
                tiers_by=tiers_by,
                replay=args.replay,
                max_calls=budget.get("max_calls"),
                max_input_tokens=budget.get("max_input_tokens"),
                max_output_tokens=budget.get("max_output_tokens"),
            )
        else:
            tier = x.get("models", {}).get("persona_tier", "tier-economy")
            try:
                backend = from_tier(models_cfg, tier, require_key=not args.replay) if args.backend == "openai" else MockBackend()
            except ValueError as e:
                print(f"错误：{e}", file=sys.stderr)
                return 2
            gw = Gateway(
                backend,
                args.out / "recording.jsonl",
                replay=args.replay,
                params=getattr(backend, "key_params", None),
                max_calls=budget.get("max_calls"),
                max_input_tokens=budget.get("max_input_tokens"),
                max_output_tokens=budget.get("max_output_tokens"),
            )
        try:
            result = run_deliberation(
                args.experiment,
                args.personas,
                args.out,
                gw,
                variant_id=args.variant,
                rounds=args.rounds,
                participants_n=args.participants,
                panel_run_dir=args.panel_run,
                memory_dir=args.memory,
            )
        except ValueError as e:
            print(f"错误：{e}", file=sys.stderr)
            return 2
        except (BackendError, BudgetExceeded, Stopped) as e:
            print(f"中断：{e}\n已完成的 {gw.recorded_calls} 次调用留在录制里，原样重跑会从断点接着做，不重复计费。", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.backend == "mock":
            print(MOCK_WARNING, file=sys.stderr)
        return 0
    elif args.cmd == "themes":
        responses = [json.loads(line) for line in (args.run / "responses.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        stimulus = yaml.safe_load((ROOT / x["stimulus"]).read_text(encoding="utf-8"))
        cb = yaml.safe_load(args.codebook.read_text(encoding="utf-8")) if args.codebook is not None else None
        coded = code_responses(responses, x["pack"], codebook=cb)
        out_doc = {"notice": NOTICE, "themes": coded}
        causal_path = args.run / "causal_graph.jsonl"
        if causal_path.is_file():
            causal_events = [json.loads(line) for line in causal_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            out_doc["propagation_drift"] = assess_propagation_drift(stimulus, causal_events)
        text = json.dumps(out_doc, ensure_ascii=False, indent=2)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return 0
    else:
        responses = [json.loads(line) for line in (args.run / "responses.jsonl").read_text(encoding="utf-8").splitlines()]
        stimulus = yaml.safe_load((ROOT / x["stimulus"]).read_text(encoding="utf-8"))
        members = [json.loads(line) for line in (args.run / "sample.jsonl").read_text(encoding="utf-8").splitlines()]
        result = contrast_table(responses, stimulus, args.measure, seed=x["design"]["seed"],
                                weights={m["persona_id"]: m["weight"] for m in members})
        summary = json.loads((args.run / "summary.json").read_text(encoding="utf-8"))
        result["sample"] = summary["sample"]
        if "model_id" in summary:
            result["model_id"] = summary["model_id"]
        if "models" in summary:
            result["models"] = summary["models"]
        if args.by_model:
            all_weights = {m["persona_id"]: m["weight"] for m in members}
            result["by_model"] = {}
            for member in summary.get("models", {}):
                model_responses = [response for response in responses if response.get("model_member") == member]
                model_personas = {response["persona_id"] for response in model_responses}
                model_weights = {pid: weight for pid, weight in all_weights.items() if pid in model_personas}
                result["by_model"][member] = contrast_table(
                    model_responses, stimulus, args.measure, seed=x["design"]["seed"], weights=model_weights)
        result["notice"] = NOTICE
    print(json.dumps(result, ensure_ascii=False, indent=2))
    mock_models = [model["model_id"] for model in result.get("models", {}).values()]
    if result.get("model_id") == MockBackend.model_id or any(model.startswith("mock:") for model in mock_models):
        print(MOCK_WARNING, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
