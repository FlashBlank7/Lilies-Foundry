# Lilies 2.0（Lilies Appliance & Lilies Foundry）

> **面向工业与企业内网交付的「防算错、可复核、可断网运行」业务流水线一体机，以及配套的内部打包与小模型蒸馏母机**
>
> 用 **约 6,000 行零业务污染内核** 替代旧版 **19.8 万行** 低代码膨胀平台：对外向客户交付“只用不搭、金额行数强守恒、异常单据自动隔离待审”的傻瓜式运行台（`Lilies Appliance`）；对内沉淀标准化的离线业务包构建、窄口小模型蒸馏与质量门禁工具链（`Lilies Foundry`）。

---

## 目录

1. [三分钟看懂：这是什么？能帮企业解决什么痛点？（非技术人员必读）](#一三分钟看懂这是什么能帮企业解决什么痛点非技术人员必读)
2. [核心设计理念：踩过 23 个真实工业项目的坑后，我们为什么这么设计？](#二核心设计理念踩过-23-个真实工业项目的坑后我们为什么这么设计)
3. [甲方现场长什么样？非专业人员日常使用的五大功能](#三甲方现场长什么样非专业人员日常使用的五大功能)
4. [To-B 项目怎么落地？四类典型企业场景的选型与搭法方案](#四to-b-项目怎么落地四类典型企业场景的选型与搭法方案)
5. [手把手部署与实战指南：从零克隆到跑通四大任务](#五手把手部署与实战指南从零克隆到跑通四大任务)
6. [诚实划清能力边界：功能现状、实测压测红线与不适用场景](#六诚实划清能力边界功能现状实测压测红线与不适用场景)
7. [内部团队协作规范与未来演进构想](#七内部团队协作规范与未来演进构想)
8. [仓库目录结构速览](#八仓库目录结构速览)

---

## 一、三分钟看懂：这是什么？能帮企业解决什么痛点？（非技术人员必读）

很多工厂和企业在做数字化或引入 AI 时，都会卡在同一个尴尬夹层里：
- **直接用外网大模型聊天网页（如 ChatGPT / 通用智能体）**：商业合同和成本表不敢往外网传；让它算 40 家供应商的对账单，它看着像模像样，实则漏算十几笔售后单也不吭声；每次回答格式还不一样，没法直接进业务系统。
- **买重型低代码平台或定制大系统**：动辄几十万行代码、满屏连线积木，工厂的财务大姐、排产班长根本不会搭，开发商每改一个小需求又牵一发动全身。
- **找人写一次性 Python 脚本**：脚本作者一离职就没人敢动；遇到客户换了 Excel 表头名字就报错崩溃；写外部 ERP 时一旦中途断网，重跑一遍就造成**双倍重复入账**。

**`Lilies 2.0` 的解法非常干脆——把“搭车的工场”和“开车的驾驶室”彻底分开：**

1. **发给客户现场的软件叫 `Lilies Appliance`（一体机运行台）**：
   - **只用不搭，打开浏览器就能干活**：里面没有任何写代码或拖连线的复杂界面。业务员只需：**上传日常 Excel / CSV 表 → 点选对齐表头列名 → 点击运行 → 查看自动拦截出来的少数异常单据（改完重跑） → 下载干净报表或安全写入 ERP**。
   - **全内网断网可用**：纯表格、算账、排产、树模型预测类项目，一台普通办公电脑（纯 CPU）就能跑；需要读文本审合同的项目，支持在内网挂载本地开源小模型（有显卡自动走高速通道，没显卡也能用 CPU 跑）。
2. **留在我们自己开发团队手里的工具叫 `Lilies Foundry`（内部锻造台）**：
   - 我们把每个客户的定制逻辑、清洗脚本、核验规则乃至瘦身后的专属小模型补丁，统一编译成一颗**只读防篡改的 `.lilies` 离线业务包**（就像游戏卡带一样），拷进客户的 `Appliance` 即可运行，平台底座一行代码都不用改。

---

## 二、核心设计理念：踩过 23 个真实工业项目的坑后，我们为什么这么设计？

这套架构不是坐在白板前空想出来的，而是在复盘 **19.8 万行旧平台代码** 与 **23 个真实横向工业项目**（半导体倒装焊、光纤衰减、光伏硅棒切割排产、41 家供应商拆账、ERP 核销、法务合同审查等）的真实教训后定型的：

### 理念 1：宁可拦下来让人看一眼，绝不悄悄算错一分钱（守恒硬门禁 + `Quarantine` 隔离台）
在工业和财务场景里，最致命的从来不是自动通过率只有 92% 而不是 95%，而是**“静默丢数”和“带病放行”**：
- **真实教训 A（财务拆账 `D-02`）**：早期脚本在拆解 41 家供应商账单时，遇到 14 条名字对不上的售后退款单，一声不吭直接丢弃，平白少算 **`1,947.96` 元**。
- **真实教训 B（硅棒切割 `P04`）**：排产算法在二阶段切毛棒时算了 `2 mm/刀` 线切损耗，一阶段库存短棒二次截断却漏扣这 `2 mm` 锯缝，真上机床切出来直接报废。
- **真实教训 C（芯片压焊 `P01`）**：遇到全压力区间都有压裂风险的高危芯片，只在几百行结果表某一格塞了一句英文提示，极易被产线工人漏看误压。
- **我们的做法**：每个业务包终点都强制配置**业务守恒门禁（`gate_step`）**——自动核对`通过行数 + 隔离行数 == 原始输入行数`、`分拆金额之和 == 总账金额`。凡是对不上号、违反工艺红线或模型拿不准的行，**一律自动分流进网页上的 `Quarantine`（异常隔离复核台）**，标明原因，由人工核改指定字段后再一键重跑。

### 理念 2：算术归代码，判断归窄口小模型（确定性三明治 `Deterministic Sandwich`）
绝不让大模型去算加减乘除、比大小或拼长篇大论。凡是涉及语义理解的流程，默认采用**“两层确定性 Python 代码夹一层极窄大模型”**的三明治结构：
1. **前菜（`python_step` 预计算）**：用 100% 确定性的代码完成金额汇总、单位换算、正则初筛，把候选法条或分类项准备好；
2. **夹心（`llm_step` 窄口语义判断）**：只让模型在严格限定的 JSON 格式内做“单选题/多选题”和简短原文摘录（严禁模型自己联网调工具或自由发挥）；
3. **后盾（`python_step` 后验 + `gate_step` 分流）**：再用代码核对“模型引用的条款是不是真在候选列表里、前后字段有没有自相矛盾”，抓出破绽立刻送进隔离台。

### 理念 3：五个标准积木封顶，内核绝对零业务污染
- 旧平台之所以膨胀到 19.8 万行，是因为塞进了 `if_else`、`loop` 等几千行琐碎连线积木，还把“电梯”、“光纤”、“金蝶”等行业代码写进了底座。
- 现在**全平台永久封顶只有 5 种节点**：`input_form`（收表与映射列名）、`python_step`（禁网沙箱纯计算）、`llm_step`（窄口结构化语义判断）、`http_step`（防重幂等外部接口读写）、`gate_step`（守恒验账与异常隔离）。自动化测试每次都会对底座源码做字节级扫描，**出现任何一个具体行业词汇直接报错拦截**。

### 理念 4：一包双格式离线交付 + 开机环境自检，不让现场实施做选择题
客户现场有的电脑插着独立显卡，有的只有一台普通 CPU 工控机。`Foundry` 在打包模型补丁时，会把 **GPU 高速格式（`PEFT .safetensors`）** 和 **CPU/单卡通用加速格式（`GGUF v3 LoRA`）** 同时封进同一个 `.lilies.tar` 离线包里。部署到现场后，运行一条自检命令（`lilies model probe`），系统就会自动探测硬件与服务状态，按 `vLLM (GPU) → llama.cpp (CPU/单卡) → Lite (纯确定性无模型)` 给出清晰诊断。

```mermaid
flowchart LR
    subgraph Foundry["我方内部：Lilies Foundry（构建 · 体检 · 蒸馏 · 封包）"]
        F1["业务规则 + Python 算法步"] --> F2["可选：窄口小模型蒸馏<br/>(开源大模型出题 → 裁判筛对错 → 1.5B 轻量补丁)"]
        F2 --> F3["一键导出单文件离线包<br/>(.lilies.tar，同包内含 PEFT + GGUF 双格式)"]
    end

    subgraph Appliance["客户内网：Lilies Appliance（只用不搭 · 断网运行）"]
        A0["开机环境只读自检<br/>(model probe 自动识别 GPU / CPU / Lite)"]
        A1["1. 上传表格 & 映射表头<br/>(兼容不同厂家不同列名)"]
        A2["2. 受控执行与防重保护<br/>(禁网沙箱计算 / 断线零重复写 ERP)"]
        A3["3. Quarantine 异常隔离复核台<br/>(查看拦截原因 → 人工改值 → 一键重跑验账)"]
        A1 --> A2 --> A3
    end

    F3 ==>|"U 盘 / 内网拷入安装"| A0
    A0 -.-> A1
```

---

## 三、甲方现场长什么样？非专业人员日常使用的五大功能

对于客户现场的财务、文员、计划员和产线工程师，不需要懂任何代码或 AI 概念，日常接触的只有以下五个直观功能：

1. **跨厂家异构表头对齐（不用再手动改 Excel 列名）**
   - 供应商 A 的表头叫 `含税单价`，供应商 B 叫 `结算价(元)`——上传 `.xlsx` 或 `.csv` 后，直接在网页下拉框里把它们指认给标准字段即可运行，不用每次手动改原表。
2. **只读流程图实时亮灯进度条**
   - 网页上清晰展示当前任务走到哪一步（收表 → 计算/审查 → 验账门禁），每步处理了多少行、耗时多久一目了然，且流程完全锁定，不怕现场误删节点。
3. **`Quarantine` 异常行隔离复核与重跑台**
   - 被拦下的异常数据会单独列在一张清晰的小表里，直接用人话写明拦截原因（如“未匹配到供应商主档”、“全区间存在压裂风险”、“条款定性与修订建议前后矛盾”）。有权限的操作员可以直接在网页表格里修改允许修订的列（如补填正确供应商编码），点**【保存并重跑】**，系统会自动创建一条留痕的关联子运行重新验账，原记录永久保留备查。
4. **外部系统“彩排模式（Mock）”与断网防重保护**
   - 要往客户的 ERP / MES 系统写单据前，可以先切换成**本地彩排模式（`mock`）**在假账本上全流程试跑确认无误；切回正式环境后，哪怕写到第 250 笔时网线被踢掉，恢复网络后续跑（`resume`）也会先向外部系统核对上一笔是否已入账，确保 **0 笔重复扣款/入账**。
5. **受限安全小助手（`Operator Copilot`）与契约红绿灯**
   - 界面右侧配有一个严格受控的本地辅助小助手和“契约状态红绿灯（绿/黄/红）”。它只能帮操作员**查有哪些可用业务包、看需要准备什么表头、用白话解释某一行刚才为什么被隔离、或在操作员当面明确下令时帮忙点启动**——它从物理权限上**不能改流程、不能写代码、也不能私自读写业务数据库**。

---

## 四、To-B 项目怎么落地？四类典型企业场景的选型与搭法方案

接到不同类型的企业项目时，不需要每次从头发明轮子。直接对照下表选择对应的节点组合与客户电脑配置即可（仓库 `examples/` 目录已内置全部 8 个可直接运行的参考样板包）：

| 项目类型 | 典型客户需求举例 | 推荐节点搭法（最多 5 类积木组合） | 客户现场电脑配置要求 | 仓库内可直接参考的样板包与实测效果 |
| :--- | :--- | :--- | :--- | :--- |
| **方案 A：多表财务对账、拆账与报表清洗** | 几十家供应商每月发来格式不一的订单/发货/售后表，要自动核销拆账、抓出对不上的糊涂账 | `input_form`（多表上传+表头映射）<br>→ `python_step`（关联核销拆账）<br>→ `gate_step`（总额分毫守恒+孤儿单隔离） | **纯 CPU `Lite` 模式**<br>（普通 8G/16G 办公电脑或轻量虚拟机，**无需显卡、无需装任何大模型**） | • [d02-supplier-recon](examples/d02-supplier-recon.lilies)：41 家供应商生成 124 张工作表，精准拦住原人工脚本漏掉的 14 条孤儿售后单（`1,947.96` 元），净结款 `198,898.2478` 元分毫不差<br>• [g2-jewelry](examples/g2-jewelry.lilies) / [t-smoke](examples/t-smoke.lilies) |
| **方案 B：产线排产优化、工艺寻优与良率预测** | 硅棒/钢材怎么下刀废料最少？焊接压力调多少克既不虚焊又不压裂？传感器数据预测批次是否超标？ | `input_form`（工单/传感器表+工艺阈值）<br>→ `python_step`（运筹求解器，或加载 CAS 只读封装的 `.cbm` 树模型）<br>→ `gate_step`（物料平衡校验+高危件隔离） | **纯 CPU `Lite` 模式**<br>（同上，传统树模型与运筹求解在普通 CPU 上即可秒级完成） | • [p04-ingot-cut](examples/p04-ingot-cut.lilies)：硅棒划线配棒与机台排产，自动揪出一阶段二次截断漏扣 `2 mm` 锯缝损耗的订单送审<br>• [p01-flipchip](examples/p01-flipchip.lilies)：挂载 `4.59 MB` 树模型集成扫描 `15–24 kg` 压力窗口，29 颗芯片中精准放行 4 颗安全件、隔离 25 颗高危件<br>• [g3-fiber](examples/g3-fiber.lilies)：挂载 `39.95 MB` 衰减模型预测 |
| **方案 C：ERP / MES / WMS 业务单据防重回写** | 对完账或排完产后，要把几百笔审核通过的结算单/工单自动写入金蝶/用友/自研 ERP，断电断网绝不能重入账 | `input_form` → `python_step`<br>→ `http_step`（凭据注入 + 幂等键 + 断线状态回查 `outcome_query`）<br>→ `gate_step`（成功+隔离笔数守恒） | **纯 CPU `Lite` 模式**<br>（上线前先绑 `mock` 本地假账本演练，确认无误再切 `live` 真实接口） | • [g1-erp](examples/g1-erp.lilies)：模拟写单中途断网崩溃，重启恢复后自动回查外部状态，实测 **0 笔重复入账** |
| **方案 D：断网内网下的合同、工单、质检文本审查** | 法务审采购合同里的“隐性无限赔偿但书/背靠背付款”、客服工单定级归类，数据严禁出内网 | **确定性三明治**：<br>`input_form` → `python_step`（预筛与候选法条提取）→ `llm_step`（窄口 JSON 选择题）→ `python_step`（校验引证防幻觉）→ `gate_step`（矛盾/坏格式行进隔离台） | **自适应双选（同一离线包通用）**：<br>• **有独立显卡（推荐 ≥8G 显存）**：挂载 `vLLM` 高速并发服务<br>• **仅普通 CPU / 单卡工控机**：挂载 `llama.cpp` C++ 加速服务 | • [g4-legal](examples/g4-legal.lilies)：经 `Foundry` 用开源 `Qwen2.5-14B` 蒸馏出仅 `4.39 MB` 的 `1.5B DPO LoRA` 补丁，未见盲测条款定性+引证命中率从原版 `20.8%` 提至 `62.5%`，格式异常与矛盾项 100% 拦入 `Quarantine` |

---

## 五、手把手部署与实战指南：从零克隆到跑通四大任务

以下所有命令均已去除任何特定机器路径耦合。除单独标注的 Linux 容器环境变量写法外，单行 CLI 命令在 **Windows PowerShell** 与 **Linux / macOS** 下均可直接执行。

### 0. 环境准备与安装（约 1 分钟）

需要 **Python 3.9 及以上版本**（推荐 Python 3.10–3.12）。

```bash
# 1. 克隆仓库并进入目录
git clone https://github.com/FlashBlank7/Lilies-Foundry.git
cd Lilies-Foundry

# 2. 安装甲方一体机核心运行环境（方案 A / B / C 仅需这一步，体积轻巧）
pip install -e .

# 3.（可选）如果你需要在内部 Foundry 做小模型权重校验与 PEFT → GGUF 双格式转换，额外装上 ai 依赖
pip install -e ".[ai]"
```

---

### 实战任务 1：5 分钟启动甲方网页工作台，体验「传表 → 验账 → 隔离复核」

无需配置外部数据库、无需显卡、甚至在本地体验时无需启动 Docker，直接拉起甲方现场同款网页工作台：

**方式 A：本地免 Docker 快速体验（Windows / Linux / macOS 通用，直接用本机 Python 运行步骤）：**
```bash
python -c "from pathlib import Path; import uvicorn; from lilies.api import create_app; from lilies.sandbox import SandboxConfig, SandboxMode; Path('./demo_runtime/data').mkdir(parents=True, exist_ok=True); uvicorn.run(create_app(Path('./demo_runtime/data'), SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV), Path('./examples')), host='127.0.0.1', port=8000)"
```

**方式 B：生产级禁网 Docker 沙箱模式（所有 `python_step` 强制在 `--network none` 只读容器内隔离执行）：**
```bash
# 1. 先构建一次受限 Python 步骤沙箱镜像
docker build -f docker/python-step.Dockerfile -t lilies-python-step:latest .

# 2. 启动一体机服务（默认启用 SandboxMode.DOCKER 强隔离；Linux / macOS 写法如下）
mkdir -p ./demo_runtime/data
LILIES_DATA_DIR="$(pwd)/demo_runtime/data" LILIES_PACKAGES_DIR="$(pwd)/examples" uvicorn lilies.api:appliance_app --factory --host 127.0.0.1 --port 8000
```

启动后用浏览器打开 **`http://127.0.0.1:8000`**：
1. 在左侧已部署业务包列表中点击 **`t-smoke`**（采购与发货对账）或 **`g2-jewelry`**（异构多表汇总）；
2. 上传测试用的 `.csv` / `.xlsx` 文件，在下拉框确认表头列名映射，点击运行；
3. 若存在金额不符或异常标记的数据行，页面下方的 **`Quarantine`（异常隔离复核台）** 会自动列出该行及原因——直接在表格内修改可编辑字段并点击重跑，即可看到关联子运行全绿通过并导出结果。

*(注：在客户正式 Linux 服务器上也可直接通过 `docker compose -f docker-compose.lite.yml up -d` 容器化一键拉起全套一体机。)*

---

### 实战任务 2：用命令行做开机环境自检、配置连接器并跑通离线对账

```bash
# 1. 开机无副作用环境自检：查看本机 CPU/GPU、已装模型槽位以及 ./examples 下 8 个包哪些可直接运行
lilies --data-dir ./demo_runtime/data model probe --packages-dir ./examples --json

# 2. 校验某个业务包结构是否合法，并用内置样本直接跑一次采购与发货对账包（t-smoke）
lilies --data-dir ./demo_runtime/data pkg validate ./examples/t-smoke.lilies
python -c "import json, pathlib; p = pathlib.Path('./demo_runtime/sample_po.json'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(json.dumps(json.loads(pathlib.Path('./examples/t-smoke.lilies/tests/unseen_inputs.json').read_text(encoding='utf-8'))['sample']['inputs']), encoding='utf-8')"
lilies --data-dir ./demo_runtime/data --sandbox-mode subprocess_dev run ./examples/t-smoke.lilies --inputs "@./demo_runtime/sample_po.json"

# 3. 为 g1-erp 业务包的外部连接器绑定本地 Mock 假账本（上线前零风险离线彩排，不碰真实外部 API）
lilies --data-dir ./demo_runtime/data env bind-connector --slot erp --base-url https://erp.example.internal --methods GET,POST --paths /api/sales/daily,/api/targets,/api/kpi-reports,/api/kpi-reports/outcome --transport mock --mock-state-path ./demo_runtime/mock_erp_state.json
```

---

### 实战任务 3：我方内部打包 `.lilies.tar` → 拷入客户内网机一键安装

在真实交付时，绝不需要把整个代码仓库拷给客户，只需导出单文件离线包：

```bash
# 【我方开发机】1. 体检业务包（含窄口 Schema 静态检查，确保无测试废代码混入 steps/）
python -m foundry.cli build ./examples/t-smoke.lilies

# 【我方开发机】2. 导出单文件只读离线交付包（自动附带 SHA-256 内容寻址校验清单）
python -m foundry.cli bundle ./examples/t-smoke.lilies --data-dir ./demo_runtime/foundry_cas --bundle-dir ./demo_runtime/t-smoke-delivery.lilies.tar

# 【客户内网机】3. 核对全部 SHA-256 完整性摘要后，一键导入业务包与只读资产到客户机目录
python -m foundry.cli import-bundle ./demo_runtime/t-smoke-delivery.lilies.tar --data-dir ./demo_runtime/client_data --packages-dir ./demo_runtime/client_packages
```

---

### 实战任务 4：含窄口小模型的双格式（`PEFT + GGUF`）离线包构建与 CPU/GPU 挂载

当业务包中含有 `llm_step`（如 `g4-legal` 合同审查）时，完整交付链路如下（以下以单行跨平台命令展示）：

```bash
# 1. 复制一份待发布包副本（Linux/macOS 用 cp -r，PowerShell 用 Copy-Item -Recurse），导出脱敏训练与盲测题包
python -m foundry.cli export-hf-distill-bundle ./demo_runtime/g4-staged.lilies --step llm_review --train-rows ./tests/fixtures/g4_legal_distill/clauses_train.jsonl --eval-rows ./tests/fixtures/g4_legal_distill/clauses_blind_eval.jsonl --assertion-script ./tests/fixtures/g4_legal_distill/assert_legal_candidate.py --out ./demo_runtime/distill_job_bundle.json

# 2. 训练完成后，将结果归档（.tar.gz）与底座配置目录（仅读取几十 KB 的 config.json，无需加载数 GB 权重）
#    交回 Foundry 验真：自动完成契约核对、生成 PEFT(P) + GGUF v3(G) 双格式补丁并固定槽位
python -m foundry.cli ingest-hf-distill-result ./demo_runtime/g4-staged.lilies /path/to/your_distill_result.tar.gz --base-model-dir /path/to/Qwen2.5-1.5B-Instruct --step llm_review --adapter-choice dpo --update-slot clause_reviewer --assertion-script ./tests/fixtures/g4_legal_distill/assert_legal_candidate.py --data-dir ./demo_runtime/foundry_cas --output-dir ./demo_runtime/distill_receipt

# 3. 封装为同包内含 GPU(PEFT) + CPU(GGUF) 双权重的单文件交付包
python -m foundry.cli bundle ./demo_runtime/g4-staged.lilies --data-dir ./demo_runtime/foundry_cas --bundle-dir ./demo_runtime/g4-dual-delivery.lilies.tar --adapter-registrations ./demo_runtime/distill_receipt/adapter_registrations.json
```

**客户现场如何挂载本地推理服务？**
- **若客户机无高端显卡（CPU 或普通单卡）**：设置 `LILIES_HOME`（客户数据目录）、`LILIES_BASE_GGUF`（底座 `.gguf` 文件路径）与 `LILIES_GGUF_SHA256`（回执中的 `G` 摘要），运行 `docker compose -f docker-compose.llamacpp.yml up -d`。容器通过 `--lora-init-without-apply` 安全预载只读补丁，每次请求动态按完整路径精确匹配适配器 ID。
- **若客户机有 NVIDIA GPU**：运行 `docker compose -f docker-compose.ai.yml up -d` 拉起 `vLLM` 服务挂载共享底座与 `PEFT` 补丁。

---

## 六、诚实划清能力边界：功能现状、实测压测红线与不适用场景

为了让使用者与技术评估者在立项前就能算清账，这里**不吹牛、不藏拙**，将当前版本的功能完成度与实测性能天花板全部摊开说明。

### 6.1 功能现状三色表（哪些今天就能用？哪些还在规划中？哪些永远不做？）

| 类别 | 具体模块与能力说明 |
| :--- | :--- |
| **✅ 今天已落地**<br>*(仓库实装，701 项自动化测试全绿通过)* | • **甲方一体机全套闭环**：Web 上传与列名映射、只读 DAG 进度图、`Quarantine` 异常隔离编辑与关联子运行重跑、结果下载<br>• **五类受控执行节点**：`input_form`、`python_step`（Docker 断网只读沙箱）、`llm_step`（JSON Schema 强约束 + 契约指纹红绿灯）、`http_step`（凭据隔离 + 幂等键 + 断线状态回查续跑 + 本地 Mock 切换）、`gate_step`（行数/金额守恒硬断言）<br>• **受限 `Operator Copilot`**：严格锁死在 4 个只读/受控触发工具内，最多 3 轮工具调用<br>• **双格式小模型交付与环境自检**：内置零额外依赖 Qwen2/Qwen3 `PEFT → GGUF v3` 字节级转换器、单包双格式安装升级、`lilies model probe` / `GET /api/v1/models/probe` 无副作用探针<br>• **Foundry 质量门禁**：窄口 Schema 静态告警（`check_llm_step_narrowness`）、按阶段诚实归因的蒸馏处方诊断（`DistillDiagnosis`）、教师模型版权来源门禁 |
| **🚧 路线图构想**<br>*(设计方向已明确，但**当前代码库尚未实现**)* | • **内部可视化建包轻工作台**：目前内部工程师仍使用命令行（`foundry.cli`）与本地代码编辑器开发 `.lilies` 包，尚未提供“网页拖拽建新包 + `vscode://` 一键唤起”的前端壳<br>• **自动统计型数据泄露探针**：目前防跨行分组数据泄露（Group Leakage）依靠规范文档与人工编写裁判，尚未内置自动扫描表格统计特征的探针脚本<br>• **`Foundry Arena` 跨项目自动比武场**：目前各历史真题包已具备独立标准测试，但“跨项目自动排列组合拼图杂交打擂”的自动化调度器属于下一阶段规划 |
| **⛔ 架构永久不做**<br>*(写死在架构宪法里的防膨胀红线)* | • **绝不在甲方端提供拖拽连线画布、在线改 Python 代码或多租户应用市场**<br>• **绝不突破 5 类节点上限**（不引入 `if_else`、`loop`、`variable_assigner` 等碎片控制流积木）<br>• **绝不使用 OpenAI / Claude 等闭源商业条款受限模型的输出作为小模型蒸馏训练数据**<br>• **绝不当分布式流计算或亿级数据湖引擎使用** |

---

### 6.2 定量能力边界与使用红线（基于真机压测，附一键复现脚本）

仓库内置了零外部耦合的基准压测脚本 [benchmarks/run_boundary_benchmarks.py](benchmarks/run_boundary_benchmarks.py)，任何人在安装本项目后均可直接运行 `python benchmarks/run_boundary_benchmarks.py` 复现以下数据（下表实测环境：AMD Ryzen 7 5800H 16 逻辑核 / 32 GB 内存 / 本地 NVMe SSD / Python 3.9 / SQLite WAL）：

#### 边界 1：表格行数、文件大小与沙箱默认保护上限
- **网页单文件上传硬上限**：解码后 **`32 MiB`**（`33,554,432` 字节，超出直接返回 `HTTP 413`）。
- **极易踩坑的默认输出保护阈值**：`python_step` 沙箱为了防内存打爆，**默认单节点返回结果上限为 `256 KiB`（`262,144` 字节）**！
  - 在默认 `256 KiB` 配置下：8 列常规业务表整表回传在 **`1,000` 行（耗时 `0.50 秒`）** 正常通过，但到 **`10,000` 行** 就会触发“结果体积超限”保护拦截。
  - 将沙箱 `max_output_bytes` 调大至 `64 MiB` 后，实测扩展曲线如下（含输入冻结、子进程计算、守恒核验与 SQLite 落盘全流程）：
    - **`1,000` 行**：`0.53 秒`（数据库占用 `0.64 MiB`）
    - **`10,000` 行**：`1.21 秒`（`8,275 行/秒`，数据库占用 `5.47 MiB`）
    - **`50,000` 行**：`4.71 秒`（`10,610 行/秒`，数据库占用 `27.16 MiB`）
    - **`100,000` 行**：`8.35 秒`（`11,977 行/秒`，父进程峰值内存增量约 `248 MiB`，数据库占用 `54.29 MiB`）
- **大白话红线**：本系统最舒服的甜区是 **几百行 ～ 5 万行（极限约 10 万行以内）** 的日常业务单据与批次表。因为每个节点的中间结果都会完整存一份 JSON 快照到 SQLite 里留痕备查，**千万不要拿它直接跑百万行流水或几个 GB 的传感器原始波形**（超大数据请先在外部数据库聚合完再喂给一体机）。另外，正式环境 Docker 沙箱默认限制单步 **`2 核 CPU / 1 GB 内存 / 60 秒超时（最高可配 300 秒）`**。

#### 边界 2：Excel 文件格式与“中国式复杂表头”限制
- **仅接收三种标准文件后缀**：**`.xlsx`、`.csv`、`.json`**。老版本 Excel 97–2003 的 **`.xls`** 二进制文件以及 `.jsonl` 会被直接拒收（`HTTP 400`），遇到老系统导出的 `.xls` 需先另存为 `.xlsx` 或 `.csv`。
- **表头与公式的实话实说**：
  - 系统默认把工作表的**第一行当成单层扁平列名**——如果你的 Excel 用了**跨列合并单元格做双层大表头**（如 `A1:B1` 合并），第二列会被命名为 `_unnamed_col_2`，第二行子表头会被当成第一行数据读进去！这类高度不规则的花式报表，需要由我方在包外配一个小转换脚本（类似 `d02` 包里的 `prepare_upload.py`）或在单个 `python_step` 里专门解析。
  - 系统以只读缓存值模式（`data_only=True`）读取 Excel，**不会替你重新计算公式**。正常用 Excel 软件保存过的文件自带公式计算结果，可读出数值；但如果文件是别的程序刚拼出来、从未被 Excel 打开计算保存过的裸公式（如 `=1+2`），读出来会是空值 `null`。
  - **多工作表性能提示**：单张表 `10,000` 行上传盘点需 `2.78 秒`、流程运行需 **`3.78 秒`**（合计约 `6.56 秒`）；但如果你把 10,000 行拆成 **50 张工作表、并声明成 50 个独立输入槽**，上传盘点需 `2.70 秒`，而运行阶段因每个槽位都要重新打开一次工作簿，需 **`33.7 秒`**（合计约 `36.4 秒`）——多 Sheet 场景推荐在单个步骤内一次性遍历读取。

#### 边界 3：`Quarantine` 人工隔离复核台的适用规模
- **实测表现**：`10,000` 行里拦出 `500` 条异常行时，网页拉取全部 500 条异常列表仅需 **`60.5 ms`**，改完后触发整图重跑验账仅需 **`1.35 秒`**；但因为修改接口是按行逐条校验提交的（单次 `p50 = 14.8 ms`），连续保存 `500` 行修改需要 **`7.48 秒`**，且界面**没有“一键批量查找替换几千行”的批处理编辑器**。
- **大白话红线**：隔离台是为**“拦住那 1%～5%（几条到一两百条）拿不准的疑难单据让人拍板”**设计的。如果一次跑出来几千条全进了隔离台，说明表头映射选错了或业务规则阈值设错了，应该回头修正规则，而不是让员工在网页上手改几千行。此外，经过分组汇总（`groupby`）合并后不再对应唯一原始行号（源行号显示 `-1`）的统计行，不支持原地改值重跑。

#### 边界 4：外部系统（ERP / MES）写入速度与“零重复”的硬前提
- **吞吐边界**：`http_step` 为了保证账务安全，采用**逐行顺序发送**（本地回环实测约 **`20.5～25.2 笔/秒`**，单次默认超时 `15 秒`；`500` 笔单据在第 250 笔提交后模拟连接中断、再调用 `resume()` 恢复跑完，两段活跃执行合计 **`19.9 秒`**，实收 `500` 笔，状态回查 `1` 次，重复请求 **`0` 笔**）。它适合每次同步**几十到几千笔业务单据**，不适合高并发实时数据流。
- **“断网零重复”的诚实前提**：天下没有凭空变出来的事务魔法——发送时系统会自动附上幂等键（`Idempotency-Key`）供外部接口去重；而一旦发生“请求已发出但未收到响应就断线”的未知状态，**要让 `resume` 自动恢复续跑，业务包必须为该节点配置明确可回查的 `outcome_query` 状态查询接口**（先查清上一笔到底入没入库，已入库则直接复用回执、确认未入库才重发）。如果客户的旧系统没有可回查状态的接口或返回结果含糊，`Lilies` 会诚实地停在 `interrupted`（中断待核）保留现场，绝不盲目重发造成双倍扣款。

#### 边界 5：`llm_step` 推理速度与 `1.5B` 蒸馏小模型的真实智力上限
- **逐行顺序调用耗时账**：引擎自身的契约与 Schema 校验极快（空载回环实测 **`112.8 行/秒`**），但因为 `llm_step` 对表格是**一行一行顺序请求模型（并发=1，单行超时 `30 秒`，`0` 次自动重试）**：
  - 接 **GPU `vLLM`**（按 `1.5B` 模型约 `0.25 秒/行` 计）：审 **100 条**约 **`26 秒`**，审 **1,000 条**约 **`4.3 分钟`**；
  - 接 **纯 CPU `llama.cpp`**（按 `1.5B` 模型约 `1.5 秒/行` 计）：审 **100 条**约 **`2.5 分钟`**，审 **1,000 条**约 **`25 分钟`**。
  - **大白话红线**：**千万别把几万行原始表格直接喂给 `llm_step`！** 一定要用“确定性三明治”——先用 `python_step` 瞬间过滤掉 90% 规则明确的常规行，只把真正需要读文字判断的几十～几百条疑难文本交给 `llm_step`。
- **小模型蒸馏到底有多准？（真实 L4 显卡实验交底）**：
  在 `g4-legal` 合同文字游戏盲测（**36 道训练母题 / 24 道完全未见的盲测题**，用开源 `Qwen2.5-14B` 蒸馏 `Qwen2.5-1.5B`）中，真实成绩单如下：

  | 模型版本（均在 24 道未见盲测合同条款上实测） | 输出合法 JSON 比例 | 条款定性 + 法条引用精确命中率 (`exact`) | 连同长文本证据理由与修订建议全套严苛过关率 (`grounded`) |
  | :--- | :---: | :---: | :---: |
  | 未微调原版 `Qwen2.5-1.5B` | 100.0% | **20.8%** (`5/24`) | 0.0% (`0/24`) |
  | 仅做模仿微调 `1.5B + SFT LoRA` | 100.0% | **45.8%** (`11/24`) | 12.5% (`3/24`) |
  | 未微调大模型基线 `Qwen2.5-14B`（体积大 9 倍） | 100.0% | **54.2%** (`13/24`) | 25.0% (`6/24`) |
  | 错题对比纠错微调 `1.5B + DPO LoRA`（仅 `4.39 MB`） | 87.5% (`21/24`) | **62.5%** (`15/24`) | **29.2%** (`7/24`) |

  - **大白话交底**：
    1. **好消息**：哪怕只有 **36 条母题（凑出 26 对错题对比样本）**，`1.5B` 小模型在做**窄口选择题（定性+选法条）**时就能从 `20.8%` 飙升到 **`62.5%`**，甚至反超零样本的 `14B` 大模型！
    2. **冷水与红线**：只有几十条训练数据时，`1.5B` 在“长句子理由必须精确摘录关键证据词组”这种高要求下全套过关率只有 **`29.2%`**，而且 DPO 后出现了 **`3/24`（`12.5%`）的 JSON 格式破损**（回放到一体机时，这 3 条坏格式和 1 条前后矛盾记录被 100% 自动拦进 `Quarantine`，未污染正式结果；但仍有 5 条虽然格式与规则自洽、语义判断却与标准答案不同的记录被放行）。因此：**几十条样本训出的 `1.5B` 绝不能当“免审全自动签字员”**；按行业工程经验，若要显著压低人工隔离比例，通常需结合 `Foundry` 的 `DistillDiagnosis` 诊断处方持续扩充数百条同分布对比样本，或改配更大参数量的底座模型。
- **内置 GGUF 转换器的模型范围**：内置零依赖转换器（在安装 `.[ai]` 并提供真实 224 张量补丁与底座 `config.json` 时，实测校验+转换耗时仅 **`99 毫秒`**；未提供本地权重归档时基准脚本会自动跳过该子项）原生仅支持等秩 **Qwen2 / Qwen2.5 / Qwen3** 系列底座；若你改用 Llama、Mistral 或 MoE 底座，需在环境变量 `LILIES_LLAMA_CPP_CONVERTER` 中指向官方 `llama.cpp` 的 `convert_lora_to_gguf.py` 脚本。

#### 边界 6：单机并发规模与数据目录要求
- 一体机采用单机嵌入式 SQLite WAL 存储（实测 **12 路并发请求：8 路状态探针 + 4 路百行任务同时写入，12/12 全部成功**，探针 `p95 = 137 ms`，运行 `p95 = 561 ms`）。
- **工程选型定位**：定位于**部门级/车间级单机内网部署**（数据目录需放在本机固态硬盘上）。**严禁把 `LILIES_DATA_DIR` 挂载在 NFS / SMB 局域网共享文件夹上**（网络文件系统会破坏 SQLite 文件锁导致损坏），也不适合作为多节点水平扩展的高并发公网 SaaS 后端。

---

## 七、内部团队协作规范与未来演进构想

针对“**1 名核心架构负责人 + 多名算法/工程实习生**”的典型初创交付团队，本项目在工程组织上采用**「底座只读锁死 + 一人一包物理隔离」**：

- **核心底座只读保护**：`src/lilies/`、`foundry/` 与 `docker/` 由核心负责人配合自动化红蓝盲审维护，任何行业定制需求严禁修改底座源码。
- **一人一抽屉零冲突交付**：每位成员独立负责一个 `.lilies` 业务包目录（如 `examples/p01-flipchip.lilies/`），内含各自的 `manifest.json`、运行时 `steps/`、`prompts/` 以及仅供内部验收的 `tests/`（在 `foundry bundle` 导出给客户时，`tests/`、`mocks/` 等内部文件会被物理白名单自动剔除，绝不泄露裁判逻辑）。
- **下一阶段演进方向（Foundry 实训与 Arena 构想）**：在当前已落地的 `Foundry CLI` + `Deterministic Sandwich` 技能规范 + `DistillDiagnosis` 瓶颈处方基础上，后续计划逐步补齐面向新人的统计数据体检探针与跨历史真题自动回测比武场（`Foundry Arena`），让不同项目中验证有效的特征与校准方法能够跨项目复用验证。

---

## 八、仓库目录结构速览

```text
Lilies-Foundry/
├── AGENTS.md                        # 最高防跑偏工程准则（双端物理边界与五条铁律）
├── docs/
│   └── ARCHITECTURE_CONSTITUTION.md # 架构宪法、历史包袱切除清单与里程碑契约
├── src/lilies/                      # 甲方交付端内核（Lilies Appliance —— 约 6,000 行纯净底座）
│   ├── cas.py                       # SHA-256 只读内容寻址存储（blobs/sha256）与契约指纹
│   ├── manifest.py                  # .lilies 包协议与严格五节点枚举 Schema
│   ├── sandbox.py                   # 禁网 Docker 沙箱与开发态受控子进程执行器
│   ├── environment.py & http_step.py# 外部凭据隔离、幂等键、断线状态回查与本地 Mock 账本
│   ├── model_host.py                # vLLM / llama.cpp 路由、无副作用环境自检与契约校验
│   ├── copilot.py                   # 4 工具严格受限本地小助手（Operator Copilot）
│   ├── runner.py & db.py            # SQLite WAL 快照、断点续跑与 Quarantine 关联重跑引擎
│   ├── api.py & cli.py              # FastAPI 一体机服务与 lilies 命令行入口
│   └── static/                      # 零前端构建依赖的原生 Web 工作台界面
├── foundry/                         # 我方内部构建与蒸馏工具链（Lilies Foundry）
│   ├── compiler.py                  # 物理白名单打包、窄口 Schema 检查与双格式离线安装升级
│   ├── distill.py                   # 开源教师来源门禁、候选过滤与诚实阶段归因诊断
│   ├── gguf_lora.py                 # 内置 Qwen2/Qwen3 PEFT → GGUF v3 LoRA 字节级转换器
│   ├── cli.py                       # foundry 命令行入口
│   └── skills/                      # Deterministic Sandwich 编写总规范与蒸馏作业指导书
├── examples/                        # 8 个开箱可跑的样板包与真实历史工业项目包（t-smoke, g1–g4, d02, p01, p04）
├── benchmarks/
│   └── run_boundary_benchmarks.py   # 零外部耦合的定量能力边界压测与复现脚本
├── docker/ & docker-compose.*.yml   # Lite（纯 CPU）、AI（vLLM GPU）与 llama.cpp（CPU/单卡）编排配置
└── tests/                           # 701 项全链路回归、零业务污染扫描与工业真题验收测试套件
```

### 开发者自检与回归测试命令

```bash
# 运行内核零业务污染扫描（4 项铁律卡口）
python -m pytest tests/test_zero_pollution.py -q

# 复现本 README 第六节的全部定量能力边界压测数据
python benchmarks/run_boundary_benchmarks.py

# 运行全仓库自动化测试套件
python -m pytest -q
```
