/* MuseConnect per-account TG bot + proxy node management (local addition).
   Injected into the compiled console: adds two items to the left nav
   "系统" group — 「TG Bot」and「代理节点」— styled exactly like the
   built-in items (cloned <a>), and swaps the workspace content area
   when clicked. No floating buttons.
   - TG Bot: per-account bot username/status + token input; token goes
     only to PUT /api/accounts/{id}/telegram-bot, never stored/echoed.
   - 代理节点: per-account current node/mode/status + usable-node
     dropdown; saving PUTs {node, manual:true} to /api/proxy/pool/{id}
     (manual lock respected by watchdog, rollback on failure).
     Only node names/regions shown, never credentials. */
(() => {
  const TOKEN_KEY = "muse_connect_admin_token";
  const headers = () => {
    const h = { "Content-Type": "application/json" };
    try {
      const t = localStorage.getItem(TOKEN_KEY);
      if (t) h.Authorization = "Bearer " + t;
    } catch {}
    return h;
  };
  const api = async (path, opts = {}) => {
    const res = await fetch(path, { ...opts, headers: { ...headers(), ...(opts.headers || {}) } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || ("HTTP " + res.status));
    return data;
  };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const PAGES = [
    { id: "tg-bot", hash: "#/tg-bot", title: "TG Bot", render: renderBotPage },
    { id: "proxy-nodes", hash: "#/proxy-nodes", title: "代理节点", render: renderProxyPage },
  ];
  let activePage = null;
  let pageEl = null;

  const card = "border:1px solid var(--border,rgba(128,128,128,.35));border-radius:12px;padding:14px;margin-bottom:12px;background:var(--card,transparent)";
  const input = "flex:1;min-width:0;padding:6px 8px;border-radius:8px;border:1px solid rgba(128,128,128,.4);background:transparent;color:inherit";
  const primaryBtn = "padding:6px 14px;border-radius:8px;border:none;background:var(--primary,#229ed9);color:#fff;cursor:pointer";
  const ghostBtn = "padding:6px 10px;border-radius:8px;border:1px solid rgba(128,128,128,.4);background:transparent;color:inherit;cursor:pointer";

  function showPage(page) {
    const main = document.getElementById("workspace");
    const workspace = document.querySelector(".workspace");
    if (!main || !workspace) return;
    activePage = page;
    if (!pageEl) {
      pageEl = document.createElement("main");
      pageEl.className = "workspace-main";
      pageEl.id = "account-manage-page";
      workspace.appendChild(pageEl);
    }
    pageEl.style.display = "";
    main.style.display = "none";
    const crumb = document.querySelector(".breadcrumb-page");
    if (crumb) crumb.textContent = page.title;
    document.title = page.title + " | MuseConnect 控制台";
    document.querySelectorAll(".main-nav a").forEach((a) => {
      if (a.dataset.localPage === page.id) a.setAttribute("aria-current", "page");
      else if (a.hasAttribute("aria-current")) a.removeAttribute("aria-current");
    });
    pageEl.innerHTML = "<div style='padding:20px;max-width:860px;margin:0 auto'>加载中…</div>";
    page.render(pageEl);
  }

  function hidePage() {
    if (!activePage) return;
    activePage = null;
    const main = document.getElementById("workspace");
    if (main) main.style.display = "";
    if (pageEl) pageEl.style.display = "none";
    document.querySelectorAll(".main-nav a[data-local-page]").forEach((a) =>
      a.removeAttribute("aria-current"));
  }

  function injectNav() {
    document.querySelectorAll("nav.main-nav").forEach((nav) => {
      if (nav.querySelector("a[data-local-page]")) return;
      const groups = nav.querySelectorAll(".nav-group");
      // 系统 group = the one containing 网络代理 (/proxy); fall back to last.
      let group = null;
      groups.forEach((g) => { if (g.querySelector('a[href="/proxy"]')) group = g; });
      if (!group) group = groups[groups.length - 1];
      if (!group) return;
      const template = group.querySelector('a[href="/proxy"]') || group.querySelector("a");
      if (!template) return;
      for (const page of PAGES) {
        const a = template.cloneNode(true);
        a.removeAttribute("aria-current");
        a.href = page.hash;
        a.dataset.localPage = page.id;
        const label = a.querySelector("span:not(.nav-count)");
        if (label) label.textContent = page.title;
        a.querySelectorAll(".nav-count").forEach((n) => n.remove());
        a.addEventListener("click", (e) => {
          e.preventDefault();
          history.pushState({ localPage: page.id }, "", page.hash);
          showPage(page);
        });
        group.appendChild(a);
      }
    });
  }

  // Clicking any built-in nav item restores the React workspace.
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest(".main-nav a");
    if (a && !a.dataset.localPage) hidePage();
  }, true);
  window.addEventListener("popstate", () => {
    const page = PAGES.find((p) => p.hash === location.hash);
    if (page) showPage(page); else hidePage();
  });

  const observer = new MutationObserver(() => injectNav());
  observer.observe(document.body, { childList: true, subtree: true });
  injectNav();
  const initial = PAGES.find((p) => p.hash === location.hash);
  if (initial) {
    const tryShow = () => { if (document.getElementById("workspace")) showPage(initial); else setTimeout(tryShow, 300); };
    tryShow();
  }

  // ---- TG Bot page -----------------------------------------------------
  async function renderBotPage(el) {
    el.innerHTML = `<div style="padding:20px;max-width:860px;margin:0 auto">
      <h2 style="margin:0 0 6px">TG Bot（按账号）</h2>
      <div style="opacity:.7;margin-bottom:14px">在 @BotFather 建 bot 后把 token 填到对应账号，保存前会先向 Telegram 验证，失败不保存，token 不回显。</div>
      <div data-body>加载中…</div></div>`;
    const body = el.querySelector("[data-body]");
    let accounts;
    try {
      accounts = (await api("/api/accounts")).accounts || [];
    } catch (e) {
      body.textContent = "读取账号失败：" + e.message + "（请先在控制台登录）";
      return;
    }
    const rows = [];
    for (const a of accounts) {
      let bot = { configured: false, bot_username: null, connected: false };
      try { bot = await api(`/api/accounts/${encodeURIComponent(a.id)}/telegram-bot`); } catch {}
      const name = a.identity || a.label || a.id;
      const sub = a.label && a.label !== name ? " · " + a.label : "";
      const status = bot.configured
        ? `@${esc(bot.bot_username || "?")} ${bot.connected ? "· 已连接" : "· 未连接"}`
        : "未配置 bot";
      rows.push(`<div style="${card}">
        <div><b>${esc(name)}</b>${esc(sub)}</div>
        <div style="opacity:.75;margin:2px 0 8px">${status}</div>
        <div style="display:flex;gap:6px">
          <input type="password" autocomplete="off" placeholder="${bot.configured ? "填新 token 更换" : "填 bot token"}" data-acct="${esc(a.id)}" style="${input}">
          <button data-save="${esc(a.id)}" style="${primaryBtn}">保存</button>
        </div>
        <div data-msg="${esc(a.id)}" style="margin-top:4px"></div>
      </div>`);
    }
    body.innerHTML = rows.join("");
    body.querySelectorAll("[data-save]").forEach((b) => {
      b.onclick = async () => {
        const id = b.getAttribute("data-save");
        const inputEl = body.querySelector(`input[data-acct="${CSS.escape(id)}"]`);
        const msgEl = body.querySelector(`[data-msg="${CSS.escape(id)}"]`);
        const token = inputEl.value.trim();
        if (!token) { msgEl.textContent = "先填 token。"; return; }
        b.disabled = true; msgEl.textContent = "验证中…";
        try {
          const r = await api(`/api/accounts/${encodeURIComponent(id)}/telegram-bot`, {
            method: "PUT", body: JSON.stringify({ bot_token: token }),
          });
          inputEl.value = "";
          msgEl.textContent = `已保存：@${r.bot_username || "?"}，正在连接…`;
          setTimeout(() => { if (activePage && activePage.id === "tg-bot") renderBotPage(el); }, 2500);
        } catch (e) {
          msgEl.textContent = "失败：" + e.message;
        } finally { b.disabled = false; }
      };
    });
  }

  // ---- Proxy node page ---------------------------------------------------
  const lockText = (p) => {
    if (!p || !p.manual_locked) return "";
    const until = new Date(p.manual_lock_until * 1000);
    return ` · 手动锁定至 ${until.toLocaleString("zh-CN", { hour12: false })}（看守不会自动换）`;
  };

  async function renderProxyPage(el) {
    el.innerHTML = `<div style="padding:20px;max-width:860px;margin:0 auto">
      <h2 style="margin:0 0 6px">代理节点（按账号）</h2>
      <div style="opacity:.7;margin-bottom:14px">选节点保存后立即生效；手动选的节点 6 小时内不会被看守自动换走。切回「自动」则解除锁定。</div>
      <div data-body>加载中…</div></div>`;
    const body = el.querySelector("[data-body]");
    let accounts, pool;
    try {
      accounts = (await api("/api/accounts")).accounts || [];
      pool = await api("/api/proxy/pool");
    } catch (e) {
      body.textContent = "读取失败：" + e.message + "（请先在控制台登录）";
      return;
    }
    const nodes = (pool.nodes || []).filter((n) => n.usable);
    const byId = {};
    for (const p of pool.accounts || []) byId[p.account_id] = p;
    const rows = [];
    for (const a of accounts) {
      const p = byId[a.id] || {};
      const st = p.status || {};
      const name = a.identity || a.label || a.id;
      const sub = a.label && a.label !== name ? " · " + a.label : "";
      const current = p.current || st.node || "";
      const mode = p.mode === "auto" ? "自动" : "手动";
      const health = st.health_ok === true ? ` · 正常${st.latency_ms ? " " + st.latency_ms + "ms" : ""}`
        : st.health_ok === false ? " · 异常：" + esc(st.health_detail || "")
        : "";
      const status = current
        ? `当前：${esc(current)}${st.region ? "（" + esc(st.region) + "）" : ""} · ${mode}${health}${lockText(p)}`
        : "未绑定节点，走全局代理";
      const options = nodes.map((n) =>
        `<option value="${esc(n.name)}"${n.name === current ? " selected" : ""}>${esc(n.name)}${n.region ? " · " + esc(n.region) : ""}</option>`).join("");
      rows.push(`<div style="${card}">
        <div><b>${esc(name)}</b>${esc(sub)}${a.connected ? "" : " · 未连接"}</div>
        <div style="opacity:.75;margin:2px 0 8px">${status}</div>
        <div style="display:flex;gap:6px">
          <select data-acct="${esc(a.id)}" style="${input}">${options}</select>
          <button data-save="${esc(a.id)}" style="${primaryBtn}">保存</button>
          <button data-auto="${esc(a.id)}" title="切回自动选节点并解除手动锁定" style="${ghostBtn}">自动</button>
        </div>
        <div data-msg="${esc(a.id)}" style="margin-top:4px"></div>
      </div>`);
    }
    body.innerHTML = (pool.load_error ? `<div style="margin-bottom:10px">订阅提示：${esc(pool.load_error)}</div>` : "") + rows.join("");
    const act = async (id, payload, doing) => {
      const msgEl = body.querySelector(`[data-msg="${CSS.escape(id)}"]`);
      msgEl.textContent = doing;
      try {
        const r = await api(`/api/proxy/pool/${encodeURIComponent(id)}`, {
          method: "PUT", body: JSON.stringify(payload),
        });
        msgEl.textContent = `已生效：${r.current || "（未绑定）"} · ${r.mode === "auto" ? "自动" : "手动"}${lockText(r)}`;
        setTimeout(() => { if (activePage && activePage.id === "proxy-nodes") renderProxyPage(el); }, 2000);
      } catch (e) {
        msgEl.textContent = "失败（已保持原绑定）：" + e.message;
      }
    };
    body.querySelectorAll("[data-save]").forEach((b) => {
      b.onclick = async () => {
        const id = b.getAttribute("data-save");
        const sel = body.querySelector(`select[data-acct="${CSS.escape(id)}"]`);
        if (!sel.value) return;
        b.disabled = true;
        await act(id, { node: sel.value, manual: true }, "切换中…");
        b.disabled = false;
      };
    });
    body.querySelectorAll("[data-auto]").forEach((b) => {
      b.onclick = async () => {
        const id = b.getAttribute("data-auto");
        b.disabled = true;
        await act(id, { mode: "auto" }, "切回自动中…");
        b.disabled = false;
      };
    });
  }
})();
