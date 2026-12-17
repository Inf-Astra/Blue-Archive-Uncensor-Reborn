# SPDX-License-Identifier: MIT
"""TableBundles 阶段：下载官方 ExcelDB → 解包成 JSON → 替换文本 → 重打包。

流程（全部基于 ``scripts/exceldb_tool.py``，不再用 SQL UPDATE / 旧库回填）::

    ⓪ 现做 dump.cs：官方 APK 的 global-metadata.dat → BlueArchiveTools.CLI → 裁剪，
       交给 exceldb_tool 当 schema（仓库里不再保存那份 49 MB 的 dump.cs）
    ① TableManifest → 官方 ExcelDB.db（官方 CDN，按 md5/size 校验）
    ② exceldb_tool.py unpack   → work/ExcelDB_unpacked/*Excel.json
    ③ localize_replace         → 按内置 ``RULES`` 的规则改 JSON 文本
    ④ exceldb_tool.py pack     → 把 JSON 写回官方库的副本（--mode patch，只改字符串）
    ⑤ exceldb_tool.py verify   → 回读校验，确认库内容与 JSON 一致

输出：

* ``out/TableBundles/<TABLE_BUNDLE_ID>_<官方 ExcelDB 的 MD5>``：本次发布的补丁库；
* ``work/restore/TableBundles/<同名文件>``：官方原版，用于 Restore 包；
* ``work/dump.cs``：本次使用的（裁剪版）schema，便于复查；
* ``work/report/table.json``：供 Release 说明使用的统计信息；
* ``work/report/localize_replace.md``：逐条替换前后对照（也作为 CI artifact 上传）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import common as C
import localize_replace

EXCELDB_NAME = "ExcelDB.db"
SQLITE_MAGIC = b"SQLite format 3\x00"


@dataclass
class TableResult:
    table_version: str
    table_manifest_path: Path
    official_crc: str = ""
    official_size: int = 0
    pristine_md5: str = ""
    patched_md5: str = ""
    patched_size: int = 0
    output_name: str = ""
    output_path: Optional[Path] = None
    rows_updated: int = 0
    skipped: List[str] = field(default_factory=list)
    duration: float = 0.0
    excel_entries: int = 0
    dump_cs: Optional[Path] = None
    unpacked_dir: Optional[Path] = None
    replace_tables: Dict[str, int] = field(default_factory=dict)
    replace_rules_hit: int = 0
    replace_report: Optional[Path] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "table_version": self.table_version,
            "table_manifest_path": str(self.table_manifest_path),
            "official_crc": self.official_crc,
            "official_size": self.official_size,
            "pristine_md5": self.pristine_md5,
            "patched_md5": self.patched_md5,
            "patched_size": self.patched_size,
            "output_name": self.output_name,
            "rows_updated": self.rows_updated,
            "skipped": self.skipped,
            "duration": round(self.duration, 1),
            "excel_entries": self.excel_entries,
            "dump_cs": str(self.dump_cs) if self.dump_cs else "",
            "unpacked_dir": str(self.unpacked_dir) if self.unpacked_dir else "",
            "replace_tables": self.replace_tables,
            "replace_rules_hit": self.replace_rules_hit,
            "replace_report": str(self.replace_report) if self.replace_report else "",
        }


def _assert_sqlite(path: Path, label: str) -> None:
    with open(path, "rb") as handle:
        header = handle.read(len(SQLITE_MAGIC))
    if header != SQLITE_MAGIC:
        raise RuntimeError(f"{label} 不是合法的 SQLite 数据库: {path}")


def fetch_table_manifest(cfg: C.Config, table_version: str) -> Dict[str, Any]:
    """下载 TableManifest（官方无后缀，本地存成 .json）。"""
    cache = cfg.downloads_dir / f"TableManifest_{table_version}.json"
    if cache.is_file():
        try:
            data = C.read_json(cache)
            C.log(f"[复用] TableManifest {table_version}: {cache.name}")
            return data
        except Exception as exc:  # noqa: BLE001 - 缓存损坏则重新下载
            C.warn(f"缓存的 TableManifest 不可用({exc})，重新下载")
            cache.unlink(missing_ok=True)

    url = cfg.table_manifest_template.format(version=table_version)
    C.log(f"[下载] TableManifest {table_version}: {url}")
    raw = C.fetch_bytes(url, timeout=(15, 300))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(raw)
    C.log(f"[完成] TableManifest: {C.human_size(len(raw))} -> {cache}")

    try:
        return C.read_json(cache)
    except ValueError as exc:
        raise RuntimeError(f"TableManifest 不是合法 JSON: {exc}") from exc


def _excel_entry(manifest: Dict[str, Any]) -> Dict[str, Any]:
    table = manifest.get("Table")
    if not isinstance(table, dict):
        raise RuntimeError("TableManifest 缺少 Table 字段")
    entry = table.get(EXCELDB_NAME)
    if not isinstance(entry, dict) or not entry.get("Crc"):
        raise RuntimeError(
            f"TableManifest 中找不到 {EXCELDB_NAME} 的 Crc（现有条目: {', '.join(sorted(table))[:200]}）"
        )
    return entry


def _check_toolchain(cfg: C.Config) -> None:
    if not cfg.exceldb_tool.is_file():
        raise RuntimeError(f"找不到解包工具: {cfg.exceldb_tool}")


def _prepare_dump_cs(cfg: C.Config) -> Path:
    """现做 exceldb_tool 需要的 dump.cs（从官方 APK 的 metadata 导出后裁剪）。

    仓库里不再保存那份 49 MB 的 dump.cs：版本一变它就过期，而且体积太大。
    """
    import dumpcs_fetch

    info = dumpcs_fetch.build(cfg.work_dir, cli_path=os.environ.get("BA_DUMPCS_CLI") or None,
                              logger=C.log)
    path = Path(info["dump_cs"])
    C.log(f"[信息] dump.cs 现做完成: {path} ({path.stat().st_size/1024:.0f} KB，"
          f"原始 {info['stats']['raw_bytes']/2**20:.1f} MiB 已裁剪)")
    return path


def _run_tool(cfg: C.Config, subcommand: str, args: List[str], *, desc: str) -> None:
    """调用 exceldb_tool.py 的子命令；输出写入 work/report/<desc>.log，失败抛错。"""
    cmd = [sys.executable, "-X", "utf8", str(cfg.exceldb_tool), subcommand, *args]
    C.log(f"[调用] exceldb_tool {subcommand}: {' '.join(args)}")
    started = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    log_path = cfg.report_dir / f"{desc}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        f"$ {' '.join(cmd)}\n\n"
        f"--- stdout ---\n{proc.stdout}\n"
        f"--- stderr ---\n{proc.stderr}\n",
        encoding="utf-8",
    )
    for line in (proc.stdout or "").strip().splitlines()[-12:]:
        C.log("    " + line)
    if proc.stderr.strip():
        for line in proc.stderr.strip().splitlines()[-12:]:
            C.warn("    " + line)
    if proc.returncode != 0:
        raise RuntimeError(
            f"exceldb_tool {subcommand} 失败（退出码 {proc.returncode}），详见 {log_path}"
        )
    C.log(f"[完成] exceldb_tool {subcommand} ({time.time() - started:.1f}s, 日志 {log_path.name})")


def run(cfg: C.Config, versions: Dict[str, str]) -> Optional[TableResult]:
    table_version = versions.get("TableVersion", "")
    if not table_version:
        C.warn("没有 TableVersion，跳过 TableBundles 阶段")
        return None

    _check_toolchain(cfg)
    started = time.time()
    dump_cs = _prepare_dump_cs(cfg)
    manifest = fetch_table_manifest(cfg, table_version)
    entry = _excel_entry(manifest)
    crc = str(entry["Crc"]).lower()
    size = int(entry.get("Size") or 0)

    result = TableResult(
        table_version=table_version,
        table_manifest_path=cfg.downloads_dir / f"TableManifest_{table_version}.json",
        official_crc=crc,
        official_size=size,
        excel_entries=len(manifest.get("Table") or {}),
    )
    C.log(f"[信息] {EXCELDB_NAME}: md5={crc}, size={C.human_size(size)}")

    # ① 官方最新库（官方 CDN）
    pool_url = cfg.table_pool_template.format(prefix=crc[:2], crc=crc)
    official_db = C.download(
        pool_url,
        cfg.downloads_dir / "ExcelDB_official.db",
        md5=crc,
        size=size,
        desc=f"{EXCELDB_NAME} (官方 {table_version})",
    )
    _assert_sqlite(official_db, EXCELDB_NAME)
    result.pristine_md5 = C.md5_file(official_db)

    # ② 解包
    unpacked = cfg.unpacked_dir
    C.clean_dir(unpacked)
    result.dump_cs = dump_cs
    result.unpacked_dir = unpacked
    _run_tool(
        cfg, "unpack",
        ["--db", str(official_db), "--dump-cs", str(dump_cs),
         "--out", str(unpacked), "--overwrite"],
        desc="unpack",
    )
    json_files = sorted(unpacked.glob("*Excel.json"))
    if not json_files:
        raise RuntimeError(f"解包后没有任何 JSON: {unpacked}")
    C.log(f"[信息] 解包 {len(json_files)} 张表 -> {unpacked} ({C.human_size(C.dir_size(unpacked))})")

    # ③ 替换文本
    result.replace_report = cfg.report_dir / "localize_replace.md"
    summary = localize_replace.run_directory(
        str(unpacked),
        report=str(result.replace_report),
    )
    result.replace_tables = dict(summary.tables)
    result.replace_rules_hit = len(summary.hit_rules)
    result.rows_updated = summary.rows_changed
    result.skipped = list(summary.errors)
    if summary.missing:
        C.warn("以下表在本次解包结果中不存在，已跳过：" + ", ".join(summary.missing))
    if not summary.ok:
        raise RuntimeError(
            "文本替换失败：" + "；".join(summary.errors[:5])
        )
    C.log(
        f"[信息] 文本替换 {result.rows_updated} 行 / 命中规则 {result.replace_rules_hit} 条"
        f"（{', '.join(f'{k}: {v}' for k, v in sorted(result.replace_tables.items())) or '无改动'}）"
    )

    # ④ 重打包：对官方库的副本原地改字符串
    patched_db = cfg.downloads_dir / "ExcelDB_patched.db"
    patched_db.unlink(missing_ok=True)
    shutil.copy2(official_db, patched_db)
    _run_tool(
        cfg, "pack",
        ["--db", str(patched_db), "--dump-cs", str(dump_cs),
         "--json-dir", str(unpacked), "--mode", "patch", "--no-backup"],
        desc="pack",
    )

    # ⑤ 回读校验
    _run_tool(
        cfg, "verify",
        ["--db", str(patched_db), "--dump-cs", str(dump_cs),
         "--json-dir", str(unpacked)],
        desc="verify",
    )
    _assert_sqlite(patched_db, "打包结果")

    result.patched_md5 = C.md5_file(patched_db)
    result.patched_size = patched_db.stat().st_size

    if result.patched_md5 == result.pristine_md5:
        raise RuntimeError(
            "替换后 ExcelDB 与官方完全一致——规则没有命中任何文本，请检查 "
            "scripts/localize_replace.py 的 RULES 是否与当前版本数据匹配"
        )
    C.log(
        f"[信息] 补丁后: {C.human_size(result.patched_size)}, md5={result.patched_md5}, "
        f"相对官方 {result.patched_size - result.official_size:+d} 字节"
    )

    # 输出
    result.output_name = f"{cfg.table_bundle_id}_{result.pristine_md5}"
    cfg.out_tables.mkdir(parents=True, exist_ok=True)
    result.output_path = cfg.out_tables / result.output_name
    result.output_path.unlink(missing_ok=True)
    shutil.move(str(patched_db), str(result.output_path))

    cfg.restore_tables.mkdir(parents=True, exist_ok=True)
    C.copy_with_digest(official_db, cfg.restore_tables / result.output_name)

    result.duration = time.time() - started
    C.log(
        f"[完成] TableBundles: {result.output_name} "
        f"({C.human_size(result.patched_size)}, 覆盖 {result.rows_updated} 行, "
        f"{result.duration:.1f}s)"
    )

    C.write_json(cfg.report_dir / "table.json", result.as_dict())
    return result
