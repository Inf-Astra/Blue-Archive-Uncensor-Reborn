# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""每次运行都用「官方 APK 里的 metadata」现做一份 ``exceldb_tool`` 需要的 dump.cs 子集。

为什么不在仓库里存 dump.cs：那一份 49 MB，而且会随游戏版本漂移。改成流水线里现生成：

    ① 从官方 APK 里按 Range 只取 global-metadata.dat（约 15 MiB，不下 2 GB 的整包）
    ② 用官方 ``BlueArchiveTools.CLI dump cn`` 导出完整 dump.cs（约 52 MB，临时文件）
       —— CLI v2 起只需要 metadata（``dump <server> <metadata> <out>``）；
       旧版需要 ``dump <server> <il2cpp> <metadata> <out>``，这里两种签名都兼容
    ③ 裁掉与 ExcelDB 无关的部分，只留 ``FlatBuffers.IFlatbufferObject`` 结构体
       和 ``FlatData`` 枚举（约 1.5 MB），这就是 ``exceldb_tool`` 真正依赖的全部内容
    ④ 删掉临时大文件，返回裁剪后的路径

CLI 从 GitHub Release 下载（``BlueArchiveTools.<os>-<arch>.zip``，v1.2 约 51 MiB，自包含运行时）。
默认固定用 **v1.2**（``DEFAULT_CLI_TAG``）：v2 起 MetaDump 只接受标准 IL2CPP metadata，
国服 APK 里的 metadata 是 Ylda 加壳 + 自定义布局，v2 解析不了。可用环境变量
``BA_TOOLS_CLI_TAG`` 覆盖；实际下载的 tag 写入 ``<tools_dir>/cli.tag``，CI 缓存键按它区分。

用法::

    python scripts/dumpcs_fetch.py                  # 默认 work/ 目录，自动抓 metadata 并下载 CLI
    python scripts/dumpcs_fetch.py --work-dir work
    python scripts/dumpcs_fetch.py --source bili    # 改从 B 站接口解析 APK 地址
    python scripts/dumpcs_fetch.py --metadata work/global-metadata.dat  # 复用已有 metadata
    python scripts/dumpcs_fetch.py --cli work/tools/BlueArchiveTools.CLI  # 复用已有 CLI
    python scripts/dumpcs_fetch.py --keep-raw       # 保留未裁剪的 dump_raw.cs

输出 ``<work>/dump.cs``（裁剪版）、``<work>/dump.cs.stamp``（对应 metadata 的 sha256）、
``<work>/tools/``（CLI 与 cli.tag）。``update_all.py`` / ``table_update.py`` 会自动调用
``build()``，并可通过环境变量 ``BA_DUMPCS_CLI`` 指定本地 CLI。
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

import requests

import cn_metadata as CN

CLI_RELEASE = ("https://github.com/BlueArchive-Translation/BlueArchive-Tools-CLI/"
               "releases/{ref}/BlueArchiveTools.{platform}.zip")
CLI_NAME = "BlueArchiveTools.CLI"
CLI_TAG_FILE = "cli.tag"
#: v2 起 MetaDump 只接受标准 IL2CPP metadata，国服的 Ylda 加壳/自定义布局解析不了，固定用 v1.2
DEFAULT_CLI_TAG = "v1.2"

_STRUCT_HEAD = re.compile(r"^public struct \w+ : FlatBuffers\.IFlatbufferObject")
_ENUM_HEAD = re.compile(r"^public enum \w+ //")
_BLOCK_END = "\n}"


# ------------------------------------------------------------------ 工具链 ----
def platform_id() -> str:
    os_map = {"linux": "linux", "darwin": "osx", "windows": "win"}
    arch_map = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}
    os_name = os_map.get(platform.system().lower())
    arch = arch_map.get(platform.machine().lower())
    if not os_name or not arch:
        raise RuntimeError(f"不支持的平台: {platform.system()} {platform.machine()}")
    return f"{os_name}-{arch}"


def _find_cli(tools_dir: Path) -> Optional[Path]:
    for candidate in (CLI_NAME, f"{CLI_NAME}.exe"):
        path = tools_dir / candidate
        if path.is_file():
            return path
    return None


def _release_tag_from_history(history) -> str:
    """从 GitHub 的 302 Location 里抠出 release tag（形如 /releases/download/v2.0/…）。"""
    for resp in list(history or []) + [None]:
        if resp is None:
            break
        location = resp.headers.get("Location", "") or ""
        match = re.search(r"/releases/download/([^/]+)/", location)
        if match:
            return match.group(1)
        match = re.search(r"/releases/download/([^/]+)/", getattr(resp, "url", "") or "")
        if match:
            return match.group(1)
    return ""


def ensure_cli(tools_dir: Path, *, logger=print, tag: Optional[str] = None,
               force: bool = False) -> Path:
    """下载并解压 CLI（同版本已存在则复用），返回可执行文件路径。

    tag：指定 release tag；默认取环境变量 ``BA_TOOLS_CLI_TAG``，仍为空则用 ``DEFAULT_CLI_TAG``。
    下载到哪个 tag 会写进 ``<tools_dir>/cli.tag``，便于 CI 缓存按版本区分。
    """
    tools_dir = Path(tools_dir)
    tools_dir.mkdir(parents=True, exist_ok=True)
    tag = (tag or os.environ.get("BA_TOOLS_CLI_TAG", "") or DEFAULT_CLI_TAG).strip()
    marker = tools_dir / CLI_TAG_FILE

    existing = _find_cli(tools_dir)
    if existing and not force:
        recorded = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
        if recorded == tag:
            return existing
        logger(f"[更新] CLI 不是 {tag}（当前 {recorded or '未知'}），重新下载")

    plat = platform_id()
    ref = "latest/download" if tag == "latest" else f"download/{tag}"
    url = CLI_RELEASE.format(ref=ref, platform=plat)
    logger(f"[下载] BlueArchiveTools.CLI ({plat}, {tag}): {url}")
    resp = requests.get(url, timeout=600, stream=True, allow_redirects=True)
    resp.raise_for_status()
    resolved = tag if tag != "latest" else _release_tag_from_history(getattr(resp, "history", []))
    # 换版本时清掉旧文件，避免上一版残留（如 v2.0 的 MetaDump.dll）
    for item in tools_dir.iterdir():
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    zip_path = tools_dir / "cli.zip"
    with open(zip_path, "wb") as handle:
        for chunk in resp.iter_content(1 << 20):
            handle.write(chunk)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(tools_dir)
    zip_path.unlink(missing_ok=True)

    found: Optional[Path] = None
    for root, _dirs, files in os.walk(tools_dir):
        for name in files:
            if name in (CLI_NAME, f"{CLI_NAME}.exe"):
                found = Path(root) / name
                break
        if found:
            break
    if found is None:
        raise RuntimeError(f"压缩包里找不到 {CLI_NAME}")
    target = tools_dir / found.name
    if found != target:
        shutil.move(str(found), str(target))
    if platform.system().lower() != "windows":
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if resolved:
        marker.write_text(resolved, encoding="utf-8")
    logger(f"[完成] CLI: {target} ({target.stat().st_size/2**20:.1f} MiB, tag={resolved or '未知'})")
    return target


# -------------------------------------------------------------------- 裁剪 ----
def trim_dumpcs(text: str) -> str:
    """只保留 FlatBuffers 结构体 + FlatData 枚举两类声明块。"""
    lines = text.splitlines()
    out: List[str] = [
        "// 由 scripts/dumpcs_fetch.py 从国服 global-metadata.dat 生成（原始 dump.cs 的裁剪版）",
        "// 只保留 exceldb_tool.py 需要的 FlatBuffers schema 声明",
        "",
    ]
    kept_structs = kept_enums = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        is_struct = bool(_STRUCT_HEAD.match(line))
        is_enum = bool(_ENUM_HEAD.match(line))
        if not (is_struct or is_enum):
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j] != "}":
            j += 1
        block = lines[i:j + 1]
        body = "\n".join(block)
        keep = is_struct or (is_enum and "public static const FlatData." in body)
        if keep:
            out.extend(block)
            out.append("")
            if is_struct:
                kept_structs += 1
            else:
                kept_enums += 1
        i = j + 1
    print(f"[裁剪] struct {kept_structs} 个 | enum {kept_enums} 个")
    return "\n".join(out)


# -------------------------------------------------------------------- 主流程 ----
def _run_cli_dump(cli: Path, server: str, meta: Path, raw_path: Path, logger=print) -> None:
    """兼容两种 CLI 签名：

    * v2 起：``dump <server> <metadataPath> <outputPath>``（不再需要 libil2cpp.so）
    * 旧版：``dump <server> <il2cppPath> <metadataPath> <outputPath>``

    先按新签名调用，失败再退回旧签名；两者都失败时把两段输出都带出来。
    """
    raw_path.unlink(missing_ok=True)
    attempts = [
        ("metadata-only", [str(cli), "dump", server, str(meta), str(raw_path)]),
        ("legacy(il2cpp+metadata)",
         [str(cli), "dump", server, str(meta), str(meta), str(raw_path)]),
    ]
    errors = []
    for label, cmd in attempts:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        if proc.returncode == 0 and raw_path.is_file():
            logger(f"[CLI] dump 成功（{label} 参数）")
            return
        tail = "\n".join(((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()[-15:])
        errors.append(f"[{label}] exit={proc.returncode}\n{tail}")
        raw_path.unlink(missing_ok=True)
    raise RuntimeError("BlueArchiveTools.CLI dump 失败（两种参数形式都不被接受）:\n"
                       + "\n\n".join(errors))


def build(
    work_dir: str | Path,
    *,
    metadata_path: Optional[str] = None,
    cli_path: Optional[str] = None,
    source: str = "official",
    keep_raw: bool = False,
    logger=print,
) -> dict:
    """返回 {"dump_cs": Path, "metadata": Path, "stats": {...}}。"""
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    meta = Path(metadata_path) if metadata_path else work / "global-metadata.dat"
    if not meta.is_file():
        logger("[抓取] 从官方 APK 按 Range 取 global-metadata.dat ...")
        data, stats = CN.fetch_metadata(str(meta), source=source)
        logger(f"  {stats['entry']}: 压缩 {stats['entry_csz']/2**20:.2f} MiB -> "
               f"{len(data)/2**20:.2f} MiB | 总流量约 {stats['traffic']/2**20:.1f} MiB "
               f"（整包 {stats['apk_size']/2**30:.2f} GiB）")
    else:
        logger(f"[复用] metadata: {meta} ({meta.stat().st_size/2**20:.2f} MiB)")

    cli = Path(cli_path) if cli_path else ensure_cli(work / "tools", logger=logger)
    raw_path = work / "dump_raw.cs"
    final_path = work / "dump.cs"
    stamp_path = work / "dump.cs.stamp"

    digest = hashlib.sha256(meta.read_bytes()).hexdigest()
    if final_path.is_file() and stamp_path.is_file() and stamp_path.read_text().strip() == digest:
        logger(f"[复用] dump.cs 已对应当前 metadata（sha256 {digest[:12]}…，"
               f"{final_path.stat().st_size/1024:.0f} KB）")
        return {"dump_cs": final_path, "metadata": meta,
                "stats": {"raw_bytes": 0, "trimmed_bytes": final_path.stat().st_size,
                          "reused": True}}

    logger("[导出] exceldb_tool 需要的 dump.cs 子集 ...")
    _run_cli_dump(cli, "cn", meta, raw_path, logger)

    raw_size = raw_path.stat().st_size
    final_path.write_text(trim_dumpcs(raw_path.read_text(encoding="utf-8", errors="replace")),
                          encoding="utf-8", newline="\n")
    stamp_path.write_text(digest, encoding="utf-8")
    if not keep_raw:
        raw_path.unlink(missing_ok=True)
    logger(f"[完成] {final_path} ({final_path.stat().st_size/1024:.0f} KB，"
           f"原始 {raw_size/2**20:.1f} MiB)")
    return {"dump_cs": final_path, "metadata": meta,
            "stats": {"raw_bytes": raw_size, "trimmed_bytes": final_path.stat().st_size}}


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="现做 exceldb_tool 需要的 dump.cs 子集")
    ap.add_argument("--work-dir", default="work", help="工作目录（默认 work）")
    ap.add_argument("--metadata", help="已有 metadata（默认自动从 APK 抓）")
    ap.add_argument("--cli", help="已有 BlueArchiveTools.CLI 路径")
    ap.add_argument("--source", choices=["official", "bili"], default="official")
    ap.add_argument("--keep-raw", action="store_true", help="保留未裁剪的完整 dump.cs")
    args = ap.parse_args(argv)

    result = build(args.work_dir, metadata_path=args.metadata, cli_path=args.cli,
                   source=args.source, keep_raw=args.keep_raw)
    print(f"[输出] {result['dump_cs']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
