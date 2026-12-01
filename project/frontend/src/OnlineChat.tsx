import { useResourceRefresh } from "./resourceEvents";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import Markdown from "react-markdown";
import { chatFileLink } from "./chatFileLinks";
import remarkGfm from "remark-gfm";
import remarkBreaks from "remark-breaks";
import DeviceAuthorizationWait from "./DeviceAuthorizationWait";
import {
  SquarePen,
  ArrowUp,
  ArrowUpRight,
  Code2,
  LayoutGrid,
  Search,
  PanelLeft,
  X,
  LoaderCircle,
  Square,
  Folder,
  Plus,
  Pin,
  PinOff,
  Pencil,
  Archive,
  ArchiveRestore,
  Trash2,
  Info,
} from "lucide-react";
import { api, ApiError, isConnectionError, requestKey } from "./api";
import type { Profile, Session } from "./types";
import { readChatHistory } from "./chatHistory";
import { ChatTextPlayback } from "./chatTextPlayback";

type Message = {
  id: string;
  role: "user" | "assistant";
  text: string;
  turnId?: string;
  optimistic?: boolean;
};
type Conversation = {
  id: string;
  aliasIds?: string[];
  profileId: string;
  title: string;
  source: string;
  messageCount: number;
  projectId?: string | null;
  projectPath?: string;
  workspace?: string;
  archived?: boolean;
  pinned?: boolean;
  titleCustom?: boolean;
  lastRun?: Run | null;
  messages: Message[];
};
type Project = {
  id: string;
  name: string;
  workspace: string;
  sessionCount: number;
};
type ProjectListing = { projects: Project[]; hasMore: boolean };
type Run = {
  requestId: string;
  sessionId: string;
  state: string;
  turnId?: string;
  error?: { code: string; message: string };
};
type Approval = {
  id: string;
  kind: string;
  description: string;
  canApprove?: boolean;
};
type Event = {
  seq: number;
  type: string;
  text?: string;
  name?: string;
  state?: string;
  start?: boolean;
};
type Update = Run & {
  events: Event[];
  cursor: number;
  hasMore: boolean;
  approvals?: Approval[];
};
type Listing = {
  syncPending?: boolean;
  sessions: Omit<Conversation, "profileId" | "messages">[];
  hasMore: boolean;
  activeRun: Run | null;
  activeRuns?: Run[];
};
type History = {
  syncPending?: boolean;
  sessionId: string;
  messages: Message[];
  nextOffset: number | string;
  hasMore: boolean;
  lastRun?: Run | null;
  pageOffset?: number | string;
  coveredOffsets?: (number | string)[];
  loadingMore?: boolean;
};
const reconciliationNotice = "正在核对这次任务的最终状态。可稍后刷新查看，请勿重复提交原消息。";
const terminal = (state: string) =>
  ["completed", "failed", "interrupted", "reconciliation_required"].includes(
    state,
  );
function RunFailure({ run }: { run: Run }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const message = run.error?.message || "上次任务执行失败，请核对历史和已执行操作后继续。";
  return (
    <>
      <div className="chat-service-error chat-run-failure" role="alert">
        <span>{message}</span>
        <button
          ref={trigger}
          type="button"
          className="icon-button"
          aria-label="查看错误明细"
          aria-haspopup="dialog"
          title="查看错误明细"
          onClick={() => dialog.current?.showModal()}
        >
          <Info size={18} aria-hidden="true" />
        </button>
      </div>
      <dialog
        ref={dialog}
        className="modal chat-error-dialog"
        aria-labelledby={`chat-error-title-${run.requestId}`}
        onClose={() => trigger.current?.focus()}
      >
        <h2 id={`chat-error-title-${run.requestId}`}>错误明细</h2>
        <dl className="chat-error-details">
          <dt>错误描述</dt><dd>{message}</dd>
          <dt>错误代码</dt><dd><code>{run.error?.code || "未记录"}</code></dd>
          <dt>任务编号</dt><dd><code>{run.requestId}</code></dd>
          <dt>会话编号</dt><dd><code>{run.sessionId}</code></dd>
          {run.turnId && <><dt>轮次编号</dt><dd><code>{run.turnId}</code></dd></>}
        </dl>
        <p className="modal-description">此记录保留了错误摘要，未保存底层服务的原始响应。可将任务编号提供给管理员排查。继续前请核对历史消息和已执行操作。</p>
        <div className="modal-footer">
          <button type="button" className="button" autoFocus onClick={() => dialog.current?.close()}>关闭</button>
        </div>
      </dialog>
    </>
  );
}
function RunProgress({ run, progress }: { run: Run; progress: string }) {
  const [startedAt] = useState(() => {
    const key = `codex-run-start:${run.requestId}`;
    const now = Date.now();
    try {
      const saved = Number(sessionStorage.getItem(key));
      if (saved > 0 && saved <= now) return saved;
      sessionStorage.setItem(key, String(now));
    } catch { /* Storage may be unavailable. */ }
    return now;
  });
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const seconds = Math.max(0, Math.floor((now - startedAt) / 1000));
  const elapsed = seconds >= 3600
    ? `${Math.floor(seconds / 3600)}小时${Math.floor(seconds % 3600 / 60)}分${seconds % 60}秒`
    : seconds >= 60 ? `${Math.floor(seconds / 60)}分${seconds % 60}秒` : `${seconds}秒`;
  return (
    <div className="chat-demo-pending" role="status">
      <div className="chat-progress-line">
        <LoaderCircle size={16} className="spin" />
        <span>{progress || (run.state === "queued" ? "正在排队，等待助手处理…" : "助手正在处理…")}</span>
      </div>
      <small>已用时 {elapsed}</small>
    </div>
  );
}
const hasConversation = (s: Pick<Conversation, "messageCount" | "messages">) =>
  s.messageCount > 0 || s.messages.some((m) => m.role === "user");
const nativePath = (path: string) => `${path}${path.includes("?") ? "&" : "?"}nativeIds=true`;
function chatApi<T>(path: string, session: Session, options?: Parameters<typeof api>[2]): Promise<T> {
  return api<T>(nativePath(path), session, options);
}
function rememberedContext(owner: string) {
  try {
    const value = JSON.parse(
      sessionStorage.getItem(`codex-chat:${owner}`) || "null",
    );
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

type Assistant = Pick<Profile, "id" | "displayName" | "status" | "avatarIcon">;
export default function OnlineChat({
  profiles,
  session,
  onAuthError,
  onServiceError,
  onSessionError,
  retryRef,
  platformHistory = false,
  runtimeOffline = false,
  readOnly = false,
  canSend = true,
  modelName,
  modelScope,
  modelChoices = [],
}: {
  profiles: Assistant[];
  session: Session;
  onAuthError: (error: unknown) => void;
  onServiceError: (message: string) => void;
  onSessionError: (message: string) => void;
  retryRef: React.MutableRefObject<(() => void) | null>;
  platformHistory?: boolean;
  runtimeOffline?: boolean;
  readOnly?: boolean;
  canSend?: boolean;
  modelName?: string;
  modelScope?: string;
  modelChoices?: string[];
}) {
  const readPath = (path: string) => platformHistory ? `${path}&store=platform` : path;
  const [catalogPending, setCatalogPending] = useState(false);
  const [pendingHistory, setPendingHistory] = useState<Record<string, boolean>>({});
  const remembered = useRef(rememberedContext(profiles[0]?.id || ""));
  const [effort, setEffort] = useState("medium");
  const [modelChoice, setModelChoice] = useState("");
  useEffect(() => { setModelChoice(""); }, [modelScope]);
  const selectedModel = modelChoices.includes(modelChoice)
    ? modelChoice : modelChoices.includes(modelName || "") ? modelName! : modelChoices[0];
  const [sessionSearch, setSessionSearch] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const historyToggle = useRef<HTMLButtonElement>(null);
  const historyPanel = useRef<HTMLElement>(null);
  const [selected, setSelected] = useState("");
  const [active, setActive] = useState<Record<string, string>>(() =>
    remembered.current.sessionId && profiles[0]
      ? { [profiles[0].id]: remembered.current.sessionId }
      : {},
  );
  const [sessions, setSessions] = useState<Conversation[]>([]);
  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;
  const listingRequests = useRef(new Map<string, { promise: Promise<void>; dirty: boolean }>());
  const [archiveView, setArchiveView] = useState(false);
  const archiveViewRef = useRef(false);
  const listingVersion = useRef(0);
  const [manageTarget, setManageTarget] = useState<Conversation | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [managing, setManaging] = useState(false);
  const [manageError, setManageError] = useState("");
  const manageDialog = useRef<HTMLDialogElement>(null);
  const cancelSessionAction = useRef<HTMLButtonElement>(null);
  const sessionActionTrigger = useRef<HTMLElement | null>(null);
  const [contextMenu, setContextMenu] = useState<{ target: Conversation; x: number; y: number } | null>(null);
  const [renameTarget, setRenameTarget] = useState<Conversation | null>(null);
  const [renameTitle, setRenameTitle] = useState("");
  const renameDialog = useRef<HTMLDialogElement>(null);
  const touchTimer = useRef<number | undefined>(undefined);
  const longPressed = useRef(false);
  useEffect(() => { if (renameTarget) renameDialog.current?.showModal(); }, [renameTarget]);
  useEffect(() => {
    if (!contextMenu) return;
    document.querySelector<HTMLButtonElement>(".session-context-menu button")?.focus();
    const dismiss = () => setContextMenu(null);
    const key = (event: KeyboardEvent) => { if (event.key === "Escape") dismiss(); };
    window.addEventListener("pointerdown", dismiss);
    window.addEventListener("keydown", key);
    window.addEventListener("resize", dismiss);
    return () => { window.removeEventListener("pointerdown", dismiss); window.removeEventListener("keydown", key); window.removeEventListener("resize", dismiss); };
  }, [contextMenu]);
  useEffect(() => {
    if (manageTarget) manageDialog.current?.showModal();
  }, [manageTarget]);
  useEffect(() => {
    if (confirmDelete) cancelSessionAction.current?.focus();
  }, [confirmDelete]);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [runs, setRuns] = useState<Record<string, Run>>({});
  const [playing, setPlaying] = useState<Record<string, string>>({});
  const playbacks = useRef(new Map<string, { profileId: string; sessionId: string; starting: boolean }>());
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [progress, setProgress] = useState<Record<string, string>>({});
  const [approvals, setApprovals] = useState<Record<string, Approval[]>>({});
  const [deciding, setDeciding] = useState(false);
  const [loading, setLoading] = useState(false);
  const [creating, setCreating] = useState(false);
  const [projectTarget, setProjectTarget] = useState<Assistant | null>(null);
  const [projectName, setProjectName] = useState("");
  const [projects, setProjects] = useState<Project[]>([]);
  const [moreProjects, setMoreProjects] = useState(false);
  const [scope, setScope] = useState<string | null>(
    remembered.current.projectId || null,
  );
  const [projectError, setProjectError] = useState("");
  const projectDialog = useRef<HTMLDialogElement>(null);
  const projectRequest = useRef<{ id: string; name: string } | null>(null);
  const sessionRequests = useRef(new Map<string, string>());
  useEffect(() => {
    if (projectTarget) projectDialog.current?.showModal();
  }, [projectTarget]);
  const [more, setMore] = useState<Record<string, boolean>>({});
  const [history, setHistory] = useState<
    Record<string, { offset: number | string; more: boolean }>
  >({});
  const mounted = useRef(true);
  const controllers = useRef(new Set<AbortController>());
  const watching = useRef(new Set<string>());
  const sending = useRef(new Set<string>());
  const retries = useRef(
    new Map<string, { id: string; text: string; effort: string; model?: string }>(),
  );
  const generation = useRef(0);
  const messagesPane = useRef<HTMLDivElement>(null);
  const historyStart = useRef<HTMLDivElement>(null);
  const messageRequests = useRef(new Map<string, Promise<void>>());
  const historyReaders = useRef(new Map<string, Set<symbol>>());
  const historyRef = useRef(history);
  const [historyLoading, setHistoryLoading] = useState<Record<string, boolean>>(
    {},
  );
  const [historyFailures, setHistoryFailures] = useState<
    Record<string, { retryAt: number; attempts: number; message: string }>
  >({});
  const historyFailuresRef = useRef(historyFailures);
  const stickToBottom = useRef(true);
  const displayedSession = useRef<string | undefined>(undefined);
  const pendingPrepend = useRef<{
    sid: string;
    anchor?: Element;
    top: number;
    short: boolean;
  } | null>(null);
  const profile = profiles.find((p) => p.id === selected) || profiles[0];
  const profileId = profile?.id;
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const current = sessions.find(
    (s) =>
      s.profileId === profileId &&
      !!s.archived === archiveView &&
      s.id === active[profileId] &&
      (s.projectId || null) === scope,
  );
  const currentId = current?.id;
  const visibleSession = useRef(currentId);
  visibleSession.current = currentId;
  const draftKey = currentId || `new:${scope || "chat"}`;
  const input = drafts[draftKey] || "";
  const activeProject = projects.find(
    (p) => p.id === (current?.projectId || scope),
  );
  const run = currentId ? runs[currentId] : undefined;
  const backendBusy = !!(run && !terminal(run.state));
  const busy = backendBusy || !!(run && playing[currentId || ""] === run.requestId);
  const base = (id: string) => `/api/codex/${id}/chat`;
  const report = (id: string, error: unknown, background = false, service = false) => {
    if (!mounted.current || (error as Error).name === "AbortError") return;
    if (background && isConnectionError(error)) return;
    if (service && error instanceof ApiError && error.code === "CODEX_CHAT_UNAVAILABLE") {
      onServiceError(error.message);
      return;
    }
    setErrors((old) => ({ ...old, [id]: (error as Error).message }));
    if (error instanceof ApiError && error.status === 401) onAuthError(error);
  };
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      controllers.current.forEach((c) => c.abort());
    };
  }, []);
  useLayoutEffect(() => {
    const pane = messagesPane.current;
    if (!pane) return;
    if (displayedSession.current !== currentId) {
      displayedSession.current = currentId;
      stickToBottom.current = true;
    }
    const prepend = pendingPrepend.current;
    pendingPrepend.current = null;
    if (prepend && prepend.sid === currentId) {
      if (prepend.short) pane.scrollTop = pane.scrollHeight;
      else if (prepend.anchor?.isConnected)
        pane.scrollTop +=
          prepend.anchor.getBoundingClientRect().top - prepend.top;
    } else if (stickToBottom.current) pane.scrollTop = pane.scrollHeight;
  }, [currentId, current?.messages, historyLoading[currentId || ""]]);

  useEffect(() => {
    const pane = messagesPane.current;
    const start = historyStart.current;
    if (
      !pane ||
      !start ||
      !profileId ||
      !currentId ||
      !history[currentId]?.more ||
      historyLoading[currentId]
    )
      return;
    const failure = historyFailures[currentId];
    if (failure?.retryAt === Infinity) return;
    let observer: IntersectionObserver | undefined;
    const observe = () => {
      observer = new IntersectionObserver(
        ([entry]) => {
          if (entry.isIntersecting)
            void loadMessages(
              profileId,
              currentId,
              history[currentId].offset,
            ).catch((e) => report(profileId, e, true));
        },
        { root: pane, rootMargin: "160px 0px 0px", threshold: 0 },
      );
      observer.observe(start);
    };
    const timer = window.setTimeout(
      observe,
      Math.max(0, (failure?.retryAt || 0) - Date.now()),
    );
    // ResizeObserver also handles a taller viewport or a shorter composer.
    const resize = new ResizeObserver(() => {
      observer?.unobserve(start);
      observer?.observe(start);
    });
    resize.observe(pane);
    return () => {
      clearTimeout(timer);
      observer?.disconnect();
      resize.disconnect();
    };
  }, [
    profileId,
    currentId,
    history[currentId || ""],
    historyLoading[currentId || ""],
    historyFailures[currentId || ""],
  ]);

  useEffect(() => {
    if (!profileId || loading || (!current && active[profileId])) return;
    try {
      sessionStorage.setItem(
        `codex-chat:${profileId}`,
        JSON.stringify({
          projectId: scope,
          sessionId: archiveView ? null : currentId || null,
        }),
      );
    } catch {
      /* Storage may be unavailable in private sessions. */
    }
  }, [scope, currentId, loading, profileId, archiveView]);

  useEffect(() => {
    if (composerInput.current) {
      composerInput.current.style.height = "auto";
      composerInput.current.style.height = `${Math.min(composerInput.current.scrollHeight, 160)}px`;
    }
  }, [input]);
  useEffect(() => {
    if (!historyOpen) return;
    const panel = historyPanel.current;
    panel?.querySelector<HTMLButtonElement>("button")?.focus();
    const keyboard = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setHistoryOpen(false);
        historyToggle.current?.focus();
      }
      if (e.key === "Tab" && panel) {
        const items = [
          ...panel.querySelectorAll<HTMLElement>(
            "button:not(:disabled), input",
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
    document.addEventListener("keydown", keyboard);
    return () => document.removeEventListener("keydown", keyboard);
  }, [historyOpen]);
  const closeHistory = () => {
    setHistoryOpen(false);
    historyToggle.current?.focus();
  };
  const useSuggestion = (text: string) => {
    setDrafts((old) => ({ ...old, [draftKey]: text }));
    composerInput.current?.focus();
  };
  const welcome = (
    <div className="chat-demo-welcome">
      <span className="workspace-welcome-mark">
        <Code2 size={31} strokeWidth={1.5} />
      </span>
      <span className="workspace-welcome-kicker">你的 Codex 工作空间</span>
      <h2>
        {activeProject
          ? `开始${activeProject.name}的对话`
          : "今天，想一起完成什么？"}
      </h2>
      <p>
        {activeProject
          ? "发送消息，在项目中继续工作。项目内的会话共用文件。"
          : "写代码、理思路、打磨细节。从一个问题开始，接着把它做好。"}
      </p>
      <div className="workspace-suggestions">
        {[
          {
            icon: Code2,
            title: "读懂一个项目",
            description: "梳理代码结构，找到下一步",
            prompt: "帮我梳理这个项目的代码结构和主要页面。",
          },
          {
            icon: LayoutGrid,
            title: "打磨一个页面",
            description: "从布局、层级到交互细节",
            prompt: "帮我检查页面布局、信息层级和表单交互。",
          },
          {
            icon: SquarePen,
            title: "拆解一个想法",
            description: "把需求变成可执行的计划",
            prompt: "帮我把产品想法拆解成一份开发计划。",
          },
        ].map(({ icon: Icon, title, description, prompt }) => (
          <button
            key={title}
            type="button"
            disabled={
              archiveView || readOnly || !canSend || busy || creating || loading
            }
            onClick={() => useSuggestion(prompt)}
          >
            <span>
              <Icon size={20} strokeWidth={1.6} />
              <ArrowUpRight size={15} />
            </span>
            <strong>{title}</strong>
            <small>{description}</small>
          </button>
        ))}
      </div>
    </div>
  );
  async function loadProjects(id: string, offset = 0) {
    const value = await chatApi<ProjectListing>(
      readPath(`${base(id)}/projects?offset=${offset}`),
      session,
    );
    if (!mounted.current) return;
    setProjects((old) =>
      offset
        ? [
            ...old.filter((p) => !value.projects.some((v) => v.id === p.id)),
            ...value.projects,
          ]
        : [
            ...value.projects,
            ...old.filter((p) => !value.projects.some((v) => v.id === p.id)),
          ],
    );
    setMoreProjects(value.hasMore);
  }
  async function loadList(id: string, offset = 0): Promise<void> {
    const key = `${id}:${listingVersion.current}:${archiveViewRef.current}:${offset}`;
    const pending = listingRequests.current.get(key);
    if (pending) {
      pending.dirty = true;
      return pending.promise;
    }
    const entry = { promise: Promise.resolve(), dirty: false };
    listingRequests.current.set(key, entry);
    entry.promise = (async () => {
      do {
        entry.dirty = false;
        await readList(id, offset);
      } while (entry.dirty && mounted.current && key ===
        `${id}:${listingVersion.current}:${archiveViewRef.current}:${offset}`);
    })();
    try { await entry.promise; onServiceError(""); }
    finally { listingRequests.current.delete(key); }
  }
  async function readList(id: string, offset = 0) {
    const archived = archiveViewRef.current;
    const version = listingVersion.current;
    let value = await chatApi<Listing>(
      readPath(`${base(id)}/sessions?offset=${offset}&archived=${archived}`), session);
    // Keep the already loaded listing window, including older pages, while
    // removing archived/deleted entries using the canonical server snapshot.
    const count = sessionsRef.current.filter((s) => s.profileId === id).length;
    while (!offset && value.hasMore && value.sessions.length < count) {
      if (!mounted.current || version !== listingVersion.current) return;
      const next = await chatApi<Listing>(
        readPath(`${base(id)}/sessions?offset=${value.sessions.length}&archived=${archived}`), session);
      if (!next.sessions.length) break;
      value = { ...value, sessions: [...value.sessions, ...next.sessions], hasMore: next.hasMore };
    }
    if (
      !mounted.current ||
      version !== listingVersion.current ||
      archived !== archiveViewRef.current
    )
      return;
    setSessions((old) => {
      const incoming = value.sessions.map((s) => ({
        ...s,
        profileId: id,
        messages:
          old.find((o) => o.profileId === id && (o.id === s.id || s.aliasIds?.includes(o.id)))?.messages || [],
      }));
      return [
        ...old.filter(
          (s) =>
            s.profileId !== id ||
            (offset > 0 && !incoming.some((n) => n.id === s.id)),
        ),
        ...incoming,
      ];
    });
    if (
      version !== listingVersion.current ||
      archived !== archiveViewRef.current
    )
      return;
    setCatalogPending(value.syncPending === true);
    setMore((old) => ({ ...old, [id]: value.hasMore }));
    setActive((old) => {
      const listed = value.sessions.find((s) => s.id === old[id] || s.aliasIds?.includes(old[id]));
      if (listed && listed.id !== old[id]) return { ...old, [id]: listed.id };
      if (
        Object.prototype.hasOwnProperty.call(old, id) &&
        (!listed || (listed.projectId || null) === scopeRef.current)
      )
        return old;
      return {
        ...old,
        [id]:
          value.sessions.find((s) => (s.projectId || null) === scopeRef.current)
            ?.id || "",
      };
    });
    for (const activeRun of value.activeRuns || (value.activeRun ? [value.activeRun] : [])) {
      setRuns((old) => ({ ...old, [activeRun.sessionId]: activeRun }));
      if (activeRun.state === "reconciliation_required")
        setErrors((old) => ({
          ...old,
          [activeRun.sessionId]: reconciliationNotice,
        }));
      if (!runtimeOffline) void watch(id, activeRun);
    }
    if (!offset) await loadProjects(id);
  }
  async function loadMessages(
    id: string,
    sid: string,
    offset: number | string = 0,
  ) {
    // Observer callbacks can retain the previous cursor after a streamed
    // batch has advanced it. Reject stale cursors synchronously.
    if (offset && (
      !historyRef.current[sid]?.more ||
      String(offset) !== String(historyRef.current[sid].offset) ||
      historyReaders.current.get(sid)?.size
    )) return;
    const pending = messageRequests.current.get(sid);
    if (pending) {
      await pending.catch(() => {});
      // A completed turn must still replace its optimistic messages with
      // canonical history, even when an earlier history read was in flight.
      if (!offset && mounted.current) return loadMessages(id, sid);
      return;
    }
    const request = readMessages(id, sid, offset);
    messageRequests.current.set(sid, request);
    try {
      await request;
    } finally {
      messageRequests.current.delete(sid);
    }
  }
  function historyReading(sid: string, token: symbol, reading: boolean) {
    const readers = historyReaders.current.get(sid) || new Set<symbol>();
    if (reading) readers.add(token);
    else readers.delete(token);
    if (readers.size) historyReaders.current.set(sid, readers);
    else historyReaders.current.delete(sid);
    if (mounted.current) setHistoryLoading((old) => old[sid] === (readers.size > 0)
      ? old : { ...old, [sid]: readers.size > 0 });
  }
  function applyHistory(id: string, sid: string, offset: number | string, value: History) {
    if (!mounted.current) return;
    // History also refreshes while the page stays open. Replace a previously
    // uncertain run only when this snapshot proves that same request ended.
    if (platformHistory) setPendingHistory(old => old[sid] === !!value.syncPending ? old : {...old, [sid]: !!value.syncPending});
    const settled = value.lastRun;
    if (!offset && settled && terminal(settled.state) && settled.state !== "reconciliation_required") {
      setRuns((old) => old[sid]?.state === "reconciliation_required" && old[sid]?.requestId === settled.requestId
        ? { ...old, [sid]: settled } : old);
      setErrors((old) => old[sid] === reconciliationNotice ? { ...old, [sid]: "" } : old);
    }
    const pendingStart = value.lastRun && playbacks.current.get(value.lastRun.requestId);
    const suppressedTurn = pendingStart?.starting && pendingStart.profileId === id && pendingStart.sessionId === sid
      ? value.lastRun?.turnId : undefined;
    const visibleMessages = suppressedTurn
      ? value.messages.filter((m) => !(m.role === "assistant" && m.turnId === suppressedTurn))
      : value.messages;
    if (offset && visibleSession.current === sid && messagesPane.current) {
      const pane = messagesPane.current;
      const anchor = [...pane.querySelectorAll("[data-message-id]")].find(
        (element) =>
          element.getBoundingClientRect().bottom >
          pane.getBoundingClientRect().top,
      );
      pendingPrepend.current = {
        sid,
        anchor,
        top: anchor?.getBoundingClientRect().top || 0,
        short: pane.scrollHeight <= pane.clientHeight + 1,
      };
    }
    setSessions((old) =>
      old.map((s) =>
        s.profileId === id && s.id === sid
          ? {
              ...s,
              ...(!offset && value.lastRun !== undefined ? { lastRun: value.lastRun } : {}),
              messages: offset
                ? [
                    ...visibleMessages,
                    ...s.messages.filter(
                      (m) => !visibleMessages.some((n) => n.id === m.id),
                    ),
                  ]
                : (() => {
                    // Refresh the tail without discarding pages already read.
                    // A reconciliation snapshot must not erase live deltas
                    // while the same native turn is still running.
                    const live = s.messages.filter((m) => m.optimistic && m.role === "assistant" && (
                      playbacks.current.get(m.id)?.profileId === id && playbacks.current.get(m.id)?.sessionId === sid ||
                      platformHistory && value.syncPending && !visibleMessages.some(n => n.role === m.role && n.turnId && n.turnId === m.turnId) ||
                      value.lastRun && !terminal(value.lastRun.state) && m.turnId && m.turnId === value.lastRun.turnId
                    ));
                    const incoming = visibleMessages.filter((m) =>
                      !live.some((pending) => m.role === "assistant" && pending.turnId === m.turnId),
                    );
                    const overlap = s.messages.findIndex((m) =>
                      visibleMessages.some(
                        (n) =>
                          n.id === m.id ||
                          (m.optimistic && n.turnId && n.turnId === m.turnId),
                      ),
                    );
                    return [
                      ...(overlap < 0
                        ? s.messages
                        : s.messages.slice(0, overlap)
                      ).filter((m) => !m.optimistic),
                      ...incoming,
                      ...live,
                    ];
                  })(),
            }
          : s,
      ),
    );
    if (offset || !historyRef.current[sid] || (platformHistory && !historyRef.current[sid].more && value.hasMore) || historyRef.current[sid].more && value.coveredOffsets?.some((cursor) =>
      String(historyRef.current[sid].offset) === String(cursor))) {
      historyRef.current = {
        ...historyRef.current,
        [sid]: {
          offset: value.nextOffset,
          more:
            value.hasMore &&
            !!value.nextOffset &&
            String(value.nextOffset) !== String(offset),
        },
      };
      setHistory(historyRef.current);
    }
    if (offset) {
      const failures = { ...historyFailuresRef.current };
      const recovered = failures[sid];
      if (recovered)
        setErrors((old) =>
          old[id] === recovered.message ? { ...old, [id]: "" } : old,
        );
      delete failures[sid];
      historyFailuresRef.current = failures;
      setHistoryFailures(failures);
    }
  }
  async function readMessages(
    id: string,
    sid: string,
    offset: number | string,
  ) {
    const token = Symbol();
    historyReading(sid, token, true);
    try {
      const controller = new AbortController();
      controllers.current.add(controller);
      try {
        await readChatHistory<History>(
          nativePath(readPath(`${base(id)}/sessions/${encodeURIComponent(sid)}/messages?batch=true&offset=${encodeURIComponent(offset)}`)),
          controller.signal,
          (value) => applyHistory(id, sid, offset, value),
        );
      } finally {
        controllers.current.delete(controller);
      }
    } catch (error) {
      if (offset && mounted.current) {
        const attempts = (historyFailuresRef.current[sid]?.attempts || 0) + 1;
        const blocked =
          error instanceof ApiError && [400, 401, 403, 404, 409].includes(error.status);
        const failures = {
          ...historyFailuresRef.current,
          [sid]: {
            attempts,
            message: (error as Error).message,
            retryAt: blocked
              ? Infinity
              : Date.now() + Math.min(30000, 1000 * 2 ** Math.min(attempts, 5)),
          },
        };
        historyFailuresRef.current = failures;
        setHistoryFailures(failures);
      }
      throw error;
    } finally {
      historyReading(sid, token, false);
    }
  }
  useEffect(() => {
    onSessionError((currentId && errors[currentId]) || (profileId && errors[profileId]) || "");
  }, [profileId, currentId, errors, onSessionError]);
  useEffect(() => {
    retryRef.current = () => {
      if (!profileId) return;
      setErrors((old) => ({ ...old, [profileId]: "", ...(currentId ? { [currentId]: "" } : {}) }));
      void loadList(profileId).catch((e) => report(profileId, e));
    };
    return () => { retryRef.current = null; };
  });
  useEffect(() => {
    const version = ++generation.current;
    if (!profileId) return;
    setLoading(true);
    setErrors((old) => ({ ...old, [profileId]: "" }));
    void loadList(profileId)
      .catch((e) => report(profileId, e, true, true))
      .finally(() => {
        if (generation.current === version) setLoading(false);
      });
  }, [profileId, archiveView]);
  useResourceRefresh(["chat"], async () => {
    if (profileId) await loadList(profileId).catch((e) => report(profileId, e, true, true));
  }, profileId);
  useEffect(() => {
    if (!profileId || !currentId) return;
    const controller = new AbortController();
    controllers.current.add(controller);
    let retry: ReturnType<typeof setTimeout> | undefined;
    let connection: AbortController | null = null;
    let failures = 0;
    let lastError = "";
    let allowed = true;
    let batchPending = true;
    const token = Symbol();
    const connect = async () => {
      if (controller.signal.aborted || connection || !navigator.onLine || !allowed) return;
      const attempt = new AbortController();
      connection = attempt;
      batchPending = true;
      historyReading(currentId, token, true);
      let forbidden = false;
      try {
        await readChatHistory<History>(
          nativePath(readPath(`${base(profileId)}/sessions/${encodeURIComponent(currentId)}/messages?follow=true&batch=true`)),
          attempt.signal,
          (value) => {
            failures = 0;
            applyHistory(profileId, currentId, 0, value);
            batchPending = value.loadingMore === true;
            historyReading(currentId, token, batchPending);
            if (lastError) setErrors((old) => old[profileId] === lastError ? { ...old, [profileId]: "" } : old);
          },
        );
      } catch (error) {
        if (controller.signal.aborted) return;
        forbidden = error instanceof ApiError && [400, 401, 403, 404, 409].includes(error.status);
        allowed = !forbidden;
        lastError = (error as Error).message;
        report(profileId, error, true);
      } finally {
        connection = null;
        if (!controller.signal.aborted) {
          // A failed initial batch resumes on this channel. Do not let the
          // top observer race that reconnect with a second offset request.
          if (!batchPending || forbidden) historyReading(currentId, token, false);
          if (!forbidden && navigator.onLine) retry = setTimeout(() => void connect(), Math.min(30000, 1000 * 2 ** Math.min(failures++, 5)));
        }
      }
    };
    const offline = () => { clearTimeout(retry); connection?.abort(); };
    const online = () => { clearTimeout(retry); void connect(); };
    window.addEventListener("offline", offline);
    window.addEventListener("online", online);
    void connect();
    return () => {
      controller.abort();
      connection?.abort();
      controllers.current.delete(controller);
      clearTimeout(retry);
      window.removeEventListener("offline", offline);
      window.removeEventListener("online", online);
      historyReading(currentId, token, false);
    };
  }, [profileId, currentId]);

  async function watch(id: string, target: Run, replayCompleted = false) {
    if (watching.current.has(target.requestId) || (terminal(target.state) && !replayCompleted))
      return;
    watching.current.add(target.requestId);
    const controller = new AbortController();
    controllers.current.add(controller);
    const playbackInfo = playbacks.current.get(target.requestId) || { profileId: id, sessionId: target.sessionId, starting: false };
    playbackInfo.sessionId = target.sessionId;
    playbacks.current.set(target.requestId, playbackInfo);
    setPlaying((old) => ({ ...old, [target.sessionId]: target.requestId }));
    let latestUpdate: Update | undefined;
    const render = (shown: string) => {
      const update = latestUpdate;
      if (!update || !mounted.current) return;
      playbackInfo.starting = false;
      setSessions((old) => old.map((s) => s.profileId === id && s.id === target.sessionId
        ? { ...s, lastRun: update, messages: [
          ...s.messages.filter((m) => m.id !== target.requestId && !(m.role === "assistant" && update.turnId && m.turnId === update.turnId)),
          { id: target.requestId, role: "assistant", text: shown, turnId: update.turnId, optimistic: true },
        ] } : s));
    };
    const playback = new ChatTextPlayback(render);
    controller.signal.addEventListener("abort", () => playback.cancel(), { once: true });
    let cursor = 0,
      text = "",
      finished = false,
      reconnecting = false,
      retryDelay = 1000;
    try {
      while (mounted.current && !finished) {
        try {
          const response = await fetch(
            nativePath(`${base(id)}/runs/${target.requestId}/events?cursor=${cursor}`),
            {
              credentials: "same-origin",
              cache: "no-store",
              signal: controller.signal,
            },
          );
          if (!response.ok) {
            const data = await response.json();
            throw new ApiError(
              data.error?.message || "接收回复失败",
              response.status,
              data.error?.code || "CHAT_UNAVAILABLE",
            );
          }
          if (!response.body) throw new Error("浏览器无法读取流式回复");
          if (reconnecting) {
            setProgress((old) => ({ ...old, [target.sessionId]: "" }));
            reconnecting = false;
          }
          retryDelay = 1000;
          const reader = response.body.getReader(),
            decoder = new TextDecoder();
          let buffer = "";
          try {
            while (true) {
              const block = await reader.read();
              if (block.done) break;
              buffer += decoder.decode(block.value, { stream: true });
              let boundary: number;
              while ((boundary = buffer.indexOf("\n\n")) >= 0) {
                const frame = buffer.slice(0, boundary);
                buffer = buffer.slice(boundary + 2);
                const payload = frame
                  .split("\n")
                  .filter((line) => line.startsWith("data:"))
                  .map((line) => line.slice(5).trim())
                  .join("\n");
                if (!payload) continue;
                if (frame.startsWith("event: error")) {
                  const error = JSON.parse(payload);
                  throw new ApiError(
                    error.message || "接收回复失败",
                    error.code === "UNAUTHENTICATED" ? 401 : 503,
                    error.code,
                  );
                }
                const update: Update = JSON.parse(payload);
                for (const event of update.events) {
                  if (event.seq <= cursor) continue;
                  if (event.type === "delta") text += event.text || "";
                  if (event.type === "final")
                    text = (event.start ? "" : text) + (event.text || "");
                  if (event.type === "progress")
                    setProgress((old) => ({ ...old, [target.sessionId]: `思考中：${(event.text || "").replace(/\s+/g, " ").trim()}` }));
                  if (event.type === "tool")
                    setProgress((old) => ({
                      ...old,
                      [target.sessionId]: `${event.state === "started" ? "正在使用" : event.state === "failed" ? "执行失败" : "已完成"}：${event.name}`,
                    }));
                  if (event.type === "notice")
                    setProgress((old) => ({ ...old, [target.sessionId]: event.text || "" }));
                }
                cursor = update.cursor;
                latestUpdate = update;
                setRuns((old) => ({ ...old, [target.sessionId]: update }));
                setApprovals((old) => ({
                  ...old,
                  [target.sessionId]: update.approvals || [],
                }));
                finished = terminal(update.state) && !update.hasMore;
                // If history arrived first after a refresh, retain its visible
                // prefix while the event stream catches up from cursor zero.
                const prior = sessionsRef.current.find((s) => s.profileId === id && s.id === target.sessionId)?.messages.find(
                  (m) => m.role === "assistant" && !m.optimistic && update.turnId && m.turnId === update.turnId,
                );
                if (prior) {
                  const prefix = prior.text.replace(/\n\[消息较长，已截取；原始记录保留在 Codex 中\]$/, "");
                  if (prefix.startsWith(text)) playback.seed(prefix);
                }
                playback.update(text, finished);
                render(playback.displayed);
                if (finished) {
                  if (update.state !== "completed" && update.state !== "failed")
                    setErrors((old) => ({
                      ...old,
                      [target.sessionId]:
                        update.state === "reconciliation_required"
                          ? reconciliationNotice
                          : update.state === "interrupted"
                            ? "回复已停止或运行服务已重启，可查看历史后继续。"
                            : "助手执行失败，请核对历史和已执行操作。",
                    }));
                  await playback.drain();
                  if (controller.signal.aborted || !mounted.current) break;
                  playbacks.current.delete(target.requestId);
                  setProgress((old) => ({ ...old, [target.sessionId]: "" }));
                  await loadList(id);
                  await loadMessages(id, target.sessionId);
                }
              }
            }
          } finally {
            await reader.cancel().catch(() => {});
          }
        } catch (e) {
          if (controller.signal.aborted || !mounted.current) break;
          if (e instanceof ApiError && (e.status === 401 || e.status === 403)) {
            report(id, e);
            break;
          }
          reconnecting = true;
          setProgress((old) => ({
            ...old,
            [target.sessionId]: "实时状态待确认，正在恢复连接…",
          }));
          await new Promise<void>((resolve) => {
            const finish = () => {
              window.clearTimeout(timer);
              controller.signal.removeEventListener("abort", finish);
              resolve();
            };
            const timer = window.setTimeout(finish, retryDelay);
            controller.signal.addEventListener("abort", finish, { once: true });
          });
          retryDelay = Math.min(retryDelay * 2, 10000);
        }
      }
    } finally {
      playback.cancel();
      playbacks.current.delete(target.requestId);
      if (mounted.current) setPlaying((old) => old[target.sessionId] === target.requestId ? { ...old, [target.sessionId]: "" } : old);
      watching.current.delete(target.requestId);
      controllers.current.delete(controller);
    }
  }
  function chooseProject(target: Assistant) {
    setHistoryOpen(false);
    if (creating || readOnly || !canSend) return;
    setProjectName("");
    setProjectError("");
    projectRequest.current = null;
    setProjectTarget(target);
  }
  function changeArchiveView(value: boolean) {
    if (archiveViewRef.current === value) return;
    archiveViewRef.current = value;
    listingVersion.current += 1;
    setArchiveView(value);
    setActive({});
    setMore({});
  }
  function openSessionActions(target: Conversation) {
    if (readOnly || managing) return;
    sessionActionTrigger.current = document.activeElement as HTMLElement | null;
    setHistoryOpen(false);
    setManageError("");
    setConfirmDelete(false);
    setManageTarget(target);
  }
  async function manageSession(action: "archive" | "restore" | "delete", directTarget?: Conversation) {
    const target = directTarget || manageTarget;
    if (!target || managing || readOnly) return;
    setManaging(true);
    setManageError("");
    try {
      await chatApi(
        `${base(target.profileId)}/sessions/${target.id}${action === "delete" ? "" : `/${action}`}`,
        session,
        {
          method: action === "delete" ? "DELETE" : "POST",
          body: {},
        },
      );
      // A pre-mutation list response must not put the session back in the UI.
      listingVersion.current += 1;
      for (const [context, sid] of sessionRequests.current) {
        if (sid === target.id) sessionRequests.current.delete(context);
      }
      setSessions((old) => old.filter((s) => s.id !== target.id));
      setActive((old) =>
        old[target.profileId] === target.id
          ? { ...old, [target.profileId]: "" }
          : old,
      );
      if (action === "delete") {
        retries.current.delete(target.id);
        setDrafts((old) => {
          const next = { ...old };
          delete next[target.id];
          return next;
        });
      }
      manageDialog.current?.close();
      setManageTarget(null);
      await loadList(target.profileId).catch((e) =>
        report(target.profileId, e),
      );
    } catch (e) {
      setManageError((e as Error).message);
      if (directTarget) report(target.profileId, e);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally {
      setManaging(false);
    }
  }
  async function updateSession(target: Conversation, action: "pin" | "rename", value: boolean | string) {
    if (managing || readOnly) return;
    setManaging(true);
    setManageError("");
    try {
      await chatApi(`${base(target.profileId)}/sessions/${target.id}/${action}`, session, {
        method: "POST", body: action === "pin" ? { pinned: value } : { title: value },
      });
      listingVersion.current += 1;
      setSessions((old) => old.map((s) => s.id === target.id && s.profileId === target.profileId
        ? { ...s, ...(action === "pin" ? { pinned: value as boolean } : { title: value as string, titleCustom: true }) } : s));
      if (action === "rename") { renameDialog.current?.close(); setRenameTarget(null); }
      await loadList(target.profileId);
    } catch (e) {
      if (action === "rename") setManageError((e as Error).message);
      else report(target.profileId, e);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally { setManaging(false); }
  }
  function showContextMenu(target: Conversation, x: number, y: number) {
    if (readOnly) return;
    setContextMenu({ target, x: Math.max(8, Math.min(x, window.innerWidth - 190)), y: Math.max(8, Math.min(y, window.innerHeight - 190)) });
  }
  async function createProject(target: Assistant) {
    if (creating || readOnly || !canSend) return;
    setCreating(true);
    setProjectError("");
    try {
      const name = projectName.trim();
      if (!projectRequest.current || projectRequest.current.name !== name)
        projectRequest.current = { id: requestKey(), name };
      const value = await chatApi<{ project: Project }>(
        `${base(target.id)}/projects`,
        session,
        {
          method: "POST",
          body: { projectId: projectRequest.current.id, name },
        },
      );
      setProjects((old) => [
        value.project,
        ...old.filter((p) => p.id !== value.project.id),
      ]);
      changeArchiveView(false);
      setScope(value.project.id);
      setActive((old) => ({ ...old, [target.id]: "" }));
      projectDialog.current?.close();
      setProjectTarget(null);
      setHistoryOpen(false);
    } catch (e) {
      setProjectError((e as Error).message);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally {
      setCreating(false);
    }
  }
  function emptyConversation(target: Assistant, projectId: string | null) {
    return sessions.find(
      (s) =>
        s.profileId === target.id &&
        (s.projectId || null) === projectId &&
        !s.archived &&
        !(runs[s.id] && !terminal(runs[s.id].state)) &&
        !hasConversation(s),
    );
  }
  function startConversation(
    target: Assistant,
    projectId: string | null = null,
  ) {
    if (creating || readOnly || !canSend)
      return;
    closeHistory();
    changeArchiveView(false);
    setSelected(target.id);
    setScope(projectId);
    setActive((old) => ({
      ...old,
      [target.id]: emptyConversation(target, projectId)?.id || "",
    }));
    requestAnimationFrame(() => composerInput.current?.focus());
  }
  async function create(target: Assistant, projectId: string | null = null) {
    if (creating || readOnly || !canSend) return;
    const empty = emptyConversation(target, projectId);
    if (empty) {
      setActive((old) => ({ ...old, [target.id]: empty.id }));
      return empty.id;
    }
    setCreating(true);
    setSelected(target.id);
    const context = `${target.id}:${projectId || "chat"}`;
    try {
      const sid = sessionRequests.current.get(context) || requestKey();
      sessionRequests.current.set(context, sid);
      const value = await chatApi<Conversation>(
        `${base(target.id)}/sessions`,
        session,
        {
          method: "POST",
          body: { sessionId: sid, ...(projectId ? { projectId } : {}) },
        },
      );
      const canonicalId = value.id || sid;
      setSessions((old) => [
        { ...value, id: canonicalId, profileId: target.id, messages: [] },
        ...old.filter((s) => s.id !== sid && s.id !== canonicalId),
      ]);
      setScope(projectId);
      setActive((old) => ({ ...old, [target.id]: canonicalId }));
      sessionRequests.current.delete(context);
      return canonicalId;
    } catch (e) {
      report(target.id, e);
      return undefined;
    } finally {
      setCreating(false);
    }
  }
  async function send() {
    const text = input.trim();
    if (
      !profileId ||
      !text ||
      creating ||
      busy ||
      readOnly ||
      archiveView ||
      !!current?.archived ||
      !canSend ||
      sending.current.has(currentId || draftKey)
    )
      return;
    const id = profileId;
    const sendKey = currentId || draftKey;
    sending.current.add(sendKey);
    const sid = current?.id || (await create(profile, scope));
    if (!sid) {
      sending.current.delete(sendKey);
      return;
    }
    setDrafts((old) => ({ ...old, [sid]: text }));
    setErrors((old) => ({ ...old, [id]: "", [sid]: "" }));
    setProgress((old) => ({ ...old, [sid]: "" }));
    const saved = retries.current.get(sid);
    const retry = saved?.text === text ? saved : undefined;
    const key = retry?.id || requestKey();
    const sentEffort = retry?.effort || effort;
    if (retry) setEffort(sentEffort);
    const sentModel = retry ? retry.model : selectedModel;
    if (retry && sentModel) setModelChoice(sentModel);
    retries.current.set(sid, { id: key, text, effort: sentEffort, model: sentModel });
    // A completed turn may reach history before the send response returns.
    // Hold its snapshot until the event player has installed its first frame.
    playbacks.current.set(key, { profileId: id, sessionId: sid, starting: true });
    setRuns((old) => ({
      ...old,
      [sid]: { requestId: key, sessionId: sid, state: "submitting" },
    }));
    try {
      const value = await chatApi<Update>(
        `${base(id)}/sessions/${encodeURIComponent(sid)}/runs`,
        session,
        {
          method: "POST",
          body: { requestId: key, message: text, effort: sentEffort, ...(sentModel ? { model: sentModel } : {}) },
        },
      );
      const canonicalId = value.sessionId || sid;
      if (canonicalId !== sid) setActive((old) => ({ ...old, [id]: canonicalId }));
      setDrafts((old) => ({
        ...old,
        [sid]: old[sid] === text ? "" : old[sid],
        [draftKey]: old[draftKey] === text ? "" : old[draftKey],
      }));
      retries.current.delete(sid);
      setSessions((old) =>
        old.map((s) =>
          s.profileId === id && s.id === sid
            ? {
                ...s,
                id: canonicalId,
                aliasIds: [...new Set([...(s.aliasIds || []), sid])],
                title: hasConversation(s) || s.titleCustom
                  ? s.title
                  : Array.from(text).slice(0, 60).join(""),
                messageCount: s.messageCount + 1,
                messages: [
                  ...s.messages,
                  { id: `${key}-user`, role: "user", text, optimistic: true },
                ],
              }
            : s,
        ),
      );
      setRuns((old) => ({ ...old, [canonicalId]: value }));
      if (value.state === "completed") {
        // A fast turn can finish before the send response arrives; its events
        // still need the same bounded display path as an ordinary live turn.
        void watch(id, value, true);
      } else if (terminal(value.state)) {
        playbacks.current.delete(key);
        await loadMessages(id, canonicalId);
        await loadList(id);
      } else void watch(id, value);
    } catch (e) {
      setRuns((old) => ({
        ...old,
        [sid]: { requestId: key, sessionId: sid, state: "failed" },
      }));
      report(sid, e);
    } finally {
      if (!watching.current.has(key)) playbacks.current.delete(key);
      sending.current.delete(sendKey);
    }
  }
  async function stop() {
    if (!profileId || !run || readOnly) return;
    try {
      await chatApi(`${base(profileId)}/runs/${run.requestId}/stop`, session, {
        method: "POST",
        body: {},
      });
      setProgress((old) => ({
        ...old,
        [run.sessionId]: "正在停止，等待当前执行结束…",
      }));
    } catch (e) {
      report(profileId, e);
    }
  }
  async function decide(approvalId: string, decision: "accept" | "decline") {
    if (!profileId || !run || readOnly || deciding) return;
    setDeciding(true);
    try {
      await chatApi(`${base(profileId)}/runs/${run.requestId}/approval`, session, {
        method: "POST",
        body: { approvalId, decision },
      });
      setApprovals((old) => ({
        ...old,
        [run.sessionId]: (old[run.sessionId] || []).filter((a) => a.id !== approvalId),
      }));
    } catch (e) {
      report(profileId, e);
    } finally {
      setDeciding(false);
    }
  }
  return (
    <div className="chat-demo">
      {contextMenu && (
        <div className="session-context-menu" role="menu" style={{ left: contextMenu.x, top: contextMenu.y }} onPointerDown={(e) => e.stopPropagation()}>
          <button role="menuitem" disabled={managing} onClick={() => { setRenameTitle(contextMenu.target.title); setManageError(""); setRenameTarget(contextMenu.target); setContextMenu(null); }}><Pencil size={16} />重命名</button>
          <button role="menuitem" disabled={managing} onClick={() => { void updateSession(contextMenu.target, "pin", !contextMenu.target.pinned); setContextMenu(null); }}>{contextMenu.target.pinned ? <PinOff size={16} /> : <Pin size={16} />}{contextMenu.target.pinned ? "取消置顶" : "置顶"}</button>
          <button role="menuitem" disabled={managing} onClick={() => { void manageSession(contextMenu.target.archived ? "restore" : "archive", contextMenu.target); setContextMenu(null); }}>{contextMenu.target.archived ? <ArchiveRestore size={16} /> : <Trash2 size={16} />}{contextMenu.target.archived ? "恢复" : "归档"}</button>
          <button role="menuitem" className="danger" disabled={managing} onClick={() => { openSessionActions(contextMenu.target); setConfirmDelete(true); setContextMenu(null); }}><Trash2 size={16} />永久删除</button>
        </div>
      )}
      <dialog className="modal" ref={renameDialog} aria-labelledby="rename-session-title" onCancel={(e) => { if (managing) e.preventDefault(); }} onClose={() => setRenameTarget(null)}>
        <form onSubmit={(e) => { e.preventDefault(); if (renameTarget && renameTitle.trim()) void updateSession(renameTarget, "rename", renameTitle.trim()); }}>
          <h2 id="rename-session-title">重命名会话</h2>
          <label>会话名称<input autoFocus maxLength={64} required value={renameTitle} onChange={(e) => setRenameTitle(e.target.value)} disabled={managing} /></label>
          {manageError && <p role="alert">{manageError}</p>}
          <div className="modal-footer"><button className="button" type="button" disabled={managing} onClick={() => renameDialog.current?.close()}>取消</button><button className="button primary" type="submit" disabled={managing || !renameTitle.trim()}>保存</button></div>
        </form>
      </dialog>
      <dialog
        className="modal chat-session-dialog"
        ref={manageDialog}
        aria-labelledby="session-actions-title"
        onCancel={(e) => {
          if (managing) e.preventDefault();
        }}
        onClose={() => {
          setManageTarget(null);
          setConfirmDelete(false);
          const trigger = sessionActionTrigger.current;
          if (trigger?.isConnected && trigger.getClientRects().length)
            trigger.focus();
          else if (historyToggle.current?.getClientRects().length)
            historyToggle.current.focus();
          else composerInput.current?.focus();
        }}
      >
        <h2 id="session-actions-title">
          {confirmDelete ? "永久删除会话？" : "会话操作"}
        </h2>
        <p className="session-actions-title">{manageTarget?.title}</p>
        <p className="modal-description">
          {confirmDelete
            ? "删除后无法从网页恢复该会话。项目文件和原生记录不受影响。"
            : manageTarget?.archived
              ? "已归档的会话保留历史，恢复后可以继续对话。"
              : "归档可将会话移出当前列表，之后可以恢复。"}
        </p>
        {manageError && <p role="alert">{manageError}</p>}
        {!confirmDelete && (
          <div className="session-actions">
            <button
              className="button"
              disabled={managing}
              onClick={() =>
                void manageSession(
                  manageTarget?.archived ? "restore" : "archive",
                )
              }
            >
              {manageTarget?.archived ? (
                <ArchiveRestore size={16} />
              ) : (
                <Archive size={16} />
              )}
              {manageTarget?.archived ? "恢复会话" : "归档会话"}
            </button>
            <button
              className="button danger"
              disabled={managing}
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2 size={16} />
              删除会话
            </button>
          </div>
        )}
        <div className="modal-footer">
          <button
            className="button"
            ref={cancelSessionAction}
            disabled={managing}
            onClick={() => manageDialog.current?.close()}
          >
            取消
          </button>
          {confirmDelete && (
            <button
              className="button danger"
              disabled={managing}
              onClick={() => void manageSession("delete")}
            >
              {managing ? "正在删除…" : "确认删除"}
            </button>
          )}
          {!confirmDelete && managing && <span role="status">正在处理…</span>}
        </div>
      </dialog>
      <dialog
        className="modal"
        ref={projectDialog}
        aria-labelledby="project-title"
        onCancel={(e) => {
          if (creating) e.preventDefault();
          else setProjectTarget(null);
        }}
        onClose={() => setProjectTarget(null)}
      >
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (projectTarget) void createProject(projectTarget);
          }}
        >
          <h2 id="project-title">新建项目</h2>
          <p className="modal-description">
            为项目创建专属目录，项目内的会话共用文件，容器重建后仍会保留。
          </p>
          <label>
            项目名称
            <input
              autoFocus
              required
              maxLength={64}
              value={projectName}
              disabled={creating}
              onChange={(e) => setProjectName(e.target.value)}
              placeholder="例如 网站开发、数据分析"
            />
          </label>
          {projectError && <p role="alert">{projectError}</p>}
          <div className="modal-footer">
            <button
              type="button"
              className="button"
              disabled={creating}
              onClick={() => projectDialog.current?.close()}
            >
              取消
            </button>
            <button
              type="submit"
              className="button primary"
              disabled={creating || readOnly || !canSend || !projectName.trim()}
            >
              {creating ? "正在创建…" : "创建项目"}
            </button>
          </div>
        </form>
      </dialog>
      {!profile ? (
        <div className="panel chat-demo-empty">
          还没有属于你的助手。请先初始化 Codex 运行环境。
        </div>
      ) : (
        <>
          <div
            className={`chat-demo-layout ${historyOpen ? "history-open" : ""}`}
          >
            {historyOpen && (
              <button
                type="button"
                className="history-backdrop"
                aria-label="关闭会话列表"
                onClick={closeHistory}
              />
            )}
            <aside
              ref={historyPanel}
              className="chat-demo-sidebar"
              id="workspace-chat-history"
              aria-label="助手与会话"
              role={historyOpen ? "dialog" : undefined}
              aria-modal={historyOpen || undefined}
            >
              <div className="chat-demo-sidebar-heading">
                <span>会话与项目</span>
                <button
                  type="button"
                  className="icon-button history-close"
                  aria-label="关闭会话列表"
                  onClick={closeHistory}
                >
                  <X size={18} />
                </button>
              </div>
              <label className="workspace-chat-search">
                <Search size={15} />
                <input
                  aria-label="搜索会话"
                  placeholder="搜索会话"
                  value={sessionSearch}
                  onChange={(e) => setSessionSearch(e.target.value)}
                />
              </label>
              <div className="chat-demo-assistants">
                {profiles.map((p) => {
                  const allItems = sessions.filter((s) => s.profileId === p.id);
                  const items = allItems.filter(
                    (s) =>
                      !!s.archived === archiveView &&
                      s.title
                        .toLocaleLowerCase()
                        .includes(sessionSearch.trim().toLocaleLowerCase()),
                  ).sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned));
                  const renderSession = (s: Conversation) => (
                    <div
                      className="chat-session-row"
                      key={s.id}
                      data-session-id={s.id}
                      onContextMenu={(e) => { if (!readOnly) { e.preventDefault(); const rect = e.currentTarget.getBoundingClientRect(); showContextMenu(s, e.clientX || rect.left + 20, e.clientY || rect.top + 20); } }}
                      onTouchStart={(e) => { const touch = e.touches[0]; longPressed.current = false; window.clearTimeout(touchTimer.current); touchTimer.current = window.setTimeout(() => { longPressed.current = true; showContextMenu(s, touch.clientX, touch.clientY); }, 550); }}
                      onTouchMove={() => window.clearTimeout(touchTimer.current)}
                      onTouchEnd={() => window.clearTimeout(touchTimer.current)}
                      onTouchCancel={() => window.clearTimeout(touchTimer.current)}
                    >
                      <button
                        className={`chat-demo-session ${s.id === currentId ? "active" : ""}`}
                        aria-current={s.id === currentId ? "true" : undefined}
                        title={`${s.title}\n${s.messageCount} 条消息`}
                        onClick={() => {
                          if (longPressed.current) { longPressed.current = false; return; }
                          closeHistory();
                          setScope(s.projectId || null);
                          setActive((old) => ({ ...old, [p.id]: s.id }));
                        }}
                      >
                        <span>{s.title}</span>
                      </button>
                      {!readOnly && <div className="session-quick-actions">
                        <button className={`icon-button ${s.pinned ? "is-pinned" : ""}`} aria-label={`${s.pinned ? "取消置顶" : "置顶"}：${s.title}`} title={s.pinned ? "取消置顶" : "置顶"} disabled={managing} onClick={() => void updateSession(s, "pin", !s.pinned)}>{s.pinned ? <PinOff size={16} /> : <Pin size={16} />}</button>
                        <button className="icon-button" aria-label={`${s.archived ? "恢复" : "归档"}：${s.title}`} title={s.archived ? "恢复" : "归档"} disabled={managing || (runs[s.id] && !terminal(runs[s.id].state)) || sending.current.has(s.id)} onClick={() => void manageSession(s.archived ? "restore" : "archive", s)}>{s.archived ? <ArchiveRestore size={16} /> : <Trash2 size={16} />}</button>
                      </div>}
                    </div>
                  );
                  return (
                    <section key={p.id}>
                      <div className="codex-project-heading">
                        <strong>项目</strong>
                        <button
                          className="icon-button"
                          aria-label="新建项目"
                          title="新建项目"
                          disabled={creating || readOnly || !canSend}
                          onClick={() => chooseProject(p)}
                        >
                          <Plus size={17} />
                        </button>
                      </div>
                      <div aria-label="项目列表">
                        {projects.map((project) => (
                          <section key={project.id}>
                            <div className="codex-project-row">
                              <button
                                className={`codex-project-toggle ${scope === project.id ? "active" : ""}`}
                                aria-expanded={scope === project.id}
                                onClick={() => {
                                  setScope(project.id);
                                  setActive((old) => ({
                                    ...old,
                                    [p.id]:
                                      items.find(
                                        (s) => s.projectId === project.id,
                                      )?.id || "",
                                  }));
                                }}
                              >
                                <Folder size={16} />
                                <span>{project.name}</span>
                                {!archiveView && (
                                  <small>{project.sessionCount}</small>
                                )}
                              </button>
                              <button
                                className="icon-button"
                                aria-label={`在${project.name}中新建会话`}
                                title="新建项目会话"
                                disabled={creating || readOnly || !canSend}
                                onClick={() => startConversation(p, project.id)}
                              >
                                <SquarePen size={16} />
                              </button>
                            </div>
                            {scope === project.id && (
                              <div
                                className="chat-demo-list"
                                aria-label={`${project.name}的会话历史`}
                              >
                                {items
                                  .filter((s) => s.projectId === project.id)
                                  .map(renderSession)}
                                {!items.some(
                                  (s) => s.projectId === project.id,
                                ) && (
                                  <p>
                                    {archiveView
                                      ? "该项目暂无已归档会话。"
                                      : "在右侧发送消息，开始项目对话。"}
                                  </p>
                                )}
                              </div>
                            )}
                          </section>
                        ))}
                        {!projects.length && !loading && (
                          <p className="codex-note">
                            把相关会话和文件放进同一个项目。
                          </p>
                        )}
                        {moreProjects && (
                          <button
                            className="button small"
                            onClick={() =>
                              void loadProjects(p.id, projects.length).catch(
                                (e) => report(p.id, e),
                              )
                            }
                          >
                            更多项目
                          </button>
                        )}
                      </div>
                      <div className="codex-project-heading">
                        <strong>
                          {archiveView ? "已归档的普通会话" : "最近会话"}
                        </strong>
                        <button
                          className="icon-button"
                          aria-label="新建会话"
                          title="新建会话"
                          disabled={creating || readOnly || !canSend}
                          onClick={() => startConversation(p)}
                        >
                          <SquarePen size={16} />
                        </button>
                      </div>
                      <div className="chat-demo-list" aria-label="聊天历史列表">
                        {loading && <p role="status">正在读取会话…</p>}
                        {catalogPending && <p role="status">正在等待同步项目和会话。</p>}
                        {items.filter((s) => !s.projectId).map(renderSession)}
                        {!loading && !items.some((s) => !s.projectId) && (
                          <p>
                            {sessionSearch
                              ? "没有匹配的普通会话"
                              : archiveView
                                ? "暂无已归档的普通会话"
                                : "从一条消息开始你的会话"}
                          </p>
                        )}
                      </div>
                      {more[p.id] && (
                        <button
                          className="button small"
                          onClick={() =>
                            void loadList(p.id, allItems.length).catch((e) =>
                              report(p.id, e),
                            )
                          }
                        >
                          更多会话
                        </button>
                      )}
                    </section>
                  );
                })}
              </div>
              <button
                className="button small workspace-archive-toggle"
                aria-pressed={archiveView}
                onClick={() => changeArchiveView(!archiveView)}
              >
                <Archive size={15} />
                {archiveView ? "返回当前会话" : "已归档会话"}
              </button>
            </aside>
            <section className="chat-demo-main" aria-label="聊天内容">
              <header>
                <button
                  ref={historyToggle}
                  className="icon-button history-toggle"
                  aria-label="打开会话列表"
                  aria-controls="workspace-chat-history"
                  aria-expanded={historyOpen}
                  onClick={() => setHistoryOpen(true)}
                >
                  <PanelLeft size={19} />
                </button>
                <div>
                  <strong>{activeProject?.name || "Codex 聊天"}</strong>
                  <small>
                    {current ? current.title : "选择或新建会话"} ·{" "}
                    {profile.status === "running" ? "Codex 助手" : "助手已停止"}
                    {readOnly ? " · 只读" : ""}
                  </small>
                </div>
              </header>
              <div
                ref={messagesPane}
                className={`chat-demo-messages ${!current || (history[current.id] && !current.messages.length) ? "chat-is-empty" : ""}`}
                aria-live="polite"
                onScroll={(event) => {
                  const pane = event.currentTarget;
                  stickToBottom.current =
                    pane.scrollHeight - pane.clientHeight - pane.scrollTop < 80;
                }}
              >
                <div
                  ref={historyStart}
                  className="chat-history-status"
                  role="status"
                >
                  {current && pendingHistory[current.id] && "历史正在同步，已同步的消息可先阅读。"}
                  {current &&
                    history[current.id]?.more &&
                    (historyFailures[current.id]
                      ? historyFailures[current.id].retryAt === Infinity
                        ? "无法读取较早消息，请刷新并核对权限"
                        : "较早消息加载失败，正在等待重试…"
                      : historyLoading[current.id]
                        ? "正在读取更早消息…"
                        : "向上滚动加载更早消息")}
                </div>
                {!current ? (
                  archiveView ? (
                    <p className="codex-note">
                      选择已归档会话查看历史，恢复后可继续对话。
                    </p>
                  ) : (
                    welcome
                  )
                ) : pendingHistory[current.id] && !current.messages.length ? null : !history[current.id] && !current.messages.length ? (
                  <p role="status">正在读取消息…</p>
                ) : current.messages.length ? (
                  current.messages.map((m) => (
                    <div
                      className={`chat-demo-message ${m.role}`}
                      key={m.id}
                      data-message-id={m.id}
                    >
                      {m.role === "user" ? (
                        <div className="chat-demo-avatar">我</div>
                      ) : (
                        <span className="workspace-assistant-mark">
                          <Code2 size={18} />
                        </span>
                      )}
                      <div>
                        <small>
                          {m.role === "user" ? "我" : profile.displayName}
                        </small>
                        <div className="chat-demo-bubble">
                          <Markdown
                            remarkPlugins={[remarkGfm, remarkBreaks]}
                            urlTransform={(url) => chatFileLink(url, current.profileId, current.id)}
                            components={{
                              a: ({ href, children }) => href ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> : <span>{children}</span>,
                              img: ({ alt }) => <span>{alt || "图片"}</span>,
                              table: ({ children }) => <div className="chat-markdown-table"><table>{children}</table></div>,
                            }}
                          >{m.text || "正在等待回复…"}</Markdown>
                        </div>
                      </div>
                    </div>
                  ))
                ) : archiveView ? (
                  <p className="codex-note">
                    该会话尚无消息，恢复后可继续对话。
                  </p>
                ) : (
                  welcome
                )}
                {current?.lastRun?.state === "failed" && (
                  <RunFailure key={current.lastRun.requestId} run={current.lastRun} />
                )}
                {busy && run?.sessionId === currentId && (
                  <RunProgress key={run.requestId} run={run} progress={runtimeOffline ? "实时状态待确认，当前显示已同步的历史。" : !backendBusy ? "正在显示回复…" : progress[run.sessionId] || ""} />
                )}
                {backendBusy && run?.sessionId === currentId && !readOnly && <DeviceAuthorizationWait />}
                {(approvals[currentId || ""] || []).map((a) => (
                  <div
                    key={a.id}
                    className="codex-chat-approval panel-inset"
                    role="region"
                    aria-label="Codex 操作审批"
                  >
                    <strong>
                      {a.kind === "command"
                        ? "Codex 请求执行命令"
                        : "Codex 请求修改文件"}
                    </strong>
                    <pre>{a.description}</pre>
                    <p>
                      操作在当前用户容器内执行。允许本次操作后，可能产生无法撤销的文件或命令副作用。
                    </p>
                    <div>
                      <button
                        className="button"
                        disabled={readOnly || deciding}
                        onClick={() => void decide(a.id, "decline")}
                      >
                        拒绝操作
                      </button>
                      <button
                        className="button primary"
                        disabled={
                          readOnly ||
                          deciding ||
                          !canSend ||
                          a.canApprove === false
                        }
                        onClick={() => void decide(a.id, "accept")}
                      >
                        允许本次操作
                      </button>
                    </div>
                  </div>
                ))}
              </div>
              {archiveView && current && (
                <p className="codex-note codex-project-description">
                  此会话已归档。
                  {!readOnly && (
                    <button
                      className="button small"
                      onClick={() => openSessionActions(current)}
                    >
                      管理此会话
                    </button>
                  )}
                </p>
              )}
              <form
                className="chat-demo-composer"
                onSubmit={(e) => {
                  e.preventDefault();
                  void send();
                }}
              >
                <textarea
                  ref={composerInput}
                  rows={2}
                  aria-label="消息内容"
                  placeholder={
                    archiveView
                      ? "恢复会话后可继续发送消息"
                      : readOnly
                        ? "管理员只读查看此用户会话"
                        : "描述你的任务，或提出一个问题…"
                  }
                  disabled={
                    creating ||
                    archiveView ||
                    managing ||
                    loading ||
                    (!!current && !history[current.id]) ||
                    busy ||
                    readOnly ||
                    !canSend ||
                    profile.status !== "running"
                  }
                  value={input}
                  maxLength={8000}
                  onChange={(e) =>
                    setDrafts((old) => ({
                      ...old,
                      [draftKey]: e.target.value,
                    }))
                  }
                  onKeyDown={(e) => {
                    if (
                      e.key === "Enter" &&
                      !e.shiftKey &&
                      !e.nativeEvent.isComposing
                    ) {
                      e.preventDefault();
                      void send();
                    }
                  }}
                />
                <div>
                  <span
                    className="workspace-composer-context"
                    title={activeProject?.name || "普通会话"}
                  >
                    <Folder size={14} />
                    {activeProject?.name || "普通会话"}
                  </span>
                  <div className="workspace-send-tools">
                    <select
                      className="workspace-applied-model workspace-effort"
                      aria-label="聊天大模型"
                      title={selectedModel || "模型未就绪"}
                      value={selectedModel || ""}
                      onChange={(e) => setModelChoice(e.target.value)}
                      disabled={archiveView || readOnly || !canSend || busy || creating || !modelChoices.length}
                    >
                      {!modelChoices.length && <option value="">{modelName || "模型未就绪"}</option>}
                      {modelChoices.map((model) => <option key={model} value={model}>{model}</option>)}
                    </select>
                    <select
                      className="workspace-effort"
                      aria-label="思考等级"
                      value={effort}
                      onChange={(e) => setEffort(e.target.value)}
                      disabled={archiveView || readOnly || !canSend || busy}
                    >
                      <option value="low">轻度</option>
                      <option value="medium">中</option>
                      <option value="high">高</option>
                      <option value="xhigh">极高</option>
                      <option value="max">Max</option>
                    </select>
                    {backendBusy ? (
                      <button
                        type="button"
                        className="button"
                        disabled={readOnly}
                        onClick={() => void stop()}
                      >
                        <Square size={14} />
                        停止生成
                      </button>
                    ) : busy ? (
                      <button type="button" className="button" disabled>正在显示回复…</button>
                    ) : (
                      <button
                        className="button primary"
                        disabled={
                          creating ||
                          archiveView ||
                          managing ||
                          loading ||
                          !input.trim() ||
                          readOnly ||
                          !canSend ||
                          profile.status !== "running"
                        }
                      >
                        <ArrowUp size={17} />
                        <span className="sr-only">发送</span>
                      </button>
                    )}
                  </div>
                </div>
              </form>
              <p className="workspace-composer-note">
                <span>Enter 发送 · Shift + Enter 换行</span>
              </p>
            </section>
          </div>
        </>
      )}
    </div>
  );
}
