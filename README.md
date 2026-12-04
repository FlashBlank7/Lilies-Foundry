# Lilies 2.0

> **工业横向交付一体机（`Lilies Appliance`）与内部锻造、蒸馏及经验进化母机（`Lilies Foundry`）**
>
> 以 **~6,000 行零业务污染内核** 替代旧版 **19.8 万行** 膨胀平台：对外交付支持断网运行、行级异常复核的标准工业运行台；对内构建“辅助普通实习生问对问题、沉淀实战 Trick、跨项目比武涌现高阶方案”的工程流水线。

---

## 目录

1. [为什么重构：四次关键认知与技术转向](#一为什么重构四次关键认知与技术转向)
2. [双端物理分离架构与五条铁律](#二双端物理分离架构与五条铁律)
3. [当前已落地的核心能力与实证战果](#三当前已落地的核心能力与实证战果)
4. [窄口小模型合规蒸馏策略与实测闭环](#四窄口小模型合规蒸馏策略与实测闭环)
5. [未来核心构想：Foundry 实习生培养范式与经验竞技场（Arena）](#五未来核心构想foundry-实习生培养范式与经验竞技场arena)
6. [面向非科班/实习生团队的物理隔离协作规范](#六面向非科班实习生团队的物理隔离协作规范)
7. [仓库目录结构与快速上手](#七仓库目录结构与快速上手)

---

## 一、为什么重构：四次关键认知与技术转向

`Lilies` 的架构演进不是坐在白板前凭空推演出来的，而是在复盘 **19.8 万行旧代码库** 与 **23 个真实工业横向项目（半导体焊接、光纤衰减、光伏硅棒排产、多供应商财务拆账、ERP 核销、合同审查等）** 的真实跟头后，历经四次果断转向定型的：

### 转向一：从「19.8 万行低代码大一统平台」转向「双端物理分离 + 五节点封顶」
- **踩过的坑**：初代平台试图让甲方也能拖拽搭建工作流，往内核塞进了 4,000 多行的微控制流积木（`if_else`、`loop`、`variable_assigner`）、拆碎的智能体内部循环积木，以及 13 对具体行业硬编码模块。每接一个新项目就改一次平台内核，最终平台与业务死锁、维护彻底失爆炸。
- **决断**：
  - **甲方现场根本不需要“搭流程”，只需要“稳稳跑出报表、拦住坏账”**。因此将系统物理一分为二：发给甲方的 `Lilies Appliance` **严禁包含节点拖拽编辑、在线写代码与模型训练**；我方在 `Lilies Foundry` 编写离线模拟预设、编排并编译工作流，以及按需蒸馏 LoRA。甲方可用 `lilies env bind-connector` 的 `--transport mock` 和 `--mock-state-path` 为连接器绑定本地模拟状态，再用 `lilies run` 离线试跑或回放。该连接器上的 `http_step` 读写本地模拟状态，无需访问外部业务 API。
  - **节点类型永久封顶为 5 种**（`input_form`、`python_step`、`llm_step`、`http_step`、`gate_step`），任何行业词严禁进入平台与 Foundry 源码，100% 装进独立的 `.lilies` 离线包。

### 转向二：从「盲目追求全自动高分」转向「守恒硬门禁 + `Quarantine` 异常隔离复核」
- **踩过的坑**：盘点历史项目与实习生交付物时发现，工业场景最致命的从来不是模型少 1% 准确率，而是**静默算错与数据泄露**：
  - 多表拆账脚本遇到对不上名字的 14 条售后单，一声不吭直接丢弃，平白少算 `1,947.96` 元（`D-02`）；
  - 硅棒排产在二阶段毛棒切割算了 `2 mm/刀` 损耗，却在一阶段配棒二次截断写成 `s2 = L - x` 漏扣 `2 mm` 锯缝，车间真上锯切会直接短 `2 mm`（`P04`）；
  - 芯片寻优遇到全区间都有压裂风险的样本，只在导出表格某格标一串英文提示混进大表，极易被产线工人漏看误压（`P01`）；
  - 训练前对全表做降维/归一化，或把同一工件的多次测量随机拆进训练集与测试集（跨行聚集分组泄露），导致线下 98 分、一上盲测崩盘。
- **输入与分流**。缺少必需映射列等表结构错误会使 `input_form` 失败。对于成功读入的记录，业务步骤可以逐行标记异常及原因。`gate_step` 按配置的标记字段分流，并对通过行和隔离行执行包中声明的守恒检查。断言失败会使该节点失败。检查通过后，标记行随节点结果写入 `Quarantine`。
- **人工复核与重跑**。操作员在工作台查看异常原因，提交对该门禁声明的一个或多个 `editable_columns` 的修改，再触发重跑。系统将修改应用到能够唯一定位的原始输入行，在新运行中重新执行工作流及守恒检查。该行在新结果中的去向由重跑结果决定。

### 转向三：从「重壳全家桶开发平台幻想」转向「极轻接单台 + 原生编辑器活代码注入」
- **取舍**：曾设想把微信/腾讯会议沟通、内置代码编辑器、内置表格软件和中心智能体全部塞进一个大生态网页，打开一个软件干完所有事。但深入推演后及时刹住：**自研网页编辑器永远打不过 `VS Code / Cursor`，自研网页表格永远打不过 `Excel`**，强造重壳只会重回数万行前端基建泥潭，且依然解决不了“文档里的老经验变不成手头代码”的真痛点。
- **决断**：砍掉重壳编辑器与会议容器，走 **「极轻内部工作台（网页点建项目、零黑框命令、`vscode://` 一键唤起本地编辑器、一键试跑实时看 `Appliance` 效果） + 中心 Agent 的 MCP 活代码资产库（直接把历史验证过的清洗/模型/守恒代码注入新项目 `steps/` 目录）」**。

### 转向四：从「单纯的项目打包器」升维为「初创团队的实习生培养范式与经验涌现母机」
- **直面核心商业命题**：对于没有高薪算法专家坐镇、主要依靠算法实习生借力 AI 承接工业横向项目的初创团队，单纯的代码脚手架没有壁垒；**真正的护城河是：让普通实习生也能稳定做出高质量工业交付，在交付中学会真方法论，且人走经验留、老经验能自己碰撞涌现出更高水平的新经验。**

---

## 二、双端物理分离架构与五条铁律

```mermaid
flowchart TB
    subgraph Foundry["我方内部端：Lilies Foundry（构建 · 体检 · 蒸馏 · 比武场）"]
        F1["原始脏样本与需求诊断"] --> F2["编写/注入 .lilies 业务包<br/>(manifest + steps + prompts + tests)"]
        F2 --> F3["窄口 llm_step 合规蒸馏<br/>(Qwen/DeepSeek 教师 → 裁判筛正反例 → SFT/DPO LoRA)"]
        F3 --> F4["冻结只读 CAS 资产包 (.tar + blobs/sha256)"]
    end

    subgraph Appliance["甲方交付端：Lilies Appliance（只用不搭 · 内网就地运行）"]
        A1["统一工作流运行台<br/>多表解析 · 表头列名映射 · 只读 DAG 实时进度"]
        A2["5 类受控节点执行引擎<br/>禁网沙箱 Python · 幂等断点续跑 HTTP · 契约红绿灯 LLM"]
        A3["Quarantine 异常隔离复核台<br/>查看标记行 · 修改可编辑列 · 重跑并复查守恒"]
        A4["Operator Copilot 受限本地小助手<br/>仅限查询状态/引导填参/解释异常/获授权触发已部署工作流，严禁改流程或越权直写外部库"]
        A1 --> A2 --> A3
        A4 -.->|"受控安全工具契约（ACL）"| A2
    end

    F4 ==>|"离线导入只读包与 SHA-256 权重"| A1
```

### 五条不可违反的架构铁律（详见 [AGENTS.md](AGENTS.md) 与 [docs/ARCHITECTURE_CONSTITUTION.md](docs/ARCHITECTURE_CONSTITUTION.md)）
1. **内核零业务污染**：`src/lilies/`、`docker/` 与 `foundry/` 源码严禁出现任何行业或具体项目词汇（由 [tests/test_zero_pollution.py](tests/test_zero_pollution.py) 在自动化测试套件中做字节级扫描强制卡口）。
2. **节点类型封顶（仅限 5 种）**：
   - `input_form`：原生支持 CSV / JSON / 多 Sheet Excel 解析与运行阈值参数。业务包通过 `column_mappings` 声明表头映射规则，运行时可用 CLI 选项 `--column-mapping` 指定实际列名映射。
   - `python_step`：禁网沙箱纯计算与传统机器学习/运筹求解节点；
   - `llm_step`：Draft 2020-12 JSON Schema 强约束单点窄口语义节点；
   - `http_step`：`Environment` 凭据注入、`Idempotency-Key` 防重幂等、写后断网恢复回查（`outcome_query`）以及由 Appliance 连接器绑定选择的离线 Mock 执行；
   - `gate_step`：行级异常分流（`Quarantine`）与终点业务守恒断言。
3. **只读资产内容寻址（CAS Blob）**：交付的模型权重（如 `.cbm`、LoRA `.safetensors`）与冻结的 `.lilies` 包归档（`.tar`）按 SHA-256 将二进制内容只读存放在 `blobs/sha256/`。对于这些资产，SQLite 只保存资产元数据和适用的 `Canonical Contract Hash`。工作流执行表另行持久化运行状态、节点输出和 `Quarantine` 异常行，供断点恢复与人工复核。`vLLM` 与 `llama.cpp` 从宿主机只读挂载共享底座。
4. **双端严格隔离**：甲方镜像（[docker/appliance.Dockerfile](docker/appliance.Dockerfile)）物理排除 `foundry` 与蒸馏代码，绝不在客户现场暴露开发或训练入口。
5. **独立盲审与未见真值验货**：任何业务包与平台改动必须通过确定性回归（Gate A）与全新上下文独立盲审（Gate B），拒绝硬编码样例混关。

---

## 三、当前已落地的核心能力与实证战果

平台已完成 `M1 → M5` 全里程碑闭环，并在 **“零扩充平台能力”** 的严苛约束下，直接跑通了仓库内多类异构真实工业场景的 CLI 与 FastAPI 双入口验收：

| 业务包 | 工业场景类型 | 核心技术栈与验证机制 | 端到端实测结果 |
| :--- | :--- | :--- | :--- |
| **`t-smoke`**<br>[examples/t-smoke.lilies](examples/t-smoke.lilies) | 采购订单与发货记录对账冒烟基准 | 3 个节点 `intake → reconcile → reconcile_gate`、防硬编码未见测试集、终点金额守恒断言 | 秒级全链路通过 |
| **`g1-erp`**<br>[examples/g1-erp.lilies](examples/g1-erp.lilies) | 外部系统幂等回写与断线续跑 | `Environment` 凭据隔离、`Idempotency-Key`、写后断网故障注入、SQLite `claim_resume` 进程锁恢复 | 断网重连后 **0 重复入账**，原快照精准续跑 |
| **`g2-jewelry`**<br>[examples/g2-jewelry.lilies](examples/g2-jewelry.lilies) | 跨厂商异构多表清洗汇总 | 复杂多工作表自动盘点、跨厂商动态表头列名映射、Web 运行台全流程交互 | ASGI 工作台 API 测试验证了异构表头映射及报表数值复算 |
| **`g3-fiber`**<br>[examples/g3-fiber.lilies](examples/g3-fiber.lilies) | 光纤衰减预测（树模型 + 规则） | `39.95 MB`（`39,948,576` B）真实 CatBoost `.cbm` 只读 CAS 挂载、工艺阈值融合，特征校验标记的异常行进入 `Quarantine` | ASGI 工作台 API 测试用真实模型验证了正常批次出表与异常行修订、重跑 |
| **`d02-supplier-recon`**<br>[examples/d02-supplier-recon.lilies](examples/d02-supplier-recon.lilies) | **真实历史项目**：41 家供应商三表拆账 | 生成 124 张工作表，含 1 张索引表与 123 张供应商表（41 家 × 3 张） | 源表售后退款审批金额合计 `7,155.59` 元，其中 `5,207.63` 元匹配到供应商。**原脚本漏掉的 14 条孤儿售后单（`1,947.96` 元）** 因供应商未匹配进入 `Quarantine`。净结款总额为 `198,898.2478` 元 |
| **`p04-ingot-cut`**<br>[examples/p04-ingot-cut.lilies](examples/p04-ingot-cut.lilies) | **真实历史项目**：成都灯塔硅棒划线、配棒与排产 | 纯运筹组合优化（毛棒划线 + 库存短棒二次截断配对 + 设备工位约束 + 双级物料守恒台账） | 原项目归档中的 3 份排产请求样例与原引擎排产一致。业务步骤发现一阶段二次截断漏扣 `2 mm` 线切损耗，并将受影响的订单标记为异常，送入复核台 |
| **`p01-flipchip`**<br>[examples/p01-flipchip.lilies](examples/p01-flipchip.lilies) | **真实历史项目**：半导体倒装焊压力区间寻优 | `4.59 MB`（`4,586,953` B） 四分类树模型集成（`800/600/600/1000` 棵树）只读 CAS 挂载 + `15–24 kg` 两阶段精细压力扫描 | 29 颗实测芯片（4 颗产出安全窗口、25 颗高危芯片拦入 `Quarantine`）；其中 7 颗有归档参考曲线，8,237 个参考点的最大绝对误差为 `1.78 × 10⁻¹⁵` |
| **`g4-legal`**<br>[examples/g4-legal.lilies](examples/g4-legal.lilies) | 合同文字游戏审查与窄口蒸馏 | 受限 `Operator Copilot` 交互、`Contract Hash` 红绿灯、真 `Qwen` 跨代 LoRA 蒸馏、双格式离线包与外部服务路由 | 见第四节实测对照表 |

`TIER1-PROOF` 使用 D-02、P04、P01 的外部工业归档，经 CLI 与 FastAPI 核对结果；G1–G4 由各自的集成测试验证。G2 与 G3 的包级结果取自直接调用工作台 ASGI 接口的测试。另有通用工作表样例的真实浏览器验收，两种验收使用不同的数据包。

---

## 四、窄口小模型合规蒸馏策略与实测闭环

在 `Lilies 2.0` 中，纯算账、排产与传统表格预测类项目（如本仓的 D-02、P04、P01、G2、G3）无需引入大模型；只有当流程中卡了一个**“必须读文本做结构化判断（`llm_step`），但甲方现场断网禁调外网 API 或高频调用成本过高”**的环节时，才启用 [foundry/distill.py](foundry/distill.py) 的五步窄口蒸馏策略：

1. **锁死窄口契约（Contract Freeze）**：`Canonical Contract Hash` 对 `context_policy`、按名称排序的 `tool_contracts` 和 `output_schema` 规范化后计算 SHA-256。`llm_step` 的工具列表为空。提示词正文随包保存，单独修改正文不会改变这项指纹。
2. **教师来源与训练记录**。Foundry 对每条候选核验 Qwen、DeepSeek 或独立人工来源声明，拒绝 OpenAI、Claude 输出。外部训练结果以 `distill_metrics.json` 记录指标，历史归档支持旧文件名。导入会核对契约、候选原文、SFT 正例、同题偏好对、适配器配置及权重，发现重复指标或不一致记录即终止。
3. **Deterministic Sandwich**。新语义节点优先采用 `pre_compute → narrow_semantic → post_verify → gate_step`。Python 完成计算与候选提取，模型在限定候选中判断或抽取短文本，Python 再核验依据、执行守恒分流。输入已归一化时可省去预处理。构建和蒸馏报告给出 `check_llm_step_narrowness` 的 Schema 警告，复杂组合标为部分分析。`DistillDiagnosis` 对每条失败按格式、规则、语义或未分类计数。交付达标判断需要独立盲测结果及显式目标。
4. **双格式离线交付**。包的物理内容限于 `manifest.json`、运行时 `steps/`、`prompts/`。交付目录包含冻结包归档、清单和去重的 CAS 资产。将 `bundle --bundle-dir` 指向新文件 `delivery.lilies.tar`，即可将这些内容封入单个离线归档；`import-bundle` 可直接验包并安装。PEFT 权重摘要 P 始终用于模型槽位绑定；提供底座配置目录时，Foundry 可额外生成 GGUF v3 LoRA，在注册元数据中记录摘要 G。导入时逐个校验，可将相同绑定从 P 升级为 P + G。
5. **甲方端外部推理**。GPU 可使用 vLLM；CPU 或单 GPU 可使用 llama.cpp 的 C++ SIMD 推理服务。工作流和 Copilot 显式传递上下文策略、工具契约与输出 Schema。启用强制校验后，契约缺失或漂移会阻止推理。llama-server 预载只读 GGUF 后，每次请求按服务当前公布的路径解析唯一适配器 ID。环境自检可通过 `lilies --data-dir DATA model probe --json` 或 `GET /api/v1/models/probe` 查看槽位可用性、推荐后端和 Lite 模式可运行的包。自检仅执行只读查询。空部署也会探测环境变量配置的共享底座。每个包的 `blocked_slots` 列出缺少固定 SHA-256 资产的槽位及不可用的推理槽位。所有固定资产均在 CAS 中且所需推理槽位就绪时，`runnable` 为真；其中无需模型推理的包可在 Lite 模式运行。

### NVIDIA L4 跨代蒸馏实测（Qwen2.5-14B 教师与 Qwen2.5-1.5B 学生）

围绕“前半句写赔偿上限、后半句但书掏空为无限责任”、“隐性背靠背付款”、“对等免责混淆项”等甲乙方文字游戏，在 **36 道训练母题 / 24 道经零重叠强校验的独立盲测分区题** 上进行评测。这 60 条合成条款的 `input_row` 保留了按样本顺序生成的 `clause_id`，编号可能透露样本顺序，后续评测应移除或随机化该字段。

训练归档为 8,089,764 字节，记录耗时 709.33 秒。下表为归档中的盲测结果。

| 评测对象（24 道未见锁死盲测题） | JSON 对象解析率 | JSON Schema 合规率 | 条款定性与引证精确命中率 (`exact`) | 条款证据与规则一致性检查通过率 (`grounded`) |
| :--- | :---: | :---: | :---: | :---: |
| **未微调原版学生**（`Qwen2.5-1.5B-Instruct` 零样本） | 100.0% | 100.0% | **20.8%** (`5/24`) | **0.0%** (`0/24`) |
| **模仿微调学生**（`1.5B + Foundry SFT LoRA`） | 100.0% | **100.0%** | **45.8%** (`11/24`) | **12.5%** (`3/24`) |
| **14B 教师零样本基线**（`Qwen2.5-14B-Instruct`） | 100.0% | 100.0% | **54.2%** (`13/24`) | **25.0%** (`6/24`) |
| **错题对比纠错学生**（`1.5B + Foundry DPO LoRA`） | 87.5% | 87.5% | **62.5%** (`15/24`) | **29.2%** (`7/24`) |

`grounded` 由确定性裁判计算。裁判核对条款定性、风险等级及法条引用，并检查理由是否包含该条款所需的证据词组、修订建议是否符合规则。

`DPO LoRA`（`4.39 MB`，`4,387,472` B，112 对 A/B 矩阵，共 224 个 F16 张量）用 26 对同题正反例训练，盲测精确命中从原版学生的 5/24 提高到 15/24。将 L4 归档的 24 条 DPO 输出逐行回放到 FastAPI `Appliance`，3 条非 JSON 输出和 1 条字段矛盾记录进入 `Quarantine`。其余 20 条通过结构与业务规则检查，其中 5 条的语义判断仍与 `exact` 金标准有出入。独立的盲测验收工作流在推理完成后读取金标准，24 条中放行 15 条、隔离 9 条。

---

## 五、未来核心构想：Foundry 实习生培养范式与经验竞技场（Arena）

前沿闭源大模型的通用智商已经是天花板，但普通实习生直接用大模型做工业项目依然频频翻车——根源在于**大模型有“顺从性讨好”（实习生问错问题，它就优雅地写出带数据泄露或错用 Accuracy 的代码），且大模型手里没有公司私有的工业脏数据切片与踩坑记忆**。

因此，`Lilies Foundry` 下一阶段的核心演进方向不是堆砌花哨功能，而是打造成 **「项目流水线交付 + 算法实习生实训 + 跨项目经验自进化」三位一体的内部母机**：

### 1. 专才解放与零命令行顺滑流
- **前后端杂活归零**：`Appliance` 固定承接上传、表格解析映射、进度展示与异常复核界面，让喜欢钻研算法的实习生不再被前端页面与 CRUD 接口消耗精力，100% 聚焦于**定义问题、选对方法论与写好核心算法步**。
- **全点选接单开发流**：在内部轻工作台网页直接点【新建项目】拖入甲方样本表 → 后台自动建好标准包目录并预装同类型历史最佳代码模板 → 点【用编辑器打开】通过 `vscode://` / `cursor://` 直接唤起本地 IDE 配合中心 Agent（MCP）编码 → 切回网页点【试运行】当场预览结果与隔离台，全程无需手敲终端命令。

### 2. 人话双语体检与“辅助提问”机制（教会怎么问好问题）
培训实习生最重要的不是死背公式细节，而是知道**在哪个环节该警惕什么坑、该向甲方和向 AI 问出什么好问题**。数据接入时先跑纯统计确定性探针，输出温和直观的三层提示（建议而非死板教条）：
- **人话讲清病症**：例如直接指出*“表里虽有 900 行，但其实是 29 颗芯片反复测的，随机切分等于把同一颗芯片拆进平时作业和期末考卷里作弊”*；
- **顺手对齐行话**：标注对应专业术语（如 **`跨行聚集 / 分组数据泄露 Group Leakage`**、**`高误放行代价`**），用熟几次自然掌握简练行话；
- **生成追问话术**：一方面给出**待向甲方确认的业务边界问题**（如孤儿单怎么挂账、漏检与误报赔钱比例），另一方面直接生成校准后的高质量 Prompt 种子，帮实习生向大模型问出资深专家级的好问题，并附带本司过往真实踩坑反例（Graveyard）。

### 3. 历史真题比武场（`Foundry Arena`）：让经验留下来并涌现出更强经验
每交付完一个真实横向项目，将其脱敏封存为一颗包含 **「真实工业脏数据切片 + 不可篡改业务裁判脚本 + 问题症状指纹 + 当期擂主代码」** 的标准 `.lilies` 真题胶囊，驱动三件事：
1. **新招式跨行业踢馆（筛掉伪经验）**：在锂电池新项目里试出的新损失函数或阈值校准 Trick，一键拉题库里同症状的老项目（如 `P01` 半导体焊接、`G3` 光纤衰减）跑盲测回测；只有在多个不同行业真数据上稳赢老方案，才晋升为公司新一代默认冠军配方。
2. **跨项目拼图杂交（无高薪专家的经验涌现）**：将不同实习生在各自项目中留下的局部闪光点——`[A 项目的物理交叉特征法] × [B 项目的代价敏感模型] × [C 项目的双模型融合/保形预测后处理]`（或数学推理场景中同底座分训 `CoT` 与 `Python 工具脚本` 再经 `MergeKit` 融合等实战配方）——在离线比武场自动排列组合跑交叉验证，由锁死盲测集铁面判分，让三个 70 分实习生的局部经验碰撞涌现出 90 分的合成方案。
3. **新人闯关实训副本**：新实习生入职首周直接领取隐去答案的 3 个历史真题胶囊独立破题，在真实脏数据与自动裁判的即时反馈中摔打通关，再解锁历代擂主方案复盘，两周养成工业实战肌肉记忆。

---

## 六、面向非科班/实习生团队的物理隔离协作规范

针对“1 名核心负责人 + 多名缺乏大型软件工程经验的算法实习生”的真实团队结构，严禁多人共改同一模块或按前后端切分扯皮，采用 **「底座只读锁死 + 一人一抽屉物理隔离」**：

- **核心底座区（负责人 + Codex 编排器专属维护，对实习生只读锁死）**：`src/lilies/`、`foundry/` 核心协议与 `docker/`。底座精炼稳定，任何业务代码报错都炸不穿平台。
- **横向交付抽屉（一人独占一个业务包目录）**：实习生甲只改 `packages/p19-xxx/`，实习生乙只改 `packages/p20-yyy/`，文件集合 100% 物理不相交，从根源上消灭 Git 合并冲突。
- **武器库插件抽屉（一人独占一个单文件探针/配方插件）**：扩展数据体检探针或算法配方时，由负责人定死输入输出字典标准，每位实习生各自独立负责一个单文件插件与对应单测。
- **机器门禁初审**：提交合并请求时由自动化检查先行卡口（越界修改核心区或他人目录直接拦截、单测未过直接拦截），负责人只花几分钟做最终审阅合并。

---

## 七、仓库目录结构与快速上手

```text
lilies-v2/
├── AGENTS.md                        # 最高防跑偏工程准则（双端边界与五条铁律）
├── docs/
│   └── ARCHITECTURE_CONSTITUTION.md # 架构宪法、旧库切除清单与五阶段路线图
├── src/lilies/                      # 甲方交付端内核（Lilies Appliance）
│   ├── cas.py                       # 只读内容寻址存储（blobs/sha256）与契约哈希计算
│   ├── manifest.py                  # .lilies 包协议与严格五节点枚举 Schema
│   ├── sandbox.py                   # 禁网 Docker 沙箱与开发态受控子进程执行器
│   ├── environment.py & http_step.py# 凭据隔离、HTTP 幂等键、断线故障注入与状态回查
│   ├── model_host.py                # vLLM / llama.cpp 外部推理、只读自检与契约校验
│   ├── copilot.py                   # 受限本地协调小助手（Operator Copilot）
│   ├── runner.py & db.py            # SQLite WAL 快照、原子续跑与 DAG 工作流运行引擎
│   ├── api.py & cli.py              # FastAPI 同源一体机服务与命令行入口
│   └── static/                      # 零构建原生 Web 工作台（上传映射 + DAG + Quarantine）
├── foundry/                         # 我方内部构建与蒸馏工具链（Lilies Foundry）
│   ├── compiler.py                  # .lilies 包校验、模型槽位绑定与离线冻结归档
│   ├── distill.py                   # 教师版权门禁、裁判过滤、CPU 投影与真 HF PEFT LoRA 蒸馏接入
│   ├── cli.py                       # foundry 命令行入口
│   └── skills/                      # 业务包编写与窄口蒸馏标准作业规程
├── examples/                        # 标准真题胶囊与真实历史工业项目包（t-smoke, g1–g4, d02, p01, p04）
├── docker/ & docker-compose.*.yml   # Lite（纯 CPU）与 AI（含本地模型底座）双形态容器编排
└── tests/                           # 全链路回归、零业务污染扫描与真实工业项目验收套件
```

### 外部推理服务

在宿主机将 `LILIES_HOME` 指向 Appliance 数据目录，`LILIES_BASE_GGUF` 指向共享底座文件，`LILIES_GGUF_SHA256` 取登记适配器的 G。运行 `docker compose -f docker-compose.llamacpp.yml up -d` 后，主机可通过 `http://127.0.0.1:8080` 访问服务。编排使用固定版本的镜像、只读挂载和 `--lora-init-without-apply --lora /models/loras/<G>.gguf`。在其他容器中运行 Appliance 时，应使用其可达且列入允许名单的服务地址。服务参数见 [llama-server 文档](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)，镜像版本见 [官方容器仓库](https://github.com/ggml-org/llama.cpp/pkgs/container/llama.cpp)。

### 常用命令速查

```powershell
# 1. 启动甲方一体机 Web 工作台（浏览器访问 http://127.0.0.1:8000）
$WORK = "F:/CodexData/tmp/lilies-demo"
New-Item -ItemType Directory -Force $WORK | Out-Null
$env:PYTHONPATH = "src"
$env:LILIES_DATA_DIR = "$WORK/data"
powershell -NoProfile -Command {
    $env:LILIES_PACKAGES_DIR = "./examples"
    uvicorn lilies.api:appliance_app --factory --host 127.0.0.1 --port 8000
}

# 可选的 Docker Lite 部署（在仓库外的部署目录执行）
# 准备 docker-compose.lite.yml、docker/、src/ 和 pyproject.toml 作为构建上下文。
# 准备宿主机卷 ./data（UID 10001 可写）和 ./examples（放入已部署的只读业务包）。
# 将 LILIES_HOST_ROOT 设为 Docker 守护进程所见的部署目录绝对 Linux 路径，
# 将 LILIES_DOCKER_GID 设为 /var/run/docker.sock 的组 ID，再依次运行：
# docker build -f docker/python-step.Dockerfile -t lilies-python-step:latest .
# docker compose -f docker-compose.lite.yml up -d

# 2. 通过 CLI 直接校验与运行某个离线业务包
python -m lilies.cli --data-dir "$WORK/data" pkg validate ./examples/t-smoke.lilies
# Windows PowerShell 的 --% 后用 %LILIES_DATA_DIR% 展开上面设置的环境变量
python --% -m lilies.cli --data-dir "%LILIES_DATA_DIR%" --sandbox-mode subprocess_dev run ./examples/t-smoke.lilies --inputs "{\"shipments\":[{\"order_no\":\"A1\",\"item\":\"X\",\"qty\":2,\"unit_price\":3}],\"purchase_orders\":[{\"order_no\":\"A1\",\"item\":\"X\",\"qty\":2,\"unit_price\":3}]}"

# 3. 内部 Foundry：校验业务包并导出只读离线交付包（含 CAS 资产）
python -m foundry.cli build ./examples/g4-legal.lilies
python -m foundry.cli bundle ./examples/g4-legal.lilies --data-dir "$WORK/data" --bundle-dir "$WORK/g4-legal-bundle"

# 4. 在新的工作目录中复制包，导出训练材料。后续槽位绑定写入此副本。
$staged = "$WORK/g4-legal.lilies"
Copy-Item -Recurse ./examples/g4-legal.lilies -Destination $staged
python -m foundry.cli export-hf-distill-bundle "$staged" --step llm_review --train-rows ./tests/fixtures/g4_legal_distill/clauses_train.jsonl --eval-rows ./tests/fixtures/g4_legal_distill/clauses_blind_eval.jsonl --assertion-script ./tests/fixtures/g4_legal_distill/assert_legal_candidate.py --out "$WORK/bundle.json"
# 外部训练归档与本地底座配置；转换仅读取 config.json。
$distillArchive = "F:/CodexData/tmp/lilies_colab_distill_result.tar.gz"
$baseConfig = "G:/CodeField/.hf-models/Qwen2.5-1.5B-Instruct"
python -m foundry.cli ingest-hf-distill-result "$staged" "$distillArchive" --base-model-dir "$baseConfig" --step llm_review --adapter-choice dpo --update-slot clause_reviewer --assertion-script ./tests/fixtures/g4_legal_distill/assert_legal_candidate.py --data-dir "$WORK/data" --output-dir "$WORK/receipt"

# 用导入回执中的注册信息生成一份可转移的双格式归档
python -m foundry.cli bundle "$staged" --data-dir "$WORK/data" --bundle-dir "$WORK/delivery.lilies.tar" --adapter-registrations "$WORK/receipt/adapter_registrations.json"

# 5. 运行零业务污染扫描与全量自动化测试
python -m pytest tests/test_zero_pollution.py -q
python -m lilies.cli --data-dir "$WORK/data" model probe --packages-dir ./examples --json
# 全量测试还会读取 Tier-1 外部归档，路径见 tests/test_e2e_tier1_proof.py。
python -m pytest -q
```
