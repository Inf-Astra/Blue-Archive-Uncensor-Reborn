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

本项目中修改的此类资源仅有 `ExcelDB.db`。

- 各类剧情、对话文本（`ScenarioScriptExcel`、`CharacterDialog*Excel`）
- 各类 UI 文本（桃信 -> MomoTalk、等级 -> Lv.、成员 -> 学员、学院名补全等，
  位于 `LocalizeExcel` / `LocalizeEtcExcel` / `LocalizeSkillExcel` / `LocalizeCharProfileExcel` 等）

## 二、替换方法
> [!TIP]
> 本仓库的 Release 仅适用于 Android 平台。不同平台的游戏资源不完全通用。
> 
> 在替换资源前，请先确保您可以正常访问`/storage/emulated/0/Android/data/`。
> 如果`/Android/data`是空白的，建议使用 Android Debug Bridge (ADB) 获取权限。

* 找到`/storage/emulated/0/Android/data/com.RoamingStar.BlueArchive[.bilibili]/files`。
* 打开从 Release 下载的 .zip 文件，将其中的 AssetBundles 和 TableBundles 目录解压到`files`目录中，覆盖游戏资源。覆盖后，`files`目录下的目录数不应该变化。
* 如果覆盖文件后无法进入游戏，您可以尝试在覆盖恢复包后只替换 `AssetBundles`。

## 三、本地运行
```
python -m pip install -r requirements.txt

python scripts/update_all.py

# 以下参数可选
--all-diffs   # 下载所有差异
--force       # 无视资源版本是否最新，强制运行
--skip-table  # 跳过检测 TableBundles 版本，即不修改 TableBundles
```

其它工具脚本：
<details>

```
# 获取资源版本
python scripts/get_version.py # 使用 --check 参数可检测仓库内清单的资源版本是否过期

# AssetBundles 贴图替换
# 示例：替换单个 bundle 内的贴图
python scripts/replace_texture.py --bundle some.bundle --replacement assets/replacement --output out/AssetBundles/some.bundle

# 参数
--bundle      path/to/bundle.bundle     # 处理单个 bundle
--bundle-dir  path/to/bundles           # 处理某个目录下所有 bundle
--in-place                              # [可选] 直接覆盖已有 bundle, 保留 .bak 备份
--replacement assets/replacement        # 需替换的贴图来源目录，自动匹配目录前缀。
--output      path/to/output.bundle     # bundle 输出位置，与 --bundle 参数配对
--output-dir  path/to/output            # bundle 输出到指定目录，与 --bundle-dir 配对

# 文本替换
# 示例：替换已解包的 json 文本
python scripts/localize_replace.py --json-dir work/ExcelDB_unpacked

# 参数
--backup-dir  /path/to/backup_directory # [可选] 替换前备份 json
--dry-run                               # [可选] 试跑，不写入文件
--list-rules                            # 列出替换规则
--json-dir    path/to/jsons             # 指定从 ExcelDB.db 解包的 .json 所在目录
--report      path/to/replace.md        # [可选] 输出替换结果的 MarkDown 报告
--rules       NAME-OF-RULE              # [可选] 指定需应用的替换规则
--tables      LocalizeExcel             # [可选] 只替换指定的表，需要同名 json 才能替换

# 单独获取 exceldb_tool 需要的 dump.cs
python scripts/dumpcs_fetch.py --work-dir work

# ExcelDB 处理
# 示例: 重新打包 ExcelDB
python scripts/exceldb_tool.py pack --db path/to/ExcelDB.db --dump-cs work/dump.cs --json-dir work/ExcelDB_unpacked

# 选项：
pack, verify, unpack # 打包，校验，解包

# 参数
--db          path/to/ExcelDB.db        # [必须] 指定要解包的 ExcelDB.db 位置
--dump-cs     path/to/dump.cs           # [必须] 指定 dump.cs 位置
--out         path/to/unpacked_json     # 指定输出 json 的位置
其它参数详见 scripts/exceldb_tool.py
```
</details>


## 四、说明

### 4.1 License
本项目（本仓库自有代码与文档）采用 **MIT License** 开源，完整文本见 [LICENSE](LICENSE)：
- 第三方项目（[见“引用与致谢”](#五引用与致谢)）不适用本 MIT 许可，仍遵循各自协议；MIT 许可不改变这些项目的授权条件。
  其中 AGPL-3.0 的 `BlueArchiveTools.CLI` 仅在流水线运行期以独立进程调用，本仓库不重新分发它。
- `requirements.txt` 中的依赖（UnityPy、Pillow、requests、urllib3、flatbuffers 等）各自遵循其原协议。
- 原始游戏美术等资产均归原开发商/发行商所有，不适用本 MIT 许可。仓库作者不拥有这些资产的所有权。

### 4.2 版权声明
* **"Blue Archive"** is a registered trademark of **NEXON Korea Corp. & NEXON GAMES Co., Ltd.** All rights reserved.
* **“蔚蓝档案”** 是 **上海星啸网络科技有限公司** 的注册商标，版权所有。
* 本项目为社区爱好者作品，与 NEXON、NEXON GAMES、上海星啸网络科技有限公司均无关。

## 五、引用与致谢

本项目的实现建立在下述开源项目/工具与格式规范之上。感谢作者的开源贡献。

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
