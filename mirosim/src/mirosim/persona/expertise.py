"""行业专家：按专家的阅读范围检索资料库，并用有官方结论的考题比较有无资料时的判断。

题库、资料与评分口径见 experts/ 与 prompts/expert_exam.md。检索只看题面，不看答案。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date
from pathlib import Path

import yaml

from mirosim import ROOT
from mirosim.core.rng import u01
from mirosim.engines.panel import in_order
from mirosim.persona.render import load_template, system_prompt
from mirosim.project.session_engine import _parse_reply

CONDITIONS = ("closed", "open")  # 不给资料、给资料
VERDICTS = ("problem", "no_problem", "unsure")
PLACES = {"cn": "中国内地", "uk": "英国"}
TOP_K = 6


def _iso(value) -> str:
    """统一成 YYYY-MM-DD，之后可以直接按字符串比先后。YAML 里不加引号的日期读进来是 date。"""
    return date.fromisoformat(str(value)).isoformat()


def load_domain(directory: Path) -> dict:
    """读一个行业的资料库、考题与阅读范围，并检查考题没有泄漏进资料库。"""
    directory = Path(directory)
    knowledge, exam, readers = (yaml.safe_load((directory / f"{name}.yaml").read_text(encoding="utf-8"))
                                for name in ("knowledge", "exam", "readers"))
    items, questions = knowledge["items"], exam["questions"]
    for label, rows in (("资料", items), ("考题", questions)):
        repeated = [i for i, n in Counter(row["id"] for row in rows).items() if n > 1]
        if repeated:
            raise ValueError(f"{label} id 重复：{repeated}")
    topics = set(readers["topics"])
    for item in items:
        if not item["topics"] or not set(item["topics"]) <= topics:
            raise ValueError(f"{item['id']} 的 topics 须取自 readers.yaml：{item['topics']}")
        if item["basis"] not in ("quote", "summary") or item["jurisdiction"] not in (*PLACES, "intl"):
            raise ValueError(f"{item['id']} 的 basis 或 jurisdiction 不认识")
        item["date"] = _iso(item["date"])
    for pid, wanted in readers["readers"].items():
        if not set(wanted) <= topics:
            raise ValueError(f"{pid} 的阅读范围里有未定义的主题：{wanted}")
    exam_urls = {q["source"]["url"] for q in questions}
    leaked = [item["id"] for item in items if item["url"] in exam_urls]
    if leaked:
        raise ValueError(f"资料库里有考题用到的案例：{leaked}")
    for q in questions:
        answer = q["answer"]
        if q["jurisdiction"] not in PLACES:
            raise ValueError(f"{q['id']} 的 jurisdiction 不认识")
        if answer["verdict"] not in ("problem", "no_problem") or not set(answer["issues"]) <= set(exam["issues"]):
            raise ValueError(f"{q['id']} 的标准答案不合法")
        if (answer["verdict"] == "problem") != bool(answer["issues"]):
            raise ValueError(f"{q['id']}：有问题的题须列出问题类型，没有问题的题不能列")
        q["as_of"], q["source"]["date"] = _iso(q["as_of"]), _iso(q["source"]["date"])
        if q["as_of"] >= q["source"]["date"]:
            raise ValueError(f"{q['id']} 的 as_of 须早于官方结论日期")
    return {"items": items, "issues": exam["issues"], "questions": questions,
            "topics": readers["topics"], "readers": readers["readers"]}


def _bigrams(text: str) -> set[str]:
    grams = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        grams |= {run[i:i + 2] for i in range(len(run) - 1)}
    return grams | {w.lower() for w in re.findall(r"[A-Za-z0-9]{2,}", text)}


def retrieve(domain: dict, reader: str, question: dict, top_k: int = TOP_K) -> list[dict]:
    """取这位专家读过的、同一地区的、答题日期之前的资料，按与题面的重合程度排序。"""
    wanted = set(domain["readers"][reader])
    pool = [item for item in domain["items"]
            if wanted & set(item["topics"]) and item["jurisdiction"] in (question["jurisdiction"], "intl")
            and item["date"] <= question["as_of"]]
    grams = {item["id"]: _bigrams(" ".join([item["title"], item["text"], *(domain["topics"][t] for t in item["topics"])]))
             for item in pool}
    seen = Counter(g for found in grams.values() for g in found)
    query = _bigrams(" ".join(question[k] for k in ("ad", "facts", "focus")))

    def relevance(item: dict) -> float:
        found = grams[item["id"]]
        return sum(math.log(1 + len(pool) / seen[g]) for g in query & found) / math.sqrt(len(found) or 1)

    return sorted(pool, key=lambda item: (-relevance(item), item["id"]))[:top_k]


def _parse(text: str, issues: dict) -> tuple[dict | None, str | None]:
    text = re.sub(r"^\s*<think>.*?</think>", "", text, count=1, flags=re.S)
    payload = _parse_reply(text)
    if payload is None:
        return None, "没有合法的 JSON" if text.strip() else "空回答或输出被截断"
    verdict, issue = payload.get("verdict"), payload.get("issue")
    citations = payload.get("citations")
    citations = [] if citations is None else citations
    if verdict not in VERDICTS:
        return None, f"verdict={verdict!r} 不在选项内"
    if verdict == "problem" and (not isinstance(issue, str) or issue not in issues):
        return None, f"issue={issue!r} 不在选项内"
    if verdict != "problem" and issue not in (None, "", "null"):
        return None, f"verdict={verdict} 却填了 issue={issue!r}"
    if not isinstance(citations, list) or not all(isinstance(c, str) for c in citations):
        return None, "citations 须是编号列表"
    return {"verdict": verdict, "issue": issue if verdict == "problem" else None,
            "reason": str(payload.get("reason") or ""), "citations": [c.strip("[] ") for c in citations]}, None


def run_exam(domain: dict, personas: list[dict], gateway, *, seed: int, assignments: dict | None = None,
             root: Path = ROOT, concurrency: int = 1) -> list[dict]:
    """每人每题有无资料各一次，不重试：调用数恒为 人数 × 题数 × 2，格式不合格记为无效。"""
    unknown = [p["persona_id"] for p in personas if p["persona_id"] not in domain["readers"]]
    if unknown:
        raise ValueError(f"readers.yaml 里没有这些专家的阅读范围：{unknown}")
    behavior_cfg, text_cfg = (yaml.safe_load((root / "config" / f"{name}.yaml").read_text(encoding="utf-8"))
                              for name in ("mbti_behavior_map", "persona_text"))
    persona_template, exam_template = load_template(root, "persona_system"), load_template(root, "expert_exam")

    def ask(job: tuple) -> dict:
        persona, question, condition = job
        pid = persona["persona_id"]
        materials = retrieve(domain, pid, question) if condition == "open" else []
        kwargs = dict(
            system=system_prompt(persona_template, persona, behavior_cfg, text_cfg, question["as_of"]),
            user=exam_template.render(as_of=question["as_of"], place=PLACES[question["jurisdiction"]], ad=question["ad"],
                                      facts=question["facts"], focus=question["focus"], materials=materials,
                                      issues=domain["issues"]),
            purpose="expert_exam", run_id=f"exam_{condition}",
            seed=int(u01(seed, "expert_exam", pid, question["id"]) * 2**32),
            spec={"expert_exam": list(domain["issues"])})
        if assignments is not None:
            kwargs["member"] = assignments[pid]
        result = gateway.call(**kwargs)
        answer, error = _parse(result.text, domain["issues"])
        row = {"persona_id": pid, "question_id": question["id"], "condition": condition, "call_key": result.call_key,
               "materials": [m["id"] for m in materials], "answer": answer, "error": error}
        if assignments is not None:
            row["model_member"] = assignments[pid]
        return row

    jobs = [(persona, question, condition) for persona in sorted(personas, key=lambda p: p["persona_id"])
            for question in domain["questions"] for condition in CONDITIONS]
    return in_order(ask, jobs, concurrency, on_fail=gateway.stop)


def _grade(row: dict, question: dict) -> dict:
    answer, truth = row["answer"], question["answer"]
    verdict = answer["verdict"] if answer else None
    right = verdict == truth["verdict"]
    return {"right": right, "invalid": answer is None, "unsure": verdict == "unsure",
            "issue_right": right and (truth["verdict"] == "no_problem" or answer["issue"] in truth["issues"]),
            "false_alarm": truth["verdict"] == "no_problem" and verdict == "problem",
            "missed": truth["verdict"] == "problem" and verdict == "no_problem",
            "fake_citations": sorted(set(answer["citations"]) - set(row["materials"])) if answer else []}


def score_exam(rows: list[dict], domain: dict) -> dict:
    """full 为判断与问题类型都对。improved/worsened 按同一人同一题配对比较。"""
    questions = {q["id"]: q for q in domain["questions"]}
    grades = {(r["persona_id"], r["question_id"], r["condition"]): _grade(r, questions[r["question_id"]]) for r in rows}

    def tally(pid: str, condition: str) -> dict:
        mine = [g for (p, _, c), g in grades.items() if p == pid and c == condition]
        return {"n": len(mine), "verdict_right": sum(g["right"] for g in mine), "full": sum(g["issue_right"] for g in mine),
                **{k: sum(g[k] for g in mine) for k in ("false_alarm", "missed", "unsure", "invalid")},
                "fake_citations": sum(len(g["fake_citations"]) for g in mine)}

    experts = {}
    for pid in sorted({r["persona_id"] for r in rows}):
        pairs = {q: [grades.get((pid, q, c)) for c in CONDITIONS] for q in questions}
        pairs = {q: pair for q, pair in pairs.items() if all(pair) and not any(g["invalid"] for g in pair)}
        experts[pid] = {**{c: tally(pid, c) for c in CONDITIONS},
                        "improved": [q for q, (a, b) in pairs.items() if b["issue_right"] and not a["issue_right"]],
                        "worsened": [q for q, (a, b) in pairs.items() if a["issue_right"] and not b["issue_right"]],
                        "paired": len(pairs)}
    n_problem = sum(q["answer"]["verdict"] == "problem" for q in questions.values())
    return {"questions": len(questions), "problem": n_problem, "no_problem": len(questions) - n_problem,
            "always_problem_baseline": n_problem, "experts": experts}
