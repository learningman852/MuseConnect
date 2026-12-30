# 每账号机场代理节点配置说明

导入机场订阅后，每个 Muse 账号可单独选一个节点走 muse.ai，
互不影响；未绑定的账号继续走全局 `MUSE_PROXY`；TG 流量不走机场。

## 配置（.env，权限 600）

```
# 订阅来源二选一：URL（含 token，按密钥对待，不要发到群里/日志）或本地 YAML 文件
AIRPORT_SUBSCRIPTION_URL=<机场订阅地址>
# AIRPORT_SUBSCRIPTION_FILE=/path/to/clash.yaml

# 每账号选节点：default=<节点名>;<账号id>=<节点名>，节点名与订阅里一致
ACCOUNT_PROXY_NODES=default=日本东京 01;<账号id>=美国洛杉矶 01

# 可选：本地代理口起始端口（默认 17901，default 第一个，其余按账号 id 排序）
ACCOUNT_PROXY_PORT_BASE=17901
# 可选：vless 节点链的现有出口（detour）。不填则用 MUSE_PROXY/全局代理
ACCOUNT_PROXY_DETOUR=http://127.0.0.1:7890
# 可选：自建节点 Clash YAML（600），订阅刷新后合并，不会被机场订阅覆盖
# ACCOUNT_PROXY_EXTRA_NODES_FILE=/app/data/account-proxy/extra-nodes.yaml
# 可选：sing-box 二进制路径（默认 sing-box，需在 PATH）
SINGBOX_BIN=sing-box
```

- 账号 id：主账号写 `default`，其他用控制台账号列表里的 id。
- 节点只支持 vless；hysteria2/tuic 走 UDP、当前出口被挡，会被标记不可用，
  绑了会明确报错（fail-closed），不会偷偷换出口 IP。
- 订阅缓存与生成的 sing-box 配置存 `data/account-proxy/`，权限 600；
  节点凭据不进日志，状态接口只露名称/地区/协议/可用性。

## 承载方式

一个 sing-box 进程：每个被选节点一个 `127.0.0.1` 本地 http 代理口，
route 规则按 inbound 精确分流到对应节点 outbound；vless outbound 默认带
`detour: upstream` 链现有出口，自建节点可在 YAML 写 `detour: false` 直连。
单节点挂只影响绑它的账号
（健康检查按账号报），sing-box 进程本身挂则绑定账号全部 fail-closed 报错。

## 控制台前台手动改节点（2026-12-30 新增）

控制台左侧「系统」组「代理节点」标签页：逐账号显示当前节点/模式/健康状态，
下拉选可用节点保存立即生效（重启 sing-box，启动失败自动回滚原绑定）；
手动选的节点锁定 6 小时，watchdog 期间不自动换、只提醒；点「自动」
切回 auto 模式并解除锁定。只显示节点名/地区，不回显凭据。

## 状态与健康检查 API（控制台登录后）

- `GET /api/proxy/accounts`：节点列表（脱敏）+ 每账号当前节点/端口/健康状态
- `POST /api/proxy/accounts/refresh`：重新导入订阅并重启 sing-box
- `POST /api/proxy/accounts/test`：逐账号经其节点测 muse.ai 连通与延迟

## 部署步骤（线上那套，执行前先备份；本次未执行）

1. 确认本机装有 sing-box（`sing-box version`），没有先装并填 `SINGBOX_BIN`。
2. 备份 `~/workspace/museconnect/app` 与 `.env`、`data`。
3. 停服务，把 `app-multibot/src` 覆盖到 `app/src`（不动 `.env`/`data`），
   确认 venv 有 PyYAML（`pip install pyyaml`，已写进 pyproject）。
4. `.env` 加订阅来源 + `ACCOUNT_PROXY_NODES`（先绑 1 个账号试点）。
5. 启动后查 `GET /api/proxy/accounts`，再 `POST /api/proxy/accounts/test`
   逐账号验证连通；私聊对应 bot 发一句确认回复正常。
6. 试点没问题再给其余账号逐个绑节点；回滚：删掉 `ACCOUNT_PROXY_NODES`
   一行重启即恢复全局代理，或恢复备份的 app 目录。

## 注意

- 订阅 URL 和节点凭据是密钥：不要发群里、不要贴聊天；暴露过就去机场重置订阅。
- 节点名在订阅更新后若变化，绑定会失效并明确报错，改 `ACCOUNT_PROXY_NODES` 即可。
- 端口段与现有服务冲突时改 `ACCOUNT_PROXY_PORT_BASE`。
