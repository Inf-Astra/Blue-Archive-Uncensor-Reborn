#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""
ExcelDB.db 解包 / 回写工具（适用于 CN 服务器的明文 FlatBuffers 表）。

原理
----
ExcelDB.db 是一个 SQLite 数据库，每张表名为 ``XxxDBSchema``，结构是：

    CREATE TABLE XxxDBSchema ('Id' INTEGER, 'GroupId' INTEGER, 'Bytes' Blob)

* 除 ``Bytes`` 外的列是索引列，供游戏用 SQL 查询（Repository.Select_Id 等）；
* ``Bytes`` 是一条独立的 FlatBuffers 记录，schema 来自 C# dump 里的
  ``namespace FlatData``（类名 ``XxxExcel``）。一条记录就是一个 FlatBuffer
  根表，不是 FlatBuffers 的 ``XxxExcelTable`` 容器。

CN 服的 ExcelDB 数据没有加密：字符串直接以 UTF-8 存放，数字就是普通标量。
本工具直接按 ``dump.cs`` 里的字段类型读写 FlatBuffer，不依赖
``FlatData/dump_wrapper.py`` 与 ``repack_wrapper.py``，原因有两个：

1. 生成器会把不同命名空间的同名枚举混在一起（例如 ``ContentType`` 被
   System.Net 的版本覆盖），遇到新枚举值时 ``Enum(...).name`` 会直接抛异常；
2. 生成器识别列表的规则要求 C# 方法写成 ``=> default;``，而当前 dump.cs 是
   ``{ }``，所以所有 ``X(int j)`` 向量字段都被误生成成标量 ``XLength``。
   例如 ``CharacterDialogExcel.VoiceId`` 实际是 ``uint32[2]``，旧 JSON 里却是
   ``VoiceIdLength: 92``（92 是向量偏移量，不是长度）。直接按这种代码回写
   会把向量槽位写成整数，破坏记录。

对应关系：
    XxxDBSchema  <->  dump.cs 里的 FlatData.XxxExcel  <->  JSON 文件 XxxExcel.json

JSON 是一个数组，每个元素是一条记录（字段顺序与 schema 一致），例如：
    [{"Key": 2476910193, "Kr": "……", "Jp": ""}, ...]

命令
----
仓库里不再内置 ``dump.cs``（49 MB 且随版本漂移）：用 ``scripts/dumpcs_fetch.py`` 从
官方 APK 的 metadata 现做一份裁剪版（约 3.6 MB），再用 ``--dump-cs`` 指过来。
``ExcelDB.db`` / ``dump.cs`` 的默认值是脚本同目录下的同名文件，本仓库通常不存在这两个
文件，建议始终显式传入 ``--db`` / ``--dump-cs``。

    # 解包全部表到目录
    python scripts/exceldb_tool.py unpack --db path/to/ExcelDB.db --dump-cs work/dump.cs \
        --out work/ExcelDB_unpacked --overwrite

    # 只解包几张表
    python scripts/exceldb_tool.py unpack --db path/to/ExcelDB.db --dump-cs work/dump.cs \
        --tables LocalizeExcel,ScenarioScriptExcel

    # 把修改过的 JSON 写回已有的 ExcelDB.db（默认 patch：只改字符串字节）
    python scripts/exceldb_tool.py pack --db path/to/ExcelDB.db --dump-cs work/dump.cs \
        --json-dir work/ExcelDB_unpacked

    # 只检查 JSON 与数据库是否一致，不写库
    python scripts/exceldb_tool.py verify --db path/to/ExcelDB.db --dump-cs work/dump.cs \
        --json-dir work/ExcelDB_unpacked

其它选项：``--tables`` 限定表；``--max-rows N`` 每张表最多处理 N 行；unpack 的
``--overwrite`` / ``--skip-errors``；pack 的 ``--mode patch|rebuild``、``--dry-run``、
``--no-backup``、``--no-verify``、``--match key|rowid``、``--commit-every N``；
verify 的 ``--match``。

写入模式
--------
patch（默认）
    只把变化的字符串追加到 FlatBuffer 末尾，并改写对应字段的 4 字节相对偏移。
    vtable、表体、其它字段和原有布局都不动；原记录没有该字符串槽位时自动退回
    rebuild。适合只改本地化文本。
rebuild
    按 dump.cs 的 schema 整条重新序列化。语义等价，但二进制布局会变。

默认只允许修改字符串字段；要改数字/枚举/列表等结构字段，加
``--allow-structural``（同时建议用 ``--match rowid``，因为索引列本身可能被改掉）。

JSON 与数据库的配对
------------------
默认按索引列（除 Bytes 外的列）分组配对，组内按顺序一一对应；数据库中多出来
的行（JSON 里没有）保持原样不动。``--match rowid`` 则要求行数完全一致，按
rowid 顺序配对，适合要改索引列本身的场合。
"""

from __future__ import annotations

import argparse
import json
import keyword
import re
import shutil
import sqlite3
import struct
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

try:
    import flatbuffers
    from flatbuffers import number_types as fb_number_types
    from flatbuffers import packer as fb_packer
except ImportError:  # pragma: no cover
    raise SystemExit("缺少 flatbuffers，请先执行：pip install flatbuffers")

DEFAULT_OUT = "ExcelDB_unpacked"
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DB = str(SCRIPT_DIR / "ExcelDB.db")
DEFAULT_DUMP_CS = str(SCRIPT_DIR / "dump.cs")

# C# 基础类型 -> 内部 kind
PRIMITIVES = {
    "bool": "bool",
    "byte": "uint8",
    "sbyte": "int8",
    "short": "int16",
    "ushort": "uint16",
    "int": "int32",
    "uint": "uint32",
    "long": "int64",
    "ulong": "uint64",
    "float": "float32",
    "double": "float64",
    "System.Boolean": "bool",
    "System.Byte": "uint8",
    "System.SByte": "int8",
    "System.Int16": "int16",
    "System.UInt16": "uint16",
    "System.Int32": "int32",
    "System.UInt32": "uint32",
    "System.Int64": "int64",
    "System.UInt64": "uint64",
    "System.Single": "float32",
    "System.Double": "float64",
}

INT_KINDS = {"int8", "uint8", "int16", "uint16", "int32", "uint32", "int64", "uint64"}
FLOAT_KINDS = {"float32", "float64"}
SCALAR_KINDS = INT_KINDS | FLOAT_KINDS | {"bool"}

FLAGS = {
    "bool": fb_number_types.BoolFlags,
    "int8": fb_number_types.Int8Flags,
    "uint8": fb_number_types.Uint8Flags,
    "int16": fb_number_types.Int16Flags,
    "uint16": fb_number_types.Uint16Flags,
    "int32": fb_number_types.Int32Flags,
    "uint32": fb_number_types.Uint32Flags,
    "int64": fb_number_types.Int64Flags,
    "uint64": fb_number_types.Uint64Flags,
    "float32": fb_number_types.Float32Flags,
    "float64": fb_number_types.Float64Flags,
}
TYPE_SIZE = {
    "bool": 1,
    "int8": 1,
    "uint8": 1,
    "int16": 2,
    "uint16": 2,
    "int32": 4,
    "uint32": 4,
    "int64": 8,
    "uint64": 8,
    "float32": 4,
    "float64": 8,
}
PREPEND = {
    "bool": "PrependBool",
    "int8": "PrependInt8",
    "uint8": "PrependUint8",
    "int16": "PrependInt16",
    "uint16": "PrependUint16",
    "int32": "PrependInt32",
    "uint32": "PrependUint32",
    "int64": "PrependInt64",
    "uint64": "PrependUint64",
    "float32": "PrependFloat32",
    "float64": "PrependFloat64",
}

# dump.cs 的块结构
_STRUCT_RE = re.compile(
    r"(?ms)^public struct (\w+) : FlatBuffers\.IFlatbufferObject[^\n]*\n\{(.*?)^\}"
)
_ENUM_RE = re.compile(r"(?ms)^public enum (\w+) //[^\n]*\n\{(.*?)^\}")
_ENUM_MEMBER_RE = re.compile(
    r"public static const ([\w.]+) (\w+)(?:\s*=\s*(-?\d+))?;"
)
_ENUM_VALUE_TYPE_RE = re.compile(r"public ([\w.]+) value__;")
_ADD_RE = re.compile(
    r"public static void Add(\w+)\(FlatBuffers\.FlatBufferBuilder builder, "
    r"([\w.<>\[\]]+) (\w+)\)"
)
_START_VECTOR_RE = re.compile(r"public static void Start(\w+)Vector\(")
_ELEMENT_GETTER_RE = re.compile(r"public ([\w.<>\[\]]+) (\w+)\(int j\)")
_START_OBJECT_RE = re.compile(r"StartObject\((\d+)\)")


class SchemaError(RuntimeError):
    """dump.cs 或数据无法按 schema 解析。"""


def log(message: str = "") -> None:
    print(message, flush=True)


def fmt_int(value: int) -> str:
    return f"{value:,}"


def py_name(name: str) -> str:
    """与 lib/compiler.py 的 Utils.convert_name_to_available 保持一致。"""
    if not name:
        return "_"
    if name[0].isdigit():
        name = "_" + name
    if name in keyword.kwlist:
        name += "_"
    return name


def int_like(text: str) -> int | None:
    text = text.strip()
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    return None


@dataclass
class EnumDef:
    name: str
    members: list[tuple[str, int]] = field(default_factory=list)
    underlying: str = "int32"

    def __post_init__(self) -> None:
        self.by_name = dict(self.members)
        # 枚举别名（多个名字对应同一个值）时保留第一个名字，和 Python Enum 行为一致
        self.by_value: dict[int, str] = {}
        for name, value in self.members:
            self.by_value.setdefault(value, name)

    def display(self, value: int) -> str | int:
        return self.by_value.get(value, value)

    def storage(self, value: Any) -> int:
        """JSON 里的枚举（名字 / 数字 / 数字字符串）-> FlatBuffers 里的整数。"""
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            number = int_like(value)
            if number is not None:
                return number
            if value in self.by_name:
                return self.by_name[value]
            raise SchemaError(f"枚举 {self.name} 中不存在值 {value!r}")
        raise SchemaError(f"枚举 {self.name} 需要字符串或整数，得到 {value!r}")


@dataclass
class Field:
    name: str
    kind: str  # string / bool / int32 / ... / enum / struct
    is_list: bool = False
    enum: EnumDef | None = None
    struct: "TableSchema | None" = None

    @property
    def storage_kind(self) -> str:
        if self.kind == "enum":
            return self.enum.underlying  # type: ignore[union-attr]
        return self.kind

    @property
    def is_scalar_string(self) -> bool:
        return self.kind == "string" and not self.is_list


@dataclass
class TableSchema:
    name: str
    fields: list[Field]

    def __post_init__(self) -> None:
        self.index = {f.name: i for i, f in enumerate(self.fields)}

    def __repr__(self) -> str:
        return f"<TableSchema {self.name}: {len(self.fields)} fields>"


class SchemaRegistry:
    """从 dump.cs 解析 FlatData 的 FlatBuffers schema。"""

    def __init__(self, dump_cs: Path) -> None:
        self.dump_cs = dump_cs
        if not dump_cs.is_file():
            raise SchemaError(
                f"找不到 dump.cs：{dump_cs}（本仓库不再内置该文件，"
                f"可先运行 python scripts/dumpcs_fetch.py 从官方 APK 现做一份）"
            )
        self.enums: dict[str, EnumDef] = {}
        self.struct_blocks: dict[str, str] = {}
        self._schemas: dict[str, TableSchema] = {}
        self._parse_dump(dump_cs)
        self.class_names = {
            name
            for name in self.struct_blocks
            if name.endswith("Excel") and not name.endswith("ExcelTable")
        }

    # ---------------------------------------------------------------- 解析 ----
    def _parse_dump(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")

        for name, body in _ENUM_RE.findall(text):
            members = _ENUM_MEMBER_RE.findall(body)
            # 只收 FlatData 命名空间下的枚举；dump.cs 里还有 System.Net 等
            # 同名枚举（例如 ContentType），不能混进来。
            if not members or not any(t.startswith("FlatData.") for t, _, _ in members):
                continue
            if name in self.enums:
                continue
            value_type = _ENUM_VALUE_TYPE_RE.search(body)
            underlying = (
                PRIMITIVES.get(value_type.group(1), "int32") if value_type else "int32"
            )
            values: list[tuple[str, int]] = []
            next_value = 0
            for _type_name, member_name, explicit in members:
                if explicit:
                    next_value = int(explicit)
                values.append((py_name(member_name), next_value))
                next_value += 1
            self.enums[name] = EnumDef(name, values, underlying)

        for name, body in _STRUCT_RE.findall(text):
            self.struct_blocks[name] = body

        if not self.struct_blocks:
            raise SchemaError(f"{path} 中没有解析到任何 FlatBuffers struct")

    # ---------------------------------------------------------------- schema ----
    def _resolve_type(self, type_name: str) -> tuple[str, EnumDef | None, "TableSchema | None"]:
        type_name = type_name.strip()
        if type_name in ("FlatBuffers.StringOffset", "string", "System.String"):
            return "string", None, None
        bare = type_name.removeprefix("FlatData.")
        if bare in PRIMITIVES:
            return PRIMITIVES[bare], None, None
        if bare in self.enums:
            return "enum", self.enums[bare], None
        if bare in self.struct_blocks:
            return "struct", None, self.build(bare)
        raise SchemaError(f"无法解析字段类型 {type_name!r}")

    def build(self, struct_name: str) -> TableSchema:
        if struct_name in self._schemas:
            return self._schemas[struct_name]
        body = self.struct_blocks.get(struct_name)
        if body is None:
            raise SchemaError(f"dump.cs 中没有 struct {struct_name}")

        # 先占位，避免（理论上的）自引用造成无限递归
        schema = TableSchema(struct_name, [])
        self._schemas[struct_name] = schema

        adds = _ADD_RE.findall(body)
        add_names = {name for name, _type, _arg in adds}
        vector_fields = set(_START_VECTOR_RE.findall(body))
        element_types = {
            name: type_name for type_name, name in _ELEMENT_GETTER_RE.findall(body)
        }

        for raw_name, add_type, _arg_name in adds:
            is_list = raw_name in vector_fields
            type_name = add_type
            field_name = raw_name

            # 修正生成器缺陷：X(int j) + AddXLength（没有 AddX）实际是向量 X。
            if (
                not is_list
                and raw_name.endswith("Length")
                and raw_name[:-6] in element_types
                and raw_name[:-6] not in add_names
            ):
                field_name = raw_name[:-6]
                is_list = True

            if is_list:
                type_name = element_types.get(field_name, "")
                if not type_name:
                    raise SchemaError(
                        f"{struct_name}.{field_name} 是列表，但在 dump.cs 中找不到 "
                        f"{field_name}(int j) 元素访问器"
                    )
            kind, enum_def, nested = self._resolve_type(type_name)
            schema.fields.append(
                Field(
                    name=py_name(field_name),
                    kind=kind,
                    is_list=is_list,
                    enum=enum_def,
                    struct=nested,
                )
            )

        m = _START_OBJECT_RE.search(body)
        if m and int(m.group(1)) != len(schema.fields):
            raise SchemaError(
                f"{struct_name}: Add 方法 {len(schema.fields)} 个，但 StartObject("
                f"{m.group(1)})，schema 解析不完整"
            )
        # 占位时 fields 还是空的，这里补上字段名 -> 槽位下标的索引
        schema.index = {f.name: i for i, f in enumerate(schema.fields)}
        return schema

    def class_name_for_table(self, table: str) -> str | None:
        base = table[: -len("DBSchema")] + "Excel" if table.endswith("DBSchema") else table
        if base in self.class_names:
            return base
        lowered = base.lower()
        for name in self.class_names:
            if name.lower() == lowered:
                return name
        return None

    def get_schema(self, class_name: str) -> TableSchema:
        return self.build(class_name)


# ---------------------------------------------------------------- 读 FlatBuffer ----
def root_table(blob: bytes) -> "flatbuffers.table.Table":
    offset = flatbuffers.encode.Get(fb_packer.uoffset, blob, 0)
    return flatbuffers.table.Table(blob, offset)


def default_value(field: Field) -> Any:
    if field.is_list:
        return []
    if field.kind == "string":
        return ""
    if field.kind == "bool":
        return False
    if field.kind == "enum":
        return field.enum.display(0)  # type: ignore[union-attr]
    if field.kind in INT_KINDS:
        return 0
    if field.kind in FLOAT_KINDS:
        return 0.0
    if field.kind == "struct":
        return None
    return None


def read_scalar(tab: "flatbuffers.table.Table", pos: int, field: Field) -> Any:
    if field.kind == "string":
        raw = tab.String(pos)
        return raw.decode("utf-8") if raw else ""
    if field.kind == "enum":
        value = tab.Get(FLAGS[field.enum.underlying], pos)  # type: ignore[union-attr]
        return field.enum.display(int(value))  # type: ignore[union-attr]
    if field.kind == "bool":
        return bool(tab.Get(FLAGS["bool"], pos))
    if field.kind in SCALAR_KINDS:
        return tab.Get(FLAGS[field.kind], pos)
    if field.kind == "struct":
        inner = tab.Indirect(pos)
        return read_table(flatbuffers.table.Table(tab.Bytes, inner), field.struct)  # type: ignore[arg-type]
    raise SchemaError(f"{field.name}: 未知字段类型 {field.kind}")


def read_field(tab: "flatbuffers.table.Table", index: int, field: Field) -> Any:
    offset = tab.Offset(4 + 2 * index)
    if offset == 0:
        return default_value(field)
    field_pos = offset + tab.Pos
    if not field.is_list:
        return read_scalar(tab, field_pos, field)

    length = tab.VectorLen(offset)
    base = tab.Vector(offset)
    if field.kind == "string":
        result = []
        for i in range(length):
            raw = tab.String(base + i * 4)
            result.append(raw.decode("utf-8") if raw else "")
        return result
    if field.kind == "struct":
        return [
            read_table(
                flatbuffers.table.Table(tab.Bytes, tab.Indirect(base + i * 4)),
                field.struct,  # type: ignore[arg-type]
            )
            for i in range(length)
        ]
    kind = field.storage_kind
    size = TYPE_SIZE[kind]
    return [
        read_scalar(tab, base + i * size, field) for i in range(length)
    ]


def read_table(tab: "flatbuffers.table.Table", schema: TableSchema) -> dict:
    return {f.name: read_field(tab, i, f) for i, f in enumerate(schema.fields)}


def decode_record(blob: bytes, schema: TableSchema) -> dict:
    return read_table(root_table(blob), schema)


# ---------------------------------------------------------------- 写 FlatBuffer ----
def storage_scalar(field: Field, value: Any) -> Any:
    if field.kind == "enum":
        return field.enum.storage(value)  # type: ignore[union-attr]
    if field.kind == "bool":
        return bool(value)
    if field.kind in INT_KINDS:
        return int(value)
    if field.kind in FLOAT_KINDS:
        return float(value)
    if field.kind == "string":
        return "" if value is None else str(value)
    return value


def encode_vector(
    builder: "flatbuffers.Builder", field: Field, values: list
) -> int:
    count = len(values)
    if field.kind == "string":
        offsets = [builder.CreateString("" if v is None else str(v)) for v in values]
        builder.StartVector(4, count, 4)
        for offset in reversed(offsets):
            builder.PrependUOffsetTRelative(offset)
        return builder.EndVector()

    if field.kind == "struct":
        offsets = [
            encode_table(builder, field.struct, v if isinstance(v, dict) else {})
            for v in values
        ]
        builder.StartVector(4, count, 4)
        for offset in reversed(offsets):
            builder.PrependUOffsetTRelative(offset)
        return builder.EndVector()

    kind = field.storage_kind
    size = TYPE_SIZE[kind]
    raw = [storage_scalar(field, v) for v in values]
    builder.StartVector(size, count, size)
    prepend = getattr(builder, PREPEND[kind])
    for value in reversed(raw):
        prepend(value)
    return builder.EndVector()


def encode_table(
    builder: "flatbuffers.Builder", schema: TableSchema, record: dict
) -> int:
    children: dict[int, Any] = {}
    for i, f in enumerate(schema.fields):
        value = record.get(f.name)
        if f.is_list:
            children[i] = encode_vector(builder, f, value if value is not None else [])
        elif f.kind == "string":
            children[i] = builder.CreateString("" if value is None else str(value))
        elif f.kind == "struct":
            children[i] = (
                encode_table(builder, f.struct, value) if isinstance(value, dict) else 0  # type: ignore[arg-type]
            )
        else:
            children[i] = storage_scalar(f, value)

    builder.StartObject(len(schema.fields))
    for i, f in enumerate(schema.fields):
        child = children[i]
        if f.is_list or f.kind in ("string", "struct"):
            builder.PrependUOffsetTRelativeSlot(i, child, 0)
        else:
            kind = f.storage_kind
            getattr(builder, f"{PREPEND[kind]}Slot")(i, child, 0)
    return builder.EndObject()


def encode_record_bytes(schema: TableSchema, record: dict) -> bytes:
    builder = flatbuffers.Builder(1024)
    offset = encode_table(builder, schema, record)
    builder.Finish(offset)
    return bytes(builder.Output())


# ------------------------------------------------------------- 原地打补丁 ----
def patch_strings(
    original: bytes,
    schema: TableSchema,
    old_values: dict,
    new_values: dict,
) -> bytes | None:
    """只替换字符串内容，保留 vtable / 表体 / 其它字段的原始布局。

    返回 None 表示无法原地打补丁（改了非字符串字段、原槽位不存在、偏移校验失败），
    调用方应退回整条重建。
    """
    changed = record_diff(schema, old_values, new_values)
    if not changed:
        return original
    if any(not f.is_scalar_string for f in changed):
        return None

    buf = bytearray(original)
    if len(buf) < 8:
        return None
    (root,) = struct.unpack_from("<I", buf, 0)
    if root + 4 > len(buf):
        return None
    (soffset,) = struct.unpack_from("<i", buf, root)
    vtable = root - soffset
    if vtable < 0 or vtable + 4 > len(buf):
        return None
    (vlen,) = struct.unpack_from("<H", buf, vtable)
    if vlen < 4 or vtable + vlen > len(buf):
        return None

    for f in changed:
        i = schema.index[f.name]
        old = "" if old_values.get(f.name) is None else str(old_values[f.name])
        new = "" if new_values.get(f.name) is None else str(new_values[f.name])
        if vtable + 4 + 2 * i + 2 > vtable + vlen:
            return None
        (slot,) = struct.unpack_from("<H", buf, vtable + 4 + 2 * i)
        if slot == 0:
            return None
        field_pos = root + slot
        if field_pos + 4 > len(buf):
            return None
        (uoffset,) = struct.unpack_from("<I", buf, field_pos)
        if uoffset == 0:
            return None
        old_pos = field_pos + uoffset
        if old_pos + 4 > len(buf):
            return None
        (old_len,) = struct.unpack_from("<I", buf, old_pos)
        if old_pos + 4 + old_len > len(buf):
            return None
        if bytes(buf[old_pos + 4 : old_pos + 4 + old_len]).decode("utf-8") != old:
            return None

        raw = new.encode("utf-8")
        while len(buf) % 4:
            buf.append(0)
        new_pos = len(buf)
        buf += struct.pack("<I", len(raw))
        buf += raw
        buf.append(0)
        new_uoffset = new_pos - field_pos
        if not 0 < new_uoffset <= 0xFFFFFFFF:
            return None
        struct.pack_into("<I", buf, field_pos, new_uoffset)

    while len(buf) % 4:
        buf.append(0)
    return bytes(buf)


# ---------------------------------------------------------------- 值转换 ----
def canonical_scalar(field: Field, value: Any) -> Any:
    """JSON 值 -> 与 decode 结果可比较的标准形式（枚举用名字）。"""
    if field.kind == "string":
        return "" if value is None else str(value)
    if field.kind == "bool":
        return bool(value)
    if field.kind == "enum":
        if isinstance(value, str):
            number = int_like(value)
            if number is not None:
                return field.enum.display(number)  # type: ignore[union-attr]
            if value in field.enum.by_name:  # type: ignore[union-attr]
                return value
            raise SchemaError(f"枚举 {field.enum.name} 中不存在值 {value!r}")  # type: ignore[union-attr]
        return field.enum.display(int(value))  # type: ignore[union-attr]
    if field.kind in INT_KINDS:
        return int(value)
    if field.kind in FLOAT_KINDS:
        return float(value)
    if field.kind == "struct":
        if value is None:
            return None
        return canonical_record(field.struct, value, require_all=False)  # type: ignore[arg-type]
    raise SchemaError(f"{field.name}: 未知字段类型 {field.kind}")


def canonical_field(field: Field, value: Any) -> Any:
    if field.is_list:
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            raise SchemaError(f"{field.name}: 需要数组，得到 {value!r}")
        return [canonical_scalar(field, item) for item in value]
    if value is None and field.kind != "string":
        return default_value(field)
    return canonical_scalar(field, value)


def canonical_record(schema: TableSchema, record: dict, require_all: bool = True) -> dict:
    result = {}
    for f in schema.fields:
        if f.name in record:
            result[f.name] = canonical_field(f, record[f.name])
        elif require_all:
            result[f.name] = canonical_field(f, None)
    return result


def scalar_equal(field: Field, a: Any, b: Any) -> bool:
    if field.kind in FLOAT_KINDS:
        try:
            fa, fb = float(a), float(b)
        except (TypeError, ValueError):
            return a == b
        if fa == fb:
            return True
        return abs(fa - fb) <= 1e-6 * max(1.0, abs(fa), abs(fb))
    if field.kind == "struct":
        if not isinstance(a, dict) or not isinstance(b, dict):
            return a == b
        return all(
            values_equal(f, a.get(f.name), b.get(f.name)) for f in field.struct.fields  # type: ignore[union-attr]
        )
    return a == b


def values_equal(field: Field, a: Any, b: Any) -> bool:
    if field.is_list:
        if not isinstance(a, list) or not isinstance(b, list) or len(a) != len(b):
            return False
        return all(scalar_equal(field, x, y) for x, y in zip(a, b))
    return scalar_equal(field, a, b)


def record_diff(schema: TableSchema, old: dict, new: dict) -> list[Field]:
    return [f for f in schema.fields if not values_equal(f, old.get(f.name), new.get(f.name))]


def raw_column_value(field: Field, value: Any) -> Any:
    """数据库索引列要写 FlatBuffers 里的原始值（枚举是整数，不是名字）。"""
    if field.is_list or field.kind == "struct":
        return None
    if field.kind == "enum":
        return field.enum.storage(value)  # type: ignore[union-attr]
    if field.kind == "bool":
        return int(bool(value))
    if field.kind in INT_KINDS:
        return int(value)
    if field.kind in FLOAT_KINDS:
        return float(value)
    if field.kind == "string":
        return "" if value is None else str(value)
    return value


def int_in_float_slot(column_value: Any, float_value: Any) -> bool:
    """少数枚举字段在 dump.cs 里被声明成 float（如 ShopExcel.CategoryType），
    但缓冲和数据库列里存的是整数位模式（4 -> 5.6e-45）。这不是数据错误，
    回写索引列时应保留原来的整数，不要把 4 改成 5.6e-45。"""
    if not isinstance(column_value, int) or isinstance(column_value, bool):
        return False
    if not isinstance(float_value, float):
        return False
    bits = column_value & 0xFFFFFFFF
    return struct.unpack("<f", struct.pack("<I", bits))[0] == float_value


# ---------------------------------------------------------------- 数据库 ----
def table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def table_names(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        if row[0] and row[0].endswith("DBSchema")
    ]


def resolve_filter(names: list[str], wanted: str) -> list[str]:
    if not wanted:
        return list(names)
    tokens = {t.strip() for t in wanted.split(",") if t.strip()}
    result = []
    for name in names:
        stem = name[: -len("DBSchema")] + "Excel" if name.endswith("DBSchema") else name
        short = stem[: -len("Excel")] if stem.endswith("Excel") else stem
        if name in tokens or stem in tokens or short in tokens:
            result.append(name)
    return result


def json_name_for_table(table: str) -> str:
    return (
        table[: -len("DBSchema")] + "Excel.json"
        if table.endswith("DBSchema")
        else table + ".json"
    )


def table_for_json_name(name: str) -> str:
    stem = Path(name).stem
    if stem.endswith("Excel"):
        return stem[: -len("Excel")] + "DBSchema"
    return stem


# ---------------------------------------------------------------- 解包 ----
def write_json_array(path: Path, records: Iterator[dict]) -> int:
    """按 json.dump(indent=4, ensure_ascii=False) 的格式流式写出，控制内存。"""
    count = 0
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[")
        for record in records:
            text = json.dumps(record, ensure_ascii=False, indent=4)
            fh.write("\n" if count == 0 else ",\n")
            fh.write("    " + text.replace("\n", "\n    "))
            count += 1
        fh.write("\n]" if count else "]")
    return count


def cmd_unpack(args: argparse.Namespace, registry: SchemaRegistry) -> int:
    db_path = Path(args.db)
    out_dir = Path(args.out)
    if not db_path.is_file():
        log(f"找不到数据库：{db_path}")
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA cache_size = -131072")
    tables = resolve_filter(table_names(conn), args.tables)
    log("=" * 78)
    log(f"解包 {db_path} -> {out_dir}")
    log(f"表数 {len(tables)} | dump.cs {registry.dump_cs}")
    log("=" * 78)

    total_rows = 0
    failures = 0
    t_all = time.time()
    try:
        for i, table in enumerate(tables, 1):
            class_name = registry.class_name_for_table(table)
            if class_name is None:
                log(f"[{i}/{len(tables)}] {table:<40} [跳过] dump.cs 里没有对应类")
                failures += 1
                continue
            try:
                schema = registry.get_schema(class_name)
            except Exception as exc:
                log(f"[{i}/{len(tables)}] {table:<40} [跳过] {exc}")
                failures += 1
                continue

            rows = conn.execute(
                f'SELECT rowid, Bytes FROM "{table}" ORDER BY rowid'
            ).fetchall()
            errors: list[str] = []
            out_path = out_dir / json_name_for_table(table)
            if out_path.exists() and not args.overwrite:
                log(
                    f"[{i}/{len(tables)}] {table:<40} [跳过] {out_path.name} 已存在"
                    f"（加 --overwrite 覆盖）"
                )
                continue

            def records() -> Iterator[dict]:
                nonlocal total_rows
                for rowid, blob in rows:
                    if not blob:
                        errors.append(f"rowid {rowid}: Bytes 为空")
                        if args.skip_errors:
                            continue
                        raise ValueError(errors[-1])
                    try:
                        value = decode_record(blob, schema)
                    except Exception as exc:
                        errors.append(f"rowid {rowid}: {type(exc).__name__}: {exc}")
                        if args.skip_errors:
                            continue
                        raise
                    total_rows += 1
                    yield value

            t0 = time.time()
            tmp_path = out_path.with_name(out_path.name + ".tmp")
            try:
                count = write_json_array(tmp_path, records())
                tmp_path.replace(out_path)
            except Exception as exc:
                log(f"[{i}/{len(tables)}] {table:<40} [失败] {exc}")
                failures += 1
                continue
            log(
                f"[{i}/{len(tables)}] {table:<40} {fmt_int(count):>7} 行  "
                f"{time.time() - t0:6.1f}s  {out_path.name}"
            )
    finally:
        conn.close()

    log("-" * 78)
    log(f"完成：{fmt_int(total_rows)} 行，用时 {time.time() - t_all:.1f}s，失败/跳过表 {failures}")
    return 0 if failures == 0 else 2


# ---------------------------------------------------------------- 回写 ----
@dataclass
class TableStats:
    table: str
    json: str = ""
    json_rows: int = 0
    db_rows: int = 0
    paired: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0
    patched: int = 0
    rebuilt: int = 0
    missing_in_db: int = 0
    extra_in_db: int = 0
    group_mismatch: int = 0
    column_updates: int = 0
    errors: list[str] = field(default_factory=list)


def load_db_rows(
    conn: sqlite3.Connection,
    table: str,
    schema: TableSchema,
    max_rows: int = 0,
) -> tuple[list[dict], list[str]]:
    """返回 [{rowid, blob, values, columns}]；values 为 None 表示 Bytes 无法解码。"""
    columns = table_columns(conn, table)
    if "Bytes" not in columns:
        return [], [f"{table} 没有 Bytes 列"]
    other = [c for c in columns if c != "Bytes"]
    select = "rowid, Bytes" + "".join(f', "{c}"' for c in other)
    sql = f'SELECT {select} FROM "{table}" ORDER BY rowid'
    if max_rows:
        sql += f" LIMIT {int(max_rows)}"
    rows = []
    for row in conn.execute(sql):
        rowid, blob = row[0], row[1]
        values = None
        if blob:
            try:
                values = decode_record(blob, schema)
            except Exception:
                values = None
        rows.append(
            {
                "rowid": rowid,
                "blob": blob,
                "values": values,
                "columns": dict(zip(other, row[2:])),
            }
        )
    return rows, []


def key_fields_for(schema: TableSchema, columns: list[str]) -> list[Field]:
    return [
        f
        for f in schema.fields
        if f.name in columns and not f.is_list and f.kind != "struct"
    ]


def json_key(record: dict, key_fields: list[Field]) -> tuple:
    key = []
    for f in key_fields:
        if f.name not in record:
            raise SchemaError(f"JSON 记录缺少索引字段 {f.name}")
        key.append(raw_column_value(f, canonical_field(f, record[f.name])))
    return tuple(key)


def pair_rows(
    db_rows: list[dict],
    json_records: list[dict],
    key_fields: list[Field],
    match: str,
    max_rows: int = 0,
) -> tuple[list[tuple[dict, dict]], TableStats]:
    stats = TableStats(table="")
    if match == "rowid":
        if len(db_rows) != len(json_records):
            stats.group_mismatch = 1
            stats.errors.append(
                f"--match rowid 需要行数一致：数据库 {len(db_rows)} 行，JSON {len(json_records)} 条"
            )
            return [], stats
        return list(zip(db_rows, json_records)), stats

    if not key_fields:
        if len(db_rows) != len(json_records):
            stats.group_mismatch = 1
            stats.errors.append(
                f"表没有可用的索引列，且行数不一致：数据库 {len(db_rows)} / JSON {len(json_records)}"
            )
            return [], stats
        return list(zip(db_rows, json_records)), stats

    db_groups: "OrderedDict[tuple, list[dict]]" = OrderedDict()
    for row in db_rows:
        if row["values"] is None:
            continue
        try:
            key = tuple(
                raw_column_value(f, row["values"].get(f.name)) for f in key_fields
            )
        except Exception:
            continue
        db_groups.setdefault(key, []).append(row)

    json_groups: "OrderedDict[tuple, list[dict]]" = OrderedDict()
    for record in json_records:
        key = json_key(record, key_fields)
        json_groups.setdefault(key, []).append(record)

    pairs: list[tuple[dict, dict]] = []
    for key, jrows in json_groups.items():
        drows = db_groups.get(key)
        if not drows:
            stats.missing_in_db += len(jrows)
            if len(stats.errors) < 8:
                stats.errors.append(f"索引 {key} 在数据库中不存在（{len(jrows)} 条）")
            continue
        if len(drows) != len(jrows):
            stats.group_mismatch += 1
            if len(stats.errors) < 8:
                stats.errors.append(
                    f"索引 {key}: 数据库 {len(drows)} 行 vs JSON {len(jrows)} 条，跳过"
                )
            continue
        pairs.extend(zip(drows, jrows))
        if max_rows and len(pairs) >= max_rows:
            pairs = pairs[:max_rows]
            break

    paired_ids = {id(row) for row, _ in pairs}
    stats.extra_in_db = sum(
        1 for row in db_rows if row["values"] is not None and id(row) not in paired_ids
    )
    return pairs, stats


def process_table(
    conn: sqlite3.Connection,
    registry: SchemaRegistry,
    json_path: Path,
    table: str,
    args: argparse.Namespace,
    write: bool,
) -> TableStats:
    stats = TableStats(table=table, json=json_path.name)
    class_name = registry.class_name_for_table(table)
    if class_name is None:
        stats.errors.append(f"dump.cs 里没有 {table} 对应的 Excel 类")
        return stats
    schema = registry.get_schema(class_name)

    try:
        json_records = json.loads(json_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        stats.errors.append(f"读取 JSON 失败：{exc}")
        return stats
    if not isinstance(json_records, list):
        stats.errors.append("JSON 顶层必须是数组")
        return stats
    stats.json_rows = len(json_records)

    db_rows, errs = load_db_rows(conn, table, schema, args.max_rows)
    stats.errors.extend(errs)
    stats.db_rows = len(db_rows)
    if errs:
        return stats

    columns = table_columns(conn, table)
    key_fields = key_fields_for(schema, columns)
    pairs, pair_stats = pair_rows(
        db_rows, json_records, key_fields, args.match, args.max_rows
    )
    stats.group_mismatch = pair_stats.group_mismatch
    stats.missing_in_db = pair_stats.missing_in_db
    stats.extra_in_db = pair_stats.extra_in_db
    stats.errors.extend(pair_stats.errors)
    stats.paired = len(pairs)

    update_cols = [
        f.name
        for f in schema.fields
        if f.name in columns and not f.is_list and f.kind != "struct"
    ]
    unknown_cols = [c for c in columns if c != "Bytes" and c not in schema.index]
    if unknown_cols:
        stats.errors.append(f"数据库列在 schema 中不存在，保持原值：{unknown_cols}")

    set_clause = 'SET "Bytes" = ?' + "".join(f', "{c}" = ?' for c in update_cols)
    sql = f'UPDATE "{table}" {set_clause} WHERE rowid = ?'
    pending: list[tuple] = []
    schema_names = set(schema.index)
    unknown_reported = False

    def flush() -> None:
        if pending and write:
            conn.executemany(sql, pending)
            conn.commit()
        pending.clear()

    for db_row, json_record in pairs:
        old = db_row["values"]
        if old is None:
            stats.skipped += 1
            if len(stats.errors) < 10:
                stats.errors.append(f"rowid {db_row['rowid']}: Bytes 无法解码，跳过")
            continue
        unknown = sorted(set(json_record) - schema_names) if not unknown_reported else []
        if unknown:
            unknown_reported = True
            if len(stats.errors) < 10:
                stats.errors.append(
                    f"rowid {db_row['rowid']}: JSON 中有 schema 未定义的字段，已忽略 {unknown}"
                )
        try:
            new = dict(old)
            for f in schema.fields:
                if f.name in json_record:
                    new[f.name] = canonical_field(f, json_record[f.name])
        except Exception as exc:
            stats.skipped += 1
            if len(stats.errors) < 10:
                stats.errors.append(f"rowid {db_row['rowid']}: {exc}")
            continue

        changed = record_diff(schema, old, new)
        if not changed:
            stats.unchanged += 1
            continue
        if not args.allow_structural and any(not f.is_scalar_string for f in changed):
            stats.skipped += 1
            names = ", ".join(f.name for f in changed if not f.is_scalar_string)
            if len(stats.errors) < 10:
                stats.errors.append(
                    f"rowid {db_row['rowid']}: 改了非字符串字段 [{names}]，"
                    f"未写（需要 --allow-structural）"
                )
            continue

        new_blob = None
        if args.mode == "patch":
            new_blob = patch_strings(db_row["blob"], schema, old, new)
            if new_blob is not None:
                stats.patched += 1
        if new_blob is None:
            try:
                new_blob = encode_record_bytes(schema, new)
            except Exception as exc:
                stats.skipped += 1
                if len(stats.errors) < 10:
                    stats.errors.append(
                        f"rowid {db_row['rowid']}: 重新序列化失败 "
                        f"{type(exc).__name__}: {exc}"
                    )
                continue
            stats.rebuilt += 1

        if args.verify:
            try:
                back = decode_record(new_blob, schema)
            except Exception as exc:
                stats.skipped += 1
                if len(stats.errors) < 10:
                    stats.errors.append(
                        f"rowid {db_row['rowid']}: 回读失败 {type(exc).__name__}: {exc}"
                    )
                continue
            diff = record_diff(schema, back, new)
            if diff:
                stats.skipped += 1
                if len(stats.errors) < 10:
                    stats.errors.append(
                        f"rowid {db_row['rowid']}: 回读校验失败 "
                        f"{[f.name for f in diff]}"
                    )
                continue

        params = [sqlite3.Binary(new_blob)]
        for name in update_cols:
            f = schema.fields[schema.index[name]]
            value = raw_column_value(f, new.get(name))
            current = db_row["columns"].get(name)
            if f.kind in FLOAT_KINDS and int_in_float_slot(current, value):
                value = current
            params.append(value)
            if current != value:
                stats.column_updates += 1
        params.append(db_row["rowid"])
        pending.append(tuple(params))
        stats.updated += 1
        if len(pending) >= args.commit_every:
            flush()

    flush()
    return stats


def cmd_pack(args: argparse.Namespace, registry: SchemaRegistry, write: bool) -> int:
    db_path = Path(args.db)
    json_dir = Path(args.json_dir)
    if not db_path.is_file():
        log(f"找不到数据库：{db_path}")
        return 1
    if not json_dir.is_dir():
        log(f"找不到 JSON 目录：{json_dir}")
        return 1

    json_files = sorted(json_dir.glob("*Excel.json"))
    if args.tables:
        wanted = {t.strip() for t in args.tables.split(",") if t.strip()}
        json_files = [
            p
            for p in json_files
            if p.stem in wanted
            or table_for_json_name(p.name) in wanted
            or p.stem[: -len("Excel")] in wanted
        ]
    if not json_files:
        log(f"{json_dir} 下没有匹配的 *Excel.json")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA cache_size = -131072")
    existing = set(table_names(conn))

    log("=" * 78)
    log(f"{'检查' if not write else '回写'}：{json_dir} -> {db_path}")
    log(
        f"表数 {len(json_files)} | 模式 {args.mode} | 校验 {'开' if args.verify else '关'}"
        f" | 匹配 {args.match}"
        + (" | DRY-RUN" if not write else "")
    )
    log("=" * 78)

    if write and not args.dry_run and not args.no_backup:
        backup = db_path.with_name(f"{db_path.name}.bak.{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(db_path, backup)
        log(f"已备份 -> {backup.name}")

    all_stats: list[TableStats] = []
    t_all = time.time()
    try:
        for i, json_path in enumerate(json_files, 1):
            table = table_for_json_name(json_path.name)
            if table not in existing:
                log(f"[{i}/{len(json_files)}] {json_path.name:<38} [跳过] 数据库中没有 {table}")
                continue
            t0 = time.time()
            try:
                stats = process_table(
                    conn, registry, json_path, table, args, write and not args.dry_run
                )
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                stats = TableStats(table=table, json=json_path.name)
                stats.errors.append(f"{type(exc).__name__}: {exc}")
            all_stats.append(stats)
            log(
                f"[{i}/{len(json_files)}] {json_path.name:<38} "
                f"DB {fmt_int(stats.db_rows):>7} / JSON {fmt_int(stats.json_rows):>7} | "
                f"配对 {fmt_int(stats.paired):>7} 改写 {fmt_int(stats.updated):>7} "
                f"(patch {fmt_int(stats.patched)} / rebuild {fmt_int(stats.rebuilt)}) "
                f"未变 {fmt_int(stats.unchanged):>7} 跳过 {fmt_int(stats.skipped):>5} "
                f"{time.time() - t0:5.1f}s"
            )
            for err in stats.errors[:8]:
                log(f"        - {err}")
            if len(stats.errors) > 8:
                log(f"        ... 另有 {len(stats.errors) - 8} 条")
    finally:
        conn.close()

    log("\n" + "=" * 78)
    log("汇总")
    log("-" * 78)
    log(
        f"{'表':<36}{'DB行':>9}{'JSON':>9}{'配对':>9}{'改写':>9}"
        f"{'未变':>9}{'跳过':>7}{'列修正':>9}"
    )
    total = TableStats(table="total")
    for st in all_stats:
        log(
            f"{st.table:<36}{fmt_int(st.db_rows):>9}{fmt_int(st.json_rows):>9}"
            f"{fmt_int(st.paired):>9}{fmt_int(st.updated):>9}"
            f"{fmt_int(st.unchanged):>9}{fmt_int(st.skipped):>7}"
            f"{fmt_int(st.column_updates):>9}"
        )
        for name in (
            "db_rows", "json_rows", "paired", "updated", "unchanged", "skipped",
            "patched", "rebuilt", "missing_in_db", "extra_in_db", "group_mismatch",
            "column_updates",
        ):
            setattr(total, name, getattr(total, name) + getattr(st, name))
    log("-" * 78)
    log(
        f"{'合计':<36}{fmt_int(total.db_rows):>9}{fmt_int(total.json_rows):>9}"
        f"{fmt_int(total.paired):>9}{fmt_int(total.updated):>9}"
        f"{fmt_int(total.unchanged):>9}{fmt_int(total.skipped):>7}"
        f"{fmt_int(total.column_updates):>9}"
    )
    log(
        f"patch {fmt_int(total.patched)} 行 / rebuild {fmt_int(total.rebuilt)} 行 | "
        f"JSON 有、DB 无 {fmt_int(total.missing_in_db)} 条 | "
        f"DB 有、JSON 无 {fmt_int(total.extra_in_db)} 行 | "
        f"组大小不一致 {fmt_int(total.group_mismatch)} 组"
    )
    log(f"用时 {time.time() - t_all:.1f}s")
    if not write or args.dry_run:
        log("未写入数据库。")
        different = total.updated + total.skipped + total.group_mismatch + total.missing_in_db
        return 0 if different == 0 else 2
    return 0 if total.skipped == 0 and total.group_mismatch == 0 and total.missing_in_db == 0 else 2


# ---------------------------------------------------------------- CLI ----
def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db", default=DEFAULT_DB,
        help="ExcelDB.db 路径（默认脚本同目录的 ExcelDB.db）",
    )
    parser.add_argument(
        "--dump-cs", default=DEFAULT_DUMP_CS,
        help="dump.cs 路径（默认脚本同目录的 dump.cs）",
    )
    parser.add_argument("--tables", default="", help="只处理指定表，逗号分隔")
    parser.add_argument("--max-rows", type=int, default=0, help="每张表最多处理 N 行（试跑）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exceldb_tool.py",
        description="ExcelDB.db 解包 / 回写工具（CN 明文 FlatBuffers）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    unpack = sub.add_parser("unpack", help="把 ExcelDB.db 解包成每表一个 JSON")
    add_common(unpack)
    unpack.add_argument("--out", default=DEFAULT_OUT, help=f"输出目录（默认 {DEFAULT_OUT}）")
    unpack.add_argument("--overwrite", action="store_true", help="覆盖已存在的 JSON")
    unpack.add_argument(
        "--skip-errors", action="store_true", help="单行解码失败时跳过，不中断整表"
    )

    pack = sub.add_parser("pack", help="把修改过的 JSON 写回现有 ExcelDB.db")
    add_common(pack)
    pack.add_argument("--json-dir", required=True, help="包含 *Excel.json 的目录")
    pack.add_argument(
        "--mode", choices=["patch", "rebuild"], default="patch",
        help="patch=只改字符串字节（默认）；rebuild=整条重新序列化",
    )
    pack.add_argument("--dry-run", action="store_true", help="只比对，不写库")
    pack.add_argument("--no-backup", action="store_true", help="写库前不备份")
    pack.add_argument("--no-verify", dest="verify", action="store_false",
                      help="关闭逐行回读校验")
    pack.add_argument("--allow-structural", action="store_true",
                      help="允许修改非字符串字段（数字/枚举/列表）")
    pack.add_argument("--match", choices=["key", "rowid"], default="key",
                      help="JSON 记录与数据库行的配对方式（默认 key=索引列）")
    pack.add_argument("--commit-every", type=int, default=5000, help="每 N 行提交一次")
    pack.set_defaults(verify=True)

    verify = sub.add_parser("verify", help="检查 JSON 与数据库是否一致（不写库）")
    add_common(verify)
    verify.add_argument("--json-dir", required=True, help="包含 *Excel.json 的目录")
    verify.add_argument("--match", choices=["key", "rowid"], default="key",
                        help="配对方式（默认 key）")
    verify.add_argument("--allow-structural", action="store_true", help="兼容参数")
    verify.add_argument("--commit-every", type=int, default=5000, help="兼容参数，无作用")
    verify.set_defaults(
        mode="rebuild", dry_run=True, no_backup=True, verify=True, allow_structural=True
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args(argv)

    dump_cs = Path(args.dump_cs)
    try:
        registry = SchemaRegistry(dump_cs)
    except SchemaError as exc:
        log(str(exc))
        return 1

    if args.command == "unpack":
        return cmd_unpack(args, registry)
    if args.command == "pack":
        return cmd_pack(args, registry, write=True)
    if args.command == "verify":
        return cmd_pack(args, registry, write=False)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
