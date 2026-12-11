# -*- coding: utf-8 -*-
"""国服 `global-metadata.dat` 的获取、解密与解析。

三件事：
1. ``fetch_*``：从官方 APK 里用 HTTP Range 只取 ``global-metadata.dat``（约 15 MiB，不用下 2 GB）；
2. ``restore``：国服 metadata 被"加壳"（magic ``94 43 72 12``），按 cn_metadata_exporter 的
   算法解出来（头部 XOR 0x66、[0x1000,0x5000) 分块 AES-128-CBC、尾部按 64 KiB 块 XOR）；
3. ``Metadata.load``：解析**自定义布局**（头 0x18..0xB8，21 个 (offset,size)），
   暴露 typeDefinitions / fields / methods / parameters / properties / 枚举默认值。

被 ``dumpcs_gen.py``（生成 dump.cs 子集）和 ``table_update.py``（流水线）使用。
"""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ----------------------------------------------------------------- 常量 ----
HOME_URL = "https://bluearchive-cn.com/"
BILI_API = "https://line1-h5-pc-api.biligame.com/game/detail/gameinfo?game_base_id=109864"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

METADATA_ENTRY = "assets/bin/Data/Managed/Metadata/global-metadata.dat"

PROTECTED_MAGIC = bytes([0x94, 0x43, 0x72, 0x12])
RESTORE_IV = bytes(range(2, 18))
KEY_CONSTANT = 0xD96603C0

EOCD_SIG = 0x06054B50
CD_SIG = 0x02014B50
LFH_SIG = 0x04034B50
MAX_EOCD_TAIL = 65535 + 22

# 自定义 metadata 头：0x18..0xB8 每 8 字节 (offset, size)
HEADER_START = 0x18
HEADER_END = 0xB8
HEADER_STRIDE = 0x08
OFF_STRING = 0x18
OFF_EVENTS = 0x20
OFF_PROPERTIES = 0x28
OFF_METHODS = 0x30
OFF_FIELD_DEFAULT_VALUES = 0x40
OFF_FIELD_AND_PARAM_DEFAULT_DATA = 0x48
OFF_PARAMETERS = 0x58
OFF_FIELDS = 0x60
OFF_GENERIC_PARAMETERS = 0x68
OFF_NESTED_TYPES = 0x80
OFF_INTERFACES = 0x88
OFF_INTERFACE_OFFSETS = 0x98
OFF_TYPEDEFS = 0xA0
OFF_IMAGE_RANGES = 0xA8
OFF_ASSEMBLY_SUMMARY = 0xB0

TYPE_DEF_SIZE = 0x58
FIELD_DEF_SIZE = 0x0C
METHOD_DEF_SIZE = 0x24
PARAM_DEF_SIZE = 0x0C
PROPERTY_DEF_SIZE = 0x14
EVENT_DEF_SIZE = 0x18
FIELD_DEFAULT_VALUE_SIZE = 0x0C

UINT_MAX = 0xFFFFFFFF


# ------------------------------------------------------------------ 抓取 ----
def get_apk_url(http, source: str = "official") -> str:
    """官网 JS 里抓 .apk；失败回退 B 站接口。"""
    if source == "bili":
        data = http.get(BILI_API, timeout=30).json()
        link = (data.get("data") or {}).get("android_download_link")
        if not link:
            raise LookupError("B 站接口没有 android_download_link")
        return link
    try:
        html = http.get(HOME_URL, timeout=30).text
        m = re.search(r'<script[^>]+type="module"[^>]+crossorigin[^>]+src="([^"]+)"[^>]*>', html)
        if not m:
            raise LookupError("首页没有 type=module 的 script")
        js = http.get(m.group(1), timeout=30).text
        m2 = re.search(r'http[s]?://[^\s"\'<>]+?\.apk', js)
        if not m2:
            raise LookupError("JS 里没有 .apk 链接")
        return m2.group()
    except (LookupError, OSError, ValueError, TypeError, KeyError) as exc:
        print(f"[警告] 官网路径失败（{exc}），改用 B 站接口", flush=True)
        return get_apk_url(http, "bili")


def _range(http, url: str, start: int, end: int) -> bytes:
    resp = http.get(url, headers={"Range": f"bytes={start}-{end}"}, timeout=300)
    if resp.status_code != 206:
        raise RuntimeError(f"服务器未返回 206（{resp.status_code}），无法按 Range 读取")
    got = resp.headers.get("Content-Range", "")
    m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", got)
    if not m or int(m.group(1)) != start or int(m.group(2)) != end:
        raise RuntimeError(f"Content-Range 不符: {got!r}")
    if len(resp.content) != end - start + 1:
        raise RuntimeError(f"Range 返回 {len(resp.content)} 字节，期望 {end - start + 1}")
    return resp.content


def _zip_entries(http, url: str) -> Tuple[List[dict], int, int]:
    head = http.head(url, timeout=60, allow_redirects=True)
    size = int(head.headers["Content-Length"])
    tail_n = min(size, MAX_EOCD_TAIL)
    tail = _range(http, url, size - tail_n, size - 1)
    off = tail.rfind(struct.pack("<I", EOCD_SIG))
    if off < 0:
        raise RuntimeError("找不到 ZIP EOCD")
    cd_size, cd_offset = struct.unpack_from("<II", tail, off + 12)

    cd = b""
    if size - tail_n <= cd_offset and cd_offset + cd_size <= size:
        cd = tail[cd_offset - (size - tail_n):][:cd_size]
    else:
        step = 1 << 20
        while len(cd) < cd_size:
            a = cd_offset + len(cd)
            b = min(cd_offset + cd_size, a + step) - 1
            cd += _range(http, url, a, b)

    entries: List[dict] = []
    i = 0
    while i + 46 <= len(cd) and struct.unpack_from("<I", cd, i)[0] == CD_SIG:
        (_sig, _vm, _vn, flags, method, _t, _d, crc, csz, usz,
         nlen, elen, clen, _disk, _ia, _ea, lho) = struct.unpack_from("<IHHHHHHIIIHHHHHII", cd, i)
        name = cd[i + 46:i + 46 + nlen].decode("utf-8" if flags & 0x800 else "cp437")
        entries.append({"path": name.replace("\\", "/"), "method": method, "crc": crc,
                        "csz": csz, "usz": usz, "lho": lho})
        i += 46 + nlen + elen + clen
    return entries, cd_size, size


def fetch_metadata(target: str, *, source: str = "official", entry: str = METADATA_ENTRY):
    """只按 Range 取一个条目，返回 (原始受保护数据, 统计 dict)。"""
    import requests

    http = requests.Session()
    http.headers.update({"User-Agent": UA, "Accept": "*/*"})
    url = get_apk_url(http, source)
    entries, cd_size, apk_size = _zip_entries(http, url)
    picked = next((e for e in entries if e["path"].lower() == entry.lower()), None)
    if picked is None:
        base = entry.rsplit("/", 1)[-1].lower()
        cands = [e for e in entries if e["path"].rsplit("/", 1)[-1].lower() == base]
        if len(cands) != 1:
            raise RuntimeError(f"APK 里找不到唯一条目 {entry}")
        picked = cands[0]

    lh = _range(http, url, picked["lho"], picked["lho"] + 29)
    (sig, _vn, _fl, method, _t, _d, _crc, csz, usz, nlen, elen) = struct.unpack_from("<IHHHHHIIIHH", lh)
    if sig != LFH_SIG:
        raise RuntimeError("local header 签名非法")
    data_off = picked["lho"] + 30 + nlen + elen
    raw = _range(http, url, data_off, data_off + picked["csz"] - 1)
    data = raw if picked["method"] == 0 else zlib.decompress(raw, -zlib.MAX_WBITS)
    if len(data) != picked["usz"] or (zlib.crc32(data) & UINT_MAX) != picked["crc"]:
        raise RuntimeError("解压结果与 CRC/大小不符")

    if target:
        import os
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        with open(target, "wb") as f:
            f.write(data)
    stats = {"apk_url": url, "apk_size": apk_size, "entries": len(entries),
             "cd_size": cd_size, "entry": picked["path"], "entry_csz": picked["csz"],
             "entry_usz": picked["usz"],
             "traffic": MAX_EOCD_TAIL + cd_size + 30 + picked["csz"]}
    return data, stats


# ------------------------------------------------------------------ 解密 ----
def looks_protected(raw: bytes) -> bool:
    return raw[:4] == PROTECTED_MAGIC


def restore(raw: bytes, key: int = KEY_CONSTANT) -> bytes:
    """照搬 cn_metadata_exporter/Metadata/YldaMetadataRestorer.cs。

    只在本地做诊断时才需要（流水线里由 BlueArchiveTools.CLI 自己解），
    所以 pycryptodome 是可选依赖。
    """
    try:
        from Crypto.Cipher import AES
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("还原 metadata 需要 pycryptodome：pip install pycryptodome") from exc

    buf = bytearray(raw)
    xor_byte = ((key >> 16) & 0xFF) or 0x87
    aes_key = f"{key:08x}{key:08x}".encode("ascii")

    for i in range(8, min(0x1000, len(buf))):
        buf[i] ^= xor_byte

    offset = 0x1000
    while offset < min(0x5000, len(buf)):
        if offset + 0x800 > len(buf):
            break
        plain = AES.new(aes_key, AES.MODE_CBC, RESTORE_IV).decrypt(bytes(buf[offset:offset + 0x800]))
        buf[offset:offset + 0x800] = plain
        offset += 0x800

    tail = len(buf) - 0x11000
    if tail > 0:
        blocks = 0
        if tail >= 0x10000:
            blocks = ((len(buf) - 0x21000) >> 16) + 1
            for b in range(blocks):
                start = 0x11000 + b * 0x10000
                for i in range(start, min(len(buf), start + 0x4000)):
                    buf[i] ^= xor_byte
        remaining = tail - (blocks << 16)
        if remaining > 0:
            start = 0x11000 + (blocks << 16)
            for i in range(start, min(len(buf), start + remaining)):
                buf[i] ^= xor_byte
    return bytes(buf)


# ------------------------------------------------------------------ 解析 ----
@dataclass
class TypeDef:
    index: int
    name: str
    namespace: str
    token: int
    flags: int
    base_index: int
    primary_index: int
    secondary_index: int
    field_start: int
    field_count: int
    method_start: int
    method_count: int
    property_start: int
    property_count: int
    event_start: int
    event_count: int

    @property
    def full_name(self) -> str:
        return f"{self.namespace}.{self.name}" if self.namespace else self.name


@dataclass
class FieldDef:
    index: int
    name: str
    type_index: int
    token: int


@dataclass
class MethodDef:
    index: int
    name: str
    token: int
    declaring: int
    return_type: int
    param_start: int
    param_count: int


@dataclass
class ParamDef:
    index: int
    name: str
    type_index: int
    token: int


@dataclass
class PropertyDef:
    index: int
    name: str
    getter_delta: int
    setter_delta: int
    token: int


@dataclass
class Metadata:
    buffer: bytes
    sections: Dict[int, Tuple[int, int]]
    types: List[TypeDef] = field(default_factory=list)
    fields: List[FieldDef] = field(default_factory=list)
    methods: List[MethodDef] = field(default_factory=list)
    parameters: List[ParamDef] = field(default_factory=list)
    properties: List[PropertyDef] = field(default_factory=list)
    field_defaults: Dict[int, int] = field(default_factory=dict)   # fieldIndex -> 整数值
    _name_map: Optional[Dict[int, str]] = None

    # ---------------------------------------------------------- 读取 ----
    @classmethod
    def load(cls, path: str, *, auto_restore: bool = True) -> "Metadata":
        raw = open(path, "rb").read()
        if auto_restore and looks_protected(raw):
            raw = restore(raw)
        md = cls(buffer=raw, sections=cls._read_sections(raw))
        md._parse_types()
        md._parse_fields()
        md._parse_methods()
        md._parse_parameters()
        md._parse_properties()
        md._parse_field_defaults()
        return md

    @staticmethod
    def _read_sections(buf: bytes) -> Dict[int, Tuple[int, int]]:
        sections = {}
        for off in range(HEADER_START, HEADER_END + 1, HEADER_STRIDE):
            offset, size = struct.unpack_from("<ii", buf, off)
            sections[off] = (offset, size)
        return sections

    def section(self, header_offset: int) -> Tuple[int, int]:
        return self.sections[header_offset]

    def string(self, index: int) -> str:
        if index == UINT_MAX:
            return ""
        start, _size = self.sections[OFF_STRING]
        base = start + index
        end = self.buffer.find(b"\x00", base)
        return self.buffer[base:end].decode("utf-8", "replace")

    def _u32(self, offset: int) -> int:
        return struct.unpack_from("<I", self.buffer, offset)[0]

    # ---------------------------------------------------------- 各表 ----
    def _parse_types(self) -> None:
        start, size = self.sections[OFF_TYPEDEFS]
        for i in range(size // TYPE_DEF_SIZE):
            w = struct.unpack_from("<22I", self.buffer, start + i * TYPE_DEF_SIZE)
            counts_a, counts_b, counts_c, counts_d = w[16], w[17], w[18], w[19]
            self.types.append(TypeDef(
                index=i, name=self.string(w[0]), namespace=self.string(w[1]),
                token=w[21], flags=w[7],
                base_index=w[4], primary_index=w[2], secondary_index=w[5],
                field_start=w[8], field_count=counts_b & 0xFFFF,
                method_start=w[9], method_count=counts_a & 0xFFFF,
                property_start=w[11], property_count=counts_a >> 16,
                event_start=w[10], event_count=counts_b >> 16,
            ))

    def _parse_fields(self) -> None:
        start, size = self.sections[OFF_FIELDS]
        for i in range(size // FIELD_DEF_SIZE):
            base = start + i * FIELD_DEF_SIZE
            self.fields.append(FieldDef(i, self.string(self._u32(base)),
                                        self._u32(base + 4), self._u32(base + 8)))

    def _parse_methods(self) -> None:
        start, size = self.sections[OFF_METHODS]
        for i in range(size // METHOD_DEF_SIZE):
            base = start + i * METHOD_DEF_SIZE
            self.methods.append(MethodDef(
                index=i,
                name=self.string(self._u32(base)),
                token=self._u32(base + 24),
                declaring=struct.unpack_from("<i", self.buffer, base + 4)[0],
                return_type=self._u32(base + 8),
                param_start=self._u32(base + 16),
                param_count=struct.unpack_from("<H", self.buffer, base + 34)[0],
            ))

    def _parse_parameters(self) -> None:
        start, size = self.sections[OFF_PARAMETERS]
        for i in range(size // PARAM_DEF_SIZE):
            base = start + i * PARAM_DEF_SIZE
            self.parameters.append(ParamDef(i, self.string(self._u32(base)),
                                            self._u32(base + 8), self._u32(base + 4)))

    def _parse_properties(self) -> None:
        start, size = self.sections[OFF_PROPERTIES]
        for i in range(size // PROPERTY_DEF_SIZE):
            base = start + i * PROPERTY_DEF_SIZE
            self.properties.append(PropertyDef(i, self.string(self._u32(base)),
                                               self._u32(base + 4), self._u32(base + 8),
                                               self._u32(base + 16)))

    def _parse_field_defaults(self) -> None:
        """枚举成员的值：fieldDefaultValues(0x40) 指向 fieldAndParameterDefaultValueData(0x48)。"""
        start, size = self.sections[OFF_FIELD_DEFAULT_VALUES]
        data_start, data_size = self.sections[OFF_FIELD_AND_PARAM_DEFAULT_DATA]
        for i in range(size // FIELD_DEFAULT_VALUE_SIZE):
            base = start + i * FIELD_DEFAULT_VALUE_SIZE
            field_index = self._u32(base)
            data_index = self._u32(base + 8)
            if field_index in self.field_defaults:
                continue
            if not (0 <= data_index < data_size):
                continue
            pos = data_start + data_index
            if pos + 4 <= len(self.buffer):
                self.field_defaults[field_index] = struct.unpack_from("<i", self.buffer, pos)[0]

    # ------------------------------------------------------- 类型名 ----
    @property
    def name_map(self) -> Dict[int, str]:
        """typeIndex -> 类型全名。

        注意：一个类型的 `primary_index` 是唯一的（= 它自己的 byval 类型下标），
        而 `secondary_index` 会被大量枚举/结构复用（枚举共享底层 int32/uint32 的类
        型下标）。所以先用 primary 建表，再用 secondary 补空缺——反过来会让
        `System.UInt32`(0x104A2) 被某个叫 `Properties` 的枚举抢走。
        """
        if self._name_map is None:
            mapping: Dict[int, str] = {}
            for t in self.types:
                if t.primary_index != UINT_MAX:
                    mapping.setdefault(t.primary_index, t.full_name)
            for t in self.types:
                if t.secondary_index != UINT_MAX:
                    mapping.setdefault(t.secondary_index, t.full_name)
            self._name_map = mapping
        return self._name_map

    def resolve_type(self, type_index: int) -> Optional[str]:
        """解 typeIndex；兼容「字段下标偏 1」的坑（cn_metadata_exporter 同款处理）。"""
        if type_index == UINT_MAX:
            return None
        mapping = self.name_map
        if type_index in mapping:
            return mapping[type_index]
        if type_index - 1 in mapping:
            return mapping[type_index - 1]
        if type_index + 1 in mapping:
            return mapping[type_index + 1]
        return None

    # ------------------------------------------------------- 便捷查询 ----
    def methods_of(self, t: TypeDef) -> List[MethodDef]:
        return self.methods[t.method_start:t.method_start + t.method_count]

    def fields_of(self, t: TypeDef) -> List[FieldDef]:
        return self.fields[t.field_start:t.field_start + t.field_count]

    def params_of(self, m: MethodDef) -> List[ParamDef]:
        if m.param_start == UINT_MAX or not m.param_count:
            return []
        return self.parameters[m.param_start:m.param_start + m.param_count]

    def is_enum(self, t: TypeDef) -> bool:
        return any(f.name == "value__" for f in self.fields_of(t))

    def enum_members(self, t: TypeDef) -> List[Tuple[str, int]]:
        """枚举成员（排除 value__），值取 fieldDefaultValues；缺失则按顺序编号。"""
        members: List[Tuple[str, int]] = []
        next_value = 0
        for f in self.fields_of(t):
            if f.name == "value__":
                continue
            value = self.field_defaults.get(f.index)
            if value is None:
                value = next_value
            members.append((f.name, value))
            next_value = value + 1
        return members
