import { useState } from "react";
import { Dialog } from "radix-ui";
import { Button } from "@/components/motion/button/base";
import { errorText, type ConsoleApi } from "@/lib/api";
import type { AccountConnections } from "@/lib/contracts";

const sources = { console: "控制台订阅", file: "本地文件", env: "环境变量", extra: "额外节点文件", none: "未配置" };

export function PoolTools({ api, data, disabled, refresh }: {
  api: ConsoleApi; data: AccountConnections; disabled: boolean; refresh: () => Promise<unknown>;
}) {
  const [open, setOpen] = useState(false);
  const [url, setUrl] = useState("");
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState("");
  async function run(node?: string, reset = false) {
    if (reset && !window.confirm("移除控制台订阅，恢复服务端配置？")) return;
    setBusy(node || "保存");
    setMessage("");
    try {
      if (node) {
        const result = await api.testNode(node);
        setMessage(`${node} · ${result.ok ? `${result.latency_ms} ms` : result.detail}`);
      } else {
        const result = await api.setSubscription(reset ? null : url.trim());
        setUrl("");
        setMessage(result.load_error || "订阅来源已更新");
      }
      await refresh();
    } catch (failure) {
      setMessage(errorText(failure));
    } finally {
      setBusy("");
    }
  }
  const search = query.trim().toLowerCase();
  const matches = data.nodes.filter((node) => `${node.name} ${node.region}`.toLowerCase().includes(search));
  return <Dialog.Root open={open} onOpenChange={(next) => {
    if (!busy) { setOpen(next); setUrl(""); setQuery(""); setMessage(""); }
  }}>
    <Dialog.Trigger asChild><Button variant="outline" size="sm" disabled={disabled}>订阅与测速</Button></Dialog.Trigger>
    <Dialog.Portal><Dialog.Overlay className="proxy-dialog-overlay" />
      <Dialog.Content className="panel proxy-dialog account-dialog"><div className="account-form">
        <Dialog.Title>订阅与测速</Dialog.Title>
        <Dialog.Description>{sources[data.source]}{data.loaded_at && ` · ${new Date(data.loaded_at * 1000).toLocaleString("zh-CN")}`}<br />
          仅导入可信的公网 HTTPS Clash 直链。地址加密保存，不回显。更新会重启已绑定的代理，测速不会切换节点。</Dialog.Description>
        <label className="profile-label">新订阅地址<input type="password" autoComplete="new-password" placeholder="https://…" value={url} disabled={!!busy}
          onChange={(event) => setUrl(event.target.value)} /></label>
        <div className="batch-controls">
          <Button disabled={!!busy || !url.trim()} onClick={() => void run()}>导入并应用</Button>
          {data.source === "console" && <Button variant="outline" disabled={!!busy} onClick={() => void run(undefined, true)}>恢复服务端配置</Button>}
        </div>
        <label className="profile-label">节点 · {matches.length} 个<input type="search" placeholder="搜索名称或地区" value={query} onChange={(event) => setQuery(event.target.value)} /></label>
        <div className="pool-list probe-list">{matches.map((node) => {
          const result = data.quality.find((item) => item.node === node.name);
          return <div key={node.name}><span>{node.name}<small>{!node.usable ? node.reason : result
            ? `${result.consecutive_fail ? "连接失败" : `${Math.round(result.latency_ms)} ms`} · 评分 ${result.score}` : "未测速"}</small></span>
            <Button size="sm" variant="outline" disabled={!!busy || !node.usable} onClick={() => void run(node.name)}>测速</Button></div>;
        })}</div>
        <p role="status">{busy ? `${busy} · 处理中…` : message}</p>
        <Dialog.Close asChild><Button variant="outline" disabled={!!busy}>关闭</Button></Dialog.Close>
      </div></Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}
