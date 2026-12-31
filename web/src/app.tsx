import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ArrowRight, Eye, EyeOff, KeyRound, LoaderCircle, RefreshCw, UserRound } from "lucide-react";
import { MotionConfig } from "motion/react";
import { AnimatedToastStack, useAnimatedToastStack } from "@/components/motion/animated-toast-stack";
import { Button } from "@/components/motion/button/base";
import { ErrorBoundary } from "@/components/console/error-boundary";
import { Busy, GateCard, Trouble } from "@/components/console/primitives";
import { Shell, usePage } from "@/components/console/shell";
import { accountName, AccountMenu, useAccounts } from "@/components/console/accounts";
import { sessionKey, useLiveActivity } from "@/hooks/use-live-activity";
import { useResource } from "@/hooks/use-resource";
import { useTheme } from "@/hooks/use-theme";
import { ACCOUNT_KEY, ApiError, createApi, errorText, health, login, logout, PRIMARY_ACCOUNT, session, type ConsoleSession } from "@/lib/api";
import { isImChannel } from "@/lib/channels";
import type { ActivityEvent, ApprovalRequest, Health } from "@/lib/contracts";
import { LocaleProvider } from "@/lib/i18n";
import { zhMessages } from "@/lib/messages-zh";
import type { HistorySearch } from "@/pages/info";
import type { AccountDrafts } from "@/pages/chat";
import { OverviewPage } from "@/pages/overview";

function storageGet(kind: "localStorage" | "sessionStorage", key: string): string | null {
  try {
    return window[kind].getItem(key);
  } catch {
    return null;
  }
}

function storageSet(kind: "localStorage" | "sessionStorage", key: string, value: string): void {
  try {
    window[kind].setItem(key, value);
  } catch {
    return;
  }
}

function storageRemove(kind: "localStorage" | "sessionStorage", key: string): void {
  try {
    window[kind].removeItem(key);
  } catch {
    return;
  }
}

const AboutPage = lazy(() => import("@/pages/about").then(({ AboutPage }) => ({ default: AboutPage })));
const AcpPage = lazy(() => import("@/pages/acp").then(({ AcpPage }) => ({ default: AcpPage })));
const ActivityPage = lazy(() => import("@/pages/activity").then(({ ActivityPage }) => ({ default: ActivityPage })));
const ApiAccessPage = lazy(() => import("@/pages/api-access").then(({ ApiAccessPage }) => ({ default: ApiAccessPage })));
const ApprovalsPage = lazy(() => import("@/pages/approvals").then(({ ApprovalsPage }) => ({ default: ApprovalsPage })));
const ChatPage = lazy(() => import("@/pages/chat").then(({ ChatPage }) => ({ default: ChatPage })));
const CookiePage = lazy(() => import("@/pages/cookie").then(({ CookiePage }) => ({ default: CookiePage })));
const GroupChatPage = lazy(() => import("@/pages/group-chat").then(({ GroupChatPage }) => ({ default: GroupChatPage })));
const InfoPage = lazy(() => import("@/pages/info").then(({ InfoPage }) => ({ default: InfoPage })));
const ProxyPage = lazy(() => import("@/pages/proxy").then(({ ProxyPage }) => ({ default: ProxyPage })));
const PushPage = lazy(() => import("@/pages/push").then(({ PushPage }) => ({ default: PushPage })));
const SettingsPage = lazy(() => import("@/pages/settings").then(({ SettingsPage }) => ({ default: SettingsPage })));

function Console({
  healthInfo, onLogout, onExpired, appearance, accountId, selectAccount, drafts,
}: {
  healthInfo: Health;
  onLogout: () => void;
  onExpired: () => void;
  appearance: ReturnType<typeof useTheme>;
  accountId: string;
  selectAccount: (id: string) => void;
  drafts: AccountDrafts;
}) {
  const { toasts, showToast: notify, dismissToast, pause, resume } = useAnimatedToastStack({ limit: 4 });
  const api = useMemo(() => createApi(accountId), [accountId]);
  const status = useResource(api.status);
  const [updateRequest, setUpdateRequest] = useState({ force: false });
  const readUpdate = useCallback((signal: AbortSignal) => api.checkUpdate(updateRequest.force, signal), [api, updateRequest]);
  const updateCheck = useResource(readUpdate);
  const [decisions, setDecisions] = useState(() => new Map<string, ApprovalRequest>());
  const settingsDirty = useRef(false);
  const onDirtyChange = useCallback((dirty: boolean) => { settingsDirty.current = dirty; }, []);
  const confirmLeave = useCallback(() => !settingsDirty.current || window.confirm("系统设置尚未保存，确定放弃修改并离开？"), []);
  const { page, go } = usePage(confirmLeave);
  const yoloMode = status.data?.yolo_mode;
  const approvals = useResource(api.approvals, page === "approvals" && !!status.data && !yoloMode);
  const accounts = useAccounts(api, notify, selectAccount, confirmLeave, page);
  const openAccountChat = useCallback((id: string) => {
    setChatKey(drafts.get(id)?.selected ?? sessionKey(null));
    setHistorySearch(undefined);
    if (id === accountId) go("chat");
    else {
      selectAccount(id);
      history.pushState({ consoleIndex: history.state?.consoleIndex ?? 0 }, "", "/chat");
    }
  }, [accountId, drafts, go, selectAccount]);
  const [loginId, setLoginId] = useState<string>();
  const manage = useRef<(id?: string) => void>(() => {});
  manage.current = (id) => { if (go("cookie")) setLoginId(id); };
  const alerted = useRef(new Set<string>());
  useEffect(() => {
    if (!accounts.data) return;
    const expired = accounts.data.filter((item) => item.expired);
    for (const item of expired) {
      if (alerted.current.has(item.id)) continue;
      notify({
        status: "error", title: `${accountName(item)} 登录失效`, duration: 12_000,
        action: { label: "重新登录", onClick: (toast) => { dismissToast(toast.id); manage.current(item.id); } },
      });
    }
    alerted.current = new Set(expired.map((item) => item.id));
  }, [accounts.data, notify, dismissToast]);
  const missingAccount = accountId !== PRIMARY_ACCOUNT && !!accounts.data && !accounts.current;
  const refreshAccounts = accounts.refresh;
  useEffect(() => {
    if (missingAccount) drafts.delete(accountId);
  }, [accountId, missingAccount, drafts]);
  const [chatVisited, setChatVisited] = useState(page === "chat");
  const [chatKey, setChatKey] = useState(() => {
    const querySession = new URLSearchParams(location.search).get("session")?.trim();
    if (location.pathname.replace(/\/$/, "") === "/chat" && querySession) return sessionKey(querySession);
    return drafts.get(accountId)?.selected ?? sessionKey(null);
  });
  const [historySearch, setHistorySearch] = useState<HistorySearch>();
  const refreshStatus = status.refresh;
  const refreshApprovals = approvals.refresh;

  useEffect(() => {
    if (page === "chat") setChatVisited(true);
    if (page !== "chat" && page !== "info") setHistorySearch(undefined);
  }, [page]);

  const gatewayAuthenticated = status.data?.gateway.authenticated;
  const previousAuth = useRef<boolean | undefined>(undefined);
  useEffect(() => {
    // Retry once on auth recovery. A failed request also changes approvals.error.
    if (previousAuth.current === false && gatewayAuthenticated && approvals.error) void refreshApprovals();
    previousAuth.current = gatewayAuthenticated;
  }, [gatewayAuthenticated, approvals.error, refreshApprovals]);

  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden) void refreshStatus();
    }, 15_000);
    return () => clearInterval(timer);
  }, [refreshStatus]);

  useEffect(() => {
    if (!(status.error instanceof ApiError) || status.error.status !== 401) return;
    const controller = new AbortController();
    void session(controller.signal).then((result) => {
      if (!controller.signal.aborted && !result.authenticated) onExpired();
    }).catch(() => undefined);
    return () => controller.abort();
  }, [status.error, onExpired]);

  // The SSE subscription stays mounted when the approvals page opens or closes.
  const readPending = useRef(refreshApprovals);
  readPending.current = refreshApprovals;
  const handleActivity = useCallback((event: ActivityEvent) => {
    if (event.kind === "approval" || event.kind === "auth") void readPending.current();
    if (event.kind === "auth") void refreshAccounts();
    if (["auth", "channel", "network", "approval"].includes(event.kind) || event.metadata?.yolo_mode !== undefined) void refreshStatus();
  }, [refreshAccounts, refreshStatus]);
  const handleReconnect = useCallback(() => {
    void refreshStatus();
    void readPending.current();
  }, [refreshStatus]);
  const live = useLiveActivity(api, handleActivity, handleReconnect);
  // The gateway can return pending requests only. Keep the decisions confirmed
  // by this console visible when subsequent stream-triggered reads arrive.
  const visibleApprovals = useMemo(() => {
    if (!approvals.data) return undefined;
    const entries = new Map(decisions);
    for (const approval of approvals.data) {
      if (approval.status !== "pending" || !entries.has(approval.approval_id)) entries.set(approval.approval_id, approval);
    }
    return [...entries.values()];
  }, [decisions, approvals.data]);
  const pending = yoloMode ? undefined : page === "approvals" && visibleApprovals && !approvals.error
    ? visibleApprovals.filter((approval) => approval.status === "pending").length
    : status.data?.pending_approvals_count ?? undefined;
  const connectedChannels = status.data?.channels.filter(({ channel, enabled, connected }) =>
    isImChannel(channel) && enabled && connected).length;

  if (missingAccount) return <GateCard>
    <Trouble>上次使用的 Muse 账号已移除，请重新选择。</Trouble>
    <Button onClick={() => { go("cookie"); selectAccount(PRIMARY_ACCOUNT); }}>进入账号管理</Button>
  </GateCard>;

  return <ErrorBoundary>
    <Shell page={page} go={go} pending={pending} connectedChannels={connectedChannels} stream={live.state}
      accountMenu={<AccountMenu accounts={accounts} manage={manage.current} />}
      version={healthInfo.version} hasUpdate={!!updateCheck.data?.has_update && !updateCheck.data.error} {...appearance}
      onLogout={() => {
        if (confirmLeave()) void logout().then(onLogout).catch(() => notify({ status: "error", title: "退出失败，请检查网络后重试。" }));
      }}>
      {page === "overview" && <OverviewPage status={status} api={api} notify={notify} go={go} accounts={accounts} />}
      <ErrorBoundary>
      <Suspense fallback={<Busy>正在载入页面</Busy>}>
        {page === "info" && <InfoPage api={api} go={go} notify={notify} initialSearch={historySearch} sessionRevision={live.sessionRevision}
          openChat={(id, search) => {
            setHistorySearch(search);
            setChatKey(sessionKey(id));
            go("chat");
          }} />}
        {page === "acp" && <AcpPage api={api} notify={notify} accounts={accounts} />}
        {page === "api-access" && <ApiAccessPage api={api} notify={notify} go={go} />}
        {page === "cookie" && <CookiePage accounts={accounts} api={api} notify={notify} mock={healthInfo.mock_mode}
          loginId={loginId} onLoginOpened={() => setLoginId(undefined)}
          openChat={openAccountChat}
          onRemoved={(id) => drafts.delete(id)}
          onUpdated={() => { void refreshStatus(); void refreshApprovals(); }} />}
        {page === "proxy" && <ProxyPage api={api} notify={notify} onUpdated={() => void refreshStatus()} />}
        {page === "push" && <PushPage key={api.accountId} api={api} accounts={accounts} notify={notify} onUpdated={() => void refreshStatus()} />}
        {page === "settings" && <SettingsPage api={api} notify={notify} channels={status.data?.channels} onDirtyChange={onDirtyChange}
          onUpdated={({ channel_statuses, reloaded_sections }) => {
            status.update((current) => current && { ...current, channels: channel_statuses });
            if (reloaded_sections.includes("muse")) void refreshAccounts();
            void refreshStatus();
            if (reloaded_sections.includes("update")) {
              updateCheck.update(() => undefined);
              setUpdateRequest({ force: true });
            }
          }} />}
        {page === "about" && <AboutPage api={api} notify={notify} update={updateCheck}
          onCheck={() => setUpdateRequest({ force: true })} go={(target) => void go(target)} />}
        {page === "group-chat" && <GroupChatPage api={api} accounts={accounts} notify={notify} />}
        {page === "approvals" && !status.data && (status.error
          ? <Trouble retry={() => void refreshStatus()}>读取审批模式失败。</Trouble> : <Busy>正在读取审批模式</Busy>)}
        {page === "approvals" && status.data && <ApprovalsPage approvals={{ ...approvals, data: visibleApprovals }} api={api} notify={notify}
          yoloMode={!!yoloMode} events={live.events} readFailures={status.data.approval_read_failures ?? 0}
          showLogs={() => go("activity")} onModeChange={(enabled) => {
            status.update((current) => current && { ...current, yolo_mode: enabled });
            void refreshAccounts();
          }}
          onDecided={(saved) => {
            if (saved.status !== "pending") setDecisions((current) => new Map(current).set(saved.approval_id, saved));
            void refreshApprovals();
          }} />}
        {page === "activity" && <ActivityPage live={live} api={api} notify={notify} />}
        {(chatVisited || page === "chat") && (
          <div className="chat-route" hidden={page !== "chat"}>
            <ChatPage api={api} live={live} active={page === "chat"} notify={notify} drafts={drafts}
              accountName={accounts.current ? accountName(accounts.current) : accountId}
              selectedKey={chatKey} onSelect={(key) => {
                setChatKey(key);
                setHistorySearch(undefined);
              }} onSearch={() => {
                setHistorySearch(historySearch ?? { scope: chatKey === sessionKey(null) ? "all" : chatKey, query: "", limit: 15 });
                go("info");
              }} />
          </div>
        )}
      </Suspense>
      </ErrorBoundary>
    </Shell>
    <AnimatedToastStack toasts={toasts} onDismiss={dismissToast} position="top-right" fixed
      onPause={pause} onResume={resume}
      labels={{ dismiss: "关闭通知", region: "通知", more: "另有 {count} 条通知" }} />
  </ErrorBoundary>;
}

function SignIn({ onSignIn, initialError, mode }: { onSignIn: () => void; initialError: string; mode: ConsoleSession["mode"] }) {
  const setup = mode === "setup";
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [visible, setVisible] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(initialError);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!username.trim() || !password || busy) return;
    if (setup && password !== confirmation) return setError("两次密码不一致，请重新输入。");
    setBusy(true);
    setError("");
    try {
      await login(username.trim(), password, setup);
      if (!(await session()).authenticated) throw new ApiError(401, "无法建立登录会话，请允许本站 Cookie 后刷新重试。");
      onSignIn();
    } catch (failure) {
      setError(errorText(failure, "登录失败，请重试。"));
    } finally {
      setBusy(false);
    }
  }

  if (mode === "unconfigured") return <GateCard>
    <p>尚未设置管理员。请在服务器本机通过 localhost 创建账号，或在服务端 .env 设置 ADMIN_USERNAME 和 ADMIN_PASSWORD（至少 12 位），重启后再登录。</p>
    <Button variant="outline" onClick={() => location.reload()}><RefreshCw size={16} />重新检查</Button>
  </GateCard>;

  return (
    <GateCard>
      <p className="gate-hint">{setup ? "首次使用，请创建控制台管理员。" : "请使用控制台管理员账号登录。"}</p>
      <form className="gate-form" onSubmit={submit}>
        <label htmlFor="admin-username">账号</label>
        <div className="token-field"><UserRound size={18} aria-hidden="true" />
          <input id="admin-username" name="username" autoComplete="username" autoCapitalize="off" maxLength={64}
            spellCheck={false} required value={username} readOnly={busy} autoFocus placeholder="管理员账号"
            onChange={(event) => { setUsername(event.target.value); setError(""); }} />
        </div>
        <label htmlFor="admin-password">密码</label>
        <div className="token-field"><KeyRound size={18} aria-hidden="true" />
          <input id="admin-password" name="password" type={visible ? "text" : "password"} autoComplete={setup ? "new-password" : "current-password"}
            required value={password} readOnly={busy} minLength={setup ? 12 : 1} maxLength={256} placeholder={setup ? "至少 12 个字符" : "输入密码"}
            aria-invalid={!!error} aria-describedby={error ? "login-error" : undefined}
            onChange={(event) => { setPassword(event.target.value); setError(""); }} />
          <button type="button" aria-label={visible ? "隐藏密码" : "显示密码"} onClick={() => setVisible(!visible)}>
            {visible ? <EyeOff size={18} /> : <Eye size={18} />}
          </button>
        </div>
        {setup && <><label htmlFor="admin-confirm">确认密码</label>
          <div className="token-field"><KeyRound size={18} aria-hidden="true" />
            <input id="admin-confirm" type="password" autoComplete="new-password" required readOnly={busy} value={confirmation}
              placeholder="再次输入密码" onChange={(event) => { setConfirmation(event.target.value); setError(""); }} />
          </div></>}
        {error && <p className="field-error" id="login-error" role="alert">{error}</p>}
        <Button type="submit" disabled={!username.trim() || !password || busy} className="gate-submit">
          {busy ? <>正在验证<LoaderCircle className="motion-safe:animate-spin" size={16} /></>
            : <>{setup ? "创建管理员并进入" : "登录控制台"}<ArrowRight size={17} /></>}
        </Button>
      </form>
    </GateCard>
  );
}

export function App() {
  const appearance = useTheme();
  const drafts = useRef<AccountDrafts>(new Map());
  const [accountId, setAccountId] = useState(() => storageGet("sessionStorage", ACCOUNT_KEY) || PRIMARY_ACCOUNT);
  const selectAccount = useCallback((id: string) => {
    storageSet("sessionStorage", ACCOUNT_KEY, id);
    setAccountId(id);
  }, []);
  const [info, setInfo] = useState<Health>();
  const [auth, setAuth] = useState<ConsoleSession>();
  const [bootError, setBootError] = useState("");
  const [signInError, setSignInError] = useState("");
  const [bootAttempt, setBootAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    setBootError("");
    void (async () => {
      try {
        storageRemove("localStorage", "muse_connect_admin_token");
        const [result, current] = await Promise.all([health(signal), session(signal)]);
        if (signal.aborted) return;
        if (!result.ok) throw new ApiError(503, "MuseConnect 服务尚未就绪。");
        setInfo(result);
        setAuth(current);
      } catch (error) {
        if (!signal.aborted) setBootError(errorText(error, "检查服务状态失败。"));
      }
    })();
    return () => controller.abort();
  }, [bootAttempt]);

  const signIn = () => {
    setSignInError("");
    setAuth({ authenticated: true, mode: "login" });
  };
  const signOut = useCallback(() => {
    drafts.current.clear();
    storageRemove("sessionStorage", ACCOUNT_KEY);
    setAccountId(PRIMARY_ACCOUNT);
    setSignInError("");
    setAuth({ authenticated: false, mode: "login" });
  }, []);
  const expire = useCallback(() => {
    signOut();
    setSignInError("登录已过期，请重新登录。");
  }, [signOut]);

  return (
    <LocaleProvider locale="zh-CN" messages={zhMessages}>
    <MotionConfig reducedMotion="user">
      {!info || !auth ? (
        <GateCard>
          {bootError ? <>
            <Trouble>{bootError}</Trouble>
            <Button variant="outline" onClick={() => setBootAttempt((count) => count + 1)}><RefreshCw size={16} />重试</Button>
          </> : <Busy>正在检查服务状态</Busy>}
        </GateCard>
      ) : !auth.authenticated ? (
        <SignIn mode={auth.mode} onSignIn={signIn} initialError={signInError} />
      ) : (
        <Console key={accountId} accountId={accountId} selectAccount={selectAccount} drafts={drafts.current}
          healthInfo={info} onLogout={signOut} onExpired={expire} appearance={appearance} />
      )}
    </MotionConfig>
    </LocaleProvider>
  );
}
