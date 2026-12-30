# 本地改动说明（相对官方 znc15/MuseConnect）

本文档记录本 fork 相对官方上游的全部本地改动：改了什么、为什么、怎么用、
合并官方新版时的注意事项。**不含任何 token / 密码 / 节点地址**，配置值只在
部署机 `.env`（600）与 data 目录里。

基线：官方 v0.11.8（2026-12-26 三方合并完成，见部署手册）。
部署形态：NAS Docker 容器，源码 bind-mount 覆盖镜像内同名包，
数据与 sing-box 二进制独立挂载；换镜像不丢本地改动，但新版源码变化
必须合并进本地源码树（版本号也来自源码 `__init__.py`）。

## 2026-12-31（d962d15）更新记录

- 控制台：改用账号密码登录和 HttpOnly 会话，增加登录限流、写请求校验和退出登录；
  原有脚本仍可使用 `ADMIN_TOKEN`。
- 账号管理：集中展示分组、批量验证、额度、Bot 绑定、代理节点和巡检；
  通知设置归入「Telegram 与通知」，移除旧版注入脚本。
- Telegram 管理私聊：用 `/menu` 分页查看账号和详情，批量检查、重连离线账号、
  确认切换节点、在独立会话提问或预览群聊发言。操作时复核权限，防止重复执行。
- 群聊与推送：按账号、Bot 和话题隔离绑定与投递，拦截多 Bot 模式下归属不明的消息；
  调整推送队列退出和会话跟进轮询。
- 代理与巡检：支持加密保存订阅、节点测速、批量绑定和切换失败回滚；
  增加账号异常与恢复提醒，外部换线和内置自动恢复只启用一套。
- 数据与备份：SQLite 迁移使用事务并检查已有字段，兼容已加列但版本号未更新的群聊绑定表。
  脱敏备份只导出白名单内的偏好，恢复时合并设置，不覆盖账号库。
- NAS 升级：新增预检、停服快照、断网迁移副本与解密检查、就绪验证和失败回滚。
  安装脚本拒绝覆盖已有部署，`--dry-run` 不写配置。详见 [NAS 升级与回滚](./NAS-UPGRADE.md)。
- 更新来源：默认镜像和更新检查指向 `learningman852/MuseConnect`，Git 自更新仅在
  工作区干净时快进合并；同步更新依赖、部署文档和前后端回归测试。

## 1. 多 bot：每账号单独 Telegram bot

- 为什么：一套 MuseConnect 管多个 Muse 账号，私聊哪个 bot 直达对应
  Muse，主动推送也走各自 bot，不用切换账号。
- 配置：`.env` 里 `TELEGRAM_ACCOUNT_BOTS=default=<token>;<账号id>=<token>;...`
  （主账号写 `default`，其余用控制台账号 id）；旧 `TELEGRAM_BOT_TOKEN`
  继续有效，没写 default 时自动当 default 的 bot。同一 token 不能绑
  两个账号，配置错误启动检查报错且不回显 token。
- 行为：每 bot 独立长轮询、独立退避重连；入站带账号标记分发；
  回复/typing/审批卡原路返回同一 bot；`/push here` 订阅只收该账号推送；
  渠道状态显示 `Polling n/m bots` 及各 bot 连接状态（不含 token）。
- 主要文件：`channels/telegram.py`、`channels/base.py`、`core/router.py`
  （多 bot 账号隔离、pick 按钮 `:acct:` 后缀 + token/chat 持久化
  kv_state 7 天 TTL、push outbox 持久队列、推送关=丢弃、跨账号投递拒绝）、
  `config.py`（`telegram_bots()` 解析）、`models.py`、`store.py`、`main.py`。
- 合并注意：官方 pick 格式变化时（如 0.11.8 加 session_id）持久化格式
  必须兼容旧数据读入；router 是冲突高发文件，逐处解。

## 2. 每账号代理节点（机场订阅 + sing-box）

- 为什么：每个 Muse 账号单独选一个机场节点走 muse.ai，互不影响；
  未绑定账号走全局 `MUSE_PROXY`；TG 流量不走机场。
- 配置：`.env` 里 `AIRPORT_SUBSCRIPTION_URL`（或 `_FILE`）、
  `ACCOUNT_PROXY_NODES=default=<节点名>;<账号id>=<节点名>`，可选
  `ACCOUNT_PROXY_PORT_BASE`（默认 17901）、`ACCOUNT_PROXY_DETOUR`
  （vless 链现有出口）、`ACCOUNT_PROXY_EXTRA_NODES_FILE`（自建节点
  Clash YAML，订阅刷新后合并）、`SINGBOX_BIN`。详见 `PROXY.md`。
- 承载：一个 sing-box 进程，每节点一个 127.0.0.1 本地 http 代理口，
  route 按 inbound 精确分流；自建节点可 `detour: false` 直连。
  只支持 vless；hysteria2/tuic 走 UDP 被标记不可用，绑定明确报错
  （fail-closed，不偷偷换出口 IP）。
- 代理池：每账号 `data/account-proxy/pools.json` 存
  mode（manual/auto）/pool/current/sticky/manual_lock_until；
  auto 模式按质量分选节点，只有另行启用自动恢复才会在持续离线后切换；
  manual 模式不自动换。订阅缓存与 sing-box 配置 0600，
  状态接口只露节点名/地区/协议/可用性。
- API：`GET /api/proxy/accounts`、`POST /api/proxy/accounts/refresh`、
  `POST /api/proxy/accounts/test`、`GET /api/proxy/pool`、
  `PUT /api/proxy/pool/{account_id}`（body: mode/node/pool/sticky/manual）、
  `POST /api/proxy/pool/test`。
- 主要文件：`account_proxy.py`（新增）、`core/extras.py`（代理质量）、
  `web/app.py`（上述路由）、`config.py`、`muse/gateway.py`（按账号解析代理）。
- 合并注意：`account_proxy.py` 是纯新增文件，官方同名文件若出现需人工比对；
  gateway 的代理解析签名变化时同步改 resolver 调用处。

## 3. 控制台：账号管理与登录

- 「Muse 工作台 → 账号管理」统一管理账号、分组、额度、分配、Bot 和节点。React 源码位于
  `web/src/pages/cookie.tsx` 和 `web/src/components/console/account-connections.tsx`。
  `GET /api/account-connections` 批量读取脱敏状态。已移除旧导航注入，不再修改构建产物。
- Telegram Bot：逐账号显示已配置 bot（@username/连接状态），填 token 保存；
  接口 `GET/PUT /api/accounts/{id}/telegram-bot`：格式校验 + 与其他账号
  查重 + Telegram getMe 验证通过才保存，失败不落盘、不影响现有 bot；
  token 不回显、不进日志。保存走 RuntimeSettingsManager
  （`telegram_account_bots` 为敏感字段，存 data DB KV），热重载重建
  Telegram 渠道，重启后仍生效；设置页「恢复环境变量默认」回退 .env。
- 代理节点：逐账号显示当前节点/地区/模式/健康状态，下拉选可用节点
  保存立即生效（重启 sing-box，启动失败自动回滚原绑定并报错）；
  手动选节点带 `manual:true`，后端钉 manual 模式并设
  `manual_lock_until`（6 小时），watchdog 锁定期间不自动换、只提醒；
  点「自动」切回 auto 并解除锁定。只显示节点名/地区，无凭据。
- 控制台改用账号密码和 12 小时 HttpOnly 会话。NAS / Docker 启动前设置
  `ADMIN_USERNAME` 和 `ADMIN_PASSWORD`；本机原生部署可在首次打开时创建管理员。
  保留 `ADMIN_TOKEN` 给原有自动化脚本，前端不再保存它。详见 README。

### Telegram 与群聊

- 「Telegram 与通知」提供单管理员私聊和独立提问账号池，指令与配置见 MULTIBOT.md。普通私聊、群聊不自动切换账号。推送检测、手动发送及订阅来源按当前账号隔离，关闭主动推送后仍允许短期内的定向后续回复。
- 数据库 schema 2 为群聊输出绑定增加可选的 `account_id`。原有绑定仍可用，新增绑定可选择收发 Bot，论坛话题和回流去重按 Bot 隔离。升级前请备份数据。

## 4. Watchdog（内置巡检与原部署侧脚本）

- 新增 `web/watchdog.py`：账号管理内可关闭、仅告警或自动恢复，默认关闭。每分钟读取已打开账号的网关状态；跳过休眠账号，登录失效或多个账号异常时只告警。单个自动模式账号连续离线 5 分钟先尝试重连，失败才在候选池内切换。全局每 10 分钟最多一次、每小时最多两次，记录跨重启保留。活动日志按账号 30 分钟节流。手动检查不换节点。
- 原外部脚本可保留用于监测 NAS 存活，但不要同时运行两套换线逻辑。以下为原部署侧行为：

- 账号持续断开 >5 分钟：单账号唤醒 worker 换代理节点
  （每小时至多 2 次、10 分钟节流）；多账号同时断开/ NAS 不可达只告警；
  登录过期只告警不换节点。手动锁定（见第 3 节）期间不自动换，
  改为 `manual_locked_down` 告警（30 分钟节流）。
- 文件：部署机 `museconnect-control/watchdog-hook.sh` +
  `control.py`（经 SSH 在容器内调 API，输出脱敏，只露 bot username /
  节点名地区）。不在本仓库内，fork 时注意别把部署机路径与凭据带进来。

## 5. 其他本地改动

- `muse/watcher.py`：审批专用模式——推送关时每 30 秒只轮询
  list_pending_approvals，不收全量事件流（省中转流量，绝不能丢；
  日志 `push.disabled watcher approval-only polling`）。
  与官方「推送关仍消费事件」类测试冲突属预期，以本地行为为准。
- `core/push.py`：持久 outbox、退避补发；`core/push_errors.py`：
  推送错误分类（blocked/permanent/not_connected 等）。
- `channels/video_probe.py`：sendVideo 宽高探测，防 TG 视频拉伸；
  `channels/telegram.py` 配套传宽高。
- `core/extras.py`：登录健康/代理质量/最近任务等扩展接口；
  `web/accounts.py`、`web/group_chat.py`：账号/群聊控制台接口配套。
- `muse/media.py`、`models.py`、`store.py`、`main.py`：多账号配套。

## 6. 合并官方新版流程要点

- 更新检查、Compose 镜像和安装脚本默认指向 `learningman852/MuseConnect`。旧环境如仍指向其他仓库，只允许检查版本；在线更新不能代替人工合并上游。

1. 备份：docker inspect、`.env`（600）、源码 tar、data tar；旧容器改名保留回滚。
2. 以当前运行版本 tag 为基线、本地源码为一支、新版 tag 为另一支三方合并，
   只改本地动过的文件，官方新增文件直接进。
3. 前端：合并本分支 `web/` 源码，再执行 `npm ci && npm run build`，与后端一起部署。
4. 本地验证：compileall 全过；跑 tests（asyncio_mode=auto）；
   watcher 审批专用相关预期失败除外，其余修到与官方基线一致。
5. 部署后验证：版本正确、全账号 connected、bot polling 全数、
   日志有 approval-only polling 与 sing-box started、账号管理页可查看 Bot 与节点。
6. 失败回滚：停新容器、旧容器改回名、源码目录换回，先恢复 bot 再排查。
