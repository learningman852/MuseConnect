# 本地改动说明（相对官方 znc15/MuseConnect）

本文档记录本 fork 相对官方上游的全部本地改动：改了什么、为什么、怎么用、
合并官方新版时的注意事项。**不含任何 token / 密码 / 节点地址**，配置值只在
部署机 `.env`（600）与 data 目录里。

基线：官方 v0.11.8（2026-12-26 三方合并完成，见部署手册）。
部署形态：NAS Docker 容器，源码 bind-mount 覆盖镜像内同名包，
数据与 sing-box 二进制独立挂载；换镜像不丢本地改动，但新版源码变化
必须合并进本地源码树（版本号也来自源码 `__init__.py`）。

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
  auto 模式按质量分选节点、连续失败自动 failover；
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

## 3. 控制台左侧标签页：TG Bot / 代理节点管理

- 为什么：加 bot、换节点以前只能改 `.env` / 配置文件重启；
  现在控制台左侧「系统」组里有两个正式标签页，和内置标签同风格。
- 实现：无前端源码，注入脚本 `web/static/account-manage-ui.js` +
  `index.html` 一行 script。脚本把内置导航项克隆成「TG Bot」「代理节点」
  两项插入系统组，点击切换 workspace 内容区（隐藏 React 的
  `#workspace`、显示本地页面、同步面包屑与 aria-current）；
  点内置标签或浏览器后退自动恢复。MutationObserver 保证 React
  重渲染后标签仍在。桌面侧栏与移动抽屉都注入。
- TG Bot 页：逐账号显示已配置 bot（@username/连接状态），填 token 保存；
  接口 `GET/PUT /api/accounts/{id}/telegram-bot`：格式校验 + 与其他账号
  查重 + Telegram getMe 验证通过才保存，失败不落盘、不影响现有 bot；
  token 不回显、不进日志。保存走 RuntimeSettingsManager
  （`telegram_account_bots` 密文字段，存 data DB KV），热重载重建
  Telegram 渠道，重启后仍生效；设置页「恢复环境变量默认」回退 .env。
- 代理节点页：逐账号显示当前节点/地区/模式/健康状态，下拉选可用节点
  保存立即生效（重启 sing-box，启动失败自动回滚原绑定并报错）；
  手动选节点带 `manual:true`，后端钉 manual 模式并设
  `manual_lock_until`（6 小时），watchdog 锁定期间不自动换、只提醒；
  点「自动」切回 auto 并解除锁定。只显示节点名/地区，无凭据。
- 主要文件：`web/static/account-manage-ui.js`（新增）、
  `web/static/index.html`（script 一行）、`web/app.py`（两个接口）、
  `core/settings_manager.py`（`account_bots` 密文字段）、
  `account_proxy.py`（manual 锁定 + 回滚）。
- 合并注意：**每次合并官方新版 static 必须保留 `account-manage-ui.js`
  并在新 index.html 补 script 行**；官方若改导航 DOM 结构
  （`nav.main-nav` / `.nav-group` / `#workspace` / `.breadcrumb-page`），
  同步改注入脚本选择器。旧的右下角悬浮按钮脚本
  （telegram-bot-ui.js / proxy-node-ui.js）已删除，不要恢复。

## 4. Watchdog（部署侧脚本，不在容器内）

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

1. 备份：docker inspect、`.env`（600）、源码 tar、data tar；旧容器改名保留回滚。
2. 以当前运行版本 tag 为基线、本地源码为一支、新版 tag 为另一支三方合并，
   只改本地动过的文件，官方新增文件直接进。
3. 前端：官方 `web/` 构建新 static 替换，并保留第 3 节注入脚本与 script 行。
4. 本地验证：compileall 全过；跑 tests（asyncio_mode=auto）；
   watcher 审批专用相关预期失败除外，其余修到与官方基线一致。
5. 部署后验证：版本正确、全账号 connected、bot polling 全数、
   日志有 approval-only polling 与 sing-box started、左侧两标签可打开。
6. 失败回滚：停新容器、旧容器改回名、源码目录换回，先恢复 bot 再排查。
