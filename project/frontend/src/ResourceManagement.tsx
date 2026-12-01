import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { RefreshCw, Search, Server, SlidersHorizontal, X } from "lucide-react";
import { api, ApiError } from "./api";
import { Badge, Button, Empty } from "./components";
import type { Session, User } from "./types";

type Limits = { cpuMillis: number; memoryMiB: number };
type Resource = {
  user: User;
  state: string;
  limits?: Limits;
  actual?: Limits | null;
  applied?: boolean;
  revision?: string;
  editable: boolean;
  error?: string;
};
type Resources = {
  users: Resource[];
  defaults: Limits;
  bounds: { maxCpuMillis: number; maxMemoryMiB: number };
};
const states: Record<string, string> = {
  running: "运行中",
  stopped: "已停止",
  retained: "待重建",
  uninitialized: "未初始化",
  unknown: "待核对",
};
const cpu = (n: number) => (n === 0 ? "不限" : `${n / 1000} 核`);
const memory = (n: number) =>
  n === 0 ? "不限" : n >= 1024 ? `${n / 1024} GiB` : `${n} MiB`;

export default function ResourceManagement({
  session,
  refreshVersion,
  onAuthError,
}: {
  session: Session;
  refreshVersion: number;
  onAuthError: (e: unknown) => void;
}) {
  const [data, setData] = useState<Resources | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("");
  const [editing, setEditing] = useState<Resource | null>(null);
  const [notice, setNotice] = useState("");
  const load = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError("");
      try {
        setData(
          await api<Resources>("/api/admin/resources", session, { signal }),
        );
      } catch (e) {
        if ((e as Error).name !== "AbortError") {
          setError((e as Error).message);
          if (e instanceof ApiError && e.status === 401) onAuthError(e);
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [session, onAuthError],
  );
  useEffect(() => {
    const abort = new AbortController();
    void load(abort.signal);
    return () => abort.abort();
  }, [load, refreshVersion]);
  const users = (data?.users || []).filter(
    (r) =>
      `${r.user.displayName} ${r.user.username}`
        .toLowerCase()
        .includes(search.toLowerCase()) &&
      (!filter || r.state === filter),
  );
  return (
    <section className="panel resource-panel" aria-busy={loading}>
      <div className="panel-title">
        <div>
          <h2>用户容器配额</h2>
          <p>逐用户管理 CPU 与内存上限，配置在保留数据重建后继续生效。</p>
        </div>
        <Badge>{data ? `${data.users.length} 位用户` : "读取中"}</Badge>
      </div>
      <div className="resource-toolbar">
        <label className="search-input">
          <Search size={17} />
          <input
            aria-label="搜索资源用户"
            placeholder="搜索用户名或显示名称"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </label>
        <select
          aria-label="筛选容器状态"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        >
          <option value="">全部容器状态</option>
          {Object.entries(states).map(([key, label]) => (
            <option key={key} value={key}>
              {label}
            </option>
          ))}
        </select>
        <Button
          className="resource-mobile-refresh"
          icon={RefreshCw}
          disabled={loading}
          onClick={() => void load()}
        >
          刷新
        </Button>
      </div>
      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button onClick={() => void load()}>重试</button>
        </div>
      )}
      {notice && (
        <p className="resource-notice" role="status">
          {notice}
        </p>
      )}
      {!data && loading ? (
        <p className="resource-note">正在核对容器配置…</p>
      ) : !users.length ? (
        <Empty
          title={search || filter ? "没有匹配的用户" : "暂无用户资源"}
          description="可调整搜索条件或刷新后重试。"
          icon={Server}
        />
      ) : (
        <div className="table-wrap plain">
          <table className="resource-table">
            <thead>
              <tr>
                <th>用户</th>
                <th>容器状态</th>
                <th>CPU 配额</th>
                <th>内存配额</th>
                <th>存储配额</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {users.map((r) => (
                <tr key={r.user.id}>
                  <td>
                    <strong>{r.user.displayName}</strong>
                    <small className="resource-secondary">
                      {r.user.username}
                      {r.user.status === "disabled" ? " · 账户已停用" : ""}
                    </small>
                  </td>
                  <td>
                    <Badge
                      tone={
                        r.state === "running"
                          ? "green"
                          : r.state === "unknown"
                            ? "amber"
                            : "neutral"
                      }
                    >
                      {states[r.state]}
                    </Badge>
                    {r.actual && !r.applied && (
                      <small className="resource-secondary">配额待应用</small>
                    )}
                  </td>
                  <td>
                    {r.limits ? cpu(r.limits.cpuMillis) : "—"}
                    {r.actual && !r.applied && (
                      <small className="resource-secondary">
                        实际：{cpu(r.actual.cpuMillis)}
                      </small>
                    )}
                    {r.state === "uninitialized" && (
                      <small className="resource-secondary">新容器默认值</small>
                    )}
                  </td>
                  <td>
                    {r.limits ? memory(r.limits.memoryMiB) : "—"}
                    {r.actual && !r.applied && (
                      <small className="resource-secondary">
                        实际：{memory(r.actual.memoryMiB)}
                      </small>
                    )}
                    {r.state === "uninitialized" && (
                      <small className="resource-secondary">新容器默认值</small>
                    )}
                  </td>
                  <td>
                    <span>共享存储</span>
                    <small className="resource-secondary">未设置硬配额</small>
                  </td>
                  <td>
                    <Button
                      icon={SlidersHorizontal}
                      disabled={!r.editable || loading}
                      title={
                        !r.editable
                          ? r.error || "请先初始化或恢复容器"
                          : undefined
                      }
                      onClick={() => {
                        setNotice("");
                        setEditing(r);
                      }}
                    >
                      编辑配置
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="resource-note">
        CPU
        为可使用的核心数上限，内存为硬限制。存储暂不支持逐用户硬配额；资源用量监控暂未接入。
      </p>
      {editing && data && (
        <ResourceEditor
          key={editing.user.id}
          row={editing}
          bounds={data.bounds}
          session={session}
          close={() => setEditing(null)}
          saved={async (message) => {
            setEditing(null);
            setNotice(message);
            await load();
          }}
          onAuthError={onAuthError}
        />
      )}
    </section>
  );
}

function ResourceEditor({
  row,
  bounds,
  session,
  close,
  saved,
  onAuthError,
}: {
  row: Resource;
  bounds: Resources["bounds"];
  session: Session;
  close: () => void;
  saved: (message: string) => Promise<void>;
  onAuthError: (e: unknown) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [current, setCurrent] = useState(row);
  const [cpuValue, setCpuValue] = useState(
    String(row.limits!.cpuMillis / 1000),
  );
  const [memoryValue, setMemoryValue] = useState(String(row.limits!.memoryMiB));
  const [uncertain, setUncertain] = useState(false);
  useEffect(() => {
    const d = ref.current;
    d?.showModal();
    return () => d?.close();
  }, []);
  async function reread() {
    setBusy(true);
    setError("");
    try {
      const result = await api<Resources>("/api/admin/resources", session);
      const next = result.users.find((r) => r.user.id === row.user.id);
      if (!next?.editable || !next.limits)
        throw new Error("容器暂不可编辑，请关闭后刷新列表核对。");
      setCurrent(next);
      setCpuValue(String(next.limits.cpuMillis / 1000));
      setMemoryValue(String(next.limits.memoryMiB));
      setUncertain(false);
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally {
      setBusy(false);
    }
  }
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result = await api<{ resource: Resource }>(
        `/api/admin/resources/${row.user.id}`,
        session,
        {
          method: "PATCH",
          body: {
            limits: {
              cpuMillis: Math.round(Number(cpuValue) * 1000),
              memoryMiB: Number(memoryValue),
            },
            expectedRevision: current.revision,
          },
        },
      );
      await saved(
        result.resource.applied
          ? "配额已保存，并已核验容器实际限制。"
          : "配额已保存，将在容器重建时生效。",
      );
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
      if (
        e instanceof ApiError &&
        (e.status === 0 || e.status === 409 || e.status >= 500)
      )
        setUncertain(true);
    } finally {
      setBusy(false);
    }
  }
  const lowering =
    current.actual && Number(memoryValue) < current.actual.memoryMiB;
  return (
    <dialog
      ref={ref}
      className="modal"
      aria-labelledby="resource-editor-title"
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) close();
      }}
    >
      <div className="modal-header">
        <h2 id="resource-editor-title">编辑资源配置</h2>
        <button
          className="icon-button"
          aria-label="关闭资源配置"
          disabled={busy}
          onClick={close}
        >
          <X size={18} />
        </button>
      </div>
      <form onSubmit={submit}>
        <fieldset className="form-fields" disabled={busy || uncertain}>
          <p>
            {row.user.displayName} · {row.user.username}
          </p>
          <label>
            CPU 配额（核）
            <input
              type="number"
              name="cpu"
              min="0.1"
              max={bounds.maxCpuMillis / 1000}
              step="0.1"
              required
              value={cpuValue}
              onChange={(e) => setCpuValue(e.target.value)}
            />
            <small>0.1–{bounds.maxCpuMillis / 1000} 核，以 0.1 核递增。</small>
          </label>
          <label>
            内存配额（MiB）
            <input
              type="number"
              name="memory"
              min="128"
              max={bounds.maxMemoryMiB}
              step="128"
              required
              value={memoryValue}
              onChange={(e) => setMemoryValue(e.target.value)}
            />
            <small>
              128–{bounds.maxMemoryMiB} MiB，以 128 MiB 递增；1024 MiB = 1 GiB。
            </small>
          </label>
          <div className="confirmation-note">
            {current.actual
              ? "保存后直接应用，无需重启容器。降低内存上限可能导致用户进程被终止，请确认当前任务可承受此调整。"
              : "当前仅保留用户数据，保存的配置将在重建容器时生效。"}
          </div>
          {lowering && (
            <label className="resource-confirm">
              <input type="checkbox" required />
              我已确认降低内存上限对当前任务的影响
            </label>
          )}
        </fieldset>
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        {uncertain && (
          <Button disabled={busy} onClick={() => void reread()}>
            重新读取配置
          </Button>
        )}
        <div className="modal-footer">
          <Button disabled={busy} onClick={close}>
            取消
          </Button>
          <Button primary type="submit" disabled={busy || uncertain}>
            {busy ? "正在核验…" : "保存配置"}
          </Button>
        </div>
      </form>
    </dialog>
  );
}
