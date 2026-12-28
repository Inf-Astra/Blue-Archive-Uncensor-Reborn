# BlueArchive-CN-Uncensor

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Update Resources](https://github.com/Inf-Astra/Blue-Archive-Uncensor-Reborn/actions/workflows/update.yml/badge.svg)](https://github.com/Inf-Astra/Blue-Archive-Uncensor-Reborn/actions/workflows/update.yml)

基于 GitHub Action 的《蔚蓝档案》简中服资源自动化修改项目。

> [!IMPORTANT]
> **本项目仅供个人学习、技术研究和展示用途。**
> 所有通过本项目获取的内容均应仅用于合法和正当的目的。开发者不对任何因用户使用本项目而引发的直接或间接损失、损害、法律责任或其他后果承担任何责任。
> 用户在使用本项目时需自行承担风险，并确保遵守所有相关法律法规。严禁将本项目用于任何未经授权或非法的活动。用户应对自身的行为负责。

## 一、修改内容
**AssetBundles:**

即后缀 .bundle 的各类资源。

- 部分角色立绘（包含 NPC 角色）
- 部分 UI 贴图（MomoTalk 等 ImageFont）
- 部分 UI Prefabs （如角色简介隐藏的信息栏目、部分按钮位置等）

**TableBundles:**

本项目中修改的资产仅有 `ExcelDB.db`。

- 各类剧情、对话文本（`ScenarioScriptExcel`、`CharacterDialog*Excel`）
- 各类 UI 文本（桃信 -> MomoTalk、等级 -> Lv.、成员 -> 学员、学院名补全等，
  位于 `LocalizeExcel` / `LocalizeEtcExcel` / `LocalizeSkillExcel` / `LocalizeCharProfileExcel` 等）

## 二、替换方法
> [!TIP]
> 本仓库的 Release 仅适用于 Android 平台。不同平台的游戏资源不完全通用。
> 
> 在替换资源前，请先确保您可以正常访问`/storage/emulated/0/Android/data/`。
> 如果无法读写，建议使用 ADB 或无线调试（Android 11+）获取权限。

* 定位到`/storage/emulated/0/Android/data/com.RoamingStar.BlueArchive[.bilibili]/files`。正常情况下，这里应当存在 AssetBundles 和 TableBundles 等目录。如果是空白的，说明您没有权限访问`/storage/emulated/0/Android/data/`。
* 打开从 Release 下载的 .zip 文件，将其中的 AssetBundles 和 TableBundles 目录解压到`files`目录中，覆盖游戏资源。覆盖后，`files`目录下的目录数不应该变化。
* 如果覆盖文件后无法进入游戏，您可以尝试在覆盖恢复包后只替换 `AssetBundles`。

## 三、本地运行
本项目同样兼容本地运行:
```
git clone https://github.com/Inf-Astra/Blue-Archive-Uncensor-Reborn.git
```
```
python -m pip install -r requirements.txt

# 仅获取当前资源版本，不进行资源拉取和修改
python scripts/get_version.py --check
python scripts/get_version.py --json
python scripts/get_version.py --check --github-output

# 完整运行（产物在 work/、out/、dist/，会改写 current.txt 与 manifest/）
python scripts/update_all.py

# 跳过修改 TableBundles
python scripts/update_all.py --skip-table

# 忽略版本比对强制运行 / 下载全部差异 bundle / 指定 zip 压缩方式
python scripts/update_all.py --force
python scripts/update_all.py --all-diffs
python scripts/update_all.py --compression lzma --level 9

# 用指定的旧清单模拟一次版本变化（调试用）
python scripts/update_all.py --force --skip-table \
    --baseline-manifest work/old_official.json \
    --manifest-dir work/test/manifest --out-dir work/test/out \
    --dist-dir work/test/dist --work-dir work/test/work \
    --current work/test/current.txt --date 261015
```

其它工具脚本：

```
# 手动修改某个 bundle 的贴图（按目录名自动匹配 assets/replacement/<前缀>）
python scripts/replace_texture.py --bundle some.bundle --replacement assets/replacement \
    --output out/AssetBundles/some.bundle

# 批量处理一个目录
python scripts/replace_texture.py --bundle-dir work/downloads/bundles \
    --replacement assets/replacement --output-dir out/AssetBundles

# 就地覆盖单个 bundle（会保留 .bak 备份）
python scripts/replace_texture.py --bundle some.bundle --in-place

# 查看全部替换规则
python scripts/localize_replace.py --list-rules

# 只在现有 JSON 上试跑（不写文件），并输出前后对照
python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked \
    --dry-run --report out/replace.md

# 只处理指定的表 / 规则，写回前备份原 JSON
python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked \
    --tables LocalizeExcel --rules L-SENSEI --backup-dir work/backup

# 现做 exceldb_tool 需要的 dump.cs（update_all 会自动调用，也可单独执行）
python scripts/dumpcs_fetch.py --work-dir work

# 手动走一遍 ExcelDB 流程：解包 -> 改文本 -> 重打包 -> 校验
python scripts/exceldb_tool.py unpack --db path/to/ExcelDB.db --dump-cs work/dump.cs \
    --out work/ExcelDB_unpacked --overwrite
python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked --report out/replace.md
python scripts/exceldb_tool.py pack   --db path/to/ExcelDB.db --dump-cs work/dump.cs \
    --json-dir work/ExcelDB_unpacked --mode patch [--no-backup]
python scripts/exceldb_tool.py verify --db path/to/ExcelDB.db --dump-cs work/dump.cs \
    --json-dir work/ExcelDB_unpacked
```

## 四、说明

### 4.1 License
本项目（本仓库自有代码与文档）采用 **MIT License** 开源，完整文本见 [LICENSE](LICENSE)：
- 第三方项目（[见 5.1](#51-实现参考)）不适用本 MIT 许可，仍遵循各自协议；MIT 许可不改变这些项目的授权条件。
  其中 AGPL-3.0 的 `BlueArchiveTools.CLI` 仅在流水线运行期以独立进程调用，本仓库不重新分发它。
- `requirements.txt` 中的依赖（UnityPy、Pillow、requests、urllib3、flatbuffers 等）各自遵循其原协议。
- 原始游戏美术等资产均归原开发商/发行商所有，不适用本 MIT 许可。仓库作者不拥有这些资产的所有权。

### 4.2 版权声明
* **"Blue Archive"** is a registered trademark of **NEXON Korea Corp. & NEXON GAMES Co., Ltd.** All rights reserved.
* **“蔚蓝档案”** 是 **上海星啸网络科技有限公司** 的注册商标，版权所有。
* 本项目为社区爱好者作品，与 NEXON、NEXON GAMES、上海星啸网络科技有限公司均无关。

## 五、引用

本项目的实现建立在下述开源项目/工具与格式规范之上。**本仓库不包含、也不随 Release 分发任何第三方源码或二进制**；
其中以 AGPL-3.0 发布的工具，仅在运行期由工作流以独立进程调用（详见 5.2 合规说明）。

| 项目 | 作者 | 协议 | 本项目如何使用 |
| --- | --- | --- | --- |
| [BlueArchive-Tools](https://github.com/BlueArchive-Translation/BlueArchive-Tools) | BlueArchive-Translation | AGPL-3.0 | 参考其「取 APK → 解包 → 改文本 → Repack」的整体流水线组织方式与 CLI 调用约定 |
| [BlueArchive-Tools-CLI](https://github.com/BlueArchive-Translation/BlueArchive-Tools-CLI) | BlueArchive-Translation | AGPL-3.0 | 运行期由 `scripts/dumpcs_fetch.py` 从其官方 Release 下载并调用 `BlueArchiveTools.CLI dump cn`，把简中服 `global-metadata.dat` 导出为 `dump.cs` |
| [Blue-Archive-Asset-Downloader](https://github.com/ZM-Kimu/Blue-Archive-Asset-Downloader) | ZM-Kimu | MIT | 参考其「官网 JS / B 站接口解析最新 APK 地址」与「ZIP 中央目录 + HTTP Range 只取单个条目」的做法 |
| [Il2CppDumper](https://github.com/Perfare/Il2CppDumper) | Perfare | MIT | 仅作为 `dump.cs` 文本格式与 Il2Cpp 元数据结构的对照参考 |
| [Cpp2IL](https://github.com/SamboyCoding/Cpp2IL) | Sam Byass | MIT | 上述 CLI 的依赖（`LibCpp2IL`），本项目不直接使用 |
| [Il2CppInspectorRedux](https://github.com/LukeFZ/Il2CppInspectorRedux)（[Il2CppInspector](https://github.com/djkaty/Il2CppInspector) 的分支） | LukeFZ / Katy Coe | AGPL-3.0 | 上述 CLI 非简中服分支的依赖，本项目不直接使用 |
| [UABEA](https://github.com/H9per/UABEA)（[原版](https://github.com/nesrak1/UABEA)） | H9per / nesrak1 | MIT | 上述 CLI 的依赖，间接依赖 |
| [Bin2Object](https://github.com/djkaty/Bin2Object) | Katy Coe / Perfare / Alican Cubukcuoglu | MIT | `Il2CppInspector` 的依赖，间接依赖 |
| [pycrcmanip](https://github.com/rr-/pycrcmanip) | rr- | MIT | 上述 CLI 的依赖，间接依赖 |
