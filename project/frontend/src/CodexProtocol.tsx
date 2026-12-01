import { useResourceRefresh } from "./resourceEvents";
import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, Check, CheckCheck, RefreshCw, ShieldCheck } from "lucide-react";
import { api, ApiError, date } from "./api";
import { Badge, Button, Empty } from "./components";
import type { Session } from "./types";
import "./CodexProtocol.css";

type Summary = {
  pendingCount: number;
  openCount: number;
  acknowledgedCount: number;
  resolvedCount: number;
  catalogCount: number;
  collectionDegradedCount: number;
  collection: { ownerId: string; message: string; lastSuccess: string | null }[];
  collector: { error_code: string | null; last_success: string | null } | null;
};
type Alert = {
  id: string;
  version: string;
  adapter: string;
  kind: string;
  eventType: string;
  issue: string;
  field: string;
  occurrences: number;
  firstSeen: string;
  lastSeen: string;
  status: "open" | "acknowledged" | "resolved";
};
type Entry = {
  version: string;
  kind: string;
  eventType: string;
  policy: string;
  requiredFields: string[];
};
const base = "/api/admin/codex-protocol";
const issueNames: Record<string, string> = {
  unknown_type: "未知事件类型",
  invalid_shape: "事件结构不兼容",
  unsupported_interaction: "网页尚未支持此交互",
  unknown_item_type: "未知会话条目类型",
  unknown_version: "缺少版本协议基线",
  capacity_exceeded: "诊断类型数量达到上限",
  storage_unavailable: "诊断持久化异常",
};
const kindNames: Record<string, string> = {
  notification: "通知", request: "交互请求", item: "会话条目", response: "接口响应", observer: "诊断服务",
};
const policyNames: Record<string, string> = {
  supported: "已支持", ignored: "有意忽略", unsupported: "交互待支持",
};
const statusNames: Record<string, string> = {
  open: "待处理", acknowledged: "已读", resolved: "已解决", all: "全部",
};

export default function CodexProtocol({ session, onAuthError, onSummaryChange, refreshVersion = 0 }: {
  session: Session;
  onAuthError: (error: unknown) => void;
  onSummaryChange?: (count: number, unavailable: boolean) => void;
  refreshVersion?: number;
}) {
  const [tab, setTab] = useState<"alerts" | "catalog">("alerts");
  const [status, setStatus] = useState("open");
  const [version, setVersion] = useState("");
  const [policy, setPolicy] = useState("");
  const [summary, setSummary] = useState<Summary | null>(null);
  const [alerts, setAlerts] = useState<Alert[]>([]);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [versions, setVersions] = useState<string[]>([]);
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const sequence = useRef(0);
  const callbacks = useRef({ onAuthError, onSummaryChange });
  callbacks.current = { onAuthError, onSummaryChange };

  const load = useCallback(async (signal?: AbortSignal) => {
    const request = ++sequence.current;
    setLoading(true);
    setError("");
    try {
      const query = new URLSearchParams({ offset: String(offset) });
      if (tab === "alerts") query.set("status", status);
      else {
        if (version) query.set("version", version);
        if (policy) query.set("policy", policy);
      }
      const [nextSummary, result] = await Promise.all([
        api<Summary>(`${base}/summary`, session, { signal }),
        tab === "alerts"
          ? api<{ alerts: Alert[]; hasMore: boolean }>(`${base}/alerts?${query}`, session, { signal })
          : api<{ entries: Entry[]; versions: string[]; hasMore: boolean }>(`${base}/catalog?${query}`, session, { signal }),
      ]);
      if (signal?.aborted || request !== sequence.current) return;
      setSummary(nextSummary);
      callbacks.current.onSummaryChange?.(nextSummary.pendingCount, nextSummary.collectionDegradedCount > 0);
      if ("alerts" in result) setAlerts(result.alerts);
      else {
        setEntries(result.entries);
        setVersions(result.versions);
      }
      setHasMore(result.hasMore);
    } catch (error) {
      if ((error as Error).name !== "AbortError" && !signal?.aborted && request === sequence.current) {
        setError((error as Error).message);
        if (error instanceof ApiError && error.status === 401) callbacks.current.onAuthError(error);
      }
    } finally {
      if (!signal?.aborted && request === sequence.current) setLoading(false);
    }
  }, [session.csrfToken, tab, status, version, policy, offset]);

  useEffect(() => {
    const abort = new AbortController();
    void load(abort.signal);
    return () => { abort.abort(); sequence.current++; };
  }, [load, refreshVersion]);

  useResourceRefresh(["protocol"], () => load());

  async function update(alert: Alert, nextStatus: "acknowledged" | "resolved") {
    setSaving(alert.id);
    setError("");
    setNotice("");
    try {
      await api(`${base}/alerts/${alert.id}`, session, {
        method: "PATCH", body: { status: nextStatus, expectedOccurrences: alert.occurrences },
      });
      setNotice(nextStatus === "resolved" ? "已标记解决；新事件再次出现时会重新提醒。" : "已标记已读。");
      await load();
    } catch (error) {
      setError((error as Error).message);
      if (error instanceof ApiError && error.status === 401) callbacks.current.onAuthError(error);
    } finally { setSaving(""); }
  }

  function filter(action: () => void) {
    setOffset(0);
    setNotice("");
    action();
  }

  return <div className="protocol-management" aria-busy={loading}>
    <section className="panel">
      <div className="panel-title">
        <div><h2>Codex 协议兼容性</h2><p>检查原生事件适配情况，处理版本与交互异常。</p></div>
        <Button icon={RefreshCw} disabled={loading} onClick={() => void load()}>刷新记录</Button>
      </div>
      <div className="protocol-summary" aria-live="polite">
        <span>待处理 <strong>{summary?.openCount ?? "—"}</strong></span>
        <span>已读 <strong>{summary?.acknowledgedCount ?? "—"}</strong></span>
        <span>已解决 <strong>{summary?.resolvedCount ?? "—"}</strong></span>
        <span>已登记类型 <strong>{summary?.catalogCount ?? "—"}</strong></span>
      </div>
      {!!summary?.collectionDegradedCount && <div role="alert" className="protocol-warning">
        <AlertTriangle size={18} aria-hidden="true" />
        <div><strong>诊断采集需要核对</strong><p>部分运行环境暂时无法可靠上报，告警列表可能尚未完整更新。</p>
          {summary.collector?.error_code && <p>平台诊断采集暂不可用。</p>}
          {summary.collection.map((row) => <p key={row.ownerId}>环境 {row.ownerId.slice(0, 8)}：{row.message}；上次成功 {row.lastSuccess ? date(row.lastSuccess) : "尚无记录"}</p>)}
        </div>
      </div>}
      <div className="protocol-tabs" role="tablist" aria-label="兼容性记录分类">
        <button type="button" role="tab" aria-selected={tab === "alerts"} onClick={() => filter(() => setTab("alerts"))}>兼容性告警</button>
        <button type="button" role="tab" aria-selected={tab === "catalog"} onClick={() => filter(() => setTab("catalog"))}>已知事件目录</button>
      </div>
      {error && <p className="protocol-error" role="alert">{error}</p>}
      {notice && <p className="protocol-notice" role="status">{notice}</p>}
      {tab === "alerts" ? <>
        <div className="protocol-filters"><label>处理状态<select aria-label="告警处理状态" value={status} onChange={(e) => filter(() => setStatus(e.target.value))}>
          {Object.entries(statusNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label><p>记录类型、版本、字段路径与次数；不保存会话正文或工具输出。</p></div>
        {!alerts.length && !loading && !error && !!summary ? <Empty icon={ShieldCheck} title={status === "open" ? "当前没有待处理告警" : "没有符合条件的告警"} description="新的不兼容事件会在后台采集后显示。" /> : <div className="protocol-alert-list">
          {alerts.map((alert) => <article className="protocol-alert" key={alert.id}>
            <div className="protocol-alert-heading"><div><h3>{issueNames[alert.issue] || "协议兼容异常"}</h3><code>{alert.eventType}</code></div><Badge tone={alert.status === "open" ? "amber" : "neutral"}>{statusNames[alert.status]}</Badge></div>
            <dl><div><dt>版本</dt><dd>{alert.version}</dd></div><div><dt>类型</dt><dd>{kindNames[alert.kind] || alert.kind}</dd></div><div><dt>出现次数</dt><dd>{alert.occurrences}</dd></div><div><dt>最近出现</dt><dd>{date(alert.lastSeen)}</dd></div>
              {alert.field && <div className="protocol-field"><dt>字段路径</dt><dd><code>{alert.field}</code></dd></div>}
            </dl>
            <div className="protocol-alert-actions">
              {alert.status === "open" && <Button icon={Check} disabled={!!saving} onClick={() => void update(alert, "acknowledged")}>标记已读</Button>}
              {alert.status !== "resolved" && <Button icon={CheckCheck} disabled={!!saving} onClick={() => void update(alert, "resolved")}>标记解决</Button>}
            </div>
          </article>)}
        </div>}
      </> : <>
        <div className="protocol-filters"><label>Codex 版本<select aria-label="事件目录版本" value={version} onChange={(e) => filter(() => setVersion(e.target.value))}>
          <option value="">全部版本</option>{versions.map((v) => <option key={v} value={v}>{v}</option>)}
        </select></label><label>适配状态<select aria-label="事件适配状态" value={policy} onChange={(e) => filter(() => setPolicy(e.target.value))}>
          <option value="">全部状态</option>{Object.entries(policyNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label></div>
        {!entries.length && !loading && !error && !!summary ? <Empty title="暂无事件目录" description="目录随开发者验证的版本发布后登记。" /> : <div className="table-wrap plain"><table className="protocol-catalog"><thead><tr><th>版本</th><th>事件类型</th><th>分类</th><th>处理策略</th></tr></thead><tbody>
          {entries.map((entry) => <tr key={`${entry.version}:${entry.kind}:${entry.eventType}`}><td>{entry.version}</td><td><code>{entry.eventType}</code></td><td>{kindNames[entry.kind]}</td><td><Badge>{policyNames[entry.policy]}</Badge></td></tr>)}
        </tbody></table></div>}
      </>}
      <div className="protocol-pagination"><Button disabled={loading || offset === 0} onClick={() => setOffset(Math.max(0, offset - 30))}>上一页</Button><span>第 {Math.floor(offset / 30) + 1} 页</span><Button disabled={loading || !hasMore} onClick={() => setOffset(offset + 30)}>下一页</Button></div>
    </section>
  </div>;
}
