<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="MuseConnect：自托管 Meta Muse 多平台网关与 Web 控制台">
</p>

<h4 align="center">自托管的 Meta Muse 多平台网关，将多账号 Muse 接入 IM 平台、网页群聊、兼容 API 与 IDE。</h4>

<p align="center">
  <a href="https://github.com/learningman852/MuseConnect/releases">
    <img src="https://img.shields.io/github/v/release/learningman852/MuseConnect?include_prereleases&color=17645b&style=flat-square" alt="Release">
  </a>
  <a href="./LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-17645b.svg?style=flat-square" alt="License: MIT">
  </a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-17645b.svg?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Docker-Compose-0f4c45.svg?style=flat-square" alt="Docker Compose">
</p>

<p align="center">
  <a href="#features">特性</a> &emsp;
  <a href="#deploy">部署</a> &emsp;
  <a href="#build">构建</a> &emsp;
  <a href="./docs/API.md">API 文档</a> &emsp;
  <a href="./CHANGELOG.md">更新日志</a> &emsp;
  <a href="https://github.com/learningman852/MuseConnect/releases">分支发布</a> &emsp;
  <a href="https://qm.qq.com/q/DEZWZwhsZM">QQ 群</a>
</p>

![MuseConnect 控制台](./assets/readme/console-accounts.png)

<a id="features"></a>
## ✨ 特性

- 👤 **多账号网页登录**：在浏览器直接登录多个 Muse 账号，自动监控周额度历史，并按 IM 渠道或 API Key 独立分配账号
- 💬 **多 Muse 网页群聊**：多个 Muse 机器人同群协作，支持 `@` 点名、顺序接力、并行、多轮与主持人汇总，并双向同步到 IM 群聊或个人
- 📡 **11 个 IM 平台**：接入 QQ OneBot v11、官方 QQ Bot、Telegram、飞书 / Lark、钉钉、Discord、企业微信、Slack、Matrix、WhatsApp 与 LINE，支持会话隔离与 `/push` 主动推送
- 🔌 **OpenAI / Anthropic 兼容 API**：支持 Chat Completions、Responses、Messages 与文件会话接口，可接入 Claude Code、Codex CLI 与 Cherry Studio（详见 [API 文档](./docs/API.md)）
- 💻 **ACP v1 IDE 桥接**：支持 Zed、Codeg 本机直连或远程 Docker 桥接
- 🎙️ **多模态与语音**：双向收发图片和文件，支持 OpenAI 兼容 STT 语音转写与 Edge、Cartesia、OpenAI、ElevenLabs、自定义模板 TTS
- 🎨 **现代化控制台**：内置 6 套 Radix UI Colors 亮/暗双模式主题，支持历史搜索、对话归档、中途插话、按账号 YOLO 自动审批与脱敏日志导出
- 🚀 **本分支更新保护**：仅允许从 `learningman852/MuseConnect` 触发在线安装；其他仓库仅检查版本。原项目见 [znc15/MuseConnect](https://github.com/znc15/MuseConnect)。
- 🛡️ **出站代理管控**：按服务独立配置代理，开启 `PROXY_ONLY` 后缺失代理直接拦截

<a id="deploy"></a>
## 🛠️ 部署

### 本分支部署（Docker Compose / NAS）

已有 NAS 实例请先读 [NAS 升级与回滚](./NAS-UPGRADE.md)。不要在原目录重跑安装脚本或直接覆盖源码。网页“脱敏偏好”只导出命令同步与表情反馈开关，不能用于迁移。旧版脱敏包请按含密钥处理。

在当前源码目录中操作。升级前备份 `.env` 和完整 `data/`，已有配置不要覆盖。本分支尚未发布对应镜像或 Release 时，请使用下方源码构建，不要拉取上游镜像。

```bash
cp -n .env.example .env
# 编辑 .env，填写 ADMIN_USERNAME 和独立的 ADMIN_PASSWORD（12–256 个字符）
chmod 600 .env
docker compose up -d --build
```

打开 `/cookie`，使用控制台账号密码登录。进入「Muse 工作台 → 账号管理」，可登录 Muse、查看额度、分配账号，再通过同一张账号卡片绑定 Telegram Bot 或选择代理节点。Telegram 渠道开关与白名单在「系统设置」；未绑定节点的账号沿用「更多工具 → 网络代理」全局设置。独立节点需按 [PROXY.md](./PROXY.md) 配置订阅和 sing-box。

若 NAS 使用源码目录挂载覆盖镜像，请同时更新后端源码和 `web/` 构建产物，移除旧的 HTML 注入。修改 `.env` 后用 `docker compose up -d --force-recreate` 重建容器，单纯重启不会重新加载 Compose 环境变量。

### Telegram 私聊、通知和群聊

1. 在「账号管理」给账号加备注、绑定 Bot。到「系统设置」启用 Telegram 并填管理员数字 ID，随后私聊 Bot 发送 `/start`。网页登录密码与 Telegram Bot 凭据是两回事。
2. 在「Telegram 与通知」选管理 Bot 和管理员，保存后点「测试私聊」或在私聊发 `/menu`、`/start` 打开按钮菜单。可查看账号、刷新额度、智能提问、查看群聊、设置巡检通知和额度下限。管理指令默认关闭，只在这个管理员与该 Bot 的私聊生效，权限还受各账号的 Bot 管理员配置限制。文字指令 `/accounts`、`/quota` 等仍可用。
3. 可选：展开「独立提问账号池」，勾选账号或按分组选择，设置剩余额度下限后保存。`/best` 显示推荐账号，`/ask 问题` 用其中剩余额度最高的在线账号新建独立会话，只发送本次文字。不会带入历史或失败后自动换号重发。普通聊天仍走原绑定。清空账号池即关闭这两条指令。
4. 要接收异常通知，在「账号管理 → 账号巡检」选「仅告警」，再开启管理私聊里的通知。离线、登录失效和恢复会通知指定管理员。要接收 **Muse 主动消息**，切换到对应账号，在「Telegram 与通知」开启自动转发并选择 Telegram、核对接收对象。管理员可用 `/push here` 订阅当前聊天。`/push test` 会发给该账号配置的推送目标，不是私聊连通性测试。
5. 在「群聊」添加 Muse 成员，再到「输出绑定」选择收发 Bot、群 ID 和可选话题 ID。把 Bot 加入群、将群 ID 加入白名单，按需打开「双向回流」。建议先用 @Bot 测试。详见 [MULTIBOT.md](./MULTIBOT.md)。

### 多账号运维

- 「总览」对比所有账号的登录、周额度、Bot 和节点状态。可筛选需关注的账号（含剩余额度低于 20%）；已保存但未打开的账号不算掉线。
- 「账号管理」支持分组、批量验证或刷新额度，未勾选时按当前筛选范围操作，每批最多 50 个。移至空分组即取消分组。分配节点必须勾选并确认预览，失败会尝试回滚。
- 「订阅与测速」导入可信的公网 HTTPS Clash 直链；也可继续使用本地文件。先测速，再在账号卡片设置手动节点或自动候选池。详见 [PROXY.md](./PROXY.md)。
- 「账号巡检」默认关闭。MUSE_RECOVERY_OWNER=external 时内置巡检只允许告警。停用外部换线后设置 MUSE_RECOVERY_OWNER=internal，重建容器后再选择自动恢复。内置巡检无法在 NAS 或服务停机时发出通知。

### 旧部署更新前检查

多账号管理、Telegram 按钮菜单和 NAS 升级的改动见 [2026-12-31（d962d15）更新记录](./CHANGES-LOCAL.md#2026-12-31d962d15更新记录)。

旧环境变量和控制台保存的更新仓库不会被静默改写。检查「关于」实际来源；需要在线安装时将「系统设置」的更新仓库改为 `learningman852/MuseConnect`。清理旧 `.env` 的 `MUSE_CONNECT_IMAGE` 上游覆盖，核对 Watchtower 或自定义 Webhook 实际拉取的镜像；应用无法控制外部脚本。Git 自更新只取本仓库指定发布标签，遇到未提交文件、分叉或游离 HEAD 会停止。

### 控制台账号与恢复

- 本机直接运行且未配置 `ADMIN_PASSWORD` 时，在服务器本机打开 `http://127.0.0.1:8080` 首次创建管理员。反向代理、局域网或 Docker 访问不能在线抢注，请预设环境变量。账号默认名 `admin`，没有默认密码。
- 本机创建的账号和加盐密码摘要保存在 `data/console-admin.json`。设置 `ADMIN_PASSWORD` 时优先使用环境变量；忘记密码可设置新的账号密码并重启服务。清空环境密码会恢复文件中的账号，并非永久改写该文件。
- 会话有效期 12 小时，退出或服务重启后须重新登录。反向代理应保留 Host、正确转发协议，远程使用 HTTPS。控制台账号与 Muse 网站账号相互独立。
- `ADMIN_TOKEN` 不再用于网页登录。已有脚本、ACP 和兼容 API 可继续使用原令牌；不需要时可留空。请勿把它当作登录密码复用。

> Linux 手动部署如遇数据卷权限问题，先执行 `sudo install -d -o 10001 -g 10001 -m 0700 data`。本地源码构建可选 `docker compose build --build-arg INSTALL_FFMPEG=true`。

### 本机运行

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)、[Node.js 22+](https://nodejs.org/) 和 Chrome 或 Edge，在项目根目录执行（Windows 也可直接双击 [start-browser.cmd](./start-browser.cmd)）：

```bash
(cd web && npm ci && npm run build)
uv run --locked muse-connect run --host 127.0.0.1
```

<a id="build"></a>
## ⚙️ 构建

使用离线模拟模式启动本地开发环境：

```bash
(cd web && npm ci && npm run build)
uv run --locked muse-connect run --mock --host 127.0.0.1 --port 8080
```

## 🧪 技术栈

- [Python 3.11+](https://www.python.org/) + [FastAPI](https://fastapi.tiangolo.com/) + [muse-cli](https://github.com/nikships/muse-cli) + SQLite
- [React 19](https://react.dev/) + [Vite](https://vite.dev/) + [Tailwind CSS](https://tailwindcss.com/) + [Radix UI](https://www.radix-ui.com/)

## 💬 社区与致谢

- 交流讨论：[QQ 群](https://qm.qq.com/q/DEZWZwhsZM)
- 致谢：[nikships/muse-cli](https://github.com/nikships/muse-cli)、[ana52070/museai-acp](https://github.com/ana52070/museai-acp)、[beUI](https://beui.dev/)、[shadcn/ui](https://ui.shadcn.com/)、[Radix Colors](https://www.radix-ui.com/colors)、[Linux DO](https://linux.do)（第三方许可见 [THIRD_PARTY.md](./web/THIRD_PARTY.md)）

> [!NOTE]
> MuseConnect 通过非官方协议连接 `muse.ai`，仅限个人自托管使用。远程访问请使用强密码与 HTTPS/WSS，并妥善保管接口密钥。

## 📜 许可证

[MIT License](./LICENSE)
