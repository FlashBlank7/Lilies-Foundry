# Lilies 2.0 项目强制防跑偏规则（AGENTS.md）

本文件为 `G:\CodeField\lilies-v2` 的最高工程准则。任何主模型或 Codex 子代理在本仓库开展规划、实现与审查前，**必须先完整阅读 `docs/ARCHITECTURE_CONSTITUTION.md`**。

## 1. 产品物理边界（双端分离，严禁混淆）

1. **甲方端（`Lilies Appliance`，唯一交付软件）**：
   - **只用不搭**：严禁在甲方端引入节点拖拽编辑、在线写代码、多租户工作流共享市场等冗余功能。
   - 只包含三部分：① **统一工作流运行台**（表头列名映射与参数表单 + 只读 DAG 节点实时高亮进度图 + 异常行人工复核台 `Quarantine` + 报表下载）；② **受限本地协调小助手（`Operator Copilot`）**（仅能查询/引导填参/触发已部署工作流、解释异常原因，严禁改流程或越权写外部库）；③ **按需启用的本地模型与只读资产托管（`blobs/sha256/` + 可选 `vLLM`/`llama.cpp` 共享底座与几十 MB 业务 LoRA）**。
2. **我方内部端（`Lilies Foundry`，构建与蒸馏 CLI）**：
   - 仅运行在我方开发环境，用于把客户需求与脏样本编译为标准 `.lilies` 离线包，并按需使用商用开源友好模型（如 DeepSeek-V3/R1 或 Qwen3，**严禁用 OpenAI/Claude 输出做模型蒸馏训练数据**）对窄口 `llm_step` 做 SFT/DPO/ORPO LoRA 蒸馏。

## 2. 六条不可违反的架构铁律（Gate B 盲审必查项）

1. **内核零业务污染**：`lilies-v2` 核心引擎、前端与通用测试框架源码中，**严禁出现任何行业或具体题包硬编码词汇**（如 `elevator`、`fiber`、`guangxian`、`jewelry`、`kingdee`、`cutting_candidates`、`candidate_allocation` 等）。所有业务逻辑必须 100% 装在独立的 `.lilies` 业务包目录中。
2. **节点类型封顶（仅限 5 种）**：`input_form`（原生支持跨厂商表头列名映射 `column_mapping` + 阈值参数）、`python_step`（禁网 Docker 沙箱纯计算）、`llm_step`（JSON Schema 强约束单点语义节点）、`http_step`（`Environment` 注入凭据 + `Idempotency-Key` 幂等 + 断线状态回查 + Mock 切换）、`gate_step`（行级异常分流 `quarantine` + 终点守恒断言）。未经作者明确书面批准，严禁新增第 6 种节点，严禁引入 `if_else`/`loop`/`variable_assigner` 或拆碎的 Agent 内部循环积木。
3. **只读资产内容寻址（CAS Blob）**：模型权重（`.cbm`、`.safetensors`、`.gguf`）及冻结包一律以 `SHA-256` 存入 `blobs/sha256/`（只读不覆盖），数据库只存元数据与 `Canonical Contract Hash`（由上下文策略规格+版本号、排序后的环境工具 JSON Schema、输出 Schema 规范化计算的 SHA-256 环境指纹）。
4. **旧仓库只读参考，严禁整坨搬运**：旧版 19.8 万行仓库位于 `G:\CodeField\lilies-migration\app`，**仅作只读参考**（按需抽离 `sandbox.py`、`db.py`、HTTP 幂等模拟与快照续跑核心思想），严禁修改旧仓库或把旧 `blocks.py` / `api.py` 整文件拷入本库。
5. **严格一步一验（M1 → M5）**：每次只实施当前激活的一个 Milestone，代码精炼克制；未通过真实测试集与作者确认前，严禁跨步提前编写下一阶段模块。
6. **信任边界与防屎山膨胀铁律（严禁启发式过度防御）**：`.lilies` 包内的 `steps/*.py` 与 `manifest.json` 属于**我方团队在 Foundry 内编写的一方受控业务代码**，而非外部不可信黑客提交的恶意攻击载荷。内核与 `gate_step` 的职责是**防开发粗心（漏行、重行、算错金额、源行号越界/重复）与拦甲方脏数据**，**严禁**为了防范“一方脚本蓄意篡改字段并伪造行号冒充另一行”而在核心引擎中编写猜测主键列名、字段相似度投票等启发式复杂补丁。红蓝对抗与 `blind-critic` 必须严守此一方信任边界，并将**内核精简度（拒绝无实质收益的代码膨胀）**列为必审项。
