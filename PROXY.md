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

## 控制台配置

控制台「Muse 工作台 → 账号管理」：点击账号卡片上的「代理节点」，可查看节点、模式和健康状态。
「订阅与测速」仅接受可信、公网 HTTPS 的 Clash YAML 直链（不跟随跳转，最大 4 MiB）。订阅内容决定网络出口，不要使用不可信来源。控制台地址和缓存一起加密存入 `data/account-proxy/source.enc`，密钥为 `data/muse-cli/profiles.key`；备份时请一起保留。生成的 sing-box 运行配置含节点凭据，请保护数据目录。控制台来源优先于本地文件和环境 URL；「恢复服务端配置」可取消覆盖。若新来源缺少已绑定的节点，先为相关账号选择「恢复全局网络」，再导入。没有全局代理时此操作可能改为直连。

「检测节点」检查已绑定账号；单节点测速通过临时 sing-box 测量到 muse.ai 的 HTTP 延迟，并非下载带宽。不会自动改绑。手动绑定和批量分配均为手动模式，附加 6 小时锁；锁过期不会自动转成自动模式。选择「自动」会解除锁定，按质量分选取候选节点，可优先保留当前健康节点。未勾选候选表示允许全部可用节点，已指定的候选失效时不会越界选择。质量分在进程内维护，刷新订阅后重置。绑定账号的网关和额度请求均使用独立节点，代理故障时不会回退到全局网络。

## 状态与健康检查 API（控制台登录后）

- `GET /api/proxy/accounts`：节点列表（脱敏）+ 每账号当前节点/端口/健康状态
- `POST /api/proxy/accounts/refresh`：重新导入订阅并重启 sing-box
- `POST /api/proxy/accounts/test`：逐账号经其节点测 muse.ai 连通与延迟
- `PUT /api/proxy/subscription`：提交 `url` 或 `{"reset":true}`，不会返回原地址
- `POST /api/proxy/pool/test`：传 `node` 测单个节点或 `account_id` 测候选池
- `PUT /api/proxy/pool/{id}`：`mode` 为 `manual`、`auto` 或 `global`，自动模式可传 `pool` 和 `sticky`
- `POST /api/proxy/bindings`：`bindings` 为账号 ID 到节点名的映射，统一校验后重启一次

## 部署步骤

1. 确认本机装有 sing-box（`sing-box version`），没有先装并填 `SINGBOX_BIN`。
2. 备份源码与 `.env`、`data`。
3. 按 README 同步依赖和前端。Docker 部署时，sing-box 须在容器内可执行。
4. 在控制台或 `.env` 设置订阅来源，先绑 1 个账号试点。
5. 启动后查 `GET /api/proxy/accounts`，再 `POST /api/proxy/accounts/test`
   逐账号验证连通；私聊对应 bot 发一句确认回复正常。
6. 试点没问题再批量配置。回滚时在账号卡片选择「恢复全局网络」；仅删除环境变量不会取消已保存的控制台绑定。

## 注意

- 订阅 URL 和节点凭据是密钥：不要发群里、不要贴聊天；暴露过就去机场重置订阅。
- 节点名在订阅更新后若变化，绑定会失效并明确报错，改 `ACCOUNT_PROXY_NODES` 即可。
- 端口段与现有服务冲突时改 `ACCOUNT_PROXY_PORT_BASE`。
