# 晶圆日检教程包开发约定

先读仓库根 AGENTS.md 和架构宪法。修改只落在业务包内，不修改运行内核、Foundry 或 Docker 去适配这个样例。节点类型封顶为 `input_form`、`python_step`、`http_step`、`gate_step`、`llm_step`。本包只用前四种类型，读写各用一个 HTTP 节点。

- 两版 `steps/predict.py` 都是纯标准库的 `main(context) -> dict`，不联网、不连 SQLite、不 import 训练脚本。读 `context["upstream_outputs"]["fetch_daily_forms"]["items"]`、`context["params"]`、只读路径 `context["blobs"]["risk_model"]`。只在 `context["output_dir"]` 写产物，按 `output_keys` 返回记录、行数、产物的相对路径。不要硬编码容器或宿主机路径。
- 每行保留稳定的 `form_id`、`_lilies_source_table="fetch_daily_forms"` 和相对于当次冻结 GET 列表的零基 `_source_row_index`。这不是 SECOM 原始行号。Gate 用这个来源做行数校验和按行修复。只允许编辑声明过的传感器列，POST 只读取 `passed_rows`，不要让标签、凭据或隔离行进入回写。
- `dev/`、`mocks/` 和 `tests/` 是内部开发资料。真标签只能用于独立评估，不能进入训练分片以外的拟合、服务响应或运行包。修复演练用另一条真实记录的观测来模拟更正，不能把它说成原晶圆实际测得的值。
- 新行为用新版本，不覆盖已安装版本。让两版各自完整，保持 `package_id` 和槽位一致。改模型须重验模型 JSON 的 SHA-256、槽位和盲测，不要手改生成数据。

从仓库根目录执行以下自检。先修命令返回的第一条诊断，再重跑验收。若出现 `missing declared step outputs`，核对返回键和 `output_keys`。若出现 `row_count expected ...`，检查是否误丢了隔离行，保留所有原始行再交给 Gate。

```bash
python -m foundry.cli build examples/tutorials/daily-wafer-triage.lilies
python -m lilies.cli package validate examples/tutorials/daily-wafer-triage.lilies/dev/v1.1.0_upgrade
python -m pytest examples/tutorials/daily-wafer-triage.lilies/tests/test_delivery.py -q
```

升级草稿的目录名不是 .lilies，Foundry 打包前按入门教程复制到临时的 daily-wafer-triage.lilies 目录。
