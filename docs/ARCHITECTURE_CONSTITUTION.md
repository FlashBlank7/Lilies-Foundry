# Lilies 2.0 总体设定定稿（防跑偏架构宪法）& 分步实施路线图

> 本文件承接自架构重构对话（`b493ffe9-4d05-4114-84b7-a2f7815567a0`），固化了旧仓库（`G:\CodeField\lilies-migration\app`，19.8 万行）解剖结论、本地 30+ 真实工业项目盘点取舍，以及 `Lilies 2.0` 的完整架构与分步实施规范。

---

## 一、核心定位与双端物理分离

- **发给甲方的软件（`Lilies Appliance` 就地部署一体机）**：**没有工作流搭建器！** 里面只有：
  1. **工作流运行台**：表头列名映射与参数上传表单 + 左侧只读 DAG 流程图（实时高亮当前运行节点与处理行数） + 异常行人工复核收件箱（`Quarantine`） + 结果指标卡片与报表文件下载；
  2. **本地协调小助手（`Operator Copilot`）**：固定单循环 Harness，仅可调用 `Environment` 授予的安全工作流查询、参数引导、触发与异常解释工具；
  3. **只读资产与可选模型底座托管**：`Lite Profile` 纯 CPU 零大模型即可跑表格与传统 ML 工作流；`AI Profile` 按需启动 `vLLM` / `llama.cpp` 托管 1 份共享底座（如 `Qwen3-4B`）并按请求动态挂载各业务包自带的几十 MB 只读 LoRA 补丁。
- **留在我们内部的兵工厂（`Lilies Foundry` 构建与蒸馏工具链）**：用强模型 Harness + 行业 Skills + 离线模拟服务调试生成 `.lilies` 离线包；需要内网低算力保密部署时，用商用开源友好模型（DeepSeek-V3/R1 或大参数 Qwen3）围绕窄口 `llm_step` 合成数据并经断言过滤后微调出几十 MB 的 LoRA 权重封入包内。厂家需要新工作流时，由我方通过 Foundry 定制交付新包。

---

## 二、旧库（`G:\CodeField\lilies-migration\app`）可抽离参考点与切除清单

### 1. 允许参考/抽离的黄金底层（总计提炼控制在 ~2,000–3,000 行内）
- **禁网容器执行**：`platform/backend/src/agent_platform/sandbox.py`（非 root UID/GID、移除 capabilities、禁网 `--network none` 挂载与超时回收）与 `python_execution.py`。
- **SQLite 基础层与原子续跑语义**：`db.py`（WAL / busy timeout），参考 `workflow_storage.py` 中的运行快照与 `claim_resume` 原子占用思想、`run_deliveries.py` 产物归档。
- **HTTP 连接器与离线模拟思路**：参考 `project_http_connections.py`（加密凭据解析、路径/方法白名单）、`project_http_runtime.py`（操作 ID、`Idempotency-Key`、写入结果未知回查 `outcome_query`）与 `project_debug.py` / `simulation_provider.py`（写后断线注入 `disconnect` 模拟传输层）。

### 2. 严禁带入新库的历史技术债
- 严禁带入旧库 13 对 `<业务>.py` + `<业务>_code.py`（`cutting_candidates`, `candidate_allocation`, `interval_trends`, `rolling_forecast`, `answer_comparison` 等）及 `replenishment.py`、`forecast_models.py`、`acceptance_pm.py`（含 `elevator-fault-v1` 白名单）。
- 严禁带入 4,096 行 `blocks.py` 中的微控制流 DSL（`if_else`, `loop`, `iteration`, `variable_assigner`, `formula`）以及拆碎的 Agent 内部积木（`budget_gate`, `context_assembler`, `tool_call_router`, `subagent_spawn`、`codex_like_workspace_agent_module`、`governed_memory`）。

---

## 三、本地真实工业数据包位置与分阶段验证矩阵

> 准则：**绝不把题包供起来迁就设计**，只抽取特定真实复杂度来检验通用引擎。

1. **`T-Smoke`（秒级冒烟回归）**
   - 来源：`G:\CodeField\lilies-migration\app\benchmarks\industrial_v1\tasks.json` 及 `reference.py`（采购对账 `T1`、银行三表核销 `T5` 等，带独立参照解与未见照妖镜输入）。
   - 验证点：基础节点串联、终点守恒断言、防写死样例答案。
2. **`G1-ERP`（外部 HTTP 幂等与断点恢复）**
   - 来源：`G:\CodeField\lilies-migration\app\real- projects\specs\erp-daily-kpi.json` 与 `scripts\fake_erp.py`。
   - 验证点：`Environment` 凭据注入、`http_step` 幂等键防重、写后断网模拟、SQLite 原快照一键续跑。
3. **`G2-Jewelry`（跨厂商表头映射与重度多表清洗）**
   - 来源：`G:\CodeField\lilies-migration\app\real- projects\restored\试题2-电商促销建议\数据样本`（61 个 Sheet，1.66 万行销售明细及空表异构结构）与 `D:\Flies\工作与学习\实践\工作台\找工作\20250919测试题(8)\20250919测试题\试题2-钟昊洋-请先看Readme`。
   - 验证点：`input_form` 跨厂商表头列名映射（`column_mapping`）、禁网容器处理复杂多表 Excel、动态复算数字报表（剔除旧版固定字符串判卷）。
4. **`G3-Fiber`（只读模型 Blob 挂载 + 工艺规则 + 异常行分流）**
   - 来源：`D:\Flies\工作与学习\实践\工作台\中科院软研所\7 横向-光纤故障预测\光纤继承`（抽取几百行脱敏测试样本 + `衰减解决方案\jia_shuaijian_catboost_model.cbm` 只读模型资产 + 真实空值/坏行样本）。
   - 验证点：`blobs/sha256/` 只读模型挂载、模型推理与区间规则结合、坏行/空值自动分流进 `quarantine` 异常复核台而不阻塞正常批次。
5. **`G4-Legal`（本地协调小助手 + 单点窄口 LoRA 蒸馏闭环）**
   - 来源：`D:\Flies\工作与学习\实践\工作台\找工作\20250919测试题(8)\20250919测试题\试题4-钟昊洋\legal_review`（5.7 万行法条与合同审查语料）。
   - 验证点：甲方本地协调小助手交互、构建端窄口 `llm_step` 蒸馏出几十 MB LoRA 并校验 `Canonical Contract Hash` 环境指纹。

*(注：旧电梯盲测包因存在 110/110 训练测试完全重复泄漏，以及迁移归档 `Lilies-migration-20261031.tar.zst` 中缺真值数据的 `P02–P15` 标书原型，在本轮核心建设期一律封存不碰。)*

---

## 四、核心技术契约速查

### 1. `.lilies` 标准离线业务包目录结构
```text
my-workflow.lilies/
├── manifest.json          # 包版本、5类节点DAG拓扑、input_form(含column_mapping与阈值)、quarantine可编辑列声明、output_artifacts看板声明、所需连接器与模型槽位契约
├── steps/                 # 各 python_step 的纯函数脚本与参数 Schema
├── prompts/               # 各 llm_step 的提示词模板与严格输出 JSON Schema
├── mocks/                 # 开发/验收期自带的离线带状态模拟服务预设
└── tests/                 # 独立参照解与未见输入验收用例
```

### 2. 环境契约指纹（`Canonical Contract Hash`）计算口径
严禁仅用策略名称计算哈希。必须将以下三项组装为键名递归排序的规范化紧凑 JSON 后计算 `SHA-256`：
1. `context_policy`: `{"id": "...", "template_version": 1, "params": {...}}`
2. `tool_contracts`: 按 `name` 排序的环境注入工具公开契约数组 `[{"name": "...", "description": "...", "parameters_schema": {...}}]`（剥离后端凭据与私密 URL）
3. `output_schema`: 节点或小助手的结构化输出 JSON Schema

---

## 五、五步递进实施计划（严格逐级解锁）

- **Milestone 1（地基，当前待启动）**：搭建 `lilies-v2` 工程骨架 + `blobs/sha256/` 只读 CAS 存储 + `.lilies` 包协议（含 `column_mapping` 完整 Schema 支持）+ 禁网 Docker Python 执行器 + `WorkflowRunner`（打通 `input_form` / `python_step` / `gate_step` 行级 `quarantine` 分流、终点断言与节点实时状态事件流）。用 **`T-Smoke` + `G3-Fiber` 切片** 完成命令行与 API 级端到端验证。
- **Milestone 2（连接与恢复）**：实现 `Environment` 凭据与连接管理 + `http_step`（`Idempotency-Key`、写后断网故障注入模拟、结果回查、SQLite 原快照一键 `resume`）。用 **`G1-ERP`** 跑通断线零重复回写验收。
- **Milestone 3（甲方一体机 Web 工作台）**：构建统一固定前端（左侧只读 DAG 拓扑实时节点高亮 + 右侧表头映射与上传表单 + 异常行原地编辑重跑收件箱 + 结果看板与下载）及 `docker-compose.lite.yml`。用 **`G2-Jewelry`（换表头测映射）+ `G3-Fiber`（网页复核异常行）** 完成实操验收。
- **Milestone 4（本地模型托管与协调小助手）**：接入 `lilies-model-host`（OpenAI-compatible / `vLLM` / `llama.cpp`）、模型注册表与 `Canonical Contract Hash` 预警灯；上线甲方受限本地协调小助手 `Operator Copilot`。
- **Milestone 5（内部兵工厂与单点蒸馏）**：构建 `foundry/` 内部生成 Skills 与 `foundry distill` CLI（DeepSeek/Qwen 教师合成 → 断言过滤 → LoRA 训练入库），在 **`G4-Legal`** 上跑通完整构建与内网离线交付闭环。
