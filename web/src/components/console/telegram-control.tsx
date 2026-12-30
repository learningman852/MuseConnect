import { useState } from "react";
import { Bot, RefreshCw, Send } from "lucide-react";
import { Button } from "@/components/motion/button/base";
import { useResource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import type { TelegramControl } from "@/lib/contracts";
import { accountName, type Accounts } from "./accounts";
import { Busy, Trouble, type Notify } from "./primitives";
import { ConsoleSelect } from "./select";

type Config = TelegramControl["config"];
const disabledConfig: Config = { bot: "", admin: "", pool: [], minimum: 10, alerts: false };

export function TelegramPanel({ api, accounts, notify }: { api: ConsoleApi; accounts: Accounts; notify: Notify }) {
  const { data, error, loading, update, refresh } = useResource(api.getTelegramControl);
  const [draft, setDraft] = useState<Config>();
  const [working, setWorking] = useState(false);
  if (error) return <Trouble retry={() => void refresh()}>{errorText(error)}</Trouble>;
  if (!data) return <Busy>正在读取管理 Bot</Busy>;
  const config = draft ?? data.config;
  const rows = accounts.data ?? [];
  const options = data.bindings.flatMap(({ account_id, bot_username }) => {
    const account = rows.find((item) => item.id === account_id);
    return account ? [[account_id, accountName(account) + (bot_username ? ` · @${bot_username}` : "")] as const] : [];
  });
  const groups = [...new Set(rows.map((row) => row.group).filter(Boolean))];
  const admins = data.bots[config.bot] ?? [];
  const busy = working || loading;
  const dirty = JSON.stringify(data.config) !== JSON.stringify(config);
  const status = !data.config.bot ? "未开启" : data.connected ? "已连接" : "请检查连接与权限";
  const change = (patch: Partial<Config>) => setDraft({ ...config, ...patch });

  async function submit(next?: Config) {
    setWorking(true);
    try {
      if (next) {
        const result = await api.saveTelegramControl(next);
        update(() => result);
        setDraft(undefined);
      } else {
        await api.testTelegramControl();
      }
      notify({ title: !next ? "已发送测试私聊" : next.bot ? "已保存管理设置" : "已停用管理私聊", status: "success" });
    } catch (failure) {
      notify({ title: errorText(failure), status: "error" });
    } finally {
      setWorking(false);
    }
  }

  return <section className="panel push-panel tg-control" aria-labelledby="tg-control-title">
    <div className="section-heading"><Bot size={19} /><h2 id="tg-control-title">管理私聊 · {status}</h2>
      <Button size="sm" variant="outline" disabled={busy} aria-label="刷新管理 Bot 状态" onClick={() => void refresh()}><RefreshCw size={14} /></Button>
    </div>
    <p>选择一个 Bot 和一位管理员，保存后在 Telegram 私聊发送 /menu 或 /start，点按钮查看额度、接收提醒或参与群聊。管理菜单不会在群内打开。</p>
    {options.length === 0 && <p>请先在「账号管理」为 Muse 账号绑定 Telegram Bot。</p>}
    <form className="push-form" onSubmit={(event) => { event.preventDefault(); void submit(config); }}>
      <div className="push-policy-grid">
        <div className="push-policy-column">
          <ConsoleSelect label="管理 Bot" placeholder="选择绑定的 Bot" value={config.bot} options={options}
            disabled={busy || !options.length} onChange={(bot) => change({ bot, admin: "" })} />
          <ConsoleSelect label="管理员 Telegram ID" placeholder="选择私聊接收人" value={config.admin}
            options={admins.map((id) => [id, id] as const)} disabled={busy || !admins.length} onChange={(admin) => change({ admin })} />
          {config.bot && !admins.length && <p>请在「系统设置」添加 Telegram 管理员，并检查该 Bot 的权限。</p>}
          <label><input type="checkbox" checked={config.alerts} disabled={busy} onChange={(event) => change({ alerts: event.target.checked })} />接收离线、登录失效和恢复通知</label>
          {config.alerts && !data.watchdog && <p role="status">巡检尚未运行。请在「账号管理 → 账号巡检」选择「仅告警」或自动恢复。</p>}
        </div>
        <div className="push-policy-column">
          <details open={!!data.config.pool.length}>
            <summary>独立提问账号池 · 已选 {config.pool.length} 个</summary>
            <p>/best 推荐剩余额度最高的在线账号。/ask 问题 在该账号新建会话，不带入聊天记录。留空关闭，不影响普通消息。</p>
            <label>周额度剩余下限 <input type="number" min="1" max="100" required value={config.minimum || ""} disabled={busy}
              onChange={(event) => change({ minimum: Number(event.target.value) })} /> %</label>
            <div className="batch-controls">
              {groups.map((group) => <Button key={group} type="button" size="sm" variant="outline" disabled={busy}
                onClick={() => change({ pool: rows.filter((row) => row.group === group).map((row) => row.id) })}>仅选 {group}</Button>)}
              <Button type="button" size="sm" variant="outline" disabled={busy || !config.pool.length} onClick={() => change({ pool: [] })}>清空</Button>
            </div>
            <div className="tg-pool">{rows.map((row) => <label key={row.id}>
              <input type="checkbox" disabled={busy} checked={config.pool.includes(row.id)} onChange={(event) => change({
                pool: event.target.checked ? [...config.pool, row.id] : config.pool.filter((id) => id !== row.id),
              })} />{accountName(row)}{row.group && ` · ${row.group}`}</label>)}</div>
            {config.pool.some((key) => !rows.some((row) => row.id === key)) && <p>账号池中有已移除的账号，请清空后重新选择。</p>}
          </details>
        </div>
      </div>
      <div className="push-form-actions">
        {data.config.bot && <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void submit(disabledConfig)}>停用管理私聊</Button>}
        <Button type="button" size="sm" variant="outline" disabled={busy || dirty || !data.connected} onClick={() => void submit()}><Send size={14} />测试私聊</Button>
        <Button type="submit" size="sm" disabled={busy || !dirty || !admins.includes(config.admin) || !config.minimum}>保存管理设置</Button>
      </div>
    </form>
  </section>;
}
