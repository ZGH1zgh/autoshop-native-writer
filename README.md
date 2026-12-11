# autoshop-native-writer

面向汇川（Inovance）小型 PLC（`Easy521-0808TN` / `H5U` 系列）与 **AutoShop V4.12.0.3** 的原生二进制工程读写、代码生成、模板复用与静态质检工具包。

> **纯 Python 标准库实现，零第三方依赖。** 支持直接生成可在 AutoShop V4.12 中打开、`F7` 全部编译及本地离线仿真的原生 `.hcp` / `.hcpp` / `.LD` / `.FB` / `.FC` / `.gvt` / `.stru` / `.fbi` / `folder.txt` 工程文件。

---

## 核心特性

1. **完整原生二进制写入能力（`autoshop_writer`）**：
   - **梯形图（`.LD`）**：支持常开/常闭/上升沿/下降沿触点、比较指令、普通指令、串并联分支（`rungs` / `prefix` / `alternatives` / `alternatives+rungs/group` 并联公因式分支 / `bypass` / `suffix` / `group` / `sections`）、标准定时器块（`TON` / `TOF` / `TONR`）、13 种原生 Easy521 PLCopen `mc_block()` 指令以及图形化 `CALL_FB` / `CALL_FC` 调用，内置列宽防截断检查（`audit_net_widths`）与未知键名严格拦截。
   - **一键标准对象网络与表读写（`autoshop_writer.standard_blocks`）**：内置 `build_standard_axis_networks`（16 网）、`build_standard_cylinder_networks`（单阀 4 网）、`build_double_valve_cylinder_networks`（双阀 4 网）、`build_production_stats_network`（日周月产量良率统计）、`build_io_mapping_networks`、`build_signal_tower_network`，以及工程打开状态下 `<1ms` 无锁磁盘读回 `read_gvt_variables` / `read_fbi_instances` / `export_fbi_csv`。
   - **全局变量表（`.gvt`）**：支持标量、结构体、基础数组、结构体数组、掉电保持（`RETAIN`）及带逐点中文注释的结构体展开初值，并在写入时拦截 AutoShop 禁忌半角分隔符（`()`、`[]`、`,`、`:=`）。
   - **结构体（`.stru`）**：支持标准 8 点 IO 状态结构体及任意自定义结构体。
   - **原生功能块（`.FB`）与函数（`.FC`）**：支持零修改复用模板标准块（附 SHA-256 校验），也支持从零生成自定义 `.FB` / `.FC`（变量声明区 + 内部梯形图）及 `功能块实例.fbi`。
   - **工程树、元数据与归档容器**：自动维护 `folder.txt`（UTF-8 + CRLF，支持中文分级目录）、`.hcp` XML 加解密登记（自动分配 `file id`、`POUID`、`MaxFileID`、`MaxSubID`）及 `.hcpp` 容器同步重建与 `byte-identical` 逐字节往返校验。
2. **随仓自带两套验证模板与标准 `.fe` 库包（`templates/`）**：
   - `templates/easy521-standard-plc/`：Easy521-0808TN 标准小型 PLC 工程模板（包含 `axisControl.FB`、`collectAxisAlarm.FB`、`singleValveCylinder.FB`、`doubleValveCylinder.FB`、`mapDigitalInputGroup.FB`、`mapDigitalOutputGroup.FB`、`productionStatistics.FB`、`signalTower.FC` 与 6 个标准结构体），并随附原厂可零重启导入的 `fe-libs/常用FB块-v1.0.fe` 与 `fe-libs/三色灯-v1.0.fe`（`get_standard_fe_paths()`）。
   - `templates/reference/`：从零生成工程所需的空白原生底座（`blank-easy521/`、`blank-easy521-seed.hcpp`、`io-records/`、`fb-format/`、`gl20-input-format.data`）。
3. **自定义模板即插即用（BYOT）与通用 Agent Skill**：
   - 根目录内置通用开源 [SKILL.md](SKILL.md)，支持作为独立 AI Agent Skill 直接安装使用；
   - 提供 `tools/inspect_template.py` 一键扫描任意用户自有模板目录或 `.hcpp`，自动导出机型、`.FB`/`.FC` 引脚表、`.stru` 成员与 `.gvt` 清单；
   - `AutoShopProjectBuilder` 支持 `显式参数 > 环境变量 / autoshop.template.json > 内置默认` 三层模板覆盖，支持直接传入 `.hcpp` 或其他汇川机型空白工程作为底座（详见 [自定义模板接入指南](docs/自定义模板接入指南.md)）。
4. **原生二进制静态质检（`autoshop_writer.auditor` / `tools/audit_project.py`）**：
   - 三态退出码（`0` 通过 / `1` 检出高危违规 / `2` 解析失败），检查 `.hcp` 解码、`.hcpp` 完整性与同步、`.gvt`/`.stru`/`.LD` 注释完整率与禁忌符、物理点 `X/Y` 隔离、双 `OUT` 线圈写冲突、`MPS/MPP` 平衡、浮点精确相等告警等。
5. **全链路零重启实时开发（Mode A / Mode 2）与原地增量修改（不再每次小改动重造一版）**：
   - **`autoshop_writer.clipboard_live` / `tools/live_paste.py`**：支持向**已打开的 AutoShop V4.12 工程**零重启完成全套开发与二次增改：
     - **零重启工程操控**：`add_motion_axis_live`、`import_fb_live` / `import_fc_live`（1 秒导入 `.fe` 标准块及依赖结构体，冲突自动覆盖不产 `_1` 副本）、`import_fbi_csv_live`、`upsert_gvt_csv_live`（支持结构体 `RETAIN` 成员子行合并导入）、`create_gvt_live`、`create_subroutine_live`、`open_project_tree_item_live`（`WM_MDIACTIVATE <2ms` 切页 + 标题强校验）、`save_and_compile_live`；
     - **可视化逐元素写入与原地增删改**：`live_paste_ladder(..., stream_elements=True, element_delay_sec=0.26, network_delay_sec=0.48)` + `insert_ladder_networks_live` / `append_ladder_networks_live` / `replace_ladder_network_live` / `delete_ladder_networks_live`（左侧树直跳 + 蓝色焦点格定位网络头 + `Ctrl+X` 删整网，严格保留尾部空网络、零多余横线、自动还原原剪贴板）；
   - **`AutoShopProjectPatcher` / `tools/patch_project.py`**：针对已有关闭工程做单文件原地增量修改（增改单个 `.LD`/`.gvt`/`.FB`/`.FC`/`.stru`/注释），未动到的全部文件逐字节保留，内置 `.autoshop_backups/` 快照与一键 `rollback_last_patch`。

---

## 目录结构

```text
autoshop-native-writer/
├── SKILL.md                          # 通用开源 Agent Skill 入口（原生支持用户自带模板）
├── autoshop.template.example.json    # 自定义模板路径配置示例
├── autoshop_writer/                  # 独立 Python 包（仅依赖标准库）
│   ├── __init__.py                   # 统一导出高阶 API、模板扫描与底层模块
│   ├── project_writer.py             # 高阶编排器 AutoShopProjectBuilder（支持 BYOT 三层覆盖）
│   ├── project_patcher.py            # 原地增量补丁器 AutoShopProjectPatcher 与一键回滚
│   ├── clipboard_live.py             # 全链路零重启 IDE 操控、CSV/FE 导入与实时流式写入引擎
│   ├── standard_blocks.py            # 一键标准轴/单双阀气缸/产量统计/三色灯生成器与无锁磁盘读回
│   ├── template_inspector.py         # 任意模板目录 / .hcpp 接口自动扫描器
│   ├── native_ld.py                  # .LD / .FB 变量编解码与梯形图布局引擎
│   ├── native_helpers.py             # 原生读回、.hcp 加解密、图形 FB/FC 调用
│   ├── hcpptool.py                   # .hcpp 归档读写、解包、roundtrip 校验
│   ├── ldtool.py / ldstruct.py       # .LD 概要与版式结构比对工具
│   └── auditor.py                    # 原生二进制静态质检模块
├── tools/
│   ├── inspect_template.py           # CLI 模板接口扫描器（输出 Markdown / JSON）
│   ├── live_paste.py                 # CLI 实时剪贴板热粘贴（默认 Mode 2 自动直贴 + 还原剪贴板）
│   ├── patch_project.py              # CLI 原地增量修改与回滚工具
│   ├── buildEasy521Io.py             # Easy521 本体与 GL20 扩展 IO 样例生成器
│   ├── audit_project.py              # CLI 静态质检入口
│   └── sync_hcpp.py                  # CLI .hcpp 同步与逐字节校验工具
├── templates/
│   ├── easy521-standard-plc/         # 默认标准小型 PLC 模板工程（含 7 FB + 1 FC + 6 STRU）
│   └── reference/                    # 空白底座、.hcpp 种子与原生格式参考样件
├── examples/
│   ├── 01_build_io_demo.py           # 生成本体 8入8出 与 扩展 16入8出 IO 样例
│   ├── 02_build_custom_fb_fc_project.py # 综合演示：标准块复用 + 自定义 STRU/FB/FC/GVT/LD
│   └── 03_live_paste_and_patch_demo.py  # 演示原地增量补丁/回滚与 Mode 2 实时剪贴板热贴
├── docs/
│   ├── 快速开始.md
│   ├── 自定义模板接入指南.md
│   ├── 实时热粘贴与原地增量修改.md
│   ├── 原生文件格式与写入顺序.md
│   ├── 功能块与实例复现指南.md
│   └── AutoShop实操避坑与故障恢复.md
└── tests/
    └── run_tests.py                  # 全自动隔离回归测试
```

---

## 快速上手

### 环境要求

- **生成与质检**：Python 3.9+（仅用标准库，跨平台可运行）
- **编译与离线仿真**：Windows + AutoShop V4.12.0.3（含本地仿真组件）

### 1. 运行回归自测（验证环境与全部模板）

```powershell
python -X utf8 tests/run_tests.py
```

### 2. 运行写入示例

```powershell
# 生成基础本体 IO 与 GL20 扩展 IO 样例（默认输出至临时目录）
python -X utf8 examples/01_build_io_demo.py

# 使用高阶 API 生成含标准块复用 + 自定义 FB/FC/STRU/GVT/分级目录 的完整工程
python -X utf8 examples/02_build_custom_fb_fc_project.py --output ./out/demo_project
```

### 3. 接入你自己的模板（BYOT）

```powershell
# 扫描你自己的模板工程目录或 .hcpp，输出所有 FB/FC 引脚与结构体清单
python -X utf8 tools/inspect_template.py "D:\MyTemplates\MyPLC"

# 或通过环境变量零改代码切换默认模板目录
$env:AUTOSHOP_TEMPLATE_DIR = "D:\MyTemplates\MyPLC"
```

### 4. 对生成的工程运行静态质检与归档同步

```powershell
# 原生二进制静态质检（加 --strict-hcpp 严格校验 .hcpp 同步）
python -X utf8 tools/audit_project.py ./out/demo_project --strict-hcpp

# 在 AutoShop 保存或外部微调后，按磁盘文件同步重建 .hcpp 并校验 byte-identical
python -X utf8 tools/sync_hcpp.py ./out/demo_project
```

### 5. 在 Python 代码中调用高阶写入 API

```python
from autoshop_writer import (
    AutoShopProjectBuilder,
    DataType,
    coil,
    contact,
    fb_call,
    instruction,
    network,
    rung,
    scalar_var,
)

builder = AutoShopProjectBuilder(
    "./out/my_plc",
    "myPlcProject",
    description="使用 autoshop-native-writer 生成的 Easy521 工程",
)
builder.copy_standard_fb("mapDigitalInputGroup")
builder.add_gvt(
    "HmiControl",
    [
        scalar_var(DataType.BOOL, "startCmd", "OFF", "启动命令"),
        scalar_var(DataType.REAL, "targetPos", "100.0", "目标位置 mm", retain=True),
    ],
    folder="HMI",
)
builder.set_main([
    network("示例网络", [rung([contact("startCmd")], [instruction("SET M0")])]),
])
summary = builder.build(sync_archive=True, verify=True)
print(summary)
```

---

## 文档索引

- [Agent Skill 入口 (SKILL.md)](SKILL.md)
- [快速开始](docs/快速开始.md)
- [自定义模板接入指南（BYOT）](docs/自定义模板接入指南.md)
- [实时热粘贴（Mode 2）与原地增量修改指南](docs/实时热粘贴与原地增量修改.md)
- [原生文件格式与写入顺序](docs/原生文件格式与写入顺序.md)
- [功能块与实例复现指南](docs/功能块与实例复现指南.md)
- [AutoShop 实操避坑与故障恢复](docs/AutoShop实操避坑与故障恢复.md)

## 使用边界与声明

- 已实测基线为 **AutoShop V4.12.0.3** + **Easy521-0808TN**（`GCMModal=H6UA8`）：
  - 离线整包示例 `examples/01_build_io_demo.py` 与 `examples/02_build_custom_fb_fc_project.py` 均一次通过 AutoShop V4.12.0.3 `F7` 全部编译（`0` 错误）；
  - 全链路零重启实机压测（3 轴 + 3 单阀缸 + 1 双阀缸 + 三色灯 + 产量统计，17 个 POU / 124 条逻辑网 / 11,331 步）：从零 9 POU 慢速逐元素演示 `75.6s`、二次扩充（+1 轴 +2 气缸 + 产量统计）`55.9s`、三次客户增改（+1 轴 +1 双阀气缸）`42.4s`，全程 `F7` `0` 错误、`0` 逻辑警告、`0` 多余横线、`0` 中间空网；切换其他控制器型号或软件大版本时，请先在独立副本上通过 `F7` 全部编译与离线仿真验证。
- 静态质检与文件回读通过**不替代** AutoShop 实编（`F7`）、逐拍逻辑审核与现场安全验收。操作前务必先关闭目标工程，避免覆盖磁盘改动；测试期间请勿连接或下载到未确认的实机 PLC。

## License

MIT License
