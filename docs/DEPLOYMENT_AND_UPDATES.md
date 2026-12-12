# Appliance 部署与版本更新

## 选运行环境

| 场景 | 起步方式 | 上线前核对 |
| --- | --- | --- |
| Lite / CPU | [`docker-compose.lite.yml`](../docker-compose.lite.yml) | 不要求 GPU 或大模型。表格、规则和传统 ML 的 `python_step` 仍由禁网 Docker 沙箱运行。 |
| AI / GPU | [`docker-compose.ai.yml`](../docker-compose.ai.yml) | 预置基础模型、兼容 LoRA、GPU 容器支持和模型注册。按交付说明配置可见路径，不能只凭显卡存在判定可用。 |
| AI / CPU 或单卡 | [`docker-compose.llamacpp.yml`](../docker-compose.llamacpp.yml) | 这份 Compose 启动独立模型服务，并不启动 Appliance。准备 `LILIES_BASE_GGUF`、`LILIES_HOME` 和 `LILIES_GGUF_SHA256`。把可达端点登记为 `llama_cpp`，限制端点允许列表。 |

在目标 host 的实际数据目录运行 `lilies --data-dir <data> model probe --json --packages-dir <packages>`。检查 GPU/CPU、模型服务可达性、已装包的资产与契约健康。探针只读，不会安装、启动或自动切换模型。也可读取 Appliance 的 `GET /api/v1/models/probe`。 [定量边界](CAPABILITY_BOUNDARIES.md)

Linux Compose 示例在实际部署的仓库目录运行。先准备 `./data` 供 UID 10001 写入，包目录供容器只读访问，并按实际 Docker socket 组设置 `LILIES_DOCKER_GID`。同一宿主路径要同时能被 Appliance 和它派生的步骤容器访问。离线现场从已核验镜像介质载入，下面的 build 命令供有镜像来源的构建环境使用。

```bash
export LILIES_HOST_ROOT="$(pwd -P)"
export LILIES_DOCKER_GID="$(stat -c '%g' /var/run/docker.sock)"
docker build -f docker/python-step.Dockerfile -t lilies-python-step:latest .
docker compose -f docker-compose.lite.yml up -d
curl --fail http://127.0.0.1:8000/health
```

Compose 默认将 `./examples` 挂为包目录。客户交付使用仅含已安装包的选定目录，可在站点配置里替换 bind source / target 和 `LILIES_PACKAGES_DIR`，不必复制开发示例。导入工具与服务必须看到同一个绝对包路径和同一个 SQLite 数据目录。不要直接把 Windows 的绝对激活指针带进 Linux 容器。SQLite WAL 数据、快照和 CAS 放本机 SSD，避免 NFS/SMB。

## 在交付 host 安装，服务内只运行

[`appliance.Dockerfile`](../docker/appliance.Dockerfile) 安装 `src/` 运行端，没有 `foundry/`、开发仓库、测试、样本或现场凭据。交付工程师在具有对应版本工具的受控交付 host 上执行 `foundry.cli import-bundle`。导入先验运行目录与 Blob 指纹，再把版本安装到宿主挂载目录，并在同一 Appliance SQLite 中登记指针。无需为换业务包重建镜像，也不用把 Foundry 塞进对方容器。

首次安装省略 `--no-activate` 即可启用。例如教程的 1.0.0 首次默认安装在 `<packages>/daily-wafer-triage.lilies/`。后续升级版本以及用 `--no-activate` 暂存的新版本安装在 `<packages>/.versions/daily-wafer-triage/<version>/daily-wafer-triage.lilies/`。各版本目录独立且不可覆盖。1.0.0 原目录保留，供历史运行续跑和复核使用。下面是在 Linux host 使用源码工具暂存更新的例子，替换交付文件及包 ID。使用提供的安装账号执行，确保写出的 SQLite 和数据目录可由服务账号继续写入。

```bash
export PYTHONPATH=src
data="$LILIES_HOST_ROOT/data"
packages="$LILIES_HOST_ROOT/examples" # 若站点用了独立包目录，改成实际挂载路径
python -m foundry.cli import-bundle /deliveries/workflow-1.1.0.lilies.tar --data-dir "$data" --packages-dir "$packages" --no-activate
python -m lilies.cli --data-dir "$data" package versions workflow --packages-dir "$packages"
python -m lilies.cli --data-dir "$data" package activate workflow 1.1.0 --packages-dir "$packages"
```

HTTP 接口与 CLI 共用 SQLite 活动指针。`GET /api/v1/packages/{package_id}/versions` 返回已安装列表、活动版本与活动目录。`POST /api/v1/packages/{package_id}/activate` 接受 JSON `{"version":"1.1.0"}`，成功后返回更新后的列表与指针。包或目标版本未安装时返回 404。回滚时提交 `{"version":"1.0.0"}`，或执行同一条 CLI 激活命令并指定旧版。

回滚后核对活动目录并运行烟测。导入同版本不同内容被拒，走新版本号，不覆盖旧文件。查看历史 DAG 时，服务从运行记录指向的原包目录加载并校验工作流。续跑（`resume`）和复核重跑（`quarantine/rerun`）也使用原包，并需要保留步骤引用的 CAS Blob。下载已完成运行的历史产物只需保留 SQLite 中的运行记录、产物元数据和运行输出目录中的文件。下载接口会校验文件路径、大小和 SHA-256。回滚改变新运行的默认版本，不撤销 ERP 已有的写入，也不会把运行中任务迁到另一版。

## Environment 不随包交付

业务包只声明槽位、方法、路径，不包含真实地址和凭据。站点在 Appliance 数据目录内绑定槽位，配置可从 **Appliance 进程** 访问的 base URL、最小路径与方法白名单、超时和鉴权方式。先按 [ERP 集成指南](ERP_INTEGRATION_GUIDE.md) 核验实际去重和回查。CLI 只记录 `env:ERP_API_TOKEN` 之类的引用。

```bash
python -m lilies.cli --data-dir "$data" env bind-connector --slot erp_api \
  --base-url https://erp.example.internal --methods GET,POST \
  --paths '/api/orders,/api/writebacks,/api/writebacks/outcome' --secret-env ERP_API_TOKEN
```

通过部署环境的密钥机制给服务提供变量。Compose 可在站点私有 override 的 `services.lilies-appliance.environment` 下透传 `ERP_API_TOKEN`，由启动环境注入值。不要把值写进包、命令历史、日志或交付卡。容器里的 `127.0.0.1` 是容器自己，不是业务 host。对外系统曾记录未知写入时，不要通过更换连接范围来强行续跑。只要包仍用同一槽位与兼容契约，升级无需重绑。

## 架构师 → 下游测试员

架构师给出仓库提交、交付件 SHA-256、演练参数和预期证据，不把工作树手工修改作为隐含依赖。测试员从固定提交开独立测试目录，命令失败则保留目录、JSON 结果和 run ID。通过后回填证据，明确记录 Docker/真实接口是否演练过。

**一键拉取并重置测试场景。** 将下面保存为团队私有 shell 脚本，运行 `bash reset-test.sh <验收分支或标签>`。每次拉取指定 ref 后，从对应提交创建一个全新的测试工作树和 pytest 目录。重置的是场景，不动测试员的工作树、不清除旧的失败现场。要求本地 Python 已安装项目与教程测试依赖，Windows 可用 Git Bash，并先把 `TMPDIR` 指向 F 盘。

```bash
#!/usr/bin/env bash
set -euo pipefail
ref="${1:?supply an acceptance branch or tag}"
repo="$(git rev-parse --show-toplevel)"
git -C "$repo" fetch --no-tags origin "$ref"
commit="$(git -C "$repo" rev-parse FETCH_HEAD)"
qa_root="$(mktemp -d "${TMPDIR:-/tmp}/lilies-accept.XXXXXX")"
git -C "$repo" worktree add --detach "$qa_root/source" "$commit"
cd "$qa_root/source"
printf 'commit=%s evidence=%s\n' "$commit" "$qa_root"
export PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1
python -m pytest examples/tutorials/daily-wafer-triage.lilies/tests/test_delivery.py -q --basetemp "$qa_root/pytest" -p no:cacheprovider
```

**三行验收卡**（缺一行就退给交付方补齐）

```text
交付物｜Git commit / package_id@version / 外层 TAR SHA-256 / 拟回滚版本
怎么跑｜将验收 ref 传给 reset-test.sh，或按教程用 2008-10-02 运行及复核 secom-1235
看什么｜同批守恒、无重复回写、断线回查、升级与回滚；附 run ID、报表和业务回执
```
