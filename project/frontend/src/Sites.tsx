import { useResourceRefresh } from "./resourceEvents";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import {
  Activity,
  ExternalLink,
  FileText,
  Globe,
  Play,
  Plus,
  Power,
  RefreshCw,
  RotateCw,
  Search,
  Settings2,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { api, ApiError, date, errorLabels, requestKey } from "./api";
import { Badge, Button, Empty } from "./components";
import type { Session } from "./types";

type Site = {
  id: string;
  ownerId: string;
  ownerName?: string;
  projectId: string;
  slug: string;
  hostname: string;
  url: string;
  port: number;
  enabled: boolean;
  command: string;
  autostart: boolean;
  version: number;
  desiredState: string;
  status: string;
  reachable: boolean;
  processState: string;
  lastError: string | null;
  observedAt: string | null;
  createdAt: string;
  updatedAt: string;
};
type Project = { id: string; name: string };
type ProjectListing = { projects: Project[]; hasMore: boolean };
const siteStates: Record<string, string> = {
  pending: "等待应用",
  running: "服务可达",
  stopped: "服务已停止",
  unreachable: "服务不可达",
  disabled: "发布已停用",
  unknown: "等待核对",
  deleting: "正在撤销",
  deleted: "已删除",
};
const processStates: Record<string, string> = {
  running: "运行中",
  stopped: "已停止",
  failed: "启动失败",
  unmanaged: "自行运行",
  unknown: "待核对",
};
const siteErrors: Record<string, string> = {
  SITE_UPSTREAM_UNREACHABLE: "应用端口暂不可达，请检查服务是否已经启动。",
  SITE_PROJECT_UNAVAILABLE: "项目目录暂不可用，请检查项目和运行环境。",
  SITE_PROCESS_FAILED: "托管进程启动失败，请查看运行日志。",
  SITE_PROCESS_EXITED: "托管进程已退出，请查看运行日志并检查启动命令。",
  SITE_PROCESS_LIMIT: "已达到可同时运行的托管应用数量上限，请先停止其他应用。",
  SITE_SUPERVISOR_UNAVAILABLE: "应用进程管理暂不可用，系统将继续核对。",
  SITE_POLICY_CONFLICT: "发布策略已更新，正在重新核对当前配置。",
  SITE_LOGS_UNAVAILABLE: "应用日志暂不可用，请稍后重新读取。",
  SITE_RUNTIME_UNAVAILABLE: "运行环境暂不可用，配置已保留，稍后自动核对。",
  SITE_SYNC_UNAVAILABLE: "站点配置尚未确认应用，系统会继续自动核对。",
  INVALID_SITE_OBSERVATION: "站点状态暂时无法核验，请稍后重新检查。",
  HOST_SITE_PROJECT_UNAVAILABLE: "所属项目暂不可用，请检查项目与运行环境。",
  HOST_SITE_NOT_FOUND: "站点尚未在运行环境确认，请稍后重新检查。",
};
const errorMessage = (code: string) =>
  siteErrors[code] ||
  siteErrors[code.replace(/^HOST_/, "")] ||
  errorLabels[code] ||
  code;

async function readProjects(session: Session, signal?: AbortSignal) {
  const projects: Project[] = [];
  let hasMore = true;
  while (hasMore) {
    const result = await api<ProjectListing>(
      `/api/codex/${session.user.id}/chat/projects?offset=${projects.length}`,
      session,
      { signal },
    );
    projects.push(...result.projects);
    hasMore = result.hasMore && result.projects.length > 0;
  }
  return projects;
}

export default function Sites({
  session,
  refreshVersion,
  onAuthError,
}: {
  session: Session;
  refreshVersion: number;
  onAuthError: (error: unknown) => void;
}) {
  const [sites, setSites] = useState<Site[] | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [scope, setScope] = useState<"mine" | "all">("mine");
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState("");
  const [editing, setEditing] = useState<Site | "new" | null>(null);
  const [deleting, setDeleting] = useState<Site | null>(null);
  const [logging, setLogging] = useState<Site | null>(null);
  const request = useRef(0);
  const admin = session.user.role === "admin";
  useEffect(() => {
    if (!admin && scope === "all") { setSites(null); setScope("mine"); }
  }, [admin, scope]);
  const canPublish =
    session.runtimeEnabled && session.policy.permissions.startProfile;
  const handleError = useCallback(
    (e: unknown) => {
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
      return (e as Error).message;
    },
    [onAuthError],
  );
  const load = useCallback(
    async (signal?: AbortSignal, quiet = false) => {
      const current = ++request.current;
      if (!quiet) setLoading(true);
      try {
        const result = await api<{ sites: Site[] }>(
          scope === "all" ? "/api/admin/sites" : "/api/sites",
          session,
          { signal },
        );
        if (current === request.current && !signal?.aborted) {
          setSites(result.sites);
          setError("");
        }
      } catch (e) {
        if (current === request.current && !signal?.aborted)
          setError(handleError(e));
      } finally {
        if (current === request.current && !signal?.aborted) setLoading(false);
      }
    },
    [scope, session, handleError],
  );
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => {
      controller.abort();
      request.current++;
    };
  }, [load, refreshVersion]);
  useEffect(() => {
    const controller = new AbortController();
    void readProjects(session, controller.signal)
      .then(setProjects)
      .catch((e: unknown) => {
        if (
          !controller.signal.aborted &&
          e instanceof ApiError &&
          e.status === 401
        )
          onAuthError(e);
      });
    return () => controller.abort();
  }, [session, onAuthError]);
  useResourceRefresh(["sites"], () => load(undefined, true),
    scope === "all" ? undefined : session.user.id,
    !busy && !editing && !deleting && !logging);
  useResourceRefresh(["chat"], async () => {
    try { setProjects(await readProjects(session)); }
    catch (error) { handleError(error); }
  }, session.user.id);

  async function act(
    site: Site,
    path: string,
    method: string,
    body: Record<string, unknown>,
    message: string,
  ) {
    setBusy(site.id);
    setError("");
    setNotice("");
    try {
      await api(path, session, { method, body });
      setNotice(message);
    } catch (e) {
      setError(handleError(e));
    } finally {
      await load(undefined, true);
      setBusy("");
    }
  }
  const visible = (sites || []).filter(
    (site) =>
      `${site.hostname} ${site.ownerName || ""} ${site.port}`
        .toLowerCase()
        .includes(search.toLowerCase()) &&
      (!filter || (filter === "enabled" ? site.enabled : !site.enabled)),
  );
  return (
    <section className="panel site-panel" aria-busy={loading}>
      <div className="panel-title site-panel-title">
        <div>
          <h2>公网访问入口</h2>
          <p>为容器里的 Web 应用分配域名，项目文件和发布配置持续保留。</p>
        </div>
        <Button
          primary
          icon={Plus}
          disabled={!canPublish || !!busy}
          onClick={() => {
            setNotice("");
            setEditing("new");
          }}
        >
          发布站点
        </Button>
      </div>
      {admin && (
        <div className="site-tabs" role="group" aria-label="站点查看范围">
          <button
            className={scope === "mine" ? "selected" : ""}
            aria-pressed={scope === "mine"}
            disabled={!!busy}
            onClick={() => {
              if (scope === "mine") return;
              setScope("mine");
              setSites(null);
              setNotice("");
            }}
          >
            我的站点
          </button>
          <button
            className={scope === "all" ? "selected" : ""}
            aria-pressed={scope === "all"}
            disabled={!!busy}
            onClick={() => {
              if (scope === "all") return;
              setScope("all");
              setSites(null);
              setNotice("");
            }}
          >
            全部站点
          </button>
        </div>
      )}
      <div className="site-toolbar">
        <label className="search-input">
          <Search size={17} />
          <input
            aria-label="搜索站点"
            placeholder="搜索域名、端口或所有者"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </label>
        <select
          aria-label="筛选站点发布状态"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        >
          <option value="">全部发布状态</option>
          <option value="enabled">已启用发布</option>
          <option value="disabled">已停用发布</option>
        </select>
        <Button
          icon={RefreshCw}
          disabled={loading || !!busy}
          onClick={() => void load()}
        >
          刷新
        </Button>
      </div>
      {!canPublish && (
        <p className="site-note">
          当前账户尚未启用运行环境或没有运行权限，可查看已有发布记录。
        </p>
      )}
      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button disabled={!!busy} onClick={() => void load()}>
            重新核对
          </button>
        </div>
      )}
      {notice && (
        <p className="site-notice" role="status">
          {notice}
        </p>
      )}
      {!sites && loading ? (
        <p className="site-note" role="status">
          正在核对站点配置…
        </p>
      ) : !sites ? null : !visible.length ? (
        <Empty
          icon={Globe}
          title={search || filter ? "没有匹配的站点" : "暂无发布站点"}
          description={
            search || filter
              ? "调整搜索或筛选条件后再试。"
              : "先在项目中启动 Web 服务，再选择项目、端口和域名发布。"
          }
        />
      ) : (
        <div className="site-list">
          {visible.map((site) => {
            const own = site.ownerId === session.user.id;
            const pending =
              ["deleting", "deleted"].includes(site.status) ||
              site.desiredState === "deleting";
            const disabled = !!busy || pending;
            const editable = own && canPublish && !disabled;
            const project = projects.find((p) => p.id === site.projectId);
            return (
              <article
                className="site-card"
                key={site.id}
                aria-label={site.hostname}
              >
                <div className="site-card-heading">
                  <div className="site-address">
                    <Globe size={20} aria-hidden="true" />
                    <div>
                      <h3>
                        <a
                          href={site.url}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          {site.hostname}
                          <ExternalLink size={13} aria-hidden="true" />
                        </a>
                      </h3>
                      <p>
                        {own
                          ? project?.name || "我的项目"
                          : site.ownerName || "其他用户"}
                        <span aria-hidden="true"> · </span>容器端口 {site.port}
                      </p>
                    </div>
                  </div>
                  <Badge
                    tone={
                      site.status === "running"
                        ? "green"
                        : site.lastError
                          ? "amber"
                          : "neutral"
                    }
                  >
                    {siteStates[site.status] || "等待核对"}
                  </Badge>
                </div>
                <dl className="site-facts">
                  <div>
                    <dt>发布配置</dt>
                    <dd>{site.enabled ? "已启用" : "已停用"}</dd>
                  </div>
                  <div>
                    <dt>应用进程</dt>
                    <dd>
                      {site.command ||
                      (!own &&
                        !["unmanaged", "unknown"].includes(site.processState))
                        ? `平台托管 · ${processStates[site.processState] || "待核对"}`
                        : !own && site.processState === "unknown"
                          ? "待核对"
                          : "自行运行"}
                    </dd>
                  </div>
                  <div>
                    <dt>最近检查</dt>
                    <dd>
                      {site.observedAt ? date(site.observedAt) : "尚未检查"}
                    </dd>
                  </div>
                </dl>
                {site.lastError && (
                  <p className="site-inline-error">
                    {errorMessage(site.lastError)}
                  </p>
                )}
                {pending && (
                  <p className="site-note">
                    正在确认撤销入口，完成后才会释放域名。
                  </p>
                )}
                <div className="site-card-actions">
                  {own && (
                    <>
                      <Button
                        icon={Activity}
                        disabled={disabled}
                        onClick={() =>
                          void act(
                            site,
                            `/api/sites/${site.id}/check`,
                            "POST",
                            {},
                            "站点状态已重新核对。",
                          )
                        }
                      >
                        检查
                      </Button>
                      <Button
                        icon={Settings2}
                        disabled={!editable}
                        onClick={() => setEditing(site)}
                      >
                        编辑
                      </Button>
                    </>
                  )}
                  {(own || admin) && (
                    <Button
                      icon={Power}
                      disabled={
                        disabled ||
                        (!own && !site.enabled) ||
                        (own && !canPublish && !site.enabled)
                      }
                      onClick={() =>
                        void act(
                          site,
                          own
                            ? `/api/sites/${site.id}`
                            : `/api/admin/sites/${site.id}`,
                          "PATCH",
                          {
                            version: site.version,
                            enabled: own ? !site.enabled : false,
                          },
                          site.enabled
                            ? "已提交停用，将核对公网入口是否已撤销。"
                            : "已提交发布，服务可达状态将自动核对。",
                        )
                      }
                    >
                      {site.enabled ? "停用发布" : "启用发布"}
                    </Button>
                  )}
                  {own && site.command && (
                    <>
                      <Button
                        icon={site.processState === "running" ? Square : Play}
                        disabled={!editable || !site.enabled}
                        onClick={() =>
                          void act(
                            site,
                            `/api/sites/${site.id}/process`,
                            "POST",
                            {
                              version: site.version,
                              action:
                                site.processState === "running"
                                  ? "stop"
                                  : "start",
                            },
                            "进程操作已提交，执行状态将自动核对。",
                          )
                        }
                      >
                        {site.processState === "running"
                          ? "停止应用"
                          : "启动应用"}
                      </Button>
                      <Button
                        icon={RotateCw}
                        disabled={!editable || !site.enabled}
                        onClick={() =>
                          void act(
                            site,
                            `/api/sites/${site.id}/process`,
                            "POST",
                            { version: site.version, action: "restart" },
                            "应用重启已提交，执行状态将自动核对。",
                          )
                        }
                      >
                        重启应用
                      </Button>
                      <Button
                        icon={FileText}
                        disabled={disabled}
                        onClick={() => setLogging(site)}
                      >
                        日志
                      </Button>
                    </>
                  )}
                  {own && (
                    <Button
                      icon={Trash2}
                      disabled={disabled}
                      onClick={() => setDeleting(site)}
                    >
                      删除
                    </Button>
                  )}
                </div>
                {!own && (
                  <p className="site-note">
                    管理员可查看和停用该入口，应用操作由所有者管理。
                  </p>
                )}
              </article>
            );
          })}
        </div>
      )}
      <p className="site-note site-public-note">
        站点启用后面向公网开放。应用的账户登录和内容权限由项目自行管理；停用发布会保留域名与配置。
      </p>
      {editing && (
        <SiteEditor
          key={editing === "new" ? "new" : editing.id}
          site={editing === "new" ? null : editing}
          session={session}
          close={() => setEditing(null)}
          saved={async (message) => {
            setEditing(null);
            setNotice(message);
            await load(undefined, true);
          }}
          handleError={handleError}
        />
      )}
      {deleting && (
        <DeleteSite
          site={deleting}
          session={session}
          close={() => setDeleting(null)}
          saved={async (deleted) => {
            setDeleting(null);
            setNotice(
              deleted
                ? "站点已删除，域名已释放。项目文件保持保留。"
                : "删除请求已保存，正在确认撤销入口，域名暂时保留。",
            );
            await load(undefined, true);
          }}
          handleError={handleError}
        />
      )}
      {logging && (
        <SiteLogs
          site={logging}
          session={session}
          close={() => setLogging(null)}
          handleError={handleError}
        />
      )}
    </section>
  );
}

function SiteModal({
  title,
  close,
  busy = false,
  children,
  wide = false,
}: {
  title: string;
  close: () => void;
  busy?: boolean;
  children: ReactNode;
  wide?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const heading = useRef(`site-dialog-${requestKey()}`);
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return (
    <dialog
      ref={ref}
      className={`modal site-modal${wide ? " site-log-modal" : ""}`}
      aria-labelledby={heading.current}
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) close();
      }}
    >
      <div className="modal-header">
        <h2 id={heading.current}>{title}</h2>
        <button
          type="button"
          className="icon-button"
          disabled={busy}
          aria-label={`关闭${title}`}
          onClick={close}
        >
          <X size={18} />
        </button>
      </div>
      {children}
    </dialog>
  );
}

function SiteEditor({
  site,
  session,
  close,
  saved,
  handleError,
}: {
  site: Site | null;
  session: Session;
  close: () => void;
  saved: (message: string) => Promise<void>;
  handleError: (e: unknown) => string;
}) {
  const [current, setCurrent] = useState(site);
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState(site?.projectId || "");
  const [slug, setSlug] = useState(site?.slug || "");
  const [port, setPort] = useState(String(site?.port || 3000));
  const [command, setCommand] = useState(site?.command || "");
  const [autostart, setAutostart] = useState(site?.autostart || false);
  const [enabled, setEnabled] = useState(site?.enabled ?? true);
  const [busy, setBusy] = useState(false);
  const [loadingProjects, setLoadingProjects] = useState(true);
  const [error, setError] = useState("");
  const [projectError, setProjectError] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const creationId = useRef(requestKey());
  const loadProjects = useCallback(
    async (signal?: AbortSignal) => {
      setLoadingProjects(true);
      setProjectError("");
      try {
        const list = await readProjects(session, signal);
        if (!signal?.aborted) setProjects(list);
      } catch (e) {
        if (!signal?.aborted) setProjectError(handleError(e));
      } finally {
        if (!signal?.aborted) setLoadingProjects(false);
      }
    },
    [session, handleError],
  );
  useEffect(() => {
    const controller = new AbortController();
    void loadProjects(controller.signal);
    return () => controller.abort();
  }, [loadProjects]);
  async function reread() {
    setBusy(true);
    setError("");
    try {
      const result = await api<{ site: Site }>(
        `/api/sites/${current?.id || creationId.current}`,
        session,
      );
      setCurrent(result.site);
      setProjectId(result.site.projectId);
      setSlug(result.site.slug);
      setPort(String(result.site.port));
      setCommand(result.site.command);
      setAutostart(result.site.autostart);
      setEnabled(result.site.enabled);
      setUncertain(false);
    } catch (e) {
      if (!current && e instanceof ApiError && e.status === 404) {
        setUncertain(false);
        setError("尚未发现该发布记录，可以继续填写并提交。");
      } else setError(handleError(e));
    } finally {
      setBusy(false);
    }
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    // Read the native form before busy disables its fieldset. Browser autofill
    // and IME commits may update a control before React receives onChange.
    const form = new FormData(event.currentTarget);
    const submittedCommand = String(form.get("command") || "").trim();
    const submittedEnabled = form.has("enabled");
    setError("");
    if (new TextEncoder().encode(submittedCommand).length > 2048) {
      setError("启动命令超过 2048 字节，请缩短命令后再保存。");
      return;
    }
    setBusy(true);
    const body: Record<string, unknown> = {
      projectId: String(form.get("projectId") || ""),
      slug: String(form.get("slug") || ""),
      port: Number(form.get("port")),
      command: submittedCommand,
      enabled: submittedEnabled,
      autostart: !!submittedCommand && form.has("autostart"),
      ...(current ? { version: current.version } : { id: creationId.current }),
    };
    try {
      await api<{ site: Site }>(
        current ? `/api/sites/${current.id}` : "/api/sites",
        session,
        { method: current ? "PATCH" : "POST", body },
      );
      await saved(
        submittedEnabled
          ? "站点配置已保存，入口与应用状态将自动核对。"
          : "站点配置已保存，当前发布处于停用状态。",
      );
    } catch (e) {
      setError(handleError(e));
      if (
        e instanceof ApiError &&
        (e.status === 0 || e.status === 409 || e.status >= 500)
      )
        setUncertain(true);
    } finally {
      setBusy(false);
    }
  }
  return (
    <SiteModal
      title={current ? "编辑站点" : "发布站点"}
      close={close}
      busy={busy}
    >
      <form onSubmit={submit}>
        <fieldset
          className="form-fields"
          disabled={busy || uncertain || loadingProjects}
        >
          <label>
            所属项目
            <select
              name="projectId"
              required
              value={projectId}
              disabled={loadingProjects || !!projectError}
              onChange={(e) => setProjectId(e.target.value)}
            >
              <option value="">
                {loadingProjects ? "正在读取项目…" : "请选择项目"}
              </option>
              {projects.map((p) => (
                <option value={p.id} key={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
            <small>仅能发布自己运行环境中的项目。</small>
          </label>
          {!loadingProjects && !projectError && !projects.length && (
            <p className="site-note">还没有项目，请先在聊天侧栏创建项目。</p>
          )}
          {projectError && (
            <div className="form-error" role="alert">
              {projectError}
              <Button onClick={() => void loadProjects()}>重新读取项目</Button>
            </div>
          )}
          <label>
            站点名称
            <input
              name="slug"
              value={slug}
              required
              minLength={1}
              maxLength={63}
              pattern={"[a-z0-9]([a-z0-9\\-]{0,61}[a-z0-9])?"}
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              autoComplete="off"
              onChange={(e) => setSlug(e.target.value)}
              placeholder="例如 my-app"
            />
            <small>
              小写字母、数字和中划线，首尾不能是中划线，名称全平台唯一。
            </small>
          </label>
          <p className="site-domain-preview" aria-live="polite">
            https://<strong>{slug || "站点名称"}</strong>.site.hnm.151051.xyz
          </p>
          <label>
            容器内服务端口
            <input
              name="port"
              type="number"
              required
              min={1024}
              max={65535}
              step={1}
              value={port}
              onChange={(e) => setPort(e.target.value)}
            />
            <small>
              填写应用实际监听的端口，平台自动定位所属容器；管理端口不可用于发布。
            </small>
          </label>
          <label>
            应用启动命令（可选）
            <textarea
              name="command"
              rows={3}
              maxLength={2048}
              value={command}
              spellCheck={false}
              placeholder="例如 python -m http.server 3000 --bind 127.0.0.1"
              onChange={(e) => {
                setCommand(e.target.value);
                if (!e.target.value.trim()) setAutostart(false);
              }}
            />
            <small>
              留空时只转发已运行的服务。填写后在所选项目目录内托管进程，可查看日志并控制启停；最多
              2048 字节，勿填写密码或密钥。
            </small>
          </label>
          <label className="site-checkbox">
            <input
              type="checkbox"
              name="autostart"
              checked={autostart}
              disabled={!command.trim()}
              onChange={(e) => setAutostart(e.target.checked)}
            />
            <span>
              随运行环境启动应用
              <small>需填写启动命令，关闭后可手动启动托管进程。</small>
            </span>
          </label>
          <label className="site-checkbox">
            <input
              type="checkbox"
              name="enabled"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            <span>
              启用公网发布<small>停用时保留域名与配置，并撤销访问入口。</small>
            </span>
          </label>
          <div className="confirmation-note">
            启用后任何人均可通过站点域名访问。请在应用中自行保护账户、业务数据和敏感接口。
          </div>
        </fieldset>
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        {uncertain && (
          <p className="site-note">
            本次请求结果需要核对，请先读取最新配置。核对时会更新表单内容。
          </p>
        )}
        <div className="modal-footer">
          <Button disabled={busy} onClick={close}>
            取消
          </Button>
          {uncertain ? (
            <Button primary disabled={busy} onClick={() => void reread()}>
              读取最新配置
            </Button>
          ) : (
            <Button
              primary
              type="submit"
              disabled={
                busy || loadingProjects || !!projectError || !projects.length
              }
            >
              {busy
                ? "正在保存…"
                : current || !enabled
                  ? "保存配置"
                  : "保存并发布"}
            </Button>
          )}
        </div>
      </form>
    </SiteModal>
  );
}

function DeleteSite({
  site,
  session,
  close,
  saved,
  handleError,
}: {
  site: Site;
  session: Session;
  close: () => void;
  saved: (deleted: boolean) => Promise<void>;
  handleError: (e: unknown) => string;
}) {
  const [confirmation, setConfirmation] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (confirmation !== site.slug) return;
    setBusy(true);
    setError("");
    try {
      const result = await api<{ deleted: boolean }>(
        `/api/sites/${site.id}`,
        session,
        { method: "DELETE", body: { version: site.version } },
      );
      await saved(result.deleted);
    } catch (e) {
      setError(handleError(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <SiteModal title="删除站点" close={close} busy={busy}>
      <form onSubmit={submit}>
        <fieldset className="form-fields" disabled={busy}>
          <p className="site-note">
            删除会撤销 {site.hostname}{" "}
            的公网入口，并在确认撤销后释放名称。平台托管的应用会停止，项目文件会保留。
          </p>
          <label>
            输入站点名称「{site.slug}」确认删除
            <input
              name="confirmation"
              autoComplete="off"
              required
              value={confirmation}
              onChange={(e) => setConfirmation(e.target.value)}
            />
          </label>
        </fieldset>
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        <div className="modal-footer">
          <Button disabled={busy} onClick={close}>
            取消
          </Button>
          <Button
            primary
            type="submit"
            disabled={busy || confirmation !== site.slug}
          >
            {busy ? "正在撤销…" : "确认删除"}
          </Button>
        </div>
      </form>
    </SiteModal>
  );
}

function SiteLogs({
  site,
  session,
  close,
  handleError,
}: {
  site: Site;
  session: Session;
  close: () => void;
  handleError: (e: unknown) => string;
}) {
  const [logs, setLogs] = useState("");
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const load = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError("");
      try {
        const result = await api<{ logs: string; truncated: boolean }>(
          `/api/sites/${site.id}/logs`,
          session,
          { signal },
        );
        if (!signal?.aborted) {
          setLogs(result.logs);
          setTruncated(result.truncated);
        }
      } catch (e) {
        if (!signal?.aborted) setError(handleError(e));
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [site.id, session, handleError],
  );
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);
  return (
    <SiteModal title="应用运行日志" close={close} wide>
      <p className="site-note">
        {site.hostname}
        {truncated ? " · 仅显示最近部分日志" : ""}
      </p>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
      <pre className="site-log" tabIndex={0} aria-label="应用日志">
        {logs || (loading ? "正在读取日志…" : "暂无运行日志。")}
      </pre>
      <div className="modal-footer">
        <Button icon={RefreshCw} disabled={loading} onClick={() => void load()}>
          刷新日志
        </Button>
        <Button onClick={close}>关闭</Button>
      </div>
    </SiteModal>
  );
}
