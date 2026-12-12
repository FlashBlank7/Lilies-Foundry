# ERP 集成指南

Lilies 可以同时对接两层 ERP。第一层处理客户或内部的业务单据，第二层是我方项目和交付台账。两层用独立连接、授权与审计，不把客户单据、凭据或模型输入顺手同步到公司 ERP。

## 第一层 · 业务单据读取和回写

1. **选择接口边界。** 用客户或内部 ERP API，或者由 ERP 负责人维护的中间件。Environment 建独立槽位，绑定可达 base URL、准确的方法/路径白名单、凭据引用和超时。测试环境与生产隔离。先验证读权限，再用明确批准的测试订单验证写契约。
2. **读取可复现的批次。** `http_step GET` 可用 `pagination`，声明页码、页大小、列表字段、总页数字段与最大页数，例如 `{"items_field":"orders","total_pages_field":"total_pages","page_size":50}`。Lilies 会合并成 `items`。总页数一致不等于数据快照不变，业务端应在批次号下提供固定排序和一致快照；只有动态游标的系统可由中间件先固化列表或提供整批响应。
3. **计算与守恒。** `python_step` 只处理材料化后的数据，绝不直连 ERP SQL。保留来源表、原行索引和业务单据 ID，Gate 分离需审数据，对输入行数/金额核验，只有通过结果进入下一步。
4. **按业务修订安全写回。** `http_step POST` 从 Gate 的 `passed_rows` 构建业务载荷，用稳定业务 ID 做操作身份，显式 `Idempotency-Key` 包含稳定的单据及修订号。同一键同一载荷必须返回同一可审回执，同一键不同载荷应明确冲突。远端业务写入和回执应在同一事务内持久化。新修订如何更新或冲销由 ERP 业务规则定义。

### 对账字段与断线续跑

| 对账对象 | 关联字段 | 核对什么 |
| --- | --- | --- |
| ERP `business_order` | 单据号、修订、待写字段 | 原单据与目标更新语义，确认不是两个修订共用一个键 |
| ERP / 中间件 `remote_receipt` | `idempotency_key`、载荷摘要、远端单据 ID、提交状态与回执 | 证明业务写入真的提交。与单据更新同事务记录 |
| Appliance `lilies.http_operations`（本地 SQLite 的 `http_operations`） | `run_id`、`node_id`、`operation_key`、`wire_idempotency_key`、`request_fingerprint`、`status` 和回执 | 证明运行尝试、内容与结果。用实际 wire key 对照远端记录 |

本地请求指纹与远端载荷摘要未必使用同一哈希输入，不能直接比字符串。跨库关联以实际 `wire_idempotency_key` 和远端回执/业务 ID 为桥，逐边校验相应的摘要。

**一次写后断线。** 假设 ERP 已提交订单 O42 修订 3 的回写，并在同一事务保存键 `report:O42:3` 的回执。响应发出前 TCP 断开，Lilies 把该操作记为 `unknown`，运行留在 `interrupted`。此时不要另开一次任务。值班员使用原 run ID 执行 `lilies --data-dir <data> resume <run_id>`。该节点配置的 `outcome_query` 发送 `GET /api/writebacks/outcome?idempotency_key=report:O42:3`。如果服务返回 `{"status":"completed","report":{"order_id":"O42","revision":3}}`，Lilies 保存回执然后继续处理余下记录，不再 POST O42。

- 只有远端明确返回 `not_applied`（或双方约定的等价状态）时，才可按原键重发同一内容。
- 超时、没有回查接口或状态无法确认时，保留中断，人工对账。不能把没有收到响应当成远端没写。
- 验收同时看本地 `GET /api/v1/runs/<run_id>/operations` 和 ERP 业务账。验收的是一次提交及对应回执，不是 API 形式上的成功响应。

[真实数据教程中的 SQLite 回写与可控断线](GETTING_STARTED_TUTORIAL.md) · [接口吞吐与幂等边界](CAPABILITY_BOUNDARIES.md)

## 第二层 · 内部项目与交付台账

这层是业务流程之外的运营记录。由交付负责人或独立的内部同步任务更新 ERP 的项目/合同记录；它不参与客户工作流的回写事务。现阶段没有默认自动同步公司 ERP 的模块。

| 内部记录 | 最少关联字段 |
| --- | --- |
| 项目 / 合同 | 公司 ERP 项目号、合同号、客户站点标识、负责人、验收条款 |
| 交付版本 | 项目号、`package_id`、`version`、实际交付的 `.lilies.tar` SHA-256、批准与交付时间、目标站点、版本回滚目标 |
| 安装回执 | 站点、导入/激活版本、交付 SHA-256、验收 run ID、验证结论、安排的跟进 |
| 运行摘要 | 站点、包及版本、run ID、时间、状态、通过/隔离数、未知写入与恢复情况。按合同保存必要指标，不复制客户原始数据 |

发包前对最终 TAR 本体计算 SHA-256（PowerShell 用 `Get-FileHash -Algorithm SHA256`，Linux 可用 `sha256sum`，macOS 可用 `shasum -a 256`），收件方核对同一个文件并登记受领结果。不要拿模型 CAS digest、冻结包归档 digest 或规范化契约哈希代替外层交付 SHA-256。升级失败回滚时追加一条带站点、目标版本、原因和验证 run ID 的记录，保留原安装和历史运行账。
