import { useCallback, useEffect, useRef, useState } from "react";
import { Globe, RefreshCw, ShieldCheck } from "lucide-react";
import { api } from "./api";
import { Badge, Button } from "./components";
import type { Session } from "./types";

type Device = { id: string; name: string; online: boolean; networkEnabled: boolean; supportsNetwork: boolean };
type Network = {
  ownerId: string; installExtensions: boolean; platformNetwork: boolean;
  route: "auto" | "platform" | "device"; deviceId: string | null;
  revision: number; devices: Device[]; effectiveRoute: string | null;
};
const routeNames: Record<string, string> = { platform: "平台公网出口", device: "我的电脑网络", unavailable: "暂无可用出口", none: "暂无可用出口" };

export default function NetworkSettings({ session, owner }: { session: Session; owner: string }) {
  const [network, setNetwork] = useState<Network | null>(null);
  const [route, setRoute] = useState<Network["route"]>("auto");
  const [device, setDevice] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const generation = useRef(0);
  const mine = owner === session.user.id;
  const load = useCallback(async () => {
    const current = ++generation.current;
    try {
      const { network: value } = await api<{ network: Network }>(`/api/network/${owner}/status`, session);
      if (current !== generation.current) return;
      setNetwork(value); setRoute(value.route); setDevice(value.deviceId || ""); setError("");
    } catch (e) { if (current === generation.current) setError((e as Error).message); }
  }, [session.csrfToken, owner]);
  useEffect(() => { setNetwork(null); setNotice(""); void load(); return () => { generation.current++; }; }, [load]);
  async function save() {
    if (!network) return;
    setBusy(true); setError(""); setNotice("");
    try {
      await api(`/api/network/${owner}/settings`, session, { method: "PATCH", body: { route, deviceId: device || null, expectedRevision: network.revision } });
      await load(); setNotice("网络出口已保存，对后续连接生效。");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  return <section className="panel extension-network-panel" aria-label="网络访问">
    <div className="panel-title"><div><h2><Globe size={18} /> 网络访问</h2><p>选择助手访问公网时使用的网络。</p></div><Button icon={RefreshCw} disabled={busy} onClick={() => void load()}>刷新网络状态</Button></div>
    {error && <div className="connection-alert" role="alert">{error}</div>}
    {notice && <p className="extension-notice" role="status">{notice}</p>}
    {network ? <>
      <div className="network-summary"><Badge tone={network.platformNetwork ? "blue" : "neutral"}>平台公网出口：{network.platformNetwork ? "已允许" : "未开放"}</Badge><Badge>安装扩展：{network.installExtensions ? "已允许" : "未开放"}</Badge><span>当前出口：{routeNames[network.effectiveRoute || "none"] || network.effectiveRoute}</span></div>
      <div className="network-form">
        <label>网络出口<select aria-label="网络出口" value={route} disabled={busy || !mine} onChange={e => { setRoute(e.target.value as Network["route"]); setNotice(""); }}>
          <option value="auto">自动选择（优先平台，其次已授权电脑）</option>
          <option value="platform" disabled={!network.platformNetwork}>平台公网出口{!network.platformNetwork ? "（未开放）" : ""}</option>
          <option value="device">我的电脑网络</option>
        </select></label>
        {route !== "platform" && <label>代理电脑<select aria-label="代理电脑" value={device} disabled={busy || !mine} onChange={e => { setDevice(e.target.value); setNotice(""); }}>
          <option value="">{route === "device" ? "请选择电脑" : "自动选择可用电脑"}</option>
          {network.devices.map(d => <option key={d.id} value={d.id}>{d.name} · {!d.online ? "离线" : !d.supportsNetwork ? "需要更新客户端" : !d.networkEnabled ? "本机网络代理未开启" : "网络代理可用"}</option>)}
        </select></label>}
        {mine && <Button primary disabled={busy || (route === "device" && !device) || (route === network.route && (device || null) === network.deviceId)} onClick={() => void save()}>{busy ? "正在保存…" : "保存网络出口"}</Button>}
      </div>
      <p className="section-note">新版客户端绑定后默认允许本机网络访问，无需勾选；电脑需保持在线，桌面操作开关不影响网络。旧版需先更新客户端。代理支持 HTTP/HTTPS 公网访问；连接中断后不会自动重发请求。</p>
    </> : !error && <p role="status">正在读取网络状态…</p>}
  </section>;
}

type Policy = { installExtensions: boolean; platformNetwork: boolean };
type GroupPolicy = Policy & { id: string; name: string; revision: number };
type UserPolicy = { id: string; displayName: string; username?: string; groupId: string; revision: number; installExtensions: boolean | null; platformNetwork: boolean | null; effective?: Policy };
type Policies = { groups: GroupPolicy[]; users: UserPolicy[] };

export function NetworkPolicyManagement({ session }: { session: Session }) {
  const [data, setData] = useState<Policies | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [target, setTarget] = useState("groups");
  const [selected, setSelected] = useState("");
  const [install, setInstall] = useState("true");
  const [platform, setPlatform] = useState("false");
  const [busy, setBusy] = useState(false);
  const version = useRef(0);
  const load = useCallback(async () => {
    const current = ++version.current;
    try { const value = await api<Policies>("/api/admin/network", session); if (current === version.current) { setData(value); setError(""); } }
    catch (e) { if (current === version.current) setError((e as Error).message); }
  }, [session.csrfToken]);
  useEffect(() => { void load(); return () => { version.current++; }; }, [load]);
  const rows = target === "groups" ? data?.groups : data?.users;
  const row = rows?.find(r => r.id === selected);
  useEffect(() => {
    if (!row) { setInstall(target === "users" ? "inherit" : "true"); setPlatform(target === "users" ? "inherit" : "false"); return; }
    setInstall(row.installExtensions === null ? "inherit" : String(row.installExtensions));
    setPlatform(row.platformNetwork === null ? "inherit" : String(row.platformNetwork));
  }, [row, target]);
  async function save() {
    if (!row) return;
    setBusy(true); setError(""); setNotice("");
    const value = (v: string) => v === "inherit" ? null : v === "true";
    try {
      await api(`/api/admin/network/${target}/${row.id}/policy`, session, { method: "PATCH", body: { installExtensions: value(install), platformNetwork: value(platform), expectedRevision: row.revision } });
      await load(); setNotice("策略已保存；撤销权限会终止相关代理连接。");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  return <section className="panel extension-network-panel network-policy-panel" aria-label="扩展与网络权限">
    <div className="panel-title"><div><h2><ShieldCheck size={18} /> 扩展与网络权限</h2><p>用户继承所属组策略，也可单独设置例外。平台公网关闭时，仍可使用本人授权的电脑网络。</p></div><Button icon={RefreshCw} disabled={busy} onClick={() => void load()}>刷新权限</Button></div>
    {error && <div className="connection-alert" role="alert">{error}</div>}
    {notice && <p className="extension-notice" role="status">{notice}</p>}
    <div className="network-form">
      <label>策略范围<select aria-label="策略范围" value={target} disabled={busy} onChange={e => { setTarget(e.target.value); setSelected(""); setNotice(""); }}><option value="groups">用户组</option><option value="users">单个用户</option></select></label>
      <label>{target === "groups" ? "用户组" : "用户"}<select aria-label={target === "groups" ? "用户组" : "用户"} value={selected} disabled={busy || !data} onChange={e => { setSelected(e.target.value); setNotice(""); }}><option value="">请选择</option>{rows?.map(r => <option value={r.id} key={r.id}>{"name" in r ? r.name : r.displayName}</option>)}</select></label>
      <label>安装插件 / Skill<select aria-label="安装插件 / Skill" value={install} disabled={busy || !row} onChange={e => setInstall(e.target.value)}>{target === "users" && <option value="inherit">继承用户组</option>}<option value="true">允许</option><option value="false">禁止</option></select></label>
      <label>平台公网出口<select aria-label="平台公网出口" value={platform} disabled={busy || !row} onChange={e => setPlatform(e.target.value)}>{target === "users" && <option value="inherit">继承用户组</option>}<option value="true">允许</option><option value="false">禁止</option></select></label>
      <Button primary disabled={busy || !row} onClick={() => void save()}>{busy ? "正在保存…" : "保存网络权限"}</Button>
    </div>
    {row && target === "users" && <p className="section-note">所属用户组：{data?.groups.find(g => g.id === (row as UserPolicy).groupId)?.name || "未知"}。选择“继承用户组”可清除个人例外。</p>}
  </section>;
}
