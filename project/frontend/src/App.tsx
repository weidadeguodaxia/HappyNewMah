import { useResourceRefresh } from "./resourceEvents";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronRight,
  Globe,
  Info,
  LoaderCircle,
  LogOut,
  Laptop,
  Menu,
  MessageSquare,
  Plus,
  RefreshCw,
  Search,
  Server,
  Settings2,
  Shield,
  ShieldCheck,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Users,
  X,
  type LucideIcon,
} from "lucide-react";
import {
  api,
  ApiError,
  isConnectionError,
  codexPermissionLabels,
  statusLabel,
  actionLabels,
  phaseLabels,
  errorLabels,
  date,
} from "./api";
import type {
  Session,
  Data,
  Page,
  Group,
  User,
  Permissions,
  Operation,
} from "./types";
const empty: Data = {
  profiles: [],
  operations: [],
  runtimes: [],
  users: [],
  groups: [],
  events: [],
};
const pageTitles: Record<Page, string> = {
  codex: "Codex 运行环境",
  codexChat: "Codex 聊天",
  operations: "运行任务",
  users: "用户管理",
  resources: "用户资源管理",
  sites: "站点发布",
  devices: "我的电脑",
  groups: "用户组与权限",
  audit: "操作审计",
  codexProtocol: "Codex 兼容性",
  settings: "设置",
};

const pending = (o: Operation) =>
  ["queued", "running", "retry"].includes(o.status);
const iconProps = { size: 18, strokeWidth: 1.7 };

import ResourceManagement from "./ResourceManagement";
import Sites from "./Sites";
import Devices from "./Devices";
import CodexRuntime from "./CodexRuntime";
import { NetworkPolicyManagement } from "./NetworkSettings";
import CodexChat from "./CodexChat";
import CodexProtocol from "./CodexProtocol";
import Login from "./Login";
import Editor from "./Editor";
import PasswordChange from "./PasswordChange";
import ModelManagement from "./ModelManagement";
import AutoLlmUsage, { AdminUsageDialog } from "./AutoLlmUsage";
import CodexPersonalization from "./CodexPersonalization";
import { Mark, Badge, Button, Empty } from "./components";
import type { DialogState } from "./types";
import { PlatformEvents, usePlatformEvents } from "./platformEvents";

export default function App() {
  const [session, setSession] = useState<Session | null>(null),
    [boot, setBoot] = useState(true),
    [data, setData] = useState<Data>(empty),
    [page, setPage] = useState<Page>("codexChat"),
    [settingsTab, setSettingsTab] = useState<"account" | "models" | "usage" | "globalAgents">("account"),
    [usageOwner, setUsageOwner] = useState<User | null>(null),
    [modelsVisited, setModelsVisited] = useState(false),
    [loading, setLoading] = useState(false),
    [loadError, setLoadError] = useState(""),
    [dialog, setDialog] = useState<DialogState | null>(null),
    [toast, setToast] = useState(""),
    [search, setSearch] = useState(""),
    [mobile, setMobile] = useState(false);
  const [resourceRefresh, setResourceRefresh] = useState(0);
  const [protocolCount, setProtocolCount] = useState(0);
  const [protocolUnavailable, setProtocolUnavailable] = useState(false);
  const sidebarPanel = useRef<HTMLElement>(null);
  const sidebarTrigger = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!mobile) return;
    const panel = sidebarPanel.current;
    panel?.querySelector<HTMLButtonElement>("button")?.focus();
    const keydown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setMobile(false);
        sidebarTrigger.current?.focus();
      }
      if (e.key === "Tab" && panel) {
        const items = [
          ...panel.querySelectorAll<HTMLElement>(
            "button:not(:disabled), a[href]",
          ),
        ].filter((el) => el.getClientRects().length);
        const first = items[0],
          last = items.at(-1);
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last?.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first?.focus();
        }
      }
    };
    document.addEventListener("keydown", keydown);
    return () => {
      document.removeEventListener("keydown", keydown);
      sidebarTrigger.current?.focus();
    };
  }, [mobile]);
  const version = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const admin = session?.user.role === "admin";
  useEffect(() => {
    if (!admin && settingsTab === "globalAgents") setSettingsTab("account");
  }, [admin, settingsTab]);
  const notify = useCallback((message: string) => setToast(message), []);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(""), 5000);
    return () => clearTimeout(t);
  }, [toast]);
  const clear = useCallback(() => {
    version.current++;
    controller.current?.abort();
    setSession(null);
    setData(empty);
    setDialog(null);
    setUsageOwner(null);
    setPage("codexChat");
    setMobile(false);
    setSettingsTab("account");
    setModelsVisited(false);
    setSearch("");
  }, []);
  const handleError = useCallback(
    (e: unknown) => {
      if (e instanceof ApiError && e.status === 401) {
        clear();
        notify("登录已失效，请重新登录。");
      } else if ((e as Error).name !== "AbortError")
        notify((e as Error).message);
    },
    [clear, notify],
  );
  const updateSession = useCallback((fresh: Session) => {
    setSession((old) => old && old.user.id === fresh.user.id &&
      JSON.stringify(old) !== JSON.stringify(fresh) ? fresh : old);
  }, []);
  const platform = usePlatformEvents(session, handleError, updateSession);
  const { connected } = platform;
  const protocolGeneration = useRef(0);
  const loadProtocol = useCallback(async () => {
    if (!session || session.user.role !== "admin") return;
    const current = ++protocolGeneration.current;
    try {
      const value = await api<{ pendingCount: number; collectionDegradedCount: number }>(
        "/api/admin/codex-protocol/summary", session);
      if (current === protocolGeneration.current) {
        setProtocolCount(value.pendingCount);
        setProtocolUnavailable(value.collectionDegradedCount > 0);
      }
    } catch (error) {
      if (current === protocolGeneration.current) {
        setProtocolUnavailable(true);
        if (error instanceof ApiError && error.status === 401) handleError(error);
      }
    }
  }, [session?.user.id, session?.user.role, session?.csrfToken, handleError]);
  useEffect(() => {
    setProtocolCount(0);
    setProtocolUnavailable(false);
    void loadProtocol();
    return () => { protocolGeneration.current++; };
  }, [loadProtocol]);
  useResourceRefresh(["protocol"], loadProtocol, undefined, !!admin && page !== "codexProtocol");
  useEffect(() => {
    let alive = true;
    api<Session>("/api/session", null)
      .then((s) => {
        if (alive) setSession(s);
      })
      .catch((e) => {
        if (alive && (!(e instanceof ApiError) || e.status !== 401))
          setLoadError((e as Error).message);
      })
      .finally(() => {
        if (alive) setBoot(false);
      });
    return () => {
      alive = false;
    };
  }, []);
  const reload = useCallback(
    async (quiet = false) => {
      if (!session) return;
      controller.current?.abort();
      const abort = new AbortController();
      controller.current = abort;
      const v = ++version.current;
      if (!quiet) setLoading(true);
      setLoadError("");
      try {
        const fresh = session;
        const opts = { signal: abort.signal };
        const [profiles, operations, runtimes, users, groups, events] =
          await Promise.all([
            Promise.resolve({ profiles: [] }),
            fresh.runtimeEnabled
              ? api<{ operations: Data["operations"] }>(
                  "/api/operations",
                  fresh,
                  opts,
                )
              : Promise.resolve({ operations: [] }),
            Promise.resolve({ runtimes: [] }),
            fresh.user.role === "admin"
              ? api<{ users: User[] }>("/api/admin/users", fresh, opts)
              : Promise.resolve({ users: [] }),
            fresh.user.role === "admin"
              ? api<{ groups: Group[] }>("/api/admin/groups", fresh, opts)
              : Promise.resolve({ groups: [] }),
            fresh.user.role === "admin" && page === "audit"
              ? api<{ events: Data["events"] }>("/api/admin/audit", fresh, opts)
              : Promise.resolve({ events: [] }),
          ]);
        if (v !== version.current) return;
        setSession((old) =>
          old && JSON.stringify(old) === JSON.stringify(fresh) ? old : fresh,
        );
        setData({
          profiles: profiles.profiles,
          operations: operations.operations,
          runtimes: runtimes.runtimes,
          users: users.users,
          groups: groups.groups,
          events: events.events,
        });
      } catch (e) {
        if ((e as Error).name !== "AbortError" && v === version.current) {
          if (e instanceof ApiError && e.status === 401) handleError(e);
          else if (!quiet || !isConnectionError(e)) setLoadError((e as Error).message);
        }
      } finally {
        if (v === version.current) setLoading(false);
      }
    },
    [session, page, handleError],
  );
  useEffect(() => {
    if (session) void reload();
    return () => controller.current?.abort();
  }, [session?.user.id, session?.user.role, session?.policy, page]);
  const hasPending = data.operations.some(pending);
  useResourceRefresh(["users", "groups", "audit"],
    () => reload(true), undefined, !!session && !dialog);
  useResourceRefresh(["operations"], async () => {
    if (!session?.runtimeEnabled) return;
    const current = version.current;
    try {
      const value = await api<{ operations: Data["operations"] }>("/api/operations", session);
      if (current === version.current) setData((old) => ({ ...old, operations: value.operations }));
    } catch (error) { if (current === version.current) handleError(error); }
  }, undefined, !!session && !dialog);
  function navigate(p: Page) {
    setPage(p);
    if (p === "settings") setSettingsTab("account");
    else setModelsVisited(false);
    setSearch("");
    setMobile(false);
  }
  async function logout() {
    try {
      await api("/api/logout", session, { method: "POST", body: {} });
      clear();
    } catch (e) {
      handleError(e);
    }
  }
  if (boot)
    return (
      <div className="boot">
        <Mark />
        <LoaderCircle className="spin" size={21} />
        <span>正在连接你的工作空间</span>
      </div>
    );
  if (!session)
    return (
      <>
        {loadError && (
          <div className="connection-alert" role="alert">
            {loadError}
            <button onClick={() => location.reload()}>重新连接</button>
          </div>
        )}
        <Login
          onLogin={(s) => {
            setSession(s);
            setData(empty);
            setLoadError("");
          }}
        />
        {toast && (
          <div className="toast" role="status">
            {toast}
          </div>
        )}
      </>
    );
  const nameOf = (id: string) =>
    data.users.find((u) => u.id === id)?.displayName ||
    (id === session.user.id ? session.user.displayName : id.slice(0, 8));
  const groupOf = (id: string) =>
    data.groups.find((g) => g.id === id)?.name || "所属用户组";
  const nav: { page: Page; icon: LucideIcon }[] = [
    { page: "codexChat", icon: MessageSquare },
    { page: "codex", icon: Server },
    { page: "sites", icon: Globe },
    { page: "devices", icon: Laptop },
    { page: "operations", icon: Activity },
  ];
  const adminNav: { page: Page; icon: LucideIcon }[] = [
    { page: "users", icon: Users },
    { page: "resources", icon: Server },
    { page: "groups", icon: ShieldCheck },
    { page: "audit", icon: BookOpen },
    { page: "codexProtocol", icon: ShieldAlert },
  ];
  const renderNav = (items: typeof nav) =>
    items.map((n) => (
      <button
        key={n.page}
        onClick={() => navigate(n.page)}
        className={`nav-item ${page === n.page ? "active" : ""}`}
        aria-current={page === n.page ? "page" : undefined}
      >
        <n.icon {...iconProps} />
        <span>{pageTitles[n.page]}</span>
        {n.page === "operations" && hasPending ? (
          <span className="nav-counter">
            {data.operations.filter(pending).length}
          </span>
        ) : n.page === "codexProtocol" && protocolCount > 0 ? (
          <span className="nav-counter" aria-label={`${protocolCount} 项兼容问题待处理`}>
            {protocolCount > 99 ? "99+" : protocolCount}
          </span>
        ) : page === n.page ? (
          <span className="nav-active-dot" />
        ) : null}
      </button>
    ));
  const currentTitle =
    page === "settings" && settingsTab === "models"
      ? "大模型管理"
      : pageTitles[page];
  const open = (d: DialogState) => setDialog(d);
  return (
    <PlatformEvents.Provider value={platform}>
    <div
      className={`app-shell workspace-ui ${page === "codexChat" ? "workspace-chat" : ""}`}
    >
      {mobile && (
        <button
          className="mobile-backdrop"
          aria-label="关闭导航"
          onClick={() => setMobile(false)}
        />
      )}
      <aside
        ref={sidebarPanel}
        className={`sidebar ${mobile ? "open" : ""}`}
        aria-label="主导航"
        role={mobile ? "dialog" : undefined}
        aria-modal={mobile || undefined}
      >
        <button
          className="icon-button sidebar-close"
          aria-label="关闭导航"
          onClick={() => setMobile(false)}
        >
          <X size={19} />
        </button>
        <a
          className="brand"
          href="#"
          onClick={(e) => {
            e.preventDefault();
            navigate("codexChat");
          }}
        >
          <Mark small />
          <span>
            HappyNewMah<small>AI WORKSPACE</small>
          </span>
        </a>
        <div className="workspace-switch">
          <span className="workspace-avatar">
            {session.user.displayName.slice(0, 1)}
          </span>
          <div>
            <strong>{admin ? "管理工作空间" : "个人工作空间"}</strong>
            <small>{admin ? "管理员工作台" : "我的 Codex 助手"}</small>
          </div>
        </div>
        <span className="nav-caption">工作空间</span>
        <nav aria-label="工作空间">
          {renderNav(nav)}
          <button
            className={`nav-item ${page === "settings" && settingsTab === "models" ? "active" : ""}`}
            aria-current={
              page === "settings" && settingsTab === "models"
                ? "page"
                : undefined
            }
            onClick={() => {
              setPage("settings");
              setSettingsTab("models");
              setModelsVisited(true);
              setMobile(false);
              setSearch("");
            }}
          >
            <SlidersHorizontal {...iconProps} />
            <span>大模型管理</span>
          </button>
        </nav>
        {admin && (
          <>
            <span className="nav-caption admin-caption">平台管理</span>
            <nav aria-label="平台管理">{renderNav(adminNav)}</nav>
          </>
        )}
        <div className="sidebar-bottom">
          <div className="sidebar-footnote">
            <ShieldCheck size={16} />
            <span>独立工作空间</span>
          </div>
          <button
            className={`nav-item ${page === "settings" && settingsTab !== "models" ? "active" : ""}`}
            aria-current={
              page === "settings" && settingsTab !== "models"
                ? "page"
                : undefined
            }
            onClick={() => navigate("settings")}
          >
            <Settings2 {...iconProps} />
            <span>设置</span>
          </button>
          <div className="sidebar-account">
            <span className="avatar">
              {session.user.displayName.slice(0, 1)}
            </span>
            <div>
              <strong>{session.user.displayName}</strong>
              <small>{admin ? "平台管理员" : "普通用户"}</small>
            </div>
            <button
              className="icon-button"
              aria-label="退出登录"
              title="退出登录"
              onClick={() => void logout()}
            >
              <LogOut size={17} />
            </button>
          </div>
        </div>
      </aside>
      <div className="main-shell">
        <header className="topbar">
          <button
            ref={sidebarTrigger}
            className="mobile-menu icon-button"
            aria-expanded={mobile}
            aria-label="打开导航"
            onClick={() => setMobile(true)}
          >
            <Menu size={20} />
          </button>
          <div className="breadcrumb">
            工作空间
            <ChevronRight size={13} />
            <span>{currentTitle}</span>
          </div>
          <div className="topbar-right">
            {admin && (protocolCount > 0 || protocolUnavailable) && (
              <button className="button protocol-alert-link" onClick={() => navigate("codexProtocol")}
                aria-label={protocolUnavailable ? "Codex 兼容性状态待核对" : `${protocolCount} 项 Codex 兼容问题待处理`}>
                <ShieldAlert size={16} />
                <span>{protocolUnavailable ? "兼容性状态待核对" : `${protocolCount} 项兼容问题`}</span>
              </button>
            )}
            <span className={`connection-state ${loadError || connected === false ? "is-disconnected" : connected === null ? "is-checking" : ""}`} role="status" aria-live="polite">
              <span className="online-dot" />
              {loadError ? "平台异常" : connected === null ? "正在连接" : connected ? "平台已连接" : "平台已断开"}
              {(loadError || connected === false) && <span className="codex-status-info platform-status-info"><button type="button" aria-label={loadError ? "查看平台异常，点击重试" : "查看平台连接状态"} aria-describedby="platform-status-detail" onClick={() => { if (loadError) void reload(); }}><Info size={16} /></button><span id="platform-status-detail" role="tooltip">{loadError ? `${loadError}（点击图标重试）` : "平台连接已断开，正在尝试重新连接。"}</span></span>}
            </span>
            <div className="top-divider" />
            <button
              className="avatar top-avatar"
              title="设置"
              aria-label="打开设置"
              onClick={() => navigate("settings")}
            >
              {session.user.displayName.slice(0, 1)}
            </button>
          </div>
        </header>
        <main className="main-content" id="workspace-main">
          {page !== "codexChat" && (
            <div className="page-heading">
              <div>
                <div className="eyebrow">
                  {admin &&
                  ["users", "resources", "groups", "audit", "codexProtocol"].includes(page)
                    ? "PLATFORM MANAGEMENT"
                    : "YOUR WORKSPACE"}
                </div>
                <h1>{currentTitle}</h1>
                <p>
                  {
                    {
                      codex: "管理你的 Codex CLI、持久化工作空间与公共配置。",
                      codexChat:
                        "和 Codex 持续对话，在你的工作空间中完成任务。",
                      operations:
                        "每一次操作都有迹可循。查看后台执行进度与核对结果。",
                      users: "管理平台成员，让每个人都有自己的工作空间。",
                      resources: "集中管理用户容器状态与 CPU、内存配额。",
                      sites:
                        "将项目服务发布到公网，管理域名、应用进程与访问状态。",
                      devices: "连接自己的电脑，在聊天中完成本地操作。",
                      groups: "为不同的成员设置合适的权限和资源上限。",
                      audit: "记录每一项重要变更，让平台操作清晰可查。",
                      codexProtocol: "查看原生事件支持范围，跟进运行中的协议兼容问题。",
                      settings: admin ? "管理账户、大模型与管理员全局指引。" : "管理账户信息、登录密码和大模型配置。",
                    }[page]
                  }
                </p>
              </div>
              <div className="heading-actions">
                {(page !== "codex" || admin) && (
                  <button
                    className={`icon-button refresh-button ${loading ? "spin" : ""}`}
                    title="刷新数据"
                    aria-label="刷新数据"
                    onClick={() => {
                      setResourceRefresh((v) => v + 1);
                      void reload();
                    }}
                    disabled={loading}
                  >
                    <RefreshCw size={17} />
                  </button>
                )}
                {page === "users" ? (
                  <Button
                    primary
                    icon={Plus}
                    onClick={() => open({ kind: "user" })}
                  >
                    添加用户
                  </Button>
                ) : page === "groups" ? (
                  <Button
                    primary
                    icon={Plus}
                    onClick={() => open({ kind: "group" })}
                  >
                    创建用户组
                  </Button>
                ) : null}
              </div>
            </div>
          )}
          {page === "resources" && admin && (
            <ResourceManagement
              session={session}
              refreshVersion={resourceRefresh}
              onAuthError={handleError}
            />
          )}
          {page === "sites" && (
            <Sites
              session={session}
              refreshVersion={resourceRefresh}
              onAuthError={handleError}
            />
          )}
          {page === "devices" && (
            <Devices
              session={session}
              refreshVersion={resourceRefresh}
              onAuthError={handleError}
              onChat={() => navigate("codexChat")}
            />
          )}
          {page === "codex" && (
            <CodexRuntime
              session={session}
              users={data.users}
              operations={data.operations}
              onSubmitted={() => void reload(true)}
            />
          )}
          {page === "codexChat" && (
            <CodexChat
              session={session}
              users={data.users}
              onAuthError={handleError}
              onOpenRuntime={() => setPage("codex")}
              onOpenModels={() => {
                setSettingsTab("models");
                setModelsVisited(true);
                setPage("settings");
              }}
            />
          )}
          {page === "codexProtocol" && admin && (
            <CodexProtocol session={session} onAuthError={handleError} refreshVersion={resourceRefresh}
              onSummaryChange={(count, unavailable) => { setProtocolCount(count); setProtocolUnavailable(unavailable); }} />
          )}
          {page === "operations" && (
            <section className="panel">
              <div className="panel-title">
                <div>
                  <h2>运行任务记录</h2>
                  <p>任务提交与实际完成分别记录，超时后先核对再重试。</p>
                </div>
                <Badge tone={hasPending ? "amber" : "green"}>
                  {hasPending
                    ? `${data.operations.filter(pending).length} 项处理中`
                    : "当前无待执行任务"}
                </Badge>
              </div>
              {!data.operations.length ? (
                <Empty
                  title="一切井然有序"
                  description="Codex 初始化、重启、升级和模型应用任务将在这里记录。"
                  icon={CheckCircle2}
                />
              ) : (
                <>
                  <div className="table-wrap plain">
                    <table>
                      <thead>
                        <tr>
                          <th>操作</th>
                          <th>所有者</th>
                          <th>状态</th>
                          <th>当前阶段</th>
                          <th>提交时间</th>
                        </tr>
                      </thead>
                      <tbody>
                        {data.operations
                          .filter((o) =>
                            `${nameOf(o.ownerId)} ${actionLabels[o.kind]}`.includes(
                              search,
                            ),
                          )
                          .map((o) => (
                            <tr key={o.id}>
                              <td>
                                <strong>
                                  {actionLabels[o.kind] || o.kind}
                                </strong>
                                {o.lastError && (
                                  <small className="text-red">
                                    {errorLabels[o.lastError] || o.lastError}
                                  </small>
                                )}
                              </td>
                              <td>{nameOf(o.ownerId)}</td>
                              <td>
                                <Badge
                                  tone={
                                    o.status === "succeeded"
                                      ? "green"
                                      : o.status === "failed"
                                        ? "red"
                                        : "amber"
                                  }
                                >
                                  {statusLabel[o.status] || o.status}
                                </Badge>
                              </td>
                              <td>
                                {phaseLabels[o.phase] || o.phase}
                                <small>已尝试 {o.attempts} 次</small>
                              </td>
                              <td>{date(o.createdAt)}</td>
                            </tr>
                          ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </section>
          )}
          {page === "users" && admin && (
            <>
              <div className="compact-stats">
                <span>
                  <Users size={18} />
                  <strong>{data.users.length}</strong>位平台成员
                </span>
                <span>
                  <span className="online-dot" />
                  {data.users.filter((u) => u.status === "active").length}{" "}
                  位已启用
                </span>
                <div className="search-input">
                  <Search size={16} />
                  <input
                    aria-label="搜索用户"
                    placeholder="搜索姓名或用户名…"
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                  />
                </div>
              </div>
              <section className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>成员</th>
                      <th>所属用户组</th>
                      <th>角色</th>
                      <th>状态</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.users
                      .filter((u) =>
                        `${u.displayName} ${u.username}`.includes(search),
                      )
                      .map((u) => (
                        <tr key={u.id}>
                          <td>
                            <div className="member-cell">
                              <span className="member-avatar">
                                {u.displayName.slice(0, 1)}
                              </span>
                              <div>
                                <strong>{u.displayName}</strong>
                                <small>@{u.username}</small>
                              </div>
                            </div>
                          </td>
                          <td>
                            <span className="group-chip">
                              <Shield size={13} />
                              {groupOf(u.groupId)}
                            </span>
                          </td>
                          <td>{u.role === "admin" ? "管理员" : "普通用户"}</td>
                          <td>
                            <Badge
                              tone={u.status === "active" ? "green" : "neutral"}
                            >
                              {statusLabel[u.status]}
                            </Badge>
                          </td>
                          <td>
                            <div className="autollm-user-actions">
                            <Button icon={Activity} onClick={() => setUsageOwner(u)}>查看用量</Button>
                            <Button
                              icon={Settings2}
                              onClick={() => open({ kind: "user", user: u })}
                            >
                              编辑
                            </Button>
                            </div>
                          </td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </section>
              <p className="section-note">
                <Info size={14} />
                停用账户会撤销登录，并提交停止容器任务；执行结果可在运行任务中查看。
              </p>
            </>
          )}
          {page === "groups" && admin && (
            <>
              <NetworkPolicyManagement session={session} />
              <div className="group-grid">
                {data.groups.map((g) => (
                  <article className="group-card" key={g.id}>
                    <div className="group-card-heading">
                      <span className="profile-symbol color-0">
                        <ShieldCheck size={24} />
                      </span>
                      {g.isDefault && <Badge tone="green">默认用户组</Badge>}
                    </div>
                    <h2>{g.name}</h2>
                    <p>
                      {g.memberCount} 位成员 · 策略版本 {g.policyVersion}
                    </p>
                    <div className="permission-grid">
                      {Object.entries(codexPermissionLabels).map(
                        ([key, label]) => (
                          <span
                            className={
                              g.permissions[key as keyof Permissions]
                                ? "allowed"
                                : "not-allowed"
                            }
                            key={key}
                          >
                            {g.permissions[key as keyof Permissions] ? (
                              <Check size={13} />
                            ) : (
                              <X size={13} />
                            )}{" "}
                            {label}
                          </span>
                        ),
                      )}
                    </div>
                    <div className="group-card-footer">
                      <Button
                        icon={SlidersHorizontal}
                        onClick={() => open({ kind: "group", group: g })}
                      >
                        编辑策略
                      </Button>
                      <button
                        className="icon-button"
                        title="删除空用户组"
                        aria-label={`删除${g.name}`}
                        disabled={g.isDefault || g.memberCount > 0}
                        onClick={() => open({ kind: "deleteGroup", group: g })}
                      >
                        <Trash2 size={16} />
                      </button>
                    </div>
                  </article>
                ))}
              </div>
              <p className="section-note">
                <ShieldCheck size={14} />
                策略变更对后续操作生效。默认组及有成员的组不可删除。
              </p>
            </>
          )}
          {page === "audit" && admin && (
            <section className="panel">
              <div className="panel-title">
                <div>
                  <h2>最近的操作</h2>
                  <p>显示最近 200 条审计记录，凭据及会话令牌不包含在记录中。</p>
                </div>
                <BookOpen size={23} />
              </div>
              {!data.events.length ? (
                <Empty
                  title="还没有审计记录"
                  description="账户、权限和运行操作会在这里记录。"
                  icon={BookOpen}
                />
              ) : (
                <div className="table-wrap plain">
                  <table>
                    <thead>
                      <tr>
                        <th>时间</th>
                        <th>动作</th>
                        <th>操作者</th>
                        <th>目标</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.events.map((e) => (
                        <tr key={e.id}>
                          <td>{date(e.createdAt)}</td>
                          <td>
                            <span className="audit-action">{e.action}</span>
                          </td>
                          <td>{e.actorId ? nameOf(e.actorId) : "系统"}</td>
                          <td className="mono muted" title={e.targetId || ""}>
                            {e.targetId ? e.targetId.slice(0, 18) + "…" : "—"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          )}
          {page === "settings" && (
            <div className="settings-page">
              <div
                className="settings-tabs"
                role="tablist"
                aria-label="设置分类"
              >
                {(
                  [
                    { id: "account", label: "账户管理", icon: Settings2 },
                    { id: "models", label: "大模型管理", icon: Sparkles },
                    { id: "usage", label: "AutoLLM 用量", icon: Activity },
                    ...(admin ? [{ id: "globalAgents" as const, label: "全局 AGENTS.md", icon: ShieldCheck }] : []),
                  ] as const
                ).map((tab, index) => (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    id={`settings-tab-${tab.id}`}
                    aria-controls={`settings-panel-${tab.id}`}
                    aria-selected={settingsTab === tab.id}
                    tabIndex={settingsTab === tab.id ? 0 : -1}
                    onClick={() => {
                      setSettingsTab(tab.id);
                      if (tab.id === "models") setModelsVisited(true);
                    }}
                    onKeyDown={(event) => {
                      if (
                        !["ArrowLeft", "ArrowRight", "Home", "End"].includes(
                          event.key,
                        )
                      )
                        return;
                      event.preventDefault();
                      const tabs = event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>('[role="tab"]');
                      if (!tabs) return;
                      const next =
                        event.key === "Home"
                          ? 0
                          : event.key === "End"
                            ? tabs.length - 1
                            : (index + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length;
                      const target =
                        tabs[next];
                      target?.click();
                      target?.focus();
                    }}
                  >
                    <tab.icon size={17} />
                    {tab.label}
                  </button>
                ))}
              </div>
              <div
                role="tabpanel"
                id="settings-panel-account"
                aria-labelledby="settings-tab-account"
                hidden={settingsTab !== "account"}
                tabIndex={0}
              >
                <div className="account-grid">
                  <section className="panel account-card">
                    <span className="account-big-avatar">
                      {session.user.displayName.slice(0, 1)}
                    </span>
                    <h2>{session.user.displayName}</h2>
                    <p>@{session.user.username}</p>
                    <Badge tone="green">
                      {admin ? "平台管理员" : "普通用户"}
                    </Badge>
                    <dl className="details">
                      <dt>账户状态</dt>
                      <dd>已启用</dd>
                      <dt>所属组</dt>
                      <dd>{groupOf(session.user.groupId)}</dd>
                    </dl>
                    <Button icon={LogOut} onClick={() => void logout()}>
                      退出当前账户
                    </Button>
                  </section>
                  <PasswordChange
                    session={session}
                    onAuthError={handleError}
                    changed={() => {
                      clear();
                      notify("密码已修改，请使用新密码重新登录。");
                    }}
                  />
                </div>
              </div>
              <div
                role="tabpanel"
                id="settings-panel-models"
                aria-labelledby="settings-tab-models"
                hidden={settingsTab !== "models"}
                tabIndex={0}
              >
                {modelsVisited && (
                  <ModelManagement
                    session={session}
                    notify={notify}
                    onAuthError={handleError}
                  />
                )}
              </div>
              {settingsTab === "usage" && <div role="tabpanel" id="settings-panel-usage" aria-labelledby="settings-tab-usage" tabIndex={0}>
                <AutoLlmUsage session={session} onAuthError={handleError} />
              </div>}
              {admin && settingsTab === "globalAgents" && <div role="tabpanel" id="settings-panel-globalAgents" aria-labelledby="settings-tab-globalAgents" tabIndex={0}>
                <CodexPersonalization session={session} owner={session.user.id} platform />
              </div>}
            </div>
          )}

          {page !== "codexChat" && (
            <footer className="page-footer">
              <span>
                HappyNewMah <i />让 AI 的工作，更有条理。
              </span>
              <span>工作空间 · v0.3</span>
            </footer>
          )}
        </main>
      </div>
      {usageOwner && admin && page === "users" && <AdminUsageDialog key={usageOwner.id} session={session} owner={usageOwner} onAuthError={handleError} close={() => setUsageOwner(null)} />}
      {dialog && (
        <Editor
          key={`${dialog.kind}:${dialog.user?.id || dialog.group?.id || "current"}`}
          dialog={dialog}
          session={session}
          data={data}
          close={() => setDialog(null)}
          done={async (message) => {
            await reload();
            setDialog(null);
            notify(message);
          }}
          onAuthError={handleError}
        />
      )}
      {toast && (
        <div className="toast" role="status">
          <CheckCircle2 size={17} />
          {toast}
          <button aria-label="关闭提示" onClick={() => setToast("")}>
            <X size={14} />
          </button>
        </div>
      )}
    </div>
    </PlatformEvents.Provider>
  );
}
