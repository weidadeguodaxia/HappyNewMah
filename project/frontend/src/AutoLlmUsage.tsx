import { useEffect, useRef, useState, type FormEvent } from "react";
import { RefreshCw, X } from "lucide-react";
import { api, ApiError } from "./api";
import { Badge, Button } from "./components";
import type { Session, User } from "./types";
import "./AutoLlmUsage.css";

const states = {
  ready: "已开通",
  pending: "正在开通 AutoLLM",
  failed: "AutoLLM 开通未完成",
  not_configured: "此账户尚未配置 AutoLLM",
  disabled: "AutoLLM 已停用",
  unavailable: "AutoLLM 用量暂时无法获取",
};
const periods = { "5h": "5 小时", "7d": "7 天", all: "两个周期" };
type Period = keyof typeof periods;
type Amount = string | number | null;
type Window = { usedUsd?: Amount; limitUsd?: Amount; remainingUsd?: Amount; usedPercent?: number | null; expiresAt: number | null };
type Snapshot = {
  status: keyof typeof states;
  warning?: string;
  plan: { name: string; followsDefault?: boolean } | null;
  quota: { enabled: boolean; windows: Partial<Record<"5h" | "7d", Window>>; pendingCount: number | null; inflightCount: number | null } | null;
  usage: {
    start: number; end: number; requests: number | null; errors: number | null;
    tokens: number | null; estimatedCostUsd?: Amount; inputTokens?: number | null;
    outputTokens?: number | null; reasoningTokens?: number | null; cachedTokens?: number | null;
    unpricedRequests?: number | null; unknownUsageRequests?: number | null; retentionDays?: number | null;
  } | null;
};
type Props = {
  session: Session; owner?: User; onAuthError: (error: unknown) => void;
};
const counts = new Intl.NumberFormat("zh-CN");
const timestamp = (s: number) => new Date(s * 1000).toLocaleString("zh-CN", {
  month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
});
const count = (v?: number | null) => v == null ? "未提供" : counts.format(v);
const usd = (v?: Amount) => v == null ? "未提供" : `$${String(v).replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1")}`;

export default function AutoLlmUsage({ session, owner, onAuthError }: Props) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [days, setDays] = useState(1), [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true), [writing, setWriting] = useState(false);
  const [resetting, setResetting] = useState(false), [period, setPeriod] = useState<Period>("5h");
  const [resetUnknown, setResetUnknown] = useState(false);
  const [reason, setReason] = useState(""), [error, setError] = useState(""), [notice, setNotice] = useState("");
  const path = owner ? `/api/admin/users/${owner.id}/usage` : "/api/me/usage";
  useEffect(() => {
    const ctrl = new AbortController(), end = Math.floor(Date.now() / 1000);
    setLoading(true); setError(""); setSnapshot(null); setResetting(false);
    api<Snapshot>(`${path}?start=${end - days * 86400}&end=${end}`, session, { signal: ctrl.signal })
      .then((value) => { if (!ctrl.signal.aborted) setSnapshot(value); })
      .catch((e: unknown) => {
        if (ctrl.signal.aborted) return;
        setError((e as Error).message);
        if (e instanceof ApiError && e.status === 401) onAuthError(e);
      })
      .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    return () => ctrl.abort();
  }, [session, path, days, refresh, onAuthError]);
  async function action(type: "reset" | "retry") {
    if (!owner || writing) return;
    setWriting(true); setError(""); setNotice("");
    try {
      await api(type === "reset" ? `${path}/reset` : `/api/admin/users/${owner.id}/autollm/retry`,
        session, { method: "POST", body: type === "reset" ? { period, reason: reason.trim(), confirm: true } : {} });
      setReason(""); setResetting(false);
      setNotice(type === "reset" ? `已重置${periods[period]}额度，历史用量已保留。` : "已提交重新开通请求。");
      setRefresh((n) => n + 1);
    } catch (e) {
      const uncertain = type === "reset" && e instanceof ApiError &&
        (e.status === 0 || [502, 503, 504].includes(e.status) || e.code === "RESET_OUTCOME_UNKNOWN");
      if (uncertain) { setResetUnknown(true); setResetting(false); }
      setError(uncertain ? "重置结果尚未确认。请先刷新额度，核对操作审计，避免重复重置。" : (e as Error).message);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally { setWriting(false); }
  }
  function submitReset(e: FormEvent) {
    e.preventDefault();
    if (reason.trim()) void action("reset");
  }
  const usage = snapshot?.usage, quota = snapshot?.quota;
  return <section className="panel autollm-usage" aria-label="AutoLLM 用量">
    <div className="panel-title">
      <div><h2>{owner ? `${owner.displayName} 的 AutoLLM 用量` : "我的 AutoLLM 用量"}</h2>
        <p>{owner && `@${owner.username} · `}仅统计平台 AutoLLM，自定义厂商不计入。</p>
      </div>
      <Button icon={RefreshCw} disabled={loading || writing} onClick={() => {setNotice(""); setResetUnknown(false); setRefresh((n) => n + 1);}}>刷新用量</Button>
    </div>
    <div className="autollm-usage-body">
      {loading && <p role="status">正在读取套餐和用量…</p>}
      {error && <p className="form-error" role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      {snapshot && <>
        {snapshot.warning && <p role="status">{snapshot.warning}</p>}
        <div className="autollm-usage-line">
          <strong>{snapshot.plan?.name ?? "平台 AutoLLM"}{snapshot.plan?.followsDefault && <small>跟随默认套餐</small>}</strong>
          <Badge tone={snapshot.status === "ready" ? "green" : snapshot.status === "pending" ? "amber" : "neutral"}>{states[snapshot.status]}</Badge>
        </div>
        {snapshot.status === "failed" && owner && <Button disabled={writing} onClick={() => void action("retry")}>重新开通</Button>}
        {quota && <>
          <div className="autollm-section-heading"><h3>套餐额度</h3><span>{quota.enabled ? (owner ? "按周期限额 · 美元" : "按周期限额") : "未启用限额"}</span></div>
          <div className="autollm-quota-grid">{(["5h", "7d"] as const).map((k) => {
            const w = quota.windows[k];
            return <div className="autollm-window" key={k}>
              <h4>{periods[k]}额度</h4>
              {w ? <>
                <dl>{owner ? <><div><dt>剩余</dt><dd>{usd(w.remainingUsd)}</dd></div>
                  <div><dt>已用 / 上限</dt><dd>{usd(w.usedUsd)} / {usd(w.limitUsd)}</dd></div></> :
                  <div><dt>已用</dt><dd>{w.usedPercent == null ? "未提供" : `${w.usedPercent}%`}</dd></div>}</dl>
                <small>{w.expiresAt == null ? "周期尚未开始" : `${timestamp(w.expiresAt)} 到期`}</small>
              </> : <small>暂无周期数据</small>}
            </div>;
          })}</div>
          <small>在途请求：{count(quota.inflightCount)} · 待核账：{count(quota.pendingCount)}</small>
        </>}
        {(usage || snapshot.status === "ready") && <>
          <div className="autollm-section-heading"><h3>使用统计</h3>
            <select aria-label="统计时段" value={days} disabled={writing} onChange={(e) => {setNotice(""); setDays(Number(e.target.value));}}>
              <option value={1}>最近 24 小时</option><option value={7}>最近 7 天</option><option value={30}>最近 30 天</option>
            </select>
          </div>
          {usage ? <>
            <dl className="autollm-metrics">
              <div><dt>请求数</dt><dd>{count(usage.requests)}</dd></div>
              <div><dt>错误数</dt><dd>{count(usage.errors)}</dd></div>
              <div><dt>总 Token</dt><dd>{count(usage.tokens)}</dd></div>
              {owner && <div><dt>估算费用</dt><dd>{usd(usage.estimatedCostUsd)}</dd></div>}
            </dl>
            <details className="autollm-breakdown"><summary>统计明细</summary>
              <dl>{([["输入 Token", usage.inputTokens], ["输出 Token", usage.outputTokens],
                ["推理 Token", usage.reasoningTokens], ["缓存读取 Token", usage.cachedTokens],
                ["未获得用量的请求", usage.unknownUsageRequests], ...(owner ? [["未估价的请求", usage.unpricedRequests] as const] : [])] as const).map(([k,v]) => <div key={k}><dt>{k}</dt><dd>{count(v)}</dd></div>)}</dl>
            </details>
            <small>{timestamp(usage.start)} 至 {timestamp(usage.end)}。{owner && "估算费用与套餐已用额度分别统计。"}
              {owner && (usage.unpricedRequests || 0) > 0 && `其中 ${count(usage.unpricedRequests)} 次请求未计入估算费用。`}
              {usage.retentionDays != null && usage.retentionDays > 0 && `统计记录保留 ${usage.retentionDays} 天。`}
            </small>
          </> : <p>此时段的使用统计暂不可用。</p>}
        </>}
        {owner && quota && (resetting ? <form className="settings-form autollm-reset" onSubmit={submitReset}>
          <h3>重置 {owner.displayName} 的额度</h3>
          <label>重置周期<select value={period} disabled={writing} onChange={(e) => setPeriod(e.target.value as Period)}>
            {Object.entries(periods).map(([k,v]) => <option key={k} value={k}>{v}</option>)}
          </select></label>
          <label>重置原因<input value={reason} maxLength={300} disabled={writing} required onChange={(e) => setReason(e.target.value)} /></label>
          <small>仅结束所选额度周期；历史用量和待核账记录会保留。</small>
          <div className="autollm-reset-actions">
            <Button disabled={writing} onClick={() => {setReason(""); setResetting(false);}}>取消</Button>
            <Button primary type="submit" disabled={writing || !reason.trim()}>{writing ? "正在重置…" : "确认重置额度"}</Button>
          </div>
        </form> : <Button disabled={resetUnknown} onClick={() => {setNotice(""); setResetting(true);}}>重置用户额度</Button>)}
      </>}
    </div>
  </section>;
}

export function AdminUsageDialog({session, owner, close, onAuthError}: Props & {owner: User; close: () => void}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return <dialog ref={ref} className="modal autollm-dialog" aria-label={`${owner.displayName} 的 AutoLLM 用量`}
    onCancel={(e) => {e.preventDefault(); close();}}>
    <div className="autollm-dialog-close"><button type="button" className="icon-button" aria-label="关闭用量详情" onClick={close}><X size={18}/></button></div>
    <AutoLlmUsage session={session} owner={owner} onAuthError={onAuthError}/>
  </dialog>;
}
