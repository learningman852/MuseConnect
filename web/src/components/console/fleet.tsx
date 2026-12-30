import { useEffect, useState } from "react";
import { ArrowUpRight, Bot, CircleAlert, Network, UsersRound } from "lucide-react";
import { Button } from "@/components/motion/button/base";
import type { Resource } from "@/hooks/use-resource";
import type { ConsoleApi } from "@/lib/api";
import type { AccountConnections, MuseAccount } from "@/lib/contracts";
import { accountName, quotaStale, remaining, type Accounts } from "./accounts";
import { Badge, Trouble } from "./primitives";

function state(row: MuseAccount) {
  if (!row.cookie_present) return "未登录";
  if (row.expired) return "登录失效";
  if (row.connected === null) return "已保存";
  return row.connected && row.authenticated ? "在线" : "离线";
}

export function Fleet({ api, connections, accounts, manage }: {
  api: ConsoleApi; connections: Resource<AccountConnections>; accounts: Accounts; manage: () => void;
}) {
  const { data, error, refresh } = connections;
  const [issuesOnly, setIssuesOnly] = useState(false);
  useEffect(() => {
    const timer = window.setInterval(() => { if (!document.hidden) void refresh(); }, 30000);
    return () => window.clearInterval(timer);
  }, [refresh]);
  const rows = (accounts.data ?? []).map((row) => {
    const bot = data?.bots.find((item) => item.account_id === row.id);
    const pool = data?.pools.find((item) => item.account_id === row.id);
    const low = !!row.quota && row.quota.remaining_percent < 20;
    const badNode = !!pool?.current && (!pool.status.singbox_running || !!pool.status.reason || pool.status.health_ok === false);
    const badBot = !!data?.telegram_enabled && !!bot?.configured && !bot.connected;
    const status = state(row);
    const issue = low || badNode || badBot || !!row.quota_error || !["在线", "已保存"].includes(status);
    return { row, status, bot, pool, low, badBot, badNode, issue };
  });
  const issues = rows.filter((entry) => entry.issue).length;
  const metrics = [
    { icon: UsersRound, label: "Muse 在线", value: `${rows.filter((entry) => entry.status === "在线").length} / ${rows.length}` },
    { icon: Bot, label: "Bot 在线", value: data ? `${data.bots.filter((bot) => bot.connected).length} / ${data.bots.filter((bot) => bot.configured).length}` : "—" },
    { icon: Network, label: "独立代理", value: data ? `${rows.filter((entry) => entry.pool?.current).length} 个账号` : "—" },
    { icon: CircleAlert, label: "需关注", value: `${issues} 个账号` },
  ];
  if (accounts.error && !accounts.data) return <Trouble retry={() => void accounts.refresh()}>无法读取账号列表。</Trouble>;
  if (!rows.length) return null;
  return <section className="panel fleet" aria-label="多账号总览">
    <div className="fleet-metrics">{metrics.map(({ icon: Icon, label, value }) => <div key={label}>
      <span><Icon size={16} />{label}</span><strong>{value}</strong>
    </div>)}</div>
    <div className="fleet-title"><h2>账号概览</h2>
      <label><input type="checkbox" checked={issuesOnly} onChange={(event) => setIssuesOnly(event.target.checked)} />只看需关注</label>
      <Button variant="outline" size="sm" onClick={manage}>账号管理<ArrowUpRight size={15} /></Button>
    </div>
    {!!(error || accounts.error) && <Trouble retry={() => { void refresh(); void accounts.refresh(); }}>部分状态未能更新。</Trouble>}
    <div className="fleet-table"><table><thead><tr><th>账号</th><th>状态</th><th>本周剩余</th><th>Telegram Bot</th><th>代理节点</th></tr></thead>
      <tbody>{rows.filter((entry) => !issuesOnly || entry.issue).map(({ row, status, bot, pool, low, badNode, badBot }) =>
        <tr key={row.id}>
          <th scope="row">{accountName(row)}{row.group && <small>{row.group}</small>}{row.id === api.accountId && <small>当前</small>}</th>
          <td><Badge tone={status === "在线" ? "success" : status === "已保存" ? "neutral" : "warning"}>{status}</Badge></td>
          <td data-warn={low || !!row.quota_error}>{remaining(row)}{row.quota_error ? " · 同步失败" : row.quota && quotaStale(row) ? " · 上次" : ""}
            {row.quota && <div className="fleet-meter"><span style={{ width: `${row.quota.remaining_percent}%` }} /></div>}</td>
          <td data-warn={badBot}>{!bot ? "—" : !bot.configured ? "未绑定" : <>{bot.bot_username && `@${bot.bot_username} · `}{!data?.telegram_enabled ? "未开启" : bot.connected ? "在线" : "离线"}</>}</td>
          <td data-warn={badNode}>{!data ? "—" : !pool?.current ? "全局设置" : <>{pool.current}<small>{badNode ? "异常" : pool.status.latency_ms != null ? `${pool.status.latency_ms} ms` : "未检测"}</small></>}</td>
        </tr>)}</tbody>
    </table></div>
    {issuesOnly && !issues && <p>暂无需要关注的账号。</p>}
  </section>;
}
