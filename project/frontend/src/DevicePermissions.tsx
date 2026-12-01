import { useEffect, useRef, useState } from "react";
import { Folder, FolderOpen, RefreshCw } from "lucide-react";
import { api, ApiError } from "./api";
import { Badge, Button } from "./components";
import type { Session } from "./types";

type Access = "readonly" | "none";
type Rule = { path: string; access: Access };
type Policy = { noDeleteMove: boolean; protect: boolean; directories: Rule[]; revision: number };
type Permissions = { policy: Policy; supported: boolean; applied: boolean };
type Device = {
  id: string; name: string; online: boolean; enabled: boolean; platform: string;
  supportsPermissions?: boolean; permissionsRevision?: number; permissionsApplied?: boolean;
};
type Entry = { path: string; name: string };
type Listing = { directories: Entry[]; truncated: boolean };

function validPermissions(data: Permissions) {
  const p = data?.policy;
  if (!p || typeof data.supported !== "boolean" || typeof data.applied !== "boolean" ||
      !Number.isSafeInteger(p.revision) || p.revision < 1 || typeof p.protect !== "boolean" ||
      typeof p.noDeleteMove !== "boolean" || !Array.isArray(p.directories) ||
      !p.directories.every(d => d && typeof d.path === "string" && ["readonly", "none"].includes(d.access))) {
    throw new Error("无法核对服务端返回的权限规则，请重新读取。");
  }
  return data;
}
const absolute = (path: string, platform: string) => platform === "windows"
  ? /^[a-z]:\\/i.test(path) && !/[<>:"/|?*]|~[0-9]/.test(path.slice(2)) && (path.length === 3 || path.slice(3).split("\\").every(part => part !== "" && !/[. ]$/.test(part))) : path.startsWith("/");

export default function DevicePermissions({ device, session, canOperate, onAuthError, onSaved, refreshVersion, visible }: {
  device: Device; session: Session; canOperate: boolean; onAuthError: (e: unknown) => void;
  onSaved: () => Promise<void>; refreshVersion: number; visible: boolean;
}) {
  const endpoint = `/api/devices/${device.id}/permissions`;
  const [saved, setSaved] = useState<Permissions | null>(null);
  const [draft, setDraft] = useState<Policy | null>(null);
  const [reload, setReload] = useState(0);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [readError, setReadError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [notice, setNotice] = useState("");
  const read = useRef<AbortController | null>(null);
  const write = useRef<AbortController | null>(null);
  useEffect(() => () => write.current?.abort(), []);
  useEffect(() => {
    if (write.current || !visible) return;
    const controller = new AbortController();
    read.current = controller;
    setLoading(true);
    void api<Permissions>(endpoint, session, { signal: controller.signal }).then(validPermissions).then(data => {
      if (controller.signal.aborted) return;
      setSaved(data);
      setReadError("");
    }).catch(e => {
      if (controller.signal.aborted) return;
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
      setReadError(e.message);
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [endpoint, session, reload, refreshVersion, device.online, device.supportsPermissions, device.permissionsRevision, device.permissionsApplied, onAuthError, visible]);

  const policy = draft ?? saved?.policy;
  const stale = conflict || (!!draft && draft.revision !== saved?.policy.revision);
  const locked = !canOperate || saving || !!readError || stale;
  const supported = saved?.supported && device.supportsPermissions !== false;
  const applied = supported && saved?.applied && device.permissionsApplied !== false &&
    (device.permissionsRevision == null || device.permissionsRevision === saved.policy.revision);
  const browseIssue = !device.online ? "电脑离线，无法浏览实际目录。" : !supported ? "当前客户端不支持浏览实际目录，请更新客户端。" : !device.enabled ? "电脑端已关闭允许操作，无法浏览实际目录。" : !applied ? "权限规则尚未同步，暂时无法浏览目录。" : "";
  function edit(patch: Partial<Policy>) {
    if (!policy || locked) return;
    setDraft({ ...policy, ...patch });
    setNotice("");
  }
  async function save() {
    if (!policy || locked || loading || write.current) return;
    read.current?.abort();
    const controller = new AbortController();
    write.current = controller;
    setSaving(true); setError(""); setNotice("");
    try {
      const { noDeleteMove, protect, directories, revision } = policy;
      const data = validPermissions(await api<Permissions>(endpoint, session, {
        method: "PUT", body: { noDeleteMove, protect, directories, revision }, signal: controller.signal,
      }));
      if (controller.signal.aborted) return;
      setSaved(data); setDraft(null); setNotice("规则已保存。");
      write.current = null;
      await onSaved();
    } catch (e) {
      if (controller.signal.aborted) return;
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
      if (e instanceof ApiError && e.status === 409 && e.code === "DEVICE_PERMISSION_CONFLICT") setConflict(true);
      else if (e instanceof ApiError && e.code === "DEVICE_BUSY") setError("电脑还有在途操作。请在「操作记录」核对或停止任务，待任务结束后再保存；本次更改已保留。");
      else setError((e as Error).message);
    } finally {
      write.current = null;
      if (!controller.signal.aborted) setSaving(false);
    }
  }
  function reread() {
    setDraft(null); setConflict(false); setNotice(""); setError(""); setReload(n => n + 1);
  }
  const status = readError ? "无法核对状态" : loading ? "正在核对" : !device.online ? "电脑离线，未确认生效" : !supported ? "客户端不支持" : applied ? "客户端已生效" : "等待客户端同步";
  return <section className="panel device-policy">
    <div className="panel-title device-panel-title"><div>
      <h2>{device.name} · 权限控制</h2>
      <p>规则仅用于这台电脑，不会开启无人值守，也不会替代本机授权。</p>
    </div>{saved && <Badge tone={status === "客户端已生效" ? "green" : "neutral"}>当前规则：{status}</Badge>}</div>
    <div className="device-policy-body">
      {(readError || error) && <p className="error-banner" role="alert">{readError || error}</p>}
      {stale && <p className="error-banner" role="alert">规则已在其他位置变更，请重新读取后编辑，不会覆盖新版本。</p>}
      {!policy && loading && <p role="status">正在读取规则…</p>}
      {policy && <>
        {saved && !supported && device.online && <p>此客户端无法执行完整规则。仍可设置规则；保存保护规则后，旧客户端仅保留安全操作。</p>}
        <label className="device-policy-check"><input type="checkbox" checked={policy.noDeleteMove} disabled={locked}
          onChange={event => edit({ noDeleteMove: event.target.checked })} />禁止删除或移动非临时文件（含移入回收站，默认开启）</label>
        <label className="device-policy-check"><input type="checkbox" checked={policy.protect} disabled={locked}
          onChange={event => edit({ protect: event.target.checked })} />保护重点目录</label>
        {policy.protect && <div className="device-rule-box">
          <h3>重点目录</h3><p>规则包括所有子目录，重叠时取更严格的权限。只读：可读取，不能修改。不可读：不向助手列出，不能读取或修改。关闭保护会停用规则，但保留目录清单。</p>
          {policy.directories.length === 0 && <p>尚未添加目录。</p>}
          {policy.directories.map((rule, i) => <div className="device-rule-row" key={rule.path}>
            <strong>{rule.path}</strong>
            <select aria-label={`${rule.path} 的访问权限`} value={rule.access} disabled={locked}
              onChange={event => edit({ directories: policy.directories.map((d, j) => j === i ? { ...d, access: event.target.value as Access } : d) })}>
              <option value="readonly">只读</option><option value="none">不可读</option>
            </select>
            <Button disabled={locked} onClick={() => edit({ directories: policy.directories.filter((_, j) => i !== j) })}>移除</Button>
          </div>)}
          {!locked && visible && <DirectoryPicker device={device} session={session} issue={browseIssue} rules={policy.directories}
            onAuthError={onAuthError} add={path => edit({ directories: [...policy.directories, { path, access: "readonly" }] })} />}
        </div>}
        <p>在支持规则的客户端，开启任一保护或本机无人值守后，助手可检查连接、列出或读取 HappyNewMah-Share 共享目录内允许访问的文件。{device.platform === "macos" ? "macOS 在此模式下不允许写入。" : "允许写入的位置可新建 .txt 文件。"}不能覆盖或传输文件，也不能使用通用桌面、Shell 或网络代理。{device.platform === "ubuntu" ? "Ubuntu 还可执行只读磁盘诊断、读取本机已授权网页的可见内容。" : "Windows 和 macOS 在此模式下不开放网页操控或磁盘诊断。"}</p>
        {!canOperate && <p>当前用户组未开放修改权限。</p>}
      </>}
      <div className="device-actions">
        {policy && <Button primary disabled={locked || loading} onClick={() => void save()}>{saving ? "正在保存…" : "保存规则"}</Button>}
        <Button icon={RefreshCw} disabled={saving || loading} onClick={reread}>{draft ? "放弃更改并重新读取" : "重新读取"}</Button>
        <span role="status">{draft ? "有未保存的更改" : notice}</span>
      </div>
    </div>
  </section>;
}

function DirectoryPicker({ device, session, issue, rules, add, onAuthError }: {
  device: Device; session: Session; issue: string; rules: Rule[]; add: (path: string) => void; onAuthError: (e: unknown) => void;
}) {
  const [trail, setTrail] = useState<string[]>([]);
  const [listing, setListing] = useState<Listing | null>(null);
  const [pending, setPending] = useState("");
  const [error, setError] = useState("");
  const [manual, setManual] = useState("");
  const work = useRef<AbortController | null>(null);
  useEffect(() => {
    setListing(null); setTrail([]); setError(""); setPending("");
    return () => work.current?.abort();
  }, [issue]);
  const contains = (path: string) => rules.some(rule => rule.path === path);
  async function browse(next: string[]) {
    if (issue || pending) return;
    work.current?.abort();
    const controller = new AbortController();
    work.current = controller;
    const signal = controller.signal;
    const base = `/api/devices/${device.id}`;
    setTrail(next); setListing(null); setError(""); setPending("正在请求目录…");
    const timeout = window.setTimeout(() => controller.abort("timeout"), 90000);
    try {
      const created = await api<{ task: { id: string } }>(`${base}/permission-directories`, session, {
        method: "POST", body: { path: next.at(-1) ?? "" }, signal,
      });
      if (!created?.task?.id) throw new Error("未收到目录任务编号。");
      while (!signal.aborted) {
        const { task } = await api<{ task: { state: string; result?: Listing; error?: string } }>(
          `${base}/tasks/${encodeURIComponent(created.task.id)}`, session, { signal });
        if (signal.aborted) return;
        if (task.state === "succeeded") {
          const result = task.result;
          if (!result || typeof result.truncated !== "boolean" || !Array.isArray(result.directories) || !result.directories.every(
            d => d && typeof d.name === "string" && typeof d.path === "string" && absolute(d.path, device.platform))) {
            throw new Error("无法核对设备返回的目录列表。");
          }
          setListing(result); return;
        }
        if (!["queued", "received", "awaiting_approval", "running", "unknown"].includes(task.state)) throw new Error(task.error || "未能读取目录，请检查电脑端授权。");
        setPending(task.state === "awaiting_approval" ? "等待电脑端授权…" : "正在等待读取目录…");
        await new Promise(resolve => window.setTimeout(resolve, 850));
      }
    } catch (e) {
      if (!signal.aborted) {
        if (e instanceof ApiError && e.status === 401) onAuthError(e);
        setError((e as Error).message);
      }
    } finally {
      clearTimeout(timeout);
      if (!signal.aborted || signal.reason === "timeout") {
        if (signal.reason === "timeout") setError("等待读取超时，请在操作记录中核对任务结果。");
        setPending("");
      }
    }
  }
  return <div className="device-picker">
    <div className="device-actions">
      <Button icon={FolderOpen} disabled={!!issue || !!pending} onClick={() => void browse([])}>浏览设备目录</Button>
      {!issue && trail.length > 0 && <Button disabled={!!pending} onClick={() => void browse(trail.slice(0, -1))}>返回上一级</Button>}
    </div>
    {issue && <p role="status">{issue}</p>}
    {!issue && (pending || listing || error) && <p>当前位置：{trail.at(-1) || "盘符 / 挂载点"}</p>}
    {pending && !issue && <p role="status">{pending}</p>}
    {error && !issue && <p className="error-banner" role="alert">无法浏览目录：{error}</p>}
    {listing && !issue && <>
      {!listing.directories.length && <p>设备未返回可浏览的子目录。</p>}
      <ul>{listing.directories.map(entry => <li key={entry.path}>
        <button className="device-folder" onClick={() => void browse([...trail, entry.path])} aria-label={`打开 ${entry.path}`}><Folder size={17}/>{entry.name || entry.path}</button>
        <Button disabled={contains(entry.path)} onClick={() => add(entry.path)}>{contains(entry.path) ? "已添加" : "添加此目录"}</Button>
      </li>)}</ul>
      {listing.truncated && <p role="status">目录较多，仅显示设备返回的部分结果。</p>}
    </>}
    <details><summary>手动输入绝对路径</summary>
      <p>手动输入的路径未经设备核验。</p>
      <div className="device-actions"><input aria-label="设备绝对路径" value={manual} onChange={event => setManual(event.target.value)} />
        <Button disabled={!absolute(manual, device.platform) || contains(manual)} onClick={() => { add(manual); setManual(""); }}>添加路径</Button>
      </div>
    </details>
  </div>;
}
