# MuseConnect NAS 升级与回滚

适用于本机 Linux Docker、Python 3.11+ 和支持 `docker compose up --wait` 的 Compose v2。脚本切换 muse-connect 和已识别的登录浏览器，保留旧容器、旧源码、旧数据和现有外部网络。它不会推送、构建或下载镜像。首次使用请先在隔离副本演练。

## 先确认部署形态

- 以唯一运行中的 muse-connect 为准。先用下方命令查看项目名、工作目录和配置路径。原始部署使用 .env、docker-compose.yml，可选 docker-compose.override.yml；已升级实例使用现用 muse-stage-* 目录的 compose.json 和 data，不再读取原始项目的 .env。不要按日期猜目录，也不要选 snapshot 子目录。

~~~sh
docker ps --filter label=com.docker.compose.service=muse-connect --format '{{.Names}} {{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.project.working_dir"}} {{.Label "com.docker.compose.project.config_files"}}'
~~~

- 实际数据必须是读写 bind mount 到 /app/data。命名卷、自定义启动命令、远程 Docker、可写外部路径和未识别的挂载会拒绝升级。不要通过删挂载强行通过检查。
- 预检、停服前和冷备前均检查其他运行容器的可写挂载。直接挂载 data、其中的文件或子目录，或挂载覆盖 data 的父目录（如 /mnt）都会阻止升级。可写不代表正在写库。可用下列命令仅列出运行容器的可写挂载来源，在本机核对，不要公开输出。经授权隔离冲突挂载后重新预检；脚本不会停用其他容器，宿主机脚本及同一存储的不同路径仍需人工核对。

~~~sh
docker ps -q | xargs -r docker inspect --format '{{.Name}} {{range .Mounts}}{{if .RW}}{{.Source}} {{end}}{{end}}'
~~~
- 先退出所有登录窗口。标准 muse-browser 只绑定 data/browser-profiles 到 /home/seluser/browser-profiles，不暴露主机端口。旧目录权限不符只会在新副本上修复。手动全新安装时，在创建 data 后、首次启动前执行 `sudo install -d -o 1200 -g 1201 -m 0700 data/browser-profiles`；使用 install.sh 启用浏览器时自动创建。不要对整个 data 递归改属主。
- 使用独立新版源码目录构建，不将 NAS 上的 .env、节点、数据或备份复制到构建上下文。保留旧源码、旧镜像、旧环境和所有外部脚本、节点文件、sing-box 二进制的独立备份。原地覆盖源码会破坏回滚。检查旧服务未运行在模拟模式，代理文件和 sing-box 应只读挂载。
- 在变更前另存原 .env。为新版预设 ADMIN_USERNAME 和 12–256 字符的 ADMIN_PASSWORD。保留原 ADMIN_TOKEN、Bot、代理等配置。不要用示例文件覆盖。先停 Watchtower、自动重启任务、会写库或换线的外部脚本。保持旧服务运行直到脚本接管，禁止双开同一 Bot。
- 快照父目录必须已存在，建议使用独立的私有本地文件系统，至少留出两份 data 加 256 MiB 余量。检查临时目录也能容纳最大的数据库和 WAL 文件。不要在公开共享或 Git 仓库中存放升级目录。

## 构建与只读检查

在新版源码根目录，将 OLD、OUT 替换为实际工作目录和私有快照父目录（权限 700）。使用未占用的新标签，禁止覆盖现用镜像标签。下例需要在干净的 Git 检出中执行。

~~~sh
OLD=/absolute/path/to/old-project
OUT=/absolute/path/to/private-storage
IMAGE="museconnect:nas-$(git rev-parse --short HEAD)-$(date +%s)"
docker build -t "$IMAGE" .
python3 scripts/nas_upgrade.py --root "$OLD" --output "$OUT" --image "$IMAGE" --dry-run
~~~

默认也是 dry-run。检查旧实例、配置、挂载、快照父目录权限（700）、可用空间、主库和子库完整性、群聊计数、密钥文件及代理依赖。候选 Compose 通过标准输入解析和比对，不写入部署目录。运行时数据并发变化可能使预检查失败，停服后还会复核。不安装 Docker 的机器可以在只含测试数据的副本上运行：

~~~sh
python3 scripts/nas_upgrade.py --root /path/to/copy --offline --dry-run
~~~

离线模式仅读取指定目录下的 data，不验证容器、环境、镜像或解密。两个 dry-run 均不代表已经部署。

## 正式切换（需要明确授权）

确认旧数据有独立离线备份，接受维护窗口后，使用能访问同一本地 Docker 的 root 用户，在与检查相同的环境下执行：

~~~sh
python3 scripts/nas_upgrade.py --root "$OLD" --output "$OUT" --image "$IMAGE" --apply
~~~

1. 记录输出的升级目录和旧容器 ID。脚本锁定镜像 ID，生成独立 Compose 项目，移除已识别的旧源码挂载，继续使用原只读代理文件及网络。重新解析并比对环境与挂载后才停旧容器。
2. 冷备旧 data 和配置到升级目录下的 snapshot，另复制一份 data 给 UID 10001 的新实例。只有副本会执行迁移。断网运行新版代码逐库升级、解密检查多账号和代理源，再核对账号与群聊计数。迁移失败会重启旧容器。
3. 如有登录浏览器，新副本的 browser-profiles 由 UID 1200、GID 1201 独占，目录权限 700。先在独立登录网络启动新浏览器，验证空闲和可写后才启动主服务，检查 Docker 健康状态和 /readyz。失败时仅清理候选项目，再依次启动上一代浏览器和主服务。无法确认新版已停止时禁止自动双开。断电、强杀、Docker 守护进程故障请走手动恢复。
4. 成功后通过网页核对账号、群聊、代理、Bot 状态及通知权限。服务就绪不代表外部凭据一定有效。新版实际运行目录是升级目录，compose.json 包含展开后的机密配置，禁止分享。旧 .env 修改不会自动同步；原项目的外部网络和只读文件仍被使用，不能删除原目录或对旧项目执行 down。先只启用告警，确认外部换线已停用后才能将新版 compose.json 的 MUSE_RECOVERY_OWNER 改为 internal 并重建新版服务。原有自动恢复设置可能重新生效。

## 断线后的只读核对

SSH 或上游响应中断不代表升级失败，也不代表成功。不要重发切换命令。先按文首命令定位运行目录，再核对新旧容器的状态和镜像。若发现多个实例、没有运行实例或无法确定所处阶段，保留现场，不要自动重试。

~~~sh
docker ps -a --filter label=com.docker.compose.service=muse-connect --format '{{.Names}} {{.Image}} {{.Status}}'
docker ps -a --filter label=com.docker.compose.service=muse-browser --format '{{.Names}} {{.Image}} {{.Status}}'
~~~

检查升级目录里的 rollback.json、snapshot 和当前 /app/data 来源。确认只有一个主服务后，在该容器内检查 /healthz、/readyz 和 /api/auth/session。就绪只代表数据库可用；还需核对账号与群聊计数、代理和浏览器。活动记录中的 WATCH_POLL_FAILED 与 WATCH_POLL_RECOVERED 可用于区分短暂波动和持续故障，无需发送测试消息。

## 手动恢复

先确认新旧容器的实际运行状态。不要在两个项目间反复运行 up。新实例已产生的消息和设置不会自动同步回旧库，先停新版并另存新版数据。以下 STAGE 仅指待撤销的新项目。按其 rollback.json 核对 previous_root、app_id 和 browser_id，恢复紧邻的上一代，不要跳回最早的部署。

~~~sh
STAGE=/absolute/path/to/muse-stage-actual
OLD_ID=recorded-container-id
OLD_BROWSER_ID=recorded-browser-id-or-empty
docker compose -p "$(basename "$STAGE")" -f "$STAGE/compose.json" down --timeout 60
docker ps --format '{{.Names}}'
~~~

确认新版主服务和浏览器均已停止且没有其他实例在轮询。若 browser_id 为 null，设置 OLD_BROWSER_ID=''。否则先恢复上一代浏览器并确认就绪，再启动上一代主服务：

~~~sh
if [ -n "$OLD_BROWSER_ID" ]; then
  docker start "$OLD_BROWSER_ID" && docker exec "$OLD_BROWSER_ID" curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:4444/status
fi
~~~

浏览器尚未就绪时只复查状态，不要重复启动。确认返回的 value.ready 为 true（或上一代没有浏览器）且仍无主服务运行后，再执行：

~~~sh
docker start "$OLD_ID"
~~~

保留 snapshot 和两个版本的数据，确认正常后再决定归档。网页脱敏备份仅包含两项非敏感 Telegram 偏好，不能做迁移备份。旧版标为脱敏的文件仍可能有 Token，请按机密保管。
