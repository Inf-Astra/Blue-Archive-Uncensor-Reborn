#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""按内置的 ``RULES`` 规则，对 ``scripts/ExcelDB_unpacked/*.json`` 执行文本替换。

设计要点
--------
* **数据驱动**：全部替换写在下方 ``RULES`` 表里（不再读取 rule.txt）。一条规则 =
  表 + 字段 + 匹配方式（literal / regex / exact / script）+ 可选 Key 白名单。
* **只改字符串**：写回前校验「每一个被改动的值都来自某条规则」「行数/顺序/字段集合未变」
  「序列化与原文件逐字节一致」，任一不满足就中止、不写文件。
* **幂等**：学院名补全用负向先行断言（已是 `歌赫娜学院` 不会再变 `歌赫娜学院学院`）；
  其余规则是「原文 -> 新文」，重复执行第二次 0 命中。
* **可审计**：``--dry-run`` 只比对；``--report`` 输出逐条前后对照。

覆盖的表（详见 ``--list-rules``）
--------------------------------
LocalizeExcel                 先生(3 Key)、桃信、桃桃朋友、地下市场、快速战斗、
                              等级(9 Key 规则形态 + 23 Key 超范围 + 1 处空格修正)、
                              评级(3 Key)、最小值/最大值(整值)、成员(整值 + 短语表)、
                              自动/菜单(整值)、必杀技能、学院名补全(12 Key)
LocalizeEtcExcel              桃信、桃桃朋友、地下市场
LocalizeSkillExcel            必杀技能
CharacterDialogExcel / CharacterDialogEventExcel / CharacterDialogSubtitleExcel
                              桃信、桃桃朋友、先生(CharacterId 白名单)
AcademyMessangerExcel         桃信、桃桃朋友、地下市场、先生(CharacterId 白名单)
LocalizeCharProfileExcel      第N年 -> N年级、桃信、地下市场、先生
ScenarioScriptExcel           桃信(前面不能是「小」)、桃桃朋友、地下市场，
                              以及按发言人（아스나/카린/아카네/세이아）判断的 先生 -> 主人

用法
----
命令行::

    python scripts/localize_replace.py --list-rules
    python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked --dry-run --report out/report.md
    python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked   # 真正写回
    python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked \
        --tables LocalizeExcel --rules L-SENSEI --dry-run
    python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked --backup-dir work/backup

``--json-dir`` 默认是 ``scripts/ExcelDB_unpacked``；流水线里传入解包目录
``work/ExcelDB_unpacked``。``--force-format`` 在无法逐字节复现原排版时仍强制写回。

在更新流水线里（``scripts/table_update.py``）::

    summary = localize_replace.run_directory(unpacked_dir, report="work/report/localize_replace.md")
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_JSON_DIR = os.path.join(HERE, "ExcelDB_unpacked")

# 每张表的主键字段（用于按 Key 定向替换与报告）
TABLE_ID_FIELD: Dict[str, str] = {
    "LocalizeExcel": "Key",
    "LocalizeEtcExcel": "Key",
    "LocalizeSkillExcel": "Key",
    "CharacterDialogExcel": "CharacterId",
    "CharacterDialogEventExcel": "OriginalCharacterId",
    "CharacterDialogSubtitleExcel": "CharacterId",
    "AcademyMessangerExcel": "CharacterId",
    "LocalizeCharProfileExcel": "CharacterId",
    "ScenarioScriptExcel": "GroupId",
}


# ---------------------------------------------------------------- 规则定义 ----
@dataclass(frozen=True)
class Rule:
    """一条替换规则。

    kind:
        literal  字段内所有 ``old`` 替换成 ``new``
        regex    字段内 ``pattern`` 用 ``repl`` 替换
        exact    仅当字段整值等于 ``old`` 时替换成 ``new``
        script   ScenarioScriptExcel 专用（按 ``;`` 分段、按发言人判断），见 apply_script_rules
    fields:
        要处理的字段名元组；``("*",)`` 表示该行所有字符串字段
    keys:
        None = 全表；否则只处理主键在该集合内的行
    """

    id: str
    table: str
    kind: str
    note: str
    fields: Tuple[str, ...] = ("Kr",)
    old: str = ""
    new: str = ""
    pattern: str = ""
    repl: str = ""
    keys: Optional[frozenset] = None

    def __post_init__(self) -> None:
        if self.kind not in {"literal", "regex", "exact", "script"}:
            raise ValueError(f"{self.id}: 未知 kind {self.kind!r}")
        if self.kind == "regex" and not self.pattern:
            raise ValueError(f"{self.id}: regex 规则缺少 pattern")
        if self.kind in {"literal", "exact"} and not self.old:
            raise ValueError(f"{self.id}: literal/exact 规则缺少 old")


K = frozenset  # 简写

# ---- 等级：rule.txt 形态（等级{n} -> Lv.{n}）的 9 个 Key
LEVEL_RULE_KEYS = K({
    1029945371, 2057882901, 1744275228, 628819338, 4175536381,
    1532089779, 2188655192, 3953084252, 3765994902,
})
# ---- 等级：超出 rule 范围的 23 个 Key（裸 等级 / 区间 / 定值），按 Key 定向
LEVEL_EXTRA_KEYS = K({
    811393088, 3331637074, 4107418006, 1517757557, 2580347134, 2337505291,
    2733632040, 3743583277, 1135425457, 138558751, 1910077527, 419177587,
    3772582990, 2415005115, 1896192126, 1007123337, 189349535, 2293460914,
    4263931589, 3796678481, 1372884507, 868929312,
})
# ---- 等级：rule 覆盖但不应修改的 Key
LEVEL_SKIP_KEYS = K({
    1668263055, 295449313, 3435466316, 2874842353,
    3899570927, 1443633166, 1444743907, 3145573079,
})
# ---- 评级 -> RANK（rule.txt 第 12 行）
RANK_KEYS = K({4120206193, 1035203172, 2664709769})
# ---- 先生 -> 主人：LocalizeExcel 的 3 个 Key
SENSEI_KEYS_LOCALIZE = K({211557474, 96680612, 4136338484})
# ---- 先生 -> 主人：对话表的 CharacterId 白名单
SENSEI_CHAR_IDS = K({16001, 13000, 10028, 20019, 26009, 10112, 20001})
# ---- 12 个学院名补全
ACADEMY_KEYS = K({
    404105934, 2978806820, 2206508743, 1843937705, 3997137133, 417290178,
    2224197674, 2877335168, 3736730534, 4226222338, 2940461121, 1563751060,
})
# ---- 剧情播放器的 “自动” 和 “菜单” 按钮（AUTO, MENU）
SCENARIO_BUTTON_KEYS = K({1937866009, 3575702447})

ACADEMY_REPLACEMENTS = [
    ("百鬼夜行", "百鬼夜行联合学院"),
    ("红冬", "红冬联邦学院"),
    ("崔尼蒂", "崔尼蒂综合学院"),
    ("歌赫娜", "歌赫娜学院"),
    ("阿拜多斯", "阿拜多斯高等学院"),
    ("千禧年", "千禧年科技学院"),
    ("阿里乌斯", "阿里乌斯分院"),
    ("山海经", "山海经高等学院"),
    ("瓦尔基丽", "瓦尔基丽警员学院"),
    ("狂猎", "狂猎艺术学院"),
    ("海兰德", "海兰德铁道学院"),
    ("SRT", "SRT特殊学院"),
]
# ---- 成员 -> 学员
# 顺序有意义：长短语必须排在短短语之前（「好感度的成员」「我的成员」在「的成员」之前）
MEMBER_PHRASES = [
    ("是否消耗招募点数兑换成员的神名文字？", "是否消耗招募点数兑换学员的神名文字？"),
    ("是否使用招募点数引进成员？", "是否使用招募点数引进学员？"),
    ("成员加成效果", "学员加成效果"),
    ("好感度的成员", "好感度的学员"),
    ("成员的好感度", "学员的好感度"),
    ("阿拜多斯成员", "阿拜多斯学员"),
    ("阿里乌斯成员", "阿里乌斯学员"),
    ("歌赫娜成员", "歌赫娜学员"),
    ("百鬼夜行成员", "百鬼夜行学员"),
    ("千禧年成员", "千禧年学员"),
    ("红冬成员", "红冬学员"),
    ("山海经成员", "山海经学员"),
    ("崔尼蒂成员", "崔尼蒂学员"),
    ("瓦尔基丽成员", "瓦尔基丽学员"),
    ("海兰德成员", "海兰德学员"),
    ("狂猎成员", "狂猎学员"),
    ("SRT成员", "SRT学员"),
    ("我的成员", "我的学员"),
    ("成员列表", "学员列表"),
    ("成员管理", "学员管理"),
    ("成员名字", "学员名字"),
    ("招募成员", "招募学员"),
    ("成员信息", "学员信息"),
    ("突击成员", "突击学员"),
    ("支援成员", "支援学员"),
    ("成员等级", "学员等级"),
    ("前排成员", "前排学员"),
    ("中排成员", "中排学员"),
    ("后排成员", "后排学员"),
    ("所有成员", "所有学员"),
    ("同名成员", "同名学员"),
    ("掩蔽成员", "掩蔽学员"),
    ("成员技能", "学员技能"),
    ("我方成员", "我方学员"),
    ("该成员", "该学员"),
    ("★成员", "★学员"),
    ("成员栏", "学员栏"),
    ("的成员", "的学员"),
]

RULES: List[Rule] = []

# ============================ LocalizeExcel ============================
RULES += [
    Rule("L-SENSEI", "LocalizeExcel", "literal", "先生 -> 主人（3 个 Key）",
         old="先生", new="主人", keys=SENSEI_KEYS_LOCALIZE),
    Rule("L-MOMO", "LocalizeExcel", "literal", "桃信 -> MomoTalk", old="桃信", new="MomoTalk"),
    Rule("L-MOMOF", "LocalizeExcel", "literal", "桃桃朋友 -> MomoFriends",
         old="桃桃朋友", new="MomoFriends"),
    Rule("L-MARKET", "LocalizeExcel", "literal", "地下市场 -> 黑市", old="地下市场", new="黑市"),
    Rule("L-BATTLE", "LocalizeExcel", "literal", "快速战斗 -> 扫荡", old="快速战斗", new="扫荡"),
    Rule("L-LEVEL-RULE", "LocalizeExcel", "regex",
         "等级{n} -> Lv.{n}",
         pattern=r"等级\{([0-9])\}", repl=r"Lv.{\1}", keys=LEVEL_RULE_KEYS),
    Rule("L-LEVEL-KEYS", "LocalizeExcel", "literal",
         "超出 rule 范围的 23 条：按 Key 定向 等级 -> Lv.",
         old="等级", new="Lv.", keys=LEVEL_EXTRA_KEYS),
    Rule("L-LEVEL-SPECIAL", "LocalizeExcel", "literal",
         "Key 2980494512 等级后多余空格，单独处理",
         old="等级 {2}", new="Lv.{2}", keys=K({2980494512})),
    Rule("L-RANK", "LocalizeExcel", "literal", "评级 -> RANK（3 个 Key）",
         old="评级", new="RANK ", keys=RANK_KEYS),
    Rule("L-MIN", "LocalizeExcel", "exact", "Kr 整值「最小值」-> MIN", old="最小值", new="MIN"),
    Rule("L-MAX", "LocalizeExcel", "exact", "Kr 整值「最大值」-> MAX", old="最大值", new="MAX"),
    Rule("L-MEMBER-VALUE", "LocalizeExcel", "exact", "Kr 整值「成员」-> 学员",
         old="成员", new="学员"),
    Rule("L-AUTO", "LocalizeExcel", "exact", "Kr 整值「自动」-> AUTO", old="自动", new="AUTO", keys=SCENARIO_BUTTON_KEYS),
    Rule("L-MENU", "LocalizeExcel", "exact", "Kr 整值「菜单」-> MENU", old="菜单", new="MENU", keys=SCENARIO_BUTTON_KEYS),
]
for i, (old, new) in enumerate(MEMBER_PHRASES, start=1):
    RULES.append(Rule(f"L-MEMBER-{i:02d}", "LocalizeExcel", "literal",
                      f"成员短语：{old} -> {new}", old=old, new=new))
RULES.append(Rule("L-EXSKILL", "LocalizeExcel", "literal", "必杀技能 -> EX技能",
                  old="必杀技能", new="EX技能"))
RULES.append(Rule("L-EXSKILL-SHORT", "LocalizeExcel", "literal", "必杀 -> EX",
                  old="必杀", new="EX"))
for i, (old, new) in enumerate(ACADEMY_REPLACEMENTS, start=1):
    # 负向先行断言：已经是「歌赫娜学院」时不再补，保证幂等
    rest = new[len(old):]
    RULES.append(Rule(f"L-ACADEMY-{i:02d}", "LocalizeExcel", "regex",
                      f"学院名补全：{old} -> {new}（12 Key）",
                      pattern=re.escape(old) + f"(?!{re.escape(rest)})", repl=new,
                      keys=ACADEMY_KEYS))

# ============================ LocalizeEtcExcel ============================
ETC_FIELDS = ("NameKr", "DescriptionKr")
RULES += [
    Rule("E-MOMO", "LocalizeEtcExcel", "literal", "桃信 -> MomoTalk",
         fields=ETC_FIELDS, old="桃信", new="MomoTalk"),
    Rule("E-MOMOF", "LocalizeEtcExcel", "literal", "桃桃朋友 -> MomoFriends",
         fields=ETC_FIELDS, old="桃桃朋友", new="MomoFriends"),
    Rule("E-MARKET", "LocalizeEtcExcel", "literal", "地下市场 -> 黑市",
         fields=ETC_FIELDS, old="地下市场", new="黑市"),
]

# ============================ LocalizeSkillExcel ============================
SKILL_FIELDS = ("NameKr", "DescriptionKr", "SkillInvokeLocalizeKr")
RULES += [
    Rule("S-EXSKILL", "LocalizeSkillExcel", "literal", "必杀技能 -> EX技能",
         fields=SKILL_FIELDS, old="必杀技能", new="EX技能"),
]

# ============================ CharacterDialog* ============================
for _table, _prefix in (
    ("CharacterDialogExcel", "D"),
    ("CharacterDialogEventExcel", "DE"),
    ("CharacterDialogSubtitleExcel", "DS"),
):
    RULES += [
        Rule(f"{_prefix}-MOMO", _table, "literal", "桃信 -> MomoTalk",
             fields=("LocalizeKR",), old="桃信", new="MomoTalk"),
        Rule(f"{_prefix}-MOMOF", _table, "literal", "桃桃朋友 -> MomoFriends",
             fields=("LocalizeKR",), old="桃桃朋友", new="MomoFriends"),
        Rule(f"{_prefix}-SENSEI-SPECIAL", _table, "literal", "先生 -> 主人（针对柚子（女仆）",
            fields=("LocalizeKR",), old="先，先生", new="主，主人", keys=K({26009})),
        Rule(f"{_prefix}-SENSEI", _table, "literal", "先生 -> 主人（CharacterId 白名单）",
             fields=("LocalizeKR",), old="先生", new="主人", keys=SENSEI_CHAR_IDS),
    ]

# ============================ AcademyMessangerExcel ============================
RULES += [
    Rule("AM-MOMO", "AcademyMessangerExcel", "literal", "桃信 -> MomoTalk",
         fields=("MessageKR",), old="桃信", new="MomoTalk"),
    Rule("AM-MOMOF", "AcademyMessangerExcel", "literal", "桃桃朋友 -> MomoFriends",
         fields=("MessageKR",), old="桃桃朋友", new="MomoFriends"),
    Rule("AM-MARKET", "AcademyMessangerExcel", "literal", "地下市场 -> 黑市",
         fields=("MessageKR",), old="地下市场", new="黑市"),
    Rule("AM-SENSEI", "AcademyMessangerExcel", "literal", "先生 -> 主人（CharacterId 白名单）",
         fields=("MessageKR",), old="先生", new="主人", keys=SENSEI_CHAR_IDS),
]

# ============================ LocalizeCharProfileExcel ============================
RULES += [
    Rule("CP-YEAR", "LocalizeCharProfileExcel", "regex", "第N年 -> N年级（N=1..3）",
         fields=("*",), pattern=r"第([1-3])年", repl=r"\1年级"),
    Rule("CP-MOMO", "LocalizeCharProfileExcel", "literal", "桃信 -> MomoTalk",
         fields=("StatusMessageKr",), old="桃信", new="MomoTalk"),
    Rule("CP-MARKET", "LocalizeCharProfileExcel", "literal", "地下市场 -> 黑市",
         fields=("ProfileIntroductionKr",), old="地下市场", new="黑市"),
    Rule("CP-SENSEI", "LocalizeCharProfileExcel", "literal", "先生 -> 主人",
         fields=("*",), old="先生", new="主人", keys=SENSEI_CHAR_IDS),
]

# ============================ ScenarioScriptExcel ============================
# 这几条不按字段整体替换，而是逐段解析，见 apply_script_rules()
RULES += [
    Rule("SC-MOMO", "ScenarioScriptExcel", "script",
         "逐段：桃信 -> MomoTalk（前面不能是「小」）", fields=("ScriptKr",)),
    Rule("SC-MOMOF", "ScenarioScriptExcel", "script",
         "逐段：桃桃朋友 -> MomoFriends", fields=("ScriptKr",)),
    Rule("SC-MOMOF-SPECIAL", "ScenarioScriptExcel", "script",
         "逐段：桃桃……朋友 -> Momo……Friends", fields=("ScriptKr",)),
    Rule("SC-MARKET", "ScenarioScriptExcel", "script",
         "逐段：地下市场 -> 黑市", fields=("ScriptKr",)),
    Rule("SC-SENSEI", "ScenarioScriptExcel", "script",
         "逐段：发言人含 아스나/카린/아카네/세이아 时 先生 -> 主人", fields=("ScriptKr",)),
    Rule("SC-SENSEI-ARIS", "ScenarioScriptExcel", "script",
         "逐段：发言人为 아리스 메이드 时 '先生！' -> '主人！'。针对爱丽丝（女仆）的特殊处理", fields=("ScriptKr",)),
]

SCRIPT_SPEAKERS = ("아스나", "카린", "아카네", "세이아")

# 不变量：跑完之后这些 Key 必须仍是原文（防止规则互相踩）
INVARIANTS = [
    (k, "等级{", f"Key {k} 属于「rule 覆盖但不改」清单，仍应保留 等级{{n}}")
    for k in sorted(LEVEL_SKIP_KEYS)
]


# ---------------------------------------------------------------- 文本读写 ----
@dataclass
class Layout:
    """原 JSON 的排版特征，用于逐字节复现。"""

    indent: int = 4
    newline: str = "\r\n"
    trailing_newline: bool = False


def detect_layout(raw: str) -> Layout:
    newline = "\r\n" if "\r\n" in raw else "\n"
    indent = 4
    for line in raw.split(newline)[1:]:
        stripped = line.lstrip(" ")
        if stripped and line != stripped:
            indent = len(line) - len(stripped)
            break
    return Layout(indent=indent, newline=newline, trailing_newline=raw.endswith(newline))


def dump_like(rows, layout: Layout) -> str:
    text = json.dumps(rows, ensure_ascii=False, indent=layout.indent)
    if layout.newline != "\n":
        text = text.replace("\n", layout.newline)
    if layout.trailing_newline:
        text += layout.newline
    return text


def first_diff(a: str, b: str) -> str:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    ctx = 40
    return (f"偏移 {i}: 原文 {a[max(0, i - ctx):i + ctx]!r}\n"
            f"        重排 {b[max(0, i - ctx):i + ctx]!r}")


# ---------------------------------------------------------------- 规则执行 ----
@dataclass
class Change:
    rule_id: str
    table: str
    key: object
    field: str
    before: str
    after: str
    row: int = -1          # 表内行号（主键可能重复，统计用行号更准）


def iter_targets(row: dict, fields: Sequence[str]):
    """产出 (字段名, 原值)，只处理字符串字段。"""
    if fields == ("*",):
        for name, value in row.items():
            if isinstance(value, str):
                yield name, value
    else:
        for name in fields:
            value = row.get(name)
            if isinstance(value, str):
                yield name, value


def row_in_scope(rule: Rule, row: dict, id_field: str) -> bool:
    return rule.keys is None or row.get(id_field) in rule.keys


def apply_rule(rows: Sequence[dict], rule: Rule, id_field: str) -> List[Change]:
    changes: List[Change] = []
    for idx, row in enumerate(rows):
        if not row_in_scope(rule, row, id_field):
            continue
        for name, value in list(iter_targets(row, rule.fields)):
            if rule.kind == "literal":
                if rule.old not in value:
                    continue
                new = value.replace(rule.old, rule.new)
            elif rule.kind == "exact":
                if value != rule.old:
                    continue
                new = rule.new
            else:  # regex
                new, n = re.subn(rule.pattern, rule.repl, value)
                if not n:
                    continue
            if new != value:
                changes.append(Change(rule.id, rule.table, row.get(id_field), name,
                                      value, new, idx))
                row[name] = new
    return changes


def parse_script_segment(seg: str) -> Optional[Tuple[str, str, str]]:
    """把一条剧本段拆成 (头部, 发言人, 正文)；无法识别时返回 None。

    形态：
        ``3;아스나;03;正文``  / ``#3;아스나;03;正文``  -> 头部 "3;아스나;03;"，发言人 "아스나"
        ``#na;正文``                                  -> 头部 "#na;"，无发言人
        ``[s] 正文``（整段就是正文，无 ``;``）          -> 头部 ""，无发言人
    """
    parts = seg.split(";")
    if len(parts) == 1:
        # 形如 `[s9] “我会用桃信给所有人发通知的！”`：整段就是正文，没有发言人
        return "", "", seg
    if len(parts) == 2:
        if not parts[0].startswith("#"):
            return None                  # 形态不明，保守跳过
        return parts[0] + ";", "", parts[1]
    return parts[0] + ";" + parts[1] + ";", parts[1], ";".join(parts[2:])


def apply_script_rules(rows: Sequence[dict], enabled: Set[str]) -> List[Change]:
    changes: List[Change] = []
    if not enabled:
        return changes
    for idx, row in enumerate(rows):
        text = row.get("ScriptKr")
        if not isinstance(text, str) or not text:
            continue
        rebuilt: List[str] = []
        hit: Set[str] = set()
        for seg in text.split("\n"):
            parsed = parse_script_segment(seg)
            if parsed is None:
                rebuilt.append(seg)
                continue
            head, speaker, body = parsed
            if not body:
                rebuilt.append(seg)
                continue
            new_body = body
            if "SC-MOMO" in enabled:
                candidate = re.sub(r"(?<!小)桃信", "MomoTalk", new_body)
                if candidate != new_body:
                    hit.add("SC-MOMO")
                    new_body = candidate
            if "SC-MOMOF" in enabled:
                candidate = new_body.replace("桃桃朋友", "MomoFriends")
                if candidate != new_body:
                    hit.add("SC-MOMOF")
                    new_body = candidate
            if "SC-MOMOF-SPECIAL" in enabled:
                candidate = new_body.replace("桃桃……朋友", "Momo……Friends")
                if candidate != new_body:
                    hit.add("SC-MOMOF-SPECIAL")
                    new_body = candidate
            if "SC-MARKET" in enabled:
                candidate = new_body.replace("地下市场", "黑市")
                if candidate != new_body:
                    hit.add("SC-MARKET")
                    new_body = candidate
            if "SC-SENSEI" in enabled and any(name in speaker for name in SCRIPT_SPEAKERS):
                candidate = new_body.replace("先生", "主人")
                if candidate != new_body:
                    hit.add("SC-SENSEI")
                    new_body = candidate
            if "SC-SENSEI-ARIS" in enabled and speaker == "아리스 메이드":
                candidate = new_body.replace("先生！", "主人！")
                if candidate != new_body:
                    hit.add("SC-SENSEI-ARIS")
                    new_body = candidate
            rebuilt.append(seg if new_body == body else head + new_body)
        if hit:
            new_text = "\n".join(rebuilt)
            if new_text != text:
                changes.append(Change(",".join(sorted(hit)), "ScenarioScriptExcel",
                                      row.get("GroupId"), "ScriptKr", text, new_text, idx))
                row["ScriptKr"] = new_text
    return changes


# ---------------------------------------------------------------- 主流程 ----
def process_table(
    json_dir: str,
    table: str,
    rules: Sequence[Rule],
    *,
    dry_run: bool,
    force_format: bool,
) -> Tuple[int, List[Change], Set[str], List[str]]:
    """处理单张表，返回 (改动记录数, 改动明细, 命中规则 id 集合, 错误列表)。"""
    path = os.path.join(json_dir, table + ".json")
    if not os.path.isfile(path):
        return 0, [], set(), [f"找不到 {path}"]

    with open(path, encoding="utf-8", newline="") as f:
        raw = f.read()
    rows = json.loads(raw)
    if not isinstance(rows, list):
        return 0, [], set(), [f"{path}: 顶层不是数组，跳过"]

    id_field = TABLE_ID_FIELD[table]
    layout = detect_layout(raw)
    roundtrip = dump_like(rows, layout)
    if roundtrip != raw and not force_format:
        return 0, [], set(), [
            f"{path}: 重新序列化与原文件不一致，拒绝写回（可用 --force-format 强制）\n"
            + first_diff(raw, roundtrip)]

    before_rows = [dict(r) for r in rows]
    changes: List[Change] = []
    plain = [r for r in rules if r.kind != "script"]
    scripts = [r for r in rules if r.kind == "script"]
    for rule in plain:
        changes.extend(apply_rule(rows, rule, id_field))
    if scripts:
        changes.extend(apply_script_rules(rows, {r.id for r in scripts}))

    hit_ids: Set[str] = set()
    for c in changes:
        hit_ids.update(c.rule_id.split(","))
    if not changes:
        return 0, [], hit_ids, []

    # 安全校验：每个被改动的值都必须来自某条规则
    if len(before_rows) != len(rows):
        return 0, [], hit_ids, [f"{path}: 行数变化 {len(before_rows)} -> {len(rows)}"]
    touched = {c.field for c in changes}
    for old, new in zip(before_rows, rows):
        if old.keys() != new.keys():
            return 0, [], hit_ids, [f"{path}: {new.get(id_field)} 字段集合变化"]
        for k in old:
            if old[k] != new[k] and k not in touched:
                return 0, [], hit_ids, [f"{path}: {new.get(id_field)} 非目标字段 {k} 被改动"]

    if not dry_run:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(dump_like(rows, layout))
        with open(tmp, encoding="utf-8", newline="") as f:
            back = json.loads(f.read())
        if back != rows:
            os.remove(tmp)
            return 0, [], hit_ids, [f"{path}: 写回校验失败（回读内容不一致）"]
        os.replace(tmp, path)

    return len({c.row for c in changes}), changes, hit_ids, []


def write_report(path: str, changes: Sequence[Change], per_table: Dict[str, int],
                 rules: Sequence[Rule], hit_ids: Set[str], errors: Sequence[str],
                 dry_run: bool) -> None:
    notes = {r.id: r.note for r in rules}
    per_rule: Dict[str, List[Change]] = {}
    for c in changes:
        for rid in c.rule_id.split(","):
            per_rule.setdefault(rid, []).append(c)

    lines: List[str] = []
    add = lines.append
    add("# localize_replace 执行报告")
    add("")
    add(("**未写盘（dry-run）**" if dry_run else "**已写回**")
        + f"　启用规则 {len(rules)} 条，命中 {len(hit_ids)} 条")
    add("")
    add("## 1. 按规则统计")
    add("")
    add("| 规则 | 说明 | 命中行 | 命中处 |")
    add("|---|---|---|---|")
    for rid, items in per_rule.items():
        add(f"| `{rid}` | {notes.get(rid, '')} | {len({i.row for i in items})} | {len(items)} |")
    add("")
    add("## 2. 按表统计")
    add("")
    add("| 表 | 改动记录数 |")
    add("|---|---|")
    for table, n in sorted(per_table.items()):
        add(f"| {table} | {n} |")
    add("")
    if errors:
        add("## 3. 错误（未写回）")
        add("")
        for e in errors:
            add("- " + e.replace("\n", "\n  "))
        add("")
    no_ops = [r for r in rules if r.id not in hit_ids]
    if no_ops:
        add("## 4. 未命中的规则（数据可能已替换过）")
        add("")
        for rule in no_ops:
            add(f"- `{rule.id}` {rule.note}")
        add("")
    add("## 5. 改动明细")
    add("")
    add("| 规则 | Key | 字段 | 原文 | 替换后 |")
    add("|---|---|---|---|---|")
    for c in changes:
        add("| {} | {} | {} | {} | {} |".format(
            c.rule_id, c.key, c.field,
            c.before.replace("|", "\\|").replace("\n", "\\n"),
            c.after.replace("|", "\\|").replace("\n", "\\n")))
    add("")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def check_invariants(json_dir: str) -> List[str]:
    path = os.path.join(json_dir, "LocalizeExcel.json")
    if not os.path.isfile(path):
        return []
    rows = json.loads(open(path, encoding="utf-8", newline="").read())
    by_key = {r.get("Key"): r.get("Kr", "") for r in rows}
    problems = []
    for key, needle, why in INVARIANTS:
        text = by_key.get(key)
        if text is None:
            continue
        if needle not in text:
            problems.append(f"{why}，实际是 {text!r}")
    return problems


@dataclass
class RunSummary:
    """一次目录级替换的结果，供 CLI 打印与 CI 流水线取统计。"""

    json_dir: str
    rules_total: int
    tables: Dict[str, int] = field(default_factory=dict)      # 表名 -> 改动记录数
    changes: List[Change] = field(default_factory=list)
    hit_rules: Set[str] = field(default_factory=set)
    no_ops: List["Rule"] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)          # 解包目录里不存在的表
    dry_run: bool = False

    @property
    def rows_changed(self) -> int:
        return sum(self.tables.values())

    @property
    def ok(self) -> bool:
        return not self.errors


def run_directory(
    json_dir: str,
    *,
    tables: Optional[Sequence[str]] = None,
    rules: Optional[Sequence[str]] = None,
    dry_run: bool = False,
    report: Optional[str] = None,
    backup_dir: Optional[str] = None,
    force_format: bool = False,
) -> RunSummary:
    """对 ``json_dir`` 下所有相关表执行规则。CI 里由 table_update 调用。"""
    json_dir = os.path.abspath(json_dir)
    summary = RunSummary(json_dir=json_dir, rules_total=0, dry_run=dry_run)
    if not os.path.isdir(json_dir):
        summary.errors.append(f"JSON 目录不存在: {json_dir}")
        return summary

    selected_rules = list(RULES)
    if tables:
        unknown = set(tables) - set(TABLE_ID_FIELD)
        if unknown:
            summary.errors.append(f"未知表: {', '.join(sorted(unknown))}")
            return summary
        selected_rules = [r for r in selected_rules if r.table in set(tables)]
    if rules:
        known = {r.id for r in selected_rules}
        missing = [r for r in rules if r not in known]
        if missing:
            summary.errors.append(f"未知规则: {', '.join(missing)}")
            return summary
        selected_rules = [r for r in selected_rules if r.id in set(rules)]

    summary.rules_total = len(selected_rules)
    by_table: Dict[str, List[Rule]] = {}
    for rule in selected_rules:
        by_table.setdefault(rule.table, []).append(rule)

    if backup_dir and not dry_run:
        os.makedirs(backup_dir, exist_ok=True)

    for table, table_rules in by_table.items():
        if not os.path.isfile(os.path.join(json_dir, table + ".json")):
            # 不同游戏版本的表集合会有出入，缺表只警告，不中断整条流水线
            summary.missing.append(table)
            print(f"[警告] 解包目录里没有 {table}.json，跳过该表的规则")
            continue
        if backup_dir and not dry_run:
            src = os.path.join(json_dir, table + ".json")
            shutil.copy2(src, os.path.join(backup_dir, table + ".json"))
        n, changes, hits, errors = process_table(
            json_dir, table, table_rules, dry_run=dry_run, force_format=force_format,
        )
        summary.errors.extend(errors)
        summary.hit_rules.update(hits)
        if changes:
            summary.tables[table] = n
            summary.changes.extend(changes)

    if not summary.errors:
        for problem in check_invariants(json_dir):
            summary.errors.append(problem)

    summary.no_ops = [r for r in selected_rules if r.id not in summary.hit_rules]

    mode = "DRY-RUN" if dry_run else "APPLY"
    print(f"[{mode}] 规则 {len(selected_rules)} 条，表 {len(by_table)} 张")
    for table, n in sorted(summary.tables.items()):
        print(f"  {table}: {n} 条记录")
    if not summary.tables and not summary.errors:
        print("  没有需要改动的内容（数据已是目标状态）")
    if summary.no_ops:
        print("  未命中规则: " + ", ".join(r.id for r in summary.no_ops))
    for problem in summary.errors:
        print(f"[错误] {problem}", file=sys.stderr)

    if report:
        write_report(report, summary.changes, summary.tables, selected_rules,
                     summary.hit_rules, summary.errors, dry_run)
        print(f"报告: {report}")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="按内置 RULES 规则执行 JSON 文本替换",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--json-dir", default=DEFAULT_JSON_DIR,
                        help=f"包含 *Excel.json 的目录（默认 {DEFAULT_JSON_DIR}）")
    parser.add_argument("--tables", default="", help="只处理指定表，逗号分隔")
    parser.add_argument("--rules", default="", help="只执行指定规则 id，逗号分隔")
    parser.add_argument("--list-rules", action="store_true", help="列出规则后退出")
    parser.add_argument("--dry-run", action="store_true", help="只比对，不写文件")
    parser.add_argument("--report", default="", help="输出 Markdown 报告路径")
    parser.add_argument("--force-format", action="store_true",
                        help="即使无法逐字节复现原排版也强制写回")
    parser.add_argument("--backup-dir", default="", help="写回前把原文件备份到该目录")
    args = parser.parse_args(argv)

    if args.list_rules:
        print(f"{'规则':<16}{'表':<30}{'字段':<36}{'Key':<7}说明")
        for rule in RULES:
            where = ",".join(rule.fields)
            nkeys = "全表" if rule.keys is None else str(len(rule.keys))
            print(f"{rule.id:<16}{rule.table:<30}{where:<36}{nkeys:<7}{rule.note}")
        return 0

    summary = run_directory(
        args.json_dir,
        tables=[t.strip() for t in args.tables.split(",") if t.strip()] or None,
        rules=[t.strip() for t in args.rules.split(",") if t.strip()] or None,
        dry_run=args.dry_run,
        report=args.report or None,
        backup_dir=args.backup_dir or None,
        force_format=args.force_format,
    )
    return 0 if summary.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
