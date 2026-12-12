# Foundry 构建工具链、团队节奏与归档规划

## 今天可用的工具链

Foundry 是内部工具，不是客户工作台，也没有上线的 Foundry Hub。新人从一份独立 `.lilies` 目录起步。项目架构师维护内核和运行契约，包作者维护本包的参数、算法、Fixture 和独立判据。 [晶圆包完整示例](GETTING_STARTED_TUTORIAL.md)

| 命令 | 产出或证据 |
| --- | --- |
| `python -m foundry.cli build <目录.lilies> [--sample <表格>]` | 验证可携带目录名、manifest、DAG 与运行文件。声明窄口 LLM 节点时检查其契约，可输出诊断。 |
| `python -m foundry.cli bundle <目录.lilies> --data-dir <构建数据> --bundle-dir <交付.lilies.tar>` | 物理白名单仅保留 manifest、运行脚本和 prompts，写入所需 CAS Blob、冻结包和交付清单。 |
| `python -m foundry.cli import-bundle ...` | 在交付 host 验证和安装，支持先暂存再激活。 [部署命令](DEPLOYMENT_AND_UPDATES.md) |
| `python -m foundry.cli distill ...`、`export-hf-distill-bundle`、`ingest-hf-distill-result` | 窄口 LoRA 的候选来源校验、断言过滤、训练交接与结果入库。区分本地 CPU 投影实验和真实 Transformer LoRA，不把前者写成后者。 |

生成业务代码可以用 Cursor、Claude Code 或 Codex 协作，**不必让编程助手预训练私有框架**。把包内 `AGENTS.md`、manifest 的实际字段、可运行的 `steps/*.py`、及一条失败的公开诊断交给它，要求先复现再最小改动。运行步纯标准库即可处理晶圆示例，入口 `main(context)`，只读 blob 和上游结果，只写指定输出目录。一般业务如需经批准的依赖，应在沙箱镜像明确固定，不要从执行步联网安装。编程助手输出可以作为代码建议，OpenAI / Claude 输出不可作为蒸馏训练数据。

| 修复前的具体证据 | 修复后如何验证 |
| --- | --- |
| `build dev/v1.1.0_upgrade` 输出 `{"error":"ValueError","message":"invalid package directory name"}` | 把同样内容复制到独立的 `daily-wafer-triage.lilies/`，再跑 build，检查返回的包 ID 和 `version: 1.1.0`。 |
| `run` 报 `missing declared step outputs: ['daily_triage_summary']` | 让 `main(context)` 真正写出摘要，并用 `daily_triage_summary` 键返回相对文件名。先重跑节点验收，再从 Appliance 下载并核对同一份摘要。 |
| `row_count expected 25, received …` | 不在推理步直接删掉待复核行。保留源表和零基行号，交给 Gate 分流，再比对输入 ID、通过 ID 和隔离 ID。 |

Foundry 的错误返回非零退出码和 JSON `error` / `message`。原样保存命令、首条诊断和退出码，让后续修复有可复现入口。不要为了让样例过关去修改内核、放宽 Schema 或把真值带进运行包。不能用“脚本能跑”替代接口与写回验收。

### 3.5 + 1 + 0.5 的一周

- **3.5 天独立交付**。一人一包，先做最小完整路径，再补边缘数据、盲测和样本说明。
- **1 天下游互测**。另一位成员按三行验收卡从干净工作树测试，不共享包作者的数据库。重点检查标签泄漏、漏写/重写、重跑、升级与回滚。
- **0.5 天复盘留档**。架构师处理跨包共性问题，包作者留下可复现命令、失败反例和交付回执，不为单个包增加节点类型。

**两小时止损**。连续两小时仍不能复现或缩小问题，就整理最小输入、命令、退出码和错误、期望结果、执行环境和已验证的排除项。判断卡在包、外部契约还是底层，交给相应负责人。其余独立验收可继续，不用用“暂时绕过门禁”占位。

## 计划中的服务器演进

**Foundry Hub** 拟在项目验收后收档，经许可后做脱敏与重放验证。内部归档计划一起保留三种产物。

| 归档件 | 至少包含 |
| --- | --- |
| `solution_card` | 问题、数据和契约边界、关键设计及证据、版本、已知失败模式与负责人 |
| `benchmark` | 可重放的脱敏输入、独立真值/裁判、未见分片与基线，附授权和适用范围 |
| `bundle` | 经验证的离线交付产物、外层 SHA-256、Blob 清单、回滚目标 |

不默认归档客户原始生产数据、可还原身份的外部 ID、凭据或可访问的私有地址。无法脱敏复用时，只保存获准的摘要和内部访问索引。

**Idle Arena** 拟在非工作时段把空闲 GPU 分给已归档的窄口题，对比不同候选方案。在固定盲集、硬件预算、同一断言下同时评测正确性、复核率、耗时与成本。候选胜出后仍须经过人审和现有交付门禁，不能自动推广到客户。Hub 与 Arena 都是规划，今天用本地 CLI、独立测试和团队验收卡完成交付。
