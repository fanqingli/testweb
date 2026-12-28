"""日常事实写入人物卡后每场沿用；没写的人物提示词不变；写错收尾引号的回答能读，没写完的不猜（全离线）。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from mirosim import ROOT
from mirosim.cli import main as cli_main
from mirosim.engines.panel import _parse_reply
from mirosim.persona.render import load_template, system_prompt

PERSONAS = ROOT / "examples" / "personas"
FACT = "每月 59 元，30GB 流量，够用。"


@pytest.fixture
def library(tmp_path: Path) -> Path:
    return Path(shutil.copytree(PERSONAS, tmp_path / "lib"))


def _card(library: Path) -> dict:
    return json.loads(next(iter(sorted(library.glob("p_*.json")))).read_text(encoding="utf-8"))


def _draft(tmp_path: Path, card: dict, facts, name: str | None = None) -> Path:
    path = tmp_path / "facts.yaml"
    entry = {"name": name or card["identity"]["name"], "facts": facts}
    path.write_text(yaml.safe_dump({"personas": {card["persona_id"]: entry}}, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _render(card: dict) -> str:
    cfg = {n: yaml.safe_load((ROOT / "config" / f"{n}.yaml").read_text(encoding="utf-8"))
           for n in ("mbti_behavior_map", "persona_text")}
    return system_prompt(load_template(ROOT, "persona_system"), card, cfg["mbti_behavior_map"], cfg["persona_text"], "2026-12-20")


def _write(library: Path, facts: Path, *extra: str) -> int:
    return cli_main(["daily-facts", "--personas", str(library), "--facts", str(facts), *extra])


def test_draft_is_only_checked_until_write(library: Path, tmp_path: Path) -> None:
    card = _card(library)
    facts = _draft(tmp_path, card, {"手机套餐": FACT})
    assert _write(library, facts) == 0
    assert _card(library) == card and not (library / "versions").exists()


def test_written_facts_reach_the_prompt_and_old_library_is_kept(library: Path, tmp_path: Path) -> None:
    card = _card(library)
    assert _write(library, _draft(tmp_path, card, {"手机套餐": FACT}), "--write") == 0
    new = _card(library)
    assert (new["version"], new["provenance"]["parent_version"]) == (card["version"] + 1, card["version"])
    before, after = _render(card), _render(new)
    assert "日常的实际情况" not in before and f"- 手机套餐：{FACT}" in after
    start, end = after.index("\n【你日常的实际情况】"), after.index("\n【你是怎样的人】")
    assert after[:start] + after[end:] == before
    (backup,) = (library / "versions").iterdir()
    assert _card(backup) == card
    assert {p.name for p in backup.iterdir()} == {p.name for p in PERSONAS.glob("*.json")}


def test_same_topic_is_replaced_and_no_change_writes_nothing(library: Path, tmp_path: Path) -> None:
    card = _card(library)
    _write(library, _draft(tmp_path, card, {"手机套餐": FACT, "常买的牌子": "随便"}), "--write")
    _write(library, _draft(tmp_path, card, {"手机套餐": "换了 39 元的。"}), "--write")
    new = _card(library)
    assert new["situation"]["daily_facts"] == [
        {"topic": "手机套餐", "fact": "换了 39 元的。"}, {"topic": "常买的牌子", "fact": "随便"}]
    _write(library, _draft(tmp_path, card, {"手机套餐": "换了 39 元的。"}), "--write")
    assert _card(library) == new and len(list((library / "versions").iterdir())) == 2


@pytest.mark.parametrize("facts,name", [({"手机套餐": FACT}, "别人"), ({}, None), ({"手机套餐": ""}, None), ({"手机套餐": 59}, None)])
def test_bad_draft_writes_nothing(library: Path, tmp_path: Path, facts, name) -> None:
    card = _card(library)
    assert _write(library, _draft(tmp_path, card, facts, name), "--write") == 2
    assert _card(library) == card and not (library / "versions").exists()


@pytest.mark.parametrize("repeat", ["person", "topic"])
def test_repeated_keys_are_rejected(library: Path, tmp_path: Path, repeat: str) -> None:
    card, facts = _card(library), tmp_path / "facts.yaml"
    person = f"  {card['persona_id']}: {{name: {card['identity']['name']}, facts: {{甲: 一%s}}}}\n"
    facts.write_text("personas:\n" + (person % "" * 2 if repeat == "person" else person % ", 甲: 二"), encoding="utf-8")
    assert _write(library, facts, "--write") == 2
    assert _card(library) == card


def test_shared_facts_can_be_merged_and_overridden(library: Path, tmp_path: Path) -> None:
    card, facts = _card(library), tmp_path / "facts.yaml"
    facts.write_text(f"""shared: &s {{甲: 一, 乙: 二}}
personas:
  {card['persona_id']}:
    name: {card['identity']['name']}
    facts: {{<<: *s, 乙: 三}}
""", encoding="utf-8")
    assert _write(library, facts, "--write") == 0
    assert {f["topic"]: f["fact"] for f in _card(library)["situation"]["daily_facts"]} == {"甲": "一", "乙": "三"}


@pytest.mark.parametrize("a,b,want", [
    ('刷手机",', '懒得多想”', ("刷手机", "懒得多想")),
    ("刷手机',", '差不多"', ("刷手机", "差不多")),
    ('刷手机",', "懒得多想", ("刷手机", "懒得多想")),
    ('刷手机",', "他说“不行”", ("刷手机", "他说“不行”")),
    ('他说"不行"，走了",', "算了”", ('他说"不行"，走了', "算了")),
])
def test_wrong_closing_quote_is_read(a: str, b: str, want) -> None:
    raw = f'```json\n{{\n  "moment": "{a}\n  "understanding": "{b}\n}}\n```'
    assert _parse_reply(raw) == dict(zip(("moment", "understanding"), want))


@pytest.mark.parametrize("raw", [
    '{\n  "moment": "刷手机",\n  "understanding": "说到一半',
    '{\n  "moment": "刷手机",\n  "understanding": "看着像写完了”',
    '{\n  "moment": "刷手机\n  "understanding": "没有逗号"\n}',
    '{"moment": "刷手机", "understanding": "挤在一行”}',
])
def test_unclear_ending_stays_invalid(raw: str) -> None:
    assert _parse_reply(raw) is None
