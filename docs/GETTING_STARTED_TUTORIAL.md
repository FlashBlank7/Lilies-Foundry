# 入门实操 · 晶圆日检风险分流

早班操作员在 Appliance 填一个检测日期。不需要上传表格。流程从指定端口的业务 API 读取当天日检表，用 CPU 逻辑回归算故障风险，把缺关键读数或分数临界的行送人工复核，只把过门禁的行写回业务 API。课内的业务 API 用独立 SQLite 存回执，可检查每笔是否真的落库。

```text
输入日期 → GET 日检表 → Python 读取 CAS 权重评分 → Gate 行数守恒 → POST 预测
                                                      └→ Quarantine → 修复后重跑冻结批次
```

`🟢 正常放行` / `🔴 高危预警` 都可以过数据门禁。红色是预测预警，不是物料放行指令。`🟡 待人工复核` 才是这次不回写。1.1.0 增加 `🟠 重点巡检`，用于通过复核筛选、分数在 0.50 至 0.75（不含 0.75）的记录，复核半宽由 0.08 改为 0.05。两个版本使用同一模型。

## 1. 先看完整建包目录

```text
examples/tutorials/daily-wafer-triage.lilies/
├── AGENTS.md                       # AI / 实习生改包规则、来源行定位、检查命令
├── manifest.json                   # v1.0.0 拓扑、字段、槽位、摘要产物和 HTTP 契约
├── steps/
│   └── predict.py                  # 纯标准库推理、打标、隔离和生成摘要
├── dev/
│   ├── dataset.lock.json           # 数据归属、ZIP / 成员 / 产物 SHA-256、切分和训练口径
│   ├── train_export.py             # 离线训练并生成锁、模型、业务样本与评估真值
│   ├── wafer_logreg_v1.model.json   # 14 个特征的训练中位数、缩放值、系数与截距
│   └── v1.1.0_upgrade/
│       ├── manifest.json           # 同包 ID、同连接槽与模型、更新版本和默认半宽
│       └── steps/
│           └── predict.py          # 新增橙色巡检徽章，摘要 / 回写记录标注 1.1.0
├── mocks/
│   ├── schema.sql                  # 业务原表、当前预测和幂等回执三张 SQLite 表
│   ├── seed_batches.json           # 真 SECOM 传感器记录，不含真值标签
│   └── service.py                  # Bearer 鉴权、批次快照、事务回写与断线注入
└── tests/
    ├── ground_truth_blind.json     # 盲批真标签，只给评估端使用
    ├── reference_oracle.py         # NumPy/SciPy 独立复算与标签评估
    └── test_delivery.py            # Foundry → Appliance → 外部 SQLite 生命周期验收
```

| 物件 | 打包后去哪里 |
| --- | --- |
| `manifest.json`、`steps/predict.py` | `.lilies.tar` 中的 `bundle/package/daily-wafer-triage.lilies/`。Foundry 的运行白名单还允许本例未用的 `prompts/`。 |
| 模型 JSON 与冻结运行包归档 | 交付文件里各是一份 `bundle/blobs/sha256/<digest>`，导入后各进入 Appliance `<data>/blobs/sha256/<digest>`。模型通过槽位按哈希挂载，冻结运行包归档与外层交付 TAR 不是同一对象。 |
| 包清单及版本目录 | `bundle/bundle_manifest.json` 记载运行文件和 Blob 哈希。首次默认激活的 1.0.0 安装在 `<packages>/daily-wafer-triage.lilies/`。后续新版本以及使用 `--no-activate` 暂存的新版本安装在 `<packages>/.versions/daily-wafer-triage/<version>/daily-wafer-triage.lilies/`。 |
| `AGENTS.md`、`dev/`、`mocks/`、`tests/` | 不进入运行目录或交付 TAR。模型作为显式 CAS 对象交付，`dev/` 本身不交付。端口、凭据和业务库由现场单独提供。 |

数据来自 Michael McCann 和 Adrian Johnston（2008）的 SECOM，DOI `10.24432/C54305`，CC BY 4.0。原 ZIP 中 1,567 条实测记录包含 590 列数值，日期和真标签在独立文件。教程将原始 `NaN` 转为 JSON `null`，记录的 ID 由原文件行号生成。1,225 条早期记录用于选特征、填补、标准化和拟合。自 2008-10-02 起的 342 条完全不参与训练，演练从其中三天按时间取 25 / 25 / 18 条。三天的未分流分数以 0.50 对照真值是 TP 2、TN 47、FP 16、FN 3，仅证实该样例的行为，不是产线效果承诺。类别加权分数也未经概率校准。 [UCI 数据与署名](https://archive.ics.uci.edu/dataset/179/secom) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)

## 2. 启动本地业务 API（终端 A）

所有终端都从仓库根目录执行。先在开发环境安装项目（`python -m pip install -e .`），以下亦可用 `PYTHONPATH=src` 从源码运行。如果端口或教程目录已用过，换新端口/新目录并在两个终端同步替换，避免旧回执影响观察。

PowerShell

```powershell
$env:WAFER_LAB = Join-Path $env:TEMP 'lilies-wafer-tutorial'
$env:WAFER_DEMO_TOKEN = 'local-wafer-demo-only'
$pkg = 'examples/tutorials/daily-wafer-triage.lilies'
python "$pkg/mocks/service.py" --db "$env:WAFER_LAB/business.sqlite" --port 8765
```

Linux / macOS Bash

```bash
export WAFER_LAB="${TMPDIR:-/tmp}/lilies-wafer-tutorial"
export WAFER_DEMO_TOKEN='local-wafer-demo-only'
pkg=examples/tutorials/daily-wafer-triage.lilies
python "$pkg/mocks/service.py" --db "$WAFER_LAB/business.sqlite" --port 8765
```

保持服务运行。它打印实际端口，首次启动把真实样本写入独立业务库。同一个 `batch_date` 的整批 GET 由一条 SQLite 查询读取。若单独试分页，第一页加 `page_size=10`，后续页传回第一页返回的 `snapshot`，不能把变化中的数据直接按偏移量拼接。

## 3. 导入 1.0.0、绑定连接、打开工作台（终端 B）

PowerShell

```powershell
$env:PYTHONPATH = 'src'
$env:WAFER_LAB = Join-Path $env:TEMP 'lilies-wafer-tutorial'
$env:WAFER_DEMO_TOKEN = 'local-wafer-demo-only'
$pkg = 'examples/tutorials/daily-wafer-triage.lilies'
$model = "$pkg/dev/wafer_logreg_v1.model.json"
$sha = '3f7a00c3f75c09fce1a48d6f53abbc0bb1108361547ebbe6bd8311a6c4a579a0'
python -m lilies.cli --data-dir "$env:WAFER_LAB/foundry" blob ingest $model --expected-sha256 $sha
python -m foundry.cli build $pkg
python -m foundry.cli bundle $pkg --data-dir "$env:WAFER_LAB/foundry" --bundle-dir "$env:WAFER_LAB/daily-wafer-triage-1.0.0.lilies.tar"
python -m foundry.cli import-bundle "$env:WAFER_LAB/daily-wafer-triage-1.0.0.lilies.tar" --data-dir "$env:WAFER_LAB/appliance" --packages-dir "$env:WAFER_LAB/packages"
python -m lilies.cli --data-dir "$env:WAFER_LAB/appliance" env bind-connector --slot daily_form_api --base-url http://127.0.0.1:8765 --methods 'GET,POST' --paths='/api/v1/daily-forms,/api/v1/predictions,/api/v1/predictions/outcome' --secret-env WAFER_DEMO_TOKEN
python -c "import os; from pathlib import Path; from uvicorn import run; from lilies.api import create_app; from lilies.sandbox import SandboxConfig, SandboxMode; p=Path(os.environ['WAFER_LAB']); run(create_app(p/'appliance',SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV),p/'packages'), host='127.0.0.1', port=8000)"
```

Linux / macOS Bash

```bash
export PYTHONPATH=src
export WAFER_LAB="${TMPDIR:-/tmp}/lilies-wafer-tutorial"
export WAFER_DEMO_TOKEN='local-wafer-demo-only'
pkg=examples/tutorials/daily-wafer-triage.lilies
model="$pkg/dev/wafer_logreg_v1.model.json"
sha=3f7a00c3f75c09fce1a48d6f53abbc0bb1108361547ebbe6bd8311a6c4a579a0
python -m lilies.cli --data-dir "$WAFER_LAB/foundry" blob ingest "$model" --expected-sha256 "$sha"
python -m foundry.cli build "$pkg"
python -m foundry.cli bundle "$pkg" --data-dir "$WAFER_LAB/foundry" --bundle-dir "$WAFER_LAB/daily-wafer-triage-1.0.0.lilies.tar"
python -m foundry.cli import-bundle "$WAFER_LAB/daily-wafer-triage-1.0.0.lilies.tar" --data-dir "$WAFER_LAB/appliance" --packages-dir "$WAFER_LAB/packages"
MSYS2_ARG_CONV_EXCL='--paths=' python -m lilies.cli --data-dir "$WAFER_LAB/appliance" env bind-connector --slot daily_form_api --base-url http://127.0.0.1:8765 --methods 'GET,POST' --paths='/api/v1/daily-forms,/api/v1/predictions,/api/v1/predictions/outcome' --secret-env WAFER_DEMO_TOKEN
python -c "import os; from pathlib import Path; from uvicorn import run; from lilies.api import create_app; from lilies.sandbox import SandboxConfig, SandboxMode; p=Path(os.environ['WAFER_LAB']); run(create_app(p/'appliance',SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV),p/'packages'), host='127.0.0.1', port=8000)"
```

`SUBPROCESS_DEV` 只用来在本机体验可信脚本。生产环境使用默认禁网 Docker 沙箱，见[部署与更新](DEPLOYMENT_AND_UPDATES.md)。

## 4. 在网页修复一条隔离行，核对 SQLite

1. 打开 `http://127.0.0.1:8000`，选「晶圆日检风险分流」，日期填 `2008-10-02`，保留 `0.08`，点击「启动运行」。本例读取 25 行。记下运行历史中的父运行，下载 `daily_triage_summary.json` 查看全部 25 行的分数和徽章。
2. 在隔离表找到 `secom-1235`（缺少 `sensor_059`，从零开始的源行索引为 9）。展开「编辑 14 个字段」，填写 `-5.4145`，点击「保存并重跑批次」。这个值取自另一条真实记录 `secom-1229`，仅演示怎么提交经人工核实的更正，并非对目标晶圆实测值的声明。子运行基于父运行冻结的 GET 批次，不重新读取远端；本行过门禁后新增回写，其余已过门禁行不再写。临界行仍然待审。
3. 在第三个终端设置同一个 `WAFER_LAB` 后，用只读方式检查业务数据库。下面的命令两种终端通用。

```text
python -c "import os, sqlite3; from pathlib import Path; p=Path(os.environ['WAFER_LAB'])/'business.sqlite'; c=sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True); print(*c.execute('SELECT form_id, write_count, payload_json FROM prediction_writebacks ORDER BY form_id'),sep=chr(10)); print('receipts=',c.execute('SELECT COUNT(*) FROM idempotency_receipts').fetchone()[0])"
```

真实系统的复核值必须可追溯到实际业务凭证。课内可自动验收远端重排、写入后断线、`resume` 回查和重复键冲突，命令见末尾；不用改真实业务表。

## 5. 发布 1.1.0、激活并回滚

在第三个终端执行。下面先将升级源码复制到独立的 `.lilies` 目录（Foundry 要求目录名带此后缀），再暂存安装、检查和切换该版本。**不重新绑定连接器，也不重启业务 API。**

PowerShell

```powershell
$env:PYTHONPATH = 'src'
$env:WAFER_LAB = Join-Path $env:TEMP 'lilies-wafer-tutorial'
$pkg = 'examples/tutorials/daily-wafer-triage.lilies'
$upgrade = "$env:WAFER_LAB/upgrade/daily-wafer-triage.lilies"
New-Item -ItemType Directory -Force "$env:WAFER_LAB/upgrade" | Out-Null
Copy-Item -LiteralPath "$pkg/dev/v1.1.0_upgrade" -Destination $upgrade -Recurse
python -m foundry.cli build $upgrade
python -m foundry.cli bundle $upgrade --data-dir "$env:WAFER_LAB/foundry" --bundle-dir "$env:WAFER_LAB/daily-wafer-triage-1.1.0.lilies.tar"
python -m foundry.cli import-bundle "$env:WAFER_LAB/daily-wafer-triage-1.1.0.lilies.tar" --data-dir "$env:WAFER_LAB/appliance" --packages-dir "$env:WAFER_LAB/packages" --no-activate
python -m lilies.cli --data-dir "$env:WAFER_LAB/appliance" package versions daily-wafer-triage --packages-dir "$env:WAFER_LAB/packages"
python -m lilies.cli --data-dir "$env:WAFER_LAB/appliance" package activate daily-wafer-triage 1.1.0 --packages-dir "$env:WAFER_LAB/packages"
```

Linux / macOS Bash

```bash
export PYTHONPATH=src
export WAFER_LAB="${TMPDIR:-/tmp}/lilies-wafer-tutorial"
pkg=examples/tutorials/daily-wafer-triage.lilies
upgrade="$WAFER_LAB/upgrade/daily-wafer-triage.lilies"
mkdir -p "$WAFER_LAB/upgrade"
cp -R "$pkg/dev/v1.1.0_upgrade" "$upgrade"
python -m foundry.cli build "$upgrade"
python -m foundry.cli bundle "$upgrade" --data-dir "$WAFER_LAB/foundry" --bundle-dir "$WAFER_LAB/daily-wafer-triage-1.1.0.lilies.tar"
python -m foundry.cli import-bundle "$WAFER_LAB/daily-wafer-triage-1.1.0.lilies.tar" --data-dir "$WAFER_LAB/appliance" --packages-dir "$WAFER_LAB/packages" --no-activate
python -m lilies.cli --data-dir "$WAFER_LAB/appliance" package versions daily-wafer-triage --packages-dir "$WAFER_LAB/packages"
python -m lilies.cli --data-dir "$WAFER_LAB/appliance" package activate daily-wafer-triage 1.1.0 --packages-dir "$WAFER_LAB/packages"
```

也可通过 Appliance HTTP API 操作。调用 `GET /api/v1/packages/daily-wafer-triage/versions` 查看 `installed_versions`、`active_version` 和 `active_package_dir`。向 `POST /api/v1/packages/daily-wafer-triage/activate` 提交 JSON `{"version":"1.1.0"}` 即可激活，提交 `{"version":"1.0.0"}` 即可回滚。两个版本各自保存在原安装目录，历史续跑和复核沿用父运行记录的目录。

刷新网页，选择 1.1.0，日期填 `2008-10-03`，用默认 `0.05` 运行。若旧标签页仍显示 1.0.0，点击运行会收到 HTTP 409，页面随即重新加载活动版本。核对新版参数后再次运行。在报表下载的 JSON 以及 SQLite 的 `payload_json` 中核对 `1.1.0` 和新增的橙色标记。回滚时执行对应终端命令，再刷新网页确认活动版本回到 1.0.0。

```powershell
python -m lilies.cli --data-dir "$env:WAFER_LAB/appliance" package activate daily-wafer-triage 1.0.0 --packages-dir "$env:WAFER_LAB/packages"
```

```bash
python -m lilies.cli --data-dir "$WAFER_LAB/appliance" package activate daily-wafer-triage 1.0.0 --packages-dir "$WAFER_LAB/packages"
```

回滚只切换新运行的版本，不撤销业务库已提交的写入。本包用 `triage:{form_id}:{model_version}` 作幂等键，同版本重放同一内容只读旧回执。用不同参数改写同一单据会改变内容，已经占用的同一键将收到 409。生产任务若允许重算覆盖，需要先定义业务修订号或更正流程。

## 6. 复现数据与验收

运行时不依赖 NumPy 或 scikit-learn。开发验收另需 `pytest`、`numpy`、`scipy`，复训还需 `scikit-learn`。准确记录的训练依赖版本见 `dev/dataset.lock.json`。`dev/train_export.py` 默认读取系统临时目录下的 `secom.zip`（也可以用 `--archive /path/to/secom.zip` 指定从 UCI 下载的同 SHA-256 压缩包）。试新工具链可用 `--output-root` 输出到独立目录后对比模型哈希，不要在未经验证时覆盖发布资产和更新 pin。

```bash
python examples/tutorials/daily-wafer-triage.lilies/dev/train_export.py --help
python examples/tutorials/daily-wafer-triage.lilies/tests/reference_oracle.py
python -m pytest examples/tutorials/daily-wafer-triage.lilies/tests/test_delivery.py -q
```

测试使用临时 Appliance 和真实本地 HTTP/SQLite，始终跑开发沙箱。Docker daemon 可用时还对比分数和产物，在缺镜像时尝试构建默认镜像。原始数据与教程版真值都不使用在运行包内。
