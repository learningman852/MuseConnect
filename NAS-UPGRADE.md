# MuseConnect NAS 升级与回滚

适用于本机 Linux Docker、Python 3.11+ 和支持 `docker compose up --wait` 的 Compose v2。脚本只切换 muse-connect 服务，保留旧容器、旧源码、旧数据和现有外部网络。它不会推送、构建或下载镜像。首次使用请先在隔离副本演练。

## 先确认部署形态

- 旧目录中需要 .env、docker-compose.yml，可选 docker-compose.override.yml。服务名 muse-connect，唯一运行实例。实际数据必须是读写 bind mount 到 /app/data。命名卷、自定义启动命令、远程 Docker、可写外部路径和未识别的挂载会拒绝升级。不要通过删挂载强行通过检查。
- 使用独立新版源码目录构建，不将 NAS 上的 .env、节点、数据或备份复制到构建上下文。保留旧源码、旧镜像、旧环境和所有外部脚本、节点文件、sing-box 二进制的独立备份。原地覆盖源码会破坏回滚。检查旧服务未运行在模拟模式，代理文件和 sing-box 应只读挂载。
- 在变更前另存原 .env。为新版预设 ADMIN_USERNAME 和 12–256 字符的 ADMIN_PASSWORD。保留原 ADMIN_TOKEN、Bot、代理等配置。不要用示例文件覆盖。先停 Watchtower、自动重启任务、会写库或换线的外部脚本。保持旧服务运行直到脚本接管，禁止双开同一 Bot。
- 快照父目录必须已存在，建议使用独立的私有本地文件系统，至少留出两份 data 加 256 MiB 余量。检查临时目录也能容纳最大的数据库和 WAL 文件。不要在公开共享或 Git 仓库中存放升级目录。

## 构建与只读检查

在新版源码根目录，将 OLD、OUT 替换为本机实际路径。只用自己信任的本地构建镜像。

~~~sh
OLD=/absolute/path/to/old-project
OUT=/absolute/path/to/private-storage
docker build -t museconnect:nas-candidate .
python3 scripts/nas_upgrade.py --root "$OLD" --output "$OUT" --image museconnect:nas-candidate --dry-run
~~~

默认也是 dry-run。检查旧实例、配置、挂载、可用空间、主库和子库完整性、群聊计数、密钥文件及代理依赖。候选 Compose 通过标准输入解析和比对，不写入部署目录。运行时数据并发变化可能使预检查失败，停服后还会复核。不安装 Docker 的机器可以在只含测试数据的副本上运行：

~~~sh
python3 scripts/nas_upgrade.py --root /path/to/copy --offline --dry-run
~~~

离线模式仅读取指定目录下的 data，不验证容器、环境、镜像或解密。两个 dry-run 均不代表已经部署。

## 正式切换（需要明确授权）

确认旧数据有独立离线备份，接受维护窗口后，使用能访问同一本地 Docker 的 root 用户，在与检查相同的环境下执行：

~~~sh
python3 scripts/nas_upgrade.py --root "$OLD" --output "$OUT" --image museconnect:nas-candidate --apply
~~~

1. 记录输出的升级目录和旧容器 ID。脚本锁定镜像 ID，生成独立 Compose 项目，移除已识别的旧源码挂载，继续使用原只读代理文件及网络。重新解析并比对环境与挂载后才停旧容器。
2. 冷备旧 data 和配置到升级目录下的 snapshot，另复制一份 data 给 UID 10001 的新实例。只有副本会执行迁移。断网运行新版代码逐库升级、解密检查多账号和代理源，再核对账号与群聊计数。迁移失败会重启旧容器。
3. 启动新项目，等待 Docker 健康检查和 /readyz。失败先停止并移除新项目容器，再启动旧容器。若不能确认新版已停止则禁止自动双开，需人工处理。断电、强杀、Docker 守护进程故障请走手动恢复。
4. 成功后通过网页核对账号、群聊、代理、Bot 状态及通知权限。服务就绪不代表外部凭据一定有效。新版实际运行目录是升级目录，compose.json 包含展开后的机密配置，禁止分享。旧 .env 修改不会自动同步；原项目的网络、浏览器服务和只读文件仍被使用，不能删除原目录或对旧项目执行 down。先只启用告警，确认外部换线已停用后才能将新版 compose.json 的 MUSE_RECOVERY_OWNER 改为 internal 并重建新版服务。原有自动恢复设置可能重新生效。

## 手动恢复

先确认新旧容器的实际运行状态。不要在两个项目间反复运行 up。新实例已产生的消息和设置不会自动同步回旧库，先停新版并另存新版数据。以下使用正式切换时记录的实际路径及 ID。

~~~sh
STAGE=/absolute/path/to/muse-stage-actual
OLD_ID=recorded-container-id
docker compose -p "$(basename "$STAGE")" -f "$STAGE/compose.json" down --timeout 60
docker ps --format '{{.Names}}'
~~~

确认新版已停止且没有其他实例在轮询，才执行：

~~~sh
docker start "$OLD_ID"
~~~

保留 snapshot 和两个版本的数据，确认正常后再决定归档。网页脱敏备份仅包含两项非敏感 Telegram 偏好，不能做迁移备份。旧版标为脱敏的文件仍可能有 Token，请按机密保管。
