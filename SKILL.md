---
name: autoshop-native-writer
description: >-
  汇川（Inovance）小型 PLC（Easy521 / Easy / H5U）AutoShop V4.12 原生二进制工程读写、
  梯形图（.LD）、功能块（.FB/.FC）、全局变量表（.gvt）、结构体（.stru）、工程树（folder.txt）、
  元数据（.hcp）与归档容器（.hcpp）自动化生成、自定义模板接入（BYOT）与静态质检技能。
  凡涉及 AutoShop 原生工程生成、模板复用、.hcp/.hcpp/.LD/.FB/.FC/.gvt/.stru 读写与质检时激活。
---

# AutoShop 原生工程写入与自定义模板复用技能

本技能提供**纯 Python 标准库**的汇川 AutoShop V4.12 原生二进制读写与静态质检能力，同时内置标准 Easy521 模板，并**原生支持任意用户接入自己的工程模板（BYOT — Bring Your Own Template）**。

> **跨目录执行约定**：下文中 `<skill_dir>` 指本 `SKILL.md` 所在的目录。若当前工作目录是用户的业务项目而非 `<skill_dir>`，命令行统一使用 `"<skill_dir>/tools/..."`，在自定义生成脚本开头加 `sys.path.insert(0, r"<skill_dir>")`（或先执行 `pip install -e "<skill_dir>"` 安装为本地包）。

---

## 一、模板选择与接入铁律（先问/先查，再写入）

开工前，按以下三层优先级确认本次任务使用的模板资产，**严禁在未读取接口的情况下盲写标准块调用**：

1. **优先级 1 — 用户明确指定的自有模板**：
   - 用户给出自己的工程目录或 `.hcpp` 文件路径时，作为 `standard_template_dir`（需要换控制器机型时同时作为 `base_dir` / `seed_hcpp`）。
2. **优先级 2 — 环境配置自动接管（零改代码）**：
   - 环境变量：`AUTOSHOP_TEMPLATE_DIR`、`AUTOSHOP_BASE_DIR`、`AUTOSHOP_SEED_HCPP`、`AUTOSHOP_TEMPLATE_CONFIG`；
   - 或当前工作目录下的 `autoshop.template.json`（参考仓库根 `autoshop.template.example.json`）。
3. **优先级 3 — 仓库默认内置模板**：
   - `templates/easy521-standard-plc/`（Easy521-0808TN 标准模板：含 7 个 `.FB` + 1 个 `.FC` + 6 个 `.stru`）
   - `templates/reference/`（`blank-easy521` 空白原生底座、`.hcpp` 容器种子、IO/FB/GL20 格式样件）。

### 接入用户自有模板的必做步骤

一旦使用非默认模板，**第一步必须先运行模板扫描器**，将用户真实接口读入上下文：

```powershell
python -X utf8 "<skill_dir>/tools/inspect_template.py" "<用户模板目录或.hcpp>"
```

- 扫描器会自动输出机型（`GCMModal`）、AutoShop 版本、全部 `.FB`/`.FC` 的精确引脚名/方向/数据类型/注释、全部 `.stru` 结构体成员以及硬件组态；
- 若用户模板与默认 `Easy521-0808TN` 机型不同（如 `H5U` / `Easy320` / `Easy523`），在 `AutoShopProjectBuilder` 中同时传入 `base_dir="<用户同型号工程或.hcpp>"` 与 `standard_template_dir="<用户模板>"`，工具会自动从用户工程提取对应机型的 `.hcp` 元数据与 217/205 字节文件头。

---

## 二、标准开发与写入工作流

1. **明确范围与复用清单**：确认本次需要零修改复用的标准块（`copy_standard_fb` / `copy_standard_fc` / `copy_standard_struct`）与需要新建的自定义 `.stru` / `.FB` / `.FC` / `.gvt` / `.LD`。
2. **按场景选对写入模式（整包新建 / 原地微调 / 开着软件实时热贴）**：
   - **从零新建工程**：用 `autoshop_writer.AutoShopProjectBuilder` 在全新输出目录生成，绝不覆盖只读模板原件；
   - **已有关闭工程做小改动**：优先用 `autoshop_writer.AutoShopProjectPatcher` 原地只改受影响文件（保留所有手工改动，自动留快照，支持 `rollback_last_patch` 一键撤回），不再每次小改动重造一版目录；
   - **开着 AutoShop 全程零重启实时开发（Mode A / Mode 2 推荐，支持 100% 纯空白零 FB 工程）**：
     - **全程不关软件**：通过 `add_motion_axis_live`、`create_gvt_live`、`create_subroutine_live`、`open_project_tree_item_live`、`save_and_compile_live` 直接操控已打开 AutoShop 的工程树（自动适配任意 Windows DPI 缩放）；
     - **变量走原厂 CSV 秒导**：`import_gvt_csv_live` / `export_gvt_csv`（~0.6–1s，兼容空表与覆盖确认，零重复行）；
     - **梯形图高速流式热贴**：`live_paste_ladder(..., stream_elements=True, maximize=True)` 基于 `LD Clip Format V3` + Win32 `WM_NULL` 同步栅栏 + 批量 `SendInput`，高速逐触点/逐块写入并保留全部尾部空网络，结束后自动还原原剪贴板；
     - **零 FB 纯原生运动控制**：内置 `mc_block("MC_Power" | "MC_Home" | "MC_MoveAbsolute" | "MC_Stop" | "MC_Reset" | "MC_ReadActualPosition" | ...)`（13 种 Easy521 原生 PLCopen `kind=14` 指令块，无需任何自定义 FB/FC/结构体）。
3. **严格遵守 AutoShop V4.12 平台红线**：
   - **`.gvt` 注释分隔符禁忌**：变量注释与结构体逐点注释中**严禁出现 ASCII 半角 `()`、`[]`、`,`、`:=`**，改用空格分隔（`validate_gvt_comment` 自动拦截）；
   - **程序目录防自动重排**：需要与 `MAIN` 调用顺序一致的中文程序目录统一加两位数字前缀（如 `01_输入采集`、`02_工艺逻辑`、`03_输出刷新`）；
   - **列宽防截断**：调用 `audit_net_widths(..., max_cond_w=18)` 拦截超宽支路；
   - **单实例与归档同步**：外部写入前先关闭 AutoShop 中的目标工程；修改或保存后使用 `tools/sync_hcpp.py <工程目录>` 同步 `.hcpp` 并校验 `roundtrip_ok=True`。
4. **静态质检门禁（三态退出码：`0` 通过 / `1` 高危违规 / `2` 解析失败）**：

```powershell
python -X utf8 "<skill_dir>/tools/audit_project.py" "<输出工程目录>" --strict-hcpp
```

5. **真实编译与验证边界声明**：
   - 静态质检通过**不等于**编译通过；
   - 最终交付前须在 Windows 版 **AutoShop V4.12** 中打开 `.hcp` 执行 **`F7` 全部编译**，核对 0 错误及 `Output.prg` / `userprog.prg` / `il_log.log`，并按需在独立副本执行本地离线仿真；严禁未授权连接或下载到物理 PLC。

---

## 三、常用命令速查

| 任务 | 命令 |
| --- | --- |
| 扫描任意自定义模板接口 | `python -X utf8 "<skill_dir>/tools/inspect_template.py" "<模板目录或.hcpp>"` |
| 运行仓库隔离回归测试 | `python -X utf8 "<skill_dir>/tests/run_tests.py"` |
| 运行高阶写入示例 | `python -X utf8 "<skill_dir>/examples/02_build_custom_fb_fc_project.py" --output ./out/demo` |
| Mode 2 实时热粘贴（开着工程改） | `python -X utf8 "<skill_dir>/tools/live_paste.py" ladder --spec ./nets.json --compile` |
| 原地增量微调 / 回滚快照 | `python -X utf8 "<skill_dir>/tools/patch_project.py" rollback "<工程目录>"` |
| 静态质检（严格归档同步） | `python -X utf8 "<skill_dir>/tools/audit_project.py" "<工程目录>" --strict-hcpp` |
| 同步重建并校验 `.hcpp` | `python -X utf8 "<skill_dir>/tools/sync_hcpp.py" "<工程目录>"` |
| 查看更多技术文档 | 见 `<skill_dir>/docs/自定义模板接入指南.md`、`实时热粘贴与原地增量修改.md`、`原生文件格式与写入顺序.md` |
