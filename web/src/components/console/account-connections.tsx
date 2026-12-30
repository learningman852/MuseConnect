import { useCallback, useEffect, useState, type FormEvent } from "react";
import { Activity, ChevronRight, Network, RefreshCw, Send } from "lucide-react";
import { Dialog } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { useResource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import type { AccountPool, MuseAccount } from "@/lib/contracts";
import { accountName } from "./accounts";
import { Trouble, type Notify } from "./primitives";
import { ConsoleSelect } from "./select";
import { PoolTools } from "./pool-tools";

type Editor = { id: string; kind: "bot" | "node" };

function nodeDetail(pool?: AccountPool) {
  if (!pool?.current) return "沿用全局网络设置";
  const { status, mode, manual_lock_until: until } = pool;
  const lock = until && until * 1000 > Date.now()
    ? `锁定至 ${new Date(until * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}` : "";
  const health = status.reason || (!status.singbox_running ? "服务未运行"
    : status.health_ok === false ? status.health_detail || "连接异常"
    : status.health_ok ? (status.latency_ms == null ? "正常" : `${status.latency_ms} ms`) : "未检测");
  return [status.region, mode === "auto" ? "自动" : "手动", lock, health].filter(Boolean).join(" · ");
}

export function useConnections(api: ConsoleApi, rows: MuseAccount[], notify: Notify, onUpdated: () => void) {
  const ids = rows.map((row) => row.id).sort().join(",");
  const read = useCallback((signal: AbortSignal) => api.connections(signal), [api, ids]);
  const { data, refresh, loading, error } = useResource(read, !!ids);
  const [editor, setEditor] = useState<Editor>();
  const [assignment, setAssignment] = useState<MuseAccount[]>();
  const [action, setAction] = useState("");
  useEffect(() => {
    const timer = window.setInterval(() => { if (!document.hidden) void refresh(); }, 30000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  async function run(kind: "check" | "refresh" | "inspect" | "off" | "alert" | "recover") {
    if (kind === "recover" && !window.confirm("单个自动模式账号持续离线 5 分钟后尝试重连，失败时切换候选节点，可能短暂影响其他账号。请先关闭外部自动换线脚本。确认启用？")) return;
    setAction(kind);
    try {
      if (kind === "check") {
        const result = await api.checkNodes();
        notify(result.ok ? { status: "success", title: "已绑定节点均可连接" }
          : { status: "error", title: "部分节点异常，请检查账号下的连接状态" });
      } else if (kind === "refresh") {
        const result = await api.refreshNodes();
        if (!result.load_error) notify({ status: "success", title: "节点订阅已刷新" });
      } else if (kind === "inspect") {
        await api.checkWatchdog();
      } else {
        await api.configureWatchdog(kind !== "off", kind === "recover");
        notify({ status: "success", title: "巡检设置已保存" });
      }
    } catch (failure) {
      notify({ status: "error", title: errorText(failure) });
    } finally {
      await refresh();
      setAction("");
    }
  }

  const selected = rows.find((row) => row.id === editor?.id);
  const nodes = data?.nodes.filter((node) => node.usable) ?? [];
  return {
    batchButton(targets: MuseAccount[], busy: boolean) {
      return <Button variant="outline" size="sm" disabled={busy || !!action || !targets.length || !nodes.length || targets.length > 50}
        onClick={() => setAssignment(targets)}>分配节点</Button>;
    },
    toolbar: <>
      <div className="connection-tools">
        <strong>账号连接</strong>
        <span>{loading && !data ? "正在读取…" : `${data?.bots.filter((bot) => bot.connected).length ?? 0} 个 Bot 在线 · ${nodes.length} 个可用节点`}</span>
        {data && <PoolTools api={api} data={data} refresh={refresh} disabled={!!action} />}
        <Button variant="outline" size="sm" disabled={!!action || !data?.pools.some((pool) => pool.current)} onClick={() => void run("check")}>
          <Activity size={15} />{action === "check" ? "检测中…" : "检测节点"}
        </Button>
        <Button variant="outline" size="sm" disabled={!!action} onClick={() => void run("refresh")}>
          <RefreshCw size={15} className={action === "refresh" ? "motion-safe:animate-spin" : ""} />刷新订阅
        </Button>
      </div>
      {data?.watchdog && <details className="monitor-settings">
        <summary>账号巡检 · {!data.watchdog.enabled ? "已关闭" : data.watchdog.recover ? "自动恢复" : "仅告警"}
          {data.watchdog.messages.length > 0 && ` · ${data.watchdog.messages.length} 条提示`}</summary>
        <p>每分钟检查已打开账号，告警写入日志。可在「Telegram 与通知」开启管理私聊提醒。仅单个自动账号连续离线 5 分钟才尝试恢复，间隔至少 10 分钟，每小时最多两次。</p>
        <div className="batch-controls">
          <ConsoleSelect label="巡检策略" placeholder="请选择" disabled={!!action}
            value={!data.watchdog.enabled ? "off" : data.watchdog.recover ? "recover" : "alert"}
            options={data.watchdog.external ? [["off", "关闭"], ["alert", "仅告警"]] : [["off", "关闭"], ["alert", "仅告警"], ["recover", "告警并自动恢复"]]}
            onChange={(next) => void run(next as "off" | "alert" | "recover")} />
          <Button variant="outline" size="sm" disabled={!!action} onClick={() => void run("inspect")}>检查状态（不换节点）</Button>
        </div>
        {data.watchdog.external && <p>内置自动换线已锁定。停用外部换线脚本后，设置 MUSE_RECOVERY_OWNER=internal 并重建容器才能启用。</p>}
        {data.watchdog.checked_at && <p>上次检查：{new Date(data.watchdog.checked_at * 1000).toLocaleString("zh-CN")}{!data.watchdog.messages.length && " · 未发现离线或过期"}</p>}
        {data.watchdog.messages.map((message, index) => <p key={index}>{message}</p>)}
      </details>}
      {!!error && <Trouble retry={() => void refresh()}>无法更新连接状态，请重试。</Trouble>}
      {data?.load_error && <p className="field-error" role="alert">{data.load_error}</p>}
    </>,
    row(id: string) {
      if (!data) return null;
      const bot = data.bots.find((item) => item.account_id === id);
      const pool = data.pools.find((item) => item.account_id === id);
      const botName = bot?.bot_username ? `@${bot.bot_username}` : bot?.configured ? "已绑定" : "未绑定";
      const botState = !data.telegram_enabled ? "渠道未开启" : bot?.connected ? "在线" : bot?.configured ? "离线" : "点击绑定";
      return <div className="account-connections">
        <button type="button" disabled={!!action} onClick={() => setEditor({ id, kind: "bot" })}>
          <Send size={17} /><span><small>Telegram Bot · {botState}</small><strong>{botName}</strong></span><ChevronRight size={16} />
        </button>
        <button type="button" disabled={!!action} onClick={() => setEditor({ id, kind: "node" })}>
          <Network size={17} /><span><small>代理节点 · {nodeDetail(pool)}</small><strong>{pool?.current || "全局代理"}</strong></span><ChevronRight size={16} />
        </button>
      </div>;
    },
    dialog: assignment ? <AssignmentDialog rows={assignment} nodes={nodes} api={api} close={() => setAssignment(undefined)}
      saved={() => {
        notify({ status: "success", title: `已为 ${assignment.length} 个账号分配节点` });
        setAssignment(undefined);
        onUpdated();
        void refresh();
      }} /> : editor && selected && <ConnectionDialog editor={editor} name={accountName(selected)} api={api}
      nodes={nodes} config={data?.pools.find((pool) => pool.account_id === editor.id)} enabled={!!data?.telegram_enabled} close={() => setEditor(undefined)}
      saved={async (title) => {
        notify({ status: "success", title });
        setEditor(undefined);
        onUpdated();
        await refresh();
      }} />,
  };
}

function AssignmentDialog({ rows, nodes, api, close, saved }: {
  rows: MuseAccount[]; nodes: { name: string }[]; api: ConsoleApi; close: () => void; saved: () => void;
}) {
  const [bindings, setBindings] = useState<Record<string, string>>(() => Object.fromEntries(
    rows.map((row, index) => [row.id, nodes[index % nodes.length].name])));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function apply() {
    setBusy(true);
    try {
      await api.bindNodes(bindings);
      saved();
    } catch (failure) {
      setError(errorText(failure));
      setBusy(false);
    }
  }
  return <Dialog.Root open onOpenChange={(open) => { if (!open && !busy) close(); }}>
    <Dialog.Portal><Dialog.Overlay className="proxy-dialog-overlay" />
      <Dialog.Content className="panel proxy-dialog account-dialog">
        <Dialog.Title>分配节点 · {rows.length} 个账号</Dialog.Title>
        <Dialog.Description>已按节点顺序轮流预选，可逐个调整。确认后覆盖所选账号的绑定，切为手动模式并重启一次代理服务。</Dialog.Description>
        <div className="pool-list">{rows.map((row) => <div key={row.id}>
          <strong>{accountName(row)}</strong>
          <ConsoleSelect label={`${accountName(row)} 的节点`} placeholder="请选择" value={bindings[row.id]} disabled={busy}
            options={nodes.map((node) => [node.name, node.name] as const)}
            onChange={(name) => setBindings((current) => ({ ...current, [row.id]: name }))} />
        </div>)}</div>
        {new Set(Object.values(bindings)).size < rows.length && <p>注意：部分账号将共用节点。</p>}
        {error && <p role="alert" className="field-error">{error}</p>}
        <div className="proxy-dialog-actions">
          <Button variant="outline" disabled={busy} onClick={close}>取消</Button>
          <Button disabled={busy} onClick={() => void apply()}>{busy ? "应用中…" : "确认分配"}</Button>
        </div>
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}

function ConnectionDialog({ editor, name, api, nodes, config, enabled, close, saved }: {
  config?: AccountPool;
  editor: Editor; name: string; api: ConsoleApi; nodes: { name: string; region: string }[];
  enabled: boolean; close: () => void; saved: (title: string) => Promise<void>;
}) {
  const bot = editor.kind === "bot";
  const [value, setValue] = useState(!bot && config?.mode === "auto" ? "auto" : "");
  const [pool, setPool] = useState(config?.pool ?? []);
  const [sticky, setSticky] = useState(config?.sticky ?? true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const change = (next: string) => { setValue(next); setError(""); };
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy || !value.trim()) return;
    setBusy(true);
    setError("");
    try {
      if (bot) {
        const result = await api.bindBot(editor.id, value.trim());
        await saved(`${name} 已绑定 @${result.bot_username}`);
      } else {
        const result = value === "global" ? await api.useGlobalNetwork(editor.id)
          : await api.setNode(editor.id, value === "auto" ? null : value.slice(5), { pool, sticky });
        await saved(`${name} 已切换到${result.mode === "auto" ? "自动模式" : result.current || "全局网络"}`);
      }
    } catch (failure) {
      setError(errorText(failure));
      setBusy(false);
    }
  }
  return <Dialog.Root open onOpenChange={(open) => { if (!open && !busy) close(); }}>
    <Dialog.Portal>
      <Dialog.Overlay className="proxy-dialog-overlay" />
      <Dialog.Content className="panel proxy-dialog account-dialog">
        <form className="account-form" onSubmit={submit}>
          <Dialog.Title>{name} · {bot ? "绑定 Telegram Bot" : "更换代理节点"}</Dialog.Title>
          <Dialog.Description>{bot
            ? `填写 BotFather 提供的密钥。验证成功后替换该账号的绑定，不显示原密钥。${enabled ? "" : "当前渠道未开启，需在系统设置中启用 Telegram。"}`
            : "手动选择后锁定 6 小时。切回自动模式会解除锁定，由系统选择节点。保存会重启代理服务，其他账号可能短暂断线。"}</Dialog.Description>
          {bot ? <label className="profile-label">Bot Token
            <input type="password" autoComplete="new-password" required readOnly={busy} value={value} onChange={(event) => change(event.target.value)} />
          </label> : nodes.length || config?.current ? <ConsoleSelect label="选择节点或模式" placeholder="请选择" value={value} disabled={busy} onChange={change}
            options={[["global", "恢复全局网络（解除独立绑定）"], ["auto", "自动选择"], ...nodes.map((node) => [`node:${node.name}`, [node.name, node.region].filter(Boolean).join(" · ")] as const)]} />
            : <p>暂无可用节点。请先在「订阅与测速」中配置订阅。</p>}
          {!bot && value === "global" && <p>将覆盖环境变量中的账号绑定。如果没有全局代理，可能改为直连。</p>}
          {!bot && value === "auto" && <fieldset className="pool-editor" disabled={busy}>
            <label><input type="checkbox" checked={sticky} onChange={(event) => setSticky(event.target.checked)} /> 优先保留当前健康节点</label>
            <p>候选节点 · {pool.length ? `仅使用勾选的 ${pool.length} 个` : "不勾选则使用全部可用节点"}。按测速评分选择，自动恢复需另行开启巡检。</p>
            <div className="pool-list">{Array.from(new Set([...nodes.map((node) => node.name), ...pool])).map((name) =>
              <label key={name}><input type="checkbox" checked={pool.includes(name)} onChange={(event) => setPool(event.target.checked
                ? [...pool, name] : pool.filter((item) => item !== name))} /> {name}{!nodes.some((node) => node.name === name) && "（已失效，请取消）"}</label>)}</div>
          </fieldset>}
          {error && <p role="alert" className="field-error">{error}</p>}
          <div className="proxy-dialog-actions">
            <Button type="button" variant="outline" disabled={busy} onClick={close}>取消</Button>
            <Button type="submit" disabled={busy || !value.trim()}>{busy ? "保存中…" : bot ? "验证并绑定" : "保存并应用"}</Button>
          </div>
        </form>
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}
