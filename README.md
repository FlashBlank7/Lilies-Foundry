# Lilies 2.0

Lilies 面向已有业务流程的工厂和企业。它把表格、业务规则、传统模型和受控接口接成可在内网运行的流水线。验算结果有据可查，疑难记录留给人复核，新增流程以离线包交付。

## 两端分工

| | 谁使用 | 做什么 |
| --- | --- | --- |
| **Lilies Appliance** | 客户现场 | 在固定工作台运行已部署流程，填写参数或映射表头，查看只读 DAG，复核 `Quarantine` 并下载结果。可启用受限 Operator Copilot 和本地模型托管，不提供流程搭建器。 |
| **Lilies Foundry** | 我方工程团队 | 在本地编辑、检查、盲测并导出 `.lilies.tar`。需要窄口语义判断时，才按需训练和打包小模型 LoRA。 |

开发在同一仓库。交付时物理分离，只部署 Appliance 和经过白名单筛选的运行包。训练、模拟服务、真值和开发规则留在内部。

## 四条设计原则

1. **守恒先于放行。** 明确应处理的行数或金额，无法自动确认的记录进入人工复核。
2. **算术归代码，语义判断只走窄口。** 用确定性步骤处理规则明确的输入，必要时才把少量文本交给带 JSON Schema 的模型。
3. **五种节点，业务全部留在包内。** 内核提供输入、计算、模型、HTTP 和门禁，不收行业硬编码。
4. **离线包和只读资产可核验。** 模型按 SHA-256 读取，版本独立安装。支持的 LoRA 可交付 PEFT 和 GGUF，现场先运行探针，再决定是否启用模型。

## 进度与路线图

| 阶段 | 范围 |
| --- | --- |
| M1–M2 · 已有基线 | 包契约、CAS、禁网沙箱、守恒及隔离。Environment、HTTP 幂等、断线回查和续跑。 |
| M3–M5 · 已有基线 | Appliance 工作台、本地模型和受限 Copilot、内部 Foundry 构建与窄口蒸馏。实测能力与上线条件见边界文档。 |
| P0 · 巩固交付 | 用真实数据复验读源、回写、冻结批次复核、升级与回滚。 |
| P1 · 团队迭代 | 固化架构师到测试员的交接、复现命令、盲测口径与证据留档。 |
| P2 · 规划 | Foundry Hub 脱敏归档和 Idle Arena 离线对比，还未实现。 |

## 5 分钟快速体验

在仓库根目录运行。需要 Python 3.9+ 已安装项目依赖（新环境先运行 `python -m pip install -e .`）。本例使用现成采购对账输入，仅本地开发模式，不需要 Docker、GPU 或外部接口。

```powershell
$env:PYTHONPATH = 'src'
$env:LILIES_QUICKSTART = Join-Path $env:TEMP 'lilies-quickstart'
```

```bash
export PYTHONPATH=src
export LILIES_QUICKSTART="$(mktemp -d)/lilies-quickstart"
```

两种终端接着执行同样的命令。

```text
python -m lilies.cli package validate examples/t-smoke.lilies
python -c "import json, os; from pathlib import Path; from lilies.cli import main; p=Path('examples/t-smoke.lilies'); sample=json.loads((p/'tests/unseen_inputs.json').read_bytes())['sample']; raise SystemExit(main(['--data-dir',os.environ['LILIES_QUICKSTART'],'--sandbox-mode','subprocess_dev','run',str(p),'--inputs',json.dumps(sample['inputs']),'--params',json.dumps(sample.get('params',{}))]))"
```

输出包含 `status: completed`、运行 ID、门禁统计与可下载产物。要体验网页复核和跨版本部署，请接着做晶圆教程。

## 文档地图

| 文档 | 你会找到什么 |
| --- | --- |
| [架构宪法](docs/ARCHITECTURE_CONSTITUTION.md) | 双端边界、五条铁律和 M1–M5 原始路线图 |
| [晶圆日检入门](docs/GETTING_STARTED_TUTORIAL.md) | 真实 SECOM 数据，从建包、网页复核到回写与升级 |
| [能力边界](docs/CAPABILITY_BOUNDARIES.md) | 现状三色表、六项定量边界和复现方法 |
| [部署与更新](docs/DEPLOYMENT_AND_UPDATES.md) | Lite / AI、离线安装、版本管理与测试交接 |
| [Foundry 工具链与归档](docs/FOUNDRY_SERVER_AND_ARCHIVE.md) | 现有命令、开发节奏和未上线的服务器规划 |
| [ERP 集成指南](docs/ERP_INTEGRATION_GUIDE.md) | 客户业务单据接口与内部项目交付台账 |
