# 每账号单独 TG bot（多 bot）配置说明

一套 MuseConnect 里，每个 Muse 账号可绑自己的 Telegram bot：
私聊哪个 bot 就直达对应 Muse，不用切换；主动推送也走各自 bot。

## 配置（.env，权限 600）

TELEGRAM_ENABLED=true
TELEGRAM_ACCOUNT_BOTS=default=<小美的bot token>;<账号id>=<该账号bot token>;...

- 账号 id：主账号写 `default`；其他账号用控制台账号列表里的 id（32 位 hex）。
- 分隔符是分号 `;`，每项 `账号id=token`。
- 原来的 `TELEGRAM_BOT_TOKEN` 继续有效：没写 default 时自动当 default 的 bot；
  只配单 bot 时行为与旧版完全一致。
- 同一个 token 不能绑两个账号，配置错误会在启动检查里报错（不回显 token）。
- 白名单仍共用：TELEGRAM_ADMIN_USERS / TELEGRAM_ALLOWED_USERS / TELEGRAM_ALLOWED_GROUPS。

## 行为

- 每个 bot 独立长轮询、独立退避重连，一个 bot 掉线/401 不影响其他。
- 入站消息带账号标记，直接分发到对应账号；回复、typing、审批卡片原路返回同一 bot。
- 主动推送：每个账号用自己的 bot 推给管理员；在某 bot 里发 /push here 订阅的
  路由只收该账号的推送。
- 同一用户私聊不同 bot 的会话互不串扰。
- 控制台渠道状态显示 `Polling n/m bots` 及每个 bot 的连接状态（不含 token）。

## 部署步骤（线上那套，执行前先备份）

1. 备份 ~/workspace/museconnect/app 与 .env、data。
2. 停服务后把 app-multibot/src 覆盖到 app/src（或整目录替换 app，保留 .env/data 不动）。
3. 在 .env 加 TELEGRAM_ACCOUNT_BOTS（7 个账号各一个 bot token）。
4. 先在控制台把 7 个 Muse 账号都登录好（账号 id 以控制台为准）。
5. 启动服务，逐个 bot 私聊发一句测试，再各发 /push test 验证推送走各自 bot。
6. 回滚：恢复备份的 app 目录并删掉 TELEGRAM_ACCOUNT_BOTS 一行，重启即可。

## 控制台左侧标签页：TG Bot / 代理节点（2026-12-30 新增）
- 控制台左侧「系统」组里「TG Bot」「代理节点」两个标签页（注入脚本
  `web/static/account-manage-ui.js` + index.html 一行 script；无前端源码，
  合并新版 static 时需保留这两处）。旧右下角悬浮按钮已移除。
- TG Bot 页逐账号显示已配置 bot（@username/连接状态），填 token 保存；
  接口 `GET/PUT /api/accounts/{id}/telegram-bot`：格式校验 + Telegram
  getMe 验证通过才保存，失败不落盘、不影响现有 bot；token 不回显。
  保存走 RuntimeSettingsManager（`telegram_account_bots` 密文字段，
  存 data DB KV），热重载重建 Telegram 渠道，重启后仍生效；
  设置页「恢复环境变量默认」会回退到 .env 的 TELEGRAM_ACCOUNT_BOTS。
- 代理节点页逐账号选节点保存立即生效，手动锁定 6 小时 watchdog 不自动换，
  「自动」解除锁定。详见 PROXY.md 与 CHANGES-LOCAL.md。
