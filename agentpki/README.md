# MN 与 Agent 证书部署

本次设计使用集群 CA 和 MN/Agent 角色校验通信身份，并通过 TLS 加密请求和回调。校验包括证书链、有效期、用途和私钥持有证明；证书不绑定 IP、VIP、DNS 或业务资源 UUID。地址变化后复用有效证书。普通镜像下载、监控和日志客户端不使用这套身份。

本文描述本次实现的部署流程。实际测试进度以交付记录为准。

TLS 使用运行时的标准协议协商，不固定为仅 TLS 1.2 或仅 TLS 1.3。Java 使用 `SSLContext.getInstance("TLS")`，Tomcat 不再设置仅 TLS 1.2 的限制；Python 和 Go 保留最低 TLS 1.2。双方运行时启用 TLS 1.3 时优先协商 TLS 1.3，不因协商或认证失败重试低版本，也不降级到 HTTP。

## MN 启动准备

安装、升级流程先完成数据库建表或迁移。`AgentClusterCaVO` 的固定主键记录保存集群 `ca.key` 和 `ca.crt`。不持久化通信模式或地址记录。

`zstack-ctl start_node` 在数据库和 HA 启动检查通过后、MN 服务启动前执行证书准备：

1. 读取数据库中的 CA。记录不存在时生成候选 CA 并插入；双 MN 同时首次启动时，仅一个插入成功，另一台读取已入库的记录。数据库读取或写入失败时明确报错。
2. 用已入库的 CA 覆盖本机 `ca.key` 和 `ca.crt`，准备本机 `mn.key` 和 `mn.crt`。本地副本写入中断时，下次准备会重新写入数据库中的完整 CA。每台 MN 使用同一 CA 在本地签发，不依赖另一台 MN 服务或远端 SSH 签发。
3. 检查本机身份，准备 Tomcat 使用的公共 CA 信任库，再启动 MN。

需要单独准备本机证书时，可以在 MN 服务未启动的情况下执行：

```sh
zstack-ctl prepare_agent_mtls
```

MN 复用已有的有效证书。证书丢失、损坏或与私钥不匹配时，MN 保留有效私钥，使用原 CA 重新签发证书。私钥丢失、损坏或为空时，MN 在本机重新生成私钥。CA 创建后保持不变，不自动更换或轮转。

证书准备流程设置本功能管理的文件的必要属主和权限，供 `zstack` 使用。默认专用目录 `/etc/zstack/agent-pki` 和本功能新建的目录设置为 `zstack` 属主及 `0750` 权限。已有自定义 PKI 目录、公共父目录及无关文件保持不变；自定义目录的访问权限由管理员配置。

本轮 CA 私钥明文入库，沿用现有数据库访问权限。能够读取该表或数据库备份的人可以取得 CA 私钥。没有业务 API 返回私钥，日志和错误信息不输出私钥。节点私钥和证书不入库。

## 安装与升级配置

bin 安装、在线安装、远端 MN 安装及升级流程调用 `zstack-ctl prepare_agent_mtls --configure-connector`，按名称配置 Tomcat 的 `zstack-agent-mtls` Connector。端口取自 `zstack.properties` 中的 `RESTFacade.agentMtlsPort`，默认为 `9443`。升级时使用新安装的 ctl 命令。普通启动仅准备证书、信任库并检查本机配置，不重写 `server.xml`。

沿用 profile 中的 `pki_dir`，默认 `/etc/zstack/agent-pki`。已有自定义目录继续使用。`prepare_agent_mtls --configure-connector` 仅配置连接器，不进行 CA 初始化。显式传入 `--pki-dir` 时，使用该目录配置证书和信任库路径，并将同一目录保存到 `/etc/zstack/agent-pki/services/mn.json`，供后续启动读取。

没有 mTLS 的旧环境升级后，新表为空，启动准备流程直接初始化 CA。尚未发布的候选测试环境保留原 CA，由测试操作先导入数据库再启动新版 MN；这不是产品迁移功能，不新增迁移 API 或状态机。

## 修改 Agent mTLS 回调端口

在 MN 上执行以下命令，将异步回调和主动上报端口改为 `10443`。

```bash
zstack-ctl change_server_ports --agent-mtls --update_value 10443
```

该命令同时更新 `RESTFacade.agentMtlsPort` 和 `server.xml` 中的 `zstack-agent-mtls`，无需再执行 `prepare_agent_mtls`。省略 `--agent-mtls` 时仍修改普通 HTTP 端口和 UI 的 `mn_port`。单独执行 `zstack-ctl configure` 只更新属性，不修改 Tomcat 监听端口。

单 MN 执行 `zstack-ctl restart_node` 后生效。HA 环境需在每台 MN 上设置相同端口，再按原有 HA 流程重启。MN 启动时按现有规则放行新端口。请确认 Agent 所在网络可访问该端口。

切换后旧端口不再监听。重连已有 KVM Host，刷新关机事件和 USB 事件脚本中保存的上报地址。

## Agent 部署

KVM、Ceph、SFTP、ZBS、iSCSI、PXE 控制接口、Console Proxy 和 ImageStore 的部署脚本调用 `deploy_agent_mtls()`，通过已有 SSH 通道准备 Host 身份。MN 和 Host 共用 `agent_pki.py`。MN 使用 Python 3 签发证书，Host 可使用 Python 2.7 或 3 校验并安装证书。重新部署无需先建立 mTLS 连接。

1. MN 下发当前集群的 `ca.crt` 和校验脚本。Host 使用下发的 CA 校验已有证书。校验通过且私钥匹配时，Host 复用 `host.key` 和 `host.crt`。本机 `ca.crt` 缺失或不一致时，Host 只更新该文件。
2. 首次部署、密钥对损坏或原证书无法通过当前集群 CA 校验时，MN 在临时目录中生成新私钥，用当前集群 CA 签发证书，再通过 SSH 下发整套密钥对。MN 不下发 `ca.key`，也不从 Host 取回私钥或 CSR。
3. Host 在文件锁内复查已有密钥对。如果其他 Agent 已完成安装，Host 直接复用。否则，Host 先校验新密钥对，校验通过后再安装并按需更新 `ca.crt`。路径、权限或通信错误会使部署报错，不触发换证。

部署结束时，MN 清理本机临时目录，并通过 SSH 清理 Host 临时目录。如果 SSH 持续中断，Host 可能保留本次部署的临时文件。

每台 Host 使用独立的密钥对。同一 Host 上启用 mTLS 的 Agent 从 `/etc/zstack/agent-pki/services/host.json` 读取 `pki_dir`，共用同一套证书。自定义证书目录时，配置文件的位置不变。`AnsibleRunner` 继续下发 `agent_pki_dir`，读取目录不触发 TLS 初始化。

`validate` 默认检查已安装证书。传入 `--certificate <路径>` 时，工具使用本机 CA、私钥和角色检查指定证书，不安装或替换证书。

| 部署参数 | 含义 |
| --- | --- |
| `agent_pki_dir` | 证书目录的绝对路径，默认 `/etc/zstack/agent-pki` |

纳入改造的 Python Agent 使用 `HttpServer(mtls=True)` 启用 mTLS。legacy Agent 即使在同一 Host 上也继续使用 HTTP。配置文件只记录证书目录。节点不保存独立 `node-id` 文件，证书 CN 不与业务资源或另一份本机记录绑定。部署后的请求、回调验证沿用原有业务连接流程；不增加暂停、排空、探测状态机、强制重启或自动降级。原有无需部署时跳过 Ansible 的规则保持不变。

ImageStore 服务、KVM 和 Ceph 主存储调用的 `zstcli` 回调，以及 KVM 停机上报均使用 `host.json`。只安装 CLI 时不写配置，命令未指定回调时也不读取配置。KVM 停机通知使用 Agent 的 Python 环境执行 `python -m zstacklib.utils.agent_transport`，无需依赖已经退出的 KVM HTTP 服务。

## 明确的 legacy 例外

本轮以下链路不提供 mTLS：

- AI 模型中心、ZDFS、NFV、独立 OVN、DPU。
- Virtual Router，包括 Python VR、VyOS/Euler 及其 VPC/SLB 链路。
- 通用 Appliance VM 的请求和回调使用原 HTTP，包括直接复用该流程的旧式 VirtualRouter 和 AI 业务网关；本轮不提供 mTLS 加密和证书身份认证。不部署该链路的证书，不额外重启 Agent，保留原安装、升级及跳过部署流程。其他组件的通信模式不随虚机或 Host 改变。
- 依赖新增本地代理的裸金属网关实例请求和 nginx 回调，以及 PXE 启动流程的 nginx 回调。保留原有 nginx 业务通信。
- 应用中心 AppBuildSystem Agent 的请求和回调保留原 HTTP 通信，本轮不提供 mTLS 加密和证书身份认证。构建操作使用构建系统 UUID；应用导入、清理和回滚使用流程选定的 ImageStore 备份存储 UUID。同 Host 的 ImageStore、KVM 继续使用 mTLS。

MN 下发请求按实际 HTTP 方法和路径匹配 `@AllowLegacy`：匹配时使用 HTTP，否则使用 mTLS。TLS 失败不会触发自动降级。同一 Host 上的 KVM Agent，以及 PXE 控制接口和其他已覆盖链路，继续使用 mTLS。

Agent 主动上报按实际协议处理：HTTP 沿用原有业务流程和检查，不提供证书身份认证；HTTPS 校验证书有效性、集群 CA 和 Agent 角色，通过后进入业务处理，认证失败直接拒绝。主动上报不按组件限制 HTTP，也不使用下发请求的 `@AllowLegacy` 规则。KVM/DPU 共享上报路径遵循同一规则，不增加组件登记或许可检查。已覆盖 Agent 继续通过 mTLS 发送，不自动降级。

`/progress/report` 同样保留原 HTTP 兼容，不保证 HTTP 上报者身份及其 API ID 的任务归属。mTLS 进度上报通过证书认证后，进入原有 API ID 进度处理，不要求存在活跃 HTTP 请求或地址缓存。

普通异步回调仍通过 `taskUuid` 找原请求，并按原请求执行认证和来源检查。发送请求时由调用方直接提供目标资源 UUID 和地址；不做发送前的 UUID 到地址反查或登记，也没有全局地址缓存；原有业务中的资源地址检查继续保留。

## 文件与端口

| 位置 | 文件或数据 | 用途 |
| --- | --- | --- |
| 数据库 `AgentClusterCaVO` | `ca.key`、`ca.crt` | 同一条记录保存集群 CA |
| 每台 MN 的 PKI 目录 | `ca.key`、`ca.crt` | 本地签发副本和信任根 |
| 每台 MN 的 PKI 目录 | `mn.key`、`mn.crt` | 本机 MN 身份 |
| 每台 Host 的 PKI 目录 | `host.key`、`host.crt`、`ca.crt` | 同机 Agent 共用身份和信任根 |
| MN 部署临时目录 | 新签发的 `host.key` 和 `host.crt` | 仅在部署期间保存，私钥权限为 `0600` |
| `/etc/zstack/agent-pki/services/` | MN 使用 `mn.json`，Host 使用 `host.json` | 仅记录证书目录 `pki_dir` |
| MN 的 PKI 目录 | `mn-truststore.p12` | Tomcat 公共 CA 信任库，不含私钥 |

纳入覆盖的 Python Agent 使用原控制端口提供 HTTPS。VR 和通用 Appliance VM 本轮继续使用原 HTTP 端口。MN 默认使用 9443 接收 mTLS 回调。裸金属网关/PXE 不新增本地代理端口。

Ceph 备份存储在原 7761 端口同时接收 HTTP 和 TLS，不另开数据端口。HTTP 每个请求只进入原上传、导出数据路由，保留上传任务和导出 token 检查；HTTPS 通过 mTLS 认证后处理管理请求。上传和导出 URL 继续使用原端口配置，ZBS 原有 7763 端口不受影响。

ImageStore Agent 默认使用 8001 端口。管理请求和发往 MN 的任务回调使用 mTLS。该端口的 HTTP 入口只处理原有的上传和下载请求。

Registry 的 `/v1/` 接口和镜像数据传输沿用原有 HTTPS 和服务端证书，默认端口为 8000。MN 通过该端口发起 `push`、`pull` 并查询同步任务。这些请求不使用集群 mTLS。

两种协议在 TLS 握手前区分。TLS 握手或认证失败直接拒绝，不转入 HTTP。HTTP 数据路由按每个请求执行；同一连接先上传或下载，不会获得管理接口访问权限。

本轮不实现证书撤销列表。更换 Host 密钥对或删除 Host 登记都不会使旧证书自动失效。已加载旧证书的 Agent 在重启前仍可使用有效的旧证书。私钥泄露时，需另行处理 CA 更换及重新签发。

## 本地验证

测试目录的上层 `conftest.py` 会替换 CherryPy 和 HTTP 模块。真实 TLS 测试需指定 `--confcutdir=zstacklib/zstacklib/test`。依赖仓库对应版本的 CherryPy、urllib3、pytest、OpenSSL 和 Java `keytool`；Python 2.7 兼容测试还需要 `python2.7`。

```sh
mkdir -p "$HOME/tmp/codex"
task_dir=$(mktemp -d "$HOME/tmp/codex/agent-mtls-tests.XXXXXX")
trap 'rm -rf "$task_dir"' EXIT
TMPDIR="$task_dir" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=zstacklib \
pytest zstacklib/zstacklib/test/test_agent_pki.py \
  zstacklib/zstacklib/test/test_agent_transport.py \
  zstacklib/zstacklib/test/test_agent_deployment.py \
  zstacklib/zstacklib/test/test_agent_cluster_ca.py \
  --confcutdir=zstacklib/zstacklib/test --basetemp="$task_dir/pytest" \
  -o cache_dir="$task_dir/cache"
```

测试覆盖 TLS 身份拒绝、地址变化复用、回调不降级、临时断连重试、证书签发与损坏恢复、部署传输边界、CA 数据库错误处理和 Tomcat 配置。数据库并发、实际安装升级及双 MN 联调还需环境验证。
