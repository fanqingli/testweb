"""给人物卡写入日常事实：先整库留底，再写成新版本。"""
from __future__ import annotations

import copy
import json
import shutil
from datetime import date
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from mirosim import ROOT


class _UniqueKeys(yaml.SafeLoader):
    """YAML 里重复的键默认只留最后一个，会悄悄丢掉事实，这里改为报错。"""

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(k, deep=True) for k, _ in node.value]
        for key in keys:
            if keys.count(key) > 1:
                raise ValueError(f"草稿里「{key}」重复出现（第 {node.start_mark.line + 1} 行起）")
        return super().construct_mapping(node, deep)


def plan_daily_facts(library: Path, facts_path: Path) -> list[dict]:
    """核对草稿并返回要写的新版人物卡，不落盘。同主题的旧事实被替换，其余保留；内容没变的人物跳过。"""
    draft = yaml.load(facts_path.read_text(encoding="utf-8"), _UniqueKeys)
    people = draft.get("personas") if isinstance(draft, dict) else None
    if not isinstance(people, dict) or not people:
        raise ValueError(f"{facts_path} 里没有 personas")
    schema = json.loads((ROOT / "schemas" / "persona.schema.json").read_text(encoding="utf-8"))
    cards = []
    for pid, entry in people.items():
        path = library / f"{pid}.json"
        if not path.is_file():
            raise ValueError(f"人物库里没有 {pid}")
        old = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entry, dict) or entry.get("name") != old["identity"]["name"]:
            raise ValueError(f"{pid} 的姓名与人物库不符（人物库：{old['identity']['name']}）")
        new = entry.get("facts")
        if not isinstance(new, dict) or not new:
            raise ValueError(f"{pid} 的 facts 须为「主题: 事实」")
        before = {f["topic"]: f["fact"] for f in old["situation"].get("daily_facts", [])}
        merged = before | new
        if merged == before:
            continue
        card = copy.deepcopy(old)
        card["situation"]["daily_facts"] = [{"topic": t, "fact": f} for t, f in merged.items()]
        card["version"] = old["version"] + 1
        card["provenance"] |= {"parent_version": old["version"], "change_note": f"写入日常事实：{'、'.join(map(str, new))}"}
        for e in Draft202012Validator(schema).iter_errors(card):
            raise ValueError(f"{pid} {'/'.join(map(str, e.absolute_path))}：{e.message}")
        cards.append(card)
    return cards


def write_daily_facts(library: Path, cards: list[dict]) -> Path:
    """留底是写入前的整个人物库，回放旧录制时把 --personas 指向它。"""
    root, n = library / "versions", 1
    while (root / f"{date.today()}-{n}").exists():
        n += 1
    backup = root / f"{date.today()}-{n}"
    backup.mkdir(parents=True)
    for path in library.glob("*.json"):
        shutil.copy2(path, backup / path.name)
    for card in cards:
        path = library / f"{card['persona_id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    return backup
