import DevicePermissions from "./DevicePermissions";
import "./Devices.css";
import { useResourceRefresh } from "./resourceEvents";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  Copy,
  Download,
  FileUp,
  Laptop,
  MessageSquare,
  Plus,
  Pencil,
  RefreshCw,
  Shield,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { sha256 } from "@noble/hashes/sha2.js";
import { api, ApiError, date, requestKey } from "./api";
import { Badge, Button, Empty } from "./components";
import type { Session } from "./types";

type Device = {
  id: string;
  name: string;
  platform: string;
  clientVersion: string;
  online: boolean;
  enabled: boolean;
  fullControl?: boolean;
  unattended?: boolean;
  desktopAuthorized?: boolean;
  supportsTabControl?: boolean;
  supportsDiskDiagnostics?: boolean;
  browserAuthorized?: boolean;
  networkEnabled?: boolean;
  supportsNetwork?: boolean;
  lastSeenAt: string | null;
  revokedAt: string | null;
  supportsPermissions?: boolean;
  permissionsApplied?: boolean;
  permissionsRevision?: number;
  supportsUpdate?: boolean;
  autoUpdate?: boolean;
  updateState?: string | null;
  updateMessage?: string | null;
};
type Task = {
  id: string;
  action: string;
  state: string;
  result: unknown;
  error: string | null;
  cancelRequested: boolean;
  createdAt: string;
};
type Transfer = {
  id: string;
  name: string;
  direction: string;
  size: number;
  sha256: string;
  offset: number;
  status: string;
  expiresAt: string;
};
type Pairing = { code: string; expiresAt: string; endpoint: string };
type Ticket = { ticket: string; expiresAt: string; baseUrl: string };
type Manifest = {
  filename: string;
  size?: number;
  sha256?: string;
  signed?: boolean;
  version?: string;
  minimumMacOS?: string;
};
const ORIGIN = "https://c.device.hnm.151051.xyz:23989";
const CHUNK = 4 * 1024 * 1024;
const newer = (next?: string, current?: string) => {
  const pattern =
    /^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$/;
  if (!next || !current || !pattern.test(next) || !pattern.test(current))
    return false;
  const a = next.split(".").map(Number),
    b = current.split(".").map(Number);
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] > b[i];
  return false;
};
const tabs = ["连接电脑", "权限控制", "操作记录"] as const;
const active = new Set([
  "queued",
  "received",
  "awaiting_approval",
  "running",
  "unknown",
]);
const states: Record<string, string> = {
  queued: "等待接收",
  received: "已接收",
  awaiting_approval: "等待电脑端授权",
  running: "执行中",
  succeeded: "已完成",
  failed: "执行失败",
  cancelled: "已取消",
  denied: "授权已拒绝",
  interrupted: "已中断",
  unknown: "等待电脑核对",
};
const actions: Record<string, string> = {
  "permissions.browse": "浏览权限目录",
  "system.info": "检查电脑",
  "disk.diagnose": "只读磁盘诊断",
  "shell.exec": "执行命令",
  "fs.list": "浏览文件",
  "fs.read": "读取文件",
  "fs.write": "写入文件",
  "browser.open": "打开网页",
  "browser.snapshot": "读取网页",
  "browser.click": "网页点击",
  "browser.type": "网页输入",
  "desktop.screenshot": "桌面截图",
  "desktop.click": "桌面点击",
  "desktop.type": "桌面输入",
  "desktop.key": "键盘操作",
  "files.upload": "电脑上传文件",
  "files.download": "保存文件到电脑",
};
const size = (bytes: number) =>
  bytes < 1024
    ? `${bytes} B`
    : bytes < 1024 ** 2
      ? `${(bytes / 1024).toFixed(1)} KiB`
      : bytes < 1024 ** 3
        ? `${(bytes / 1024 ** 2).toFixed(1)} MiB`
        : `${(bytes / 1024 ** 3).toFixed(2)} GiB`;

export default function Devices({
  session,
  refreshVersion,
  onAuthError,
  onChat,
}: {
  session: Session;
  refreshVersion: number;
  onAuthError: (e: unknown) => void;
  onChat: () => void;
}) {
  const [devices, setDevices] = useState<Device[] | null>(null);
  const [tab, setTab] = useState<typeof tabs[number]>("连接电脑");
  const [permissionDevice, setPermissionDevice] = useState("");
  const [selected, setSelected] = useState("");
  const [tasks, setTasks] = useState<Task[]>([]);
  const [files, setFiles] = useState<Transfer[]>([]);
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [pairOpen, setPairOpen] = useState(false);
  const [revoking, setRevoking] = useState<Device | null>(null);
  const [renaming, setRenaming] = useState<Device | null>(null);
  const [deviceName, setDeviceName] = useState("");
  const [renameError, setRenameError] = useState("");
  const [latestVersion, setLatestVersion] = useState<string | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [listUnavailable, setListUnavailable] = useState(false);
  const [detailsUnavailable, setDetailsUnavailable] = useState(false);
  const [notice, setNotice] = useState("");
  const [manifest, setManifest] = useState<Manifest | null>(null);
  const [ubuntuPackages, setUbuntuPackages] = useState<Partial<Record<"amd64" | "arm64", Manifest>>>({});
  const [macManifest, setMacManifest] = useState<Manifest | null>(null);
  const [progress, setProgress] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const revokeDialog = useRef<HTMLDialogElement>(null);
  const renameDialog = useRef<HTMLDialogElement>(null);
  const uploadAbort = useRef<AbortController | null>(null);
  const generation = useRef(0);
  const detailsGeneration = useRef(0);
  const canOperate = session.policy.permissions.startProfile;
  const explain = useCallback(
    (e: unknown) => {
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
      setError((e as Error).message || "操作暂时未完成，请稍后重试。");
    },
    [onAuthError],
  );
  const load = useCallback(
    async (signal?: AbortSignal) => {
      const current = ++generation.current;
      try {
        const result = await api<{
          devices: Device[];
          latestClientVersion?: string | null;
        }>("/api/devices", session, { signal });
        if (current === generation.current && !signal?.aborted) {
          setListUnavailable(false);
          const visible = result.devices.filter((d) => !d.revokedAt);
          setDevices(visible);
          setLatestVersion(result.latestClientVersion || null);
          setSelected((old) =>
            visible.some((d) => d.id === old) ? old : visible[0]?.id || "",
          );
        }
      } catch (e) {
        if (current === generation.current && !signal?.aborted) {
          if (e instanceof ApiError && e.status === 401) onAuthError(e);
          else setListUnavailable(true);
        }
      }
    },
    [session, onAuthError],
  );
  const loadDetails = useCallback(
    async (signal?: AbortSignal) => {
      const current = ++detailsGeneration.current;
      if (!selected) {
        setTasks([]);
        setFiles([]);
        setDetailsUnavailable(false);
        return;
      }
      try {
        const [taskList, fileList] = await Promise.all([
          api<{ tasks: Task[] }>(`/api/devices/${selected}/tasks`, session, {
            signal,
          }),
          api<{ transfers: Transfer[] }>(
            `/api/devices/${selected}/files`,
            session,
            { signal },
          ),
        ]);
        if (current === detailsGeneration.current && !signal?.aborted) {
          setTasks(taskList.tasks);
          setFiles(fileList.transfers);
          setDetailsUnavailable(false);
        }
      } catch (e) {
        if (current === detailsGeneration.current && !signal?.aborted) {
          if (e instanceof ApiError && e.status === 401) onAuthError(e);
          else setDetailsUnavailable(true);
        }
      }
    },
    [selected, session, onAuthError],
  );
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => {
      controller.abort();
      generation.current++;
    };
  }, [load, refreshVersion]);
  useEffect(() => {
    const controller = new AbortController();
    setTasks([]);
    setFiles([]);
    void loadDetails(controller.signal);
    return () => {
      controller.abort();
      detailsGeneration.current++;
    };
  }, [loadDetails]);
  useResourceRefresh(["devices"], () => load(), session.user.id);
  useResourceRefresh(["devices", "files"], () => loadDetails(), session.user.id);
  useEffect(() => {
    let alive = true;
    void api<Manifest>("/api/device-client/windows/manifest", session)
      .then((value) => {
        if (alive) setManifest(value);
      })
      .catch(() => {});
    for (const arch of ["amd64", "arm64"] as const) {
      void api<Manifest>(`/api/device-client/ubuntu-${arch}/manifest`, session)
        .then(value => { if (alive) setUbuntuPackages(previous => ({ ...previous, [arch]: value })); })
        .catch(() => {});
    }
    void api<Manifest>("/api/device-client/macos/manifest", session)
      .then((value) => {
        if (alive) setMacManifest(value);
      })
      .catch(() => {});
    return () => {
      alive = false;
      uploadAbort.current?.abort();
    };
  }, [session]);
  useEffect(() => {
    if (pairOpen) dialog.current?.showModal();
    else dialog.current?.close();
  }, [pairOpen]);
  useEffect(() => {
    if (revoking) revokeDialog.current?.showModal();
    else revokeDialog.current?.close();
  }, [revoking]);
  useEffect(() => {
    if (renaming) renameDialog.current?.showModal();
    else renameDialog.current?.close();
  }, [renaming]);
  async function renameDevice() {
    if (!renaming || busy) return;
    setBusy("rename");
    setRenameError("");
    try {
      await api(`/api/devices/${renaming.id}`, session, {
        method: "PATCH",
        body: { name: deviceName.trim() },
      });
      setRenaming(null);
      setNotice("电脑名称已修改。");
      await load();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
      setRenameError((e as Error).message || "名称保存失败，请重试。");
    } finally {
      setBusy("");
    }
  }
  async function updateClient(device: Device) {
    if (busy) return;
    setBusy("update");
    setError("");
    try {
      const result = await api<{ version: string }>(
        `/api/devices/${device.id}/update`,
        session,
        { method: "POST", body: {} },
      );
      setNotice(
        `已下发更新至 ${result.version} 的指令。客户端会短暂重启，请以重新连接后的版本号确认完成。`,
      );
      await load();
    } catch (e) {
      explain(e);
    } finally {
      setBusy("");
    }
  }
  async function pair() {
    setBusy("pair");
    setError("");
    setPairing(null);
    setPairOpen(true);
    try {
      setPairing(
        await api<Pairing>("/api/devices/pairings", session, {
          method: "POST",
          body: {},
        }),
      );
    } catch (e) {
      explain(e);
      setPairOpen(false);
    } finally {
      setBusy("");
    }
  }
  async function copyCode() {
    if (!pairing) return;
    try {
      if (navigator.clipboard && window.isSecureContext)
        await navigator.clipboard.writeText(pairing.code);
      else {
        const input = document.getElementById(
          "device-pair-code",
        ) as HTMLInputElement;
        input.focus();
        input.select();
        if (!document.execCommand("copy"))
          throw new Error("请选中绑定码后复制。");
      }
      setNotice("绑定码已复制。");
    } catch (e) {
      explain(e);
    }
  }
  async function revoke() {
    if (!revoking) return;
    setBusy("revoke");
    setError("");
    try {
      await api(`/api/devices/${revoking.id}`, session, { method: "DELETE" });
      setRevoking(null);
      setNotice("设备已解除绑定，连接和授权已撤销。");
      await load();
    } catch (e) {
      explain(e);
    } finally {
      setBusy("");
    }
  }
  async function check(device: Device, action: "system.info" | "disk.diagnose" = "system.info") {
    setBusy(device.id);
    setError("");
    setSelected(device.id);
    try {
      await api(`/api/devices/${device.id}/tasks`, session, {
        method: "POST",
        body: { requestId: requestKey(), action, params: {} },
      });
      await loadDetails();
    } catch (e) {
      explain(e);
    } finally {
      setBusy("");
    }
  }
  async function cancel(task: Task) {
    setBusy(task.id);
    setError("");
    try {
      await api(`/api/devices/${selected}/tasks/${task.id}/cancel`, session, {
        method: "POST",
        body: {},
      });
      await loadDetails();
    } catch (e) {
      explain(e);
    } finally {
      setBusy("");
    }
  }
  async function ticket(transferId: string, operation: "upload" | "download") {
    const result = await api<Ticket>(
      `/api/devices/${selected}/files/${transferId}/ticket`,
      session,
      { method: "POST", body: { operation } },
    );
    if (new URL(result.baseUrl).origin !== ORIGIN)
      throw new Error("文件入口地址不符合当前设备配置。");
    return result;
  }
  async function upload(file: File) {
    if (!selected || busy) return;
    setError("");
    setBusy("upload");
    const controller = new AbortController();
    uploadAbort.current = controller;
    try {
      const hash = sha256.create();
      for (let offset = 0; offset < file.size; offset += CHUNK) {
        if (controller.signal.aborted)
          throw new DOMException("已取消", "AbortError");
        hash.update(
          new Uint8Array(
            await file.slice(offset, offset + CHUNK).arrayBuffer(),
          ),
        );
        setProgress(
          `正在校验 ${file.name} · ${Math.round((Math.min(file.size, offset + CHUNK) / file.size) * 100)}%`,
        );
      }
      const digest = Array.from(hash.digest(), (value) =>
        value.toString(16).padStart(2, "0"),
      ).join("");
      const listing = await api<{ transfers: Transfer[] }>(
        `/api/devices/${selected}/files`,
        session,
        { signal: controller.signal },
      );
      let transfer = listing.transfers.find(
        (item) =>
          item.direction === "to_device" &&
          item.name === file.name &&
          item.size === file.size &&
          item.sha256 === digest &&
          item.status === "uploading",
      );
      if (!transfer)
        transfer = (
          await api<{ transfer: Transfer }>(
            `/api/devices/${selected}/files`,
            session,
            {
              method: "POST",
              body: { name: file.name, size: file.size, sha256: digest },
              signal: controller.signal,
            },
          )
        ).transfer;
      let authorization = await ticket(transfer.id, "upload");
      const direct = async (path: string, init: RequestInit = {}) => {
        if (Date.parse(authorization.expiresAt) - Date.now() < 60_000)
          authorization = await ticket(transfer!.id, "upload");
        const response = await fetch(`${authorization.baseUrl}${path}`, {
          ...init,
          credentials: "omit",
          headers: {
            Authorization: `Bearer ${authorization.ticket}`,
            ...init.headers,
          },
          signal: controller.signal,
        });
        const value = await response.json().catch(() => ({}));
        if (!response.ok)
          throw new Error(
            value.error?.message ||
              "文件传输中断，重新选择同一文件可继续上传。",
          );
        return value as { transfer: Transfer };
      };
      transfer = (await direct("")).transfer;
      let offset = transfer.offset;
      while (offset < file.size) {
        setProgress(
          `正在上传 ${file.name} · ${Math.round((offset / file.size) * 100)}%`,
        );
        const result = await direct(`/chunks?offset=${offset}`, {
          method: "PUT",
          headers: { "Content-Type": "application/octet-stream" },
          body: file.slice(offset, offset + CHUNK),
        });
        if (
          result.transfer.offset <= offset ||
          result.transfer.offset > file.size
        )
          throw new Error("文件进度无法核对，请重新选择同一文件后续传。");
        offset = result.transfer.offset;
      }
      await direct("/complete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      setNotice(
        `“${file.name}”已上传。可在聊天中让助手保存到这台电脑，电脑端会请求授权。`,
      );
      await loadDetails();
    } catch (e) {
      if ((e as Error).name === "AbortError")
        setNotice("上传已停止，重新选择同一文件可继续。");
      else explain(e);
    } finally {
      setBusy("");
      setProgress("");
      uploadAbort.current = null;
    }
  }
  async function download(transfer: Transfer) {
    setError("");
    setBusy(transfer.id);
    try {
      const authorization = await ticket(transfer.id, "download");
      const form = document.createElement("form");
      form.method = "POST";
      form.action = `${authorization.baseUrl}/download`;
      form.style.display = "none";
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = "ticket";
      input.value = authorization.ticket;
      form.append(input);
      document.body.append(form);
      form.submit();
      setTimeout(() => form.remove(), 1000);
    } catch (e) {
      explain(e);
    } finally {
      setBusy("");
    }
  }
  const chosen = devices?.find((item) => item.id === selected);
  useEffect(() => {
    if (tab === "权限控制") setPermissionDevice(selected);
  }, [tab, selected]);
  return (
    <div className="devices-page">
      {error && (
        <div className="error-banner" role="alert">
          {error}
        </div>
      )}
      {notice && (
        <div className="device-notice" role="status">
          {notice}
          <button
            className="icon-button"
            aria-label="关闭提示"
            onClick={() => setNotice("")}
          >
            <X size={16} />
          </button>
        </div>
      )}
      <div className="device-toolbar">
        <div className="device-tabs" role="tablist" aria-label="我的电脑">
          {tabs.map((label, index) => (
            <button key={label} role="tab" id={`device-tab-${index}`} aria-controls="device-tab-panel"
              aria-selected={tab === label} tabIndex={tab === label ? 0 : -1} onClick={() => setTab(label)}
              onKeyDown={event => {
                const next = event.key === "ArrowRight" ? (index + 1) % tabs.length : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
                if (next < 0) return;
                event.preventDefault();
                setTab(tabs[next]);
                document.getElementById(`device-tab-${next}`)?.focus();
              }}>{label}</button>
          ))}
        </div>
        {tab !== "连接电脑" && chosen && <label className="device-selector">当前电脑
          <select disabled={!!busy} value={selected} onChange={event => setSelected(event.target.value)}>
            {devices?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </label>}
      </div>
      <div className="device-tab-panel" id="device-tab-panel" role="tabpanel" aria-labelledby={`device-tab-${tabs.indexOf(tab)}`}>
      {tab === "连接电脑" && <>
      <section className="panel">
        <div className="panel-title device-panel-title">
          <div>
            <h2>连接你的电脑</h2>
            <p role="status" aria-live="polite">
              {listUnavailable
                ? devices === null ? "暂时无法读取电脑，正在重试。" : "电脑状态暂未更新，正在重试。"
                : detailsUnavailable
                  ? "操作记录暂未更新，正在重试。"
                  : "安装客户端并输入绑定码，开启允许操作后即可在聊天中使用。"}
            </p>
          </div>
          <div className="device-actions">
            {manifest?.filename ? (
              <a className="button" href="/api/device-client/windows">
                <Download size={17} />
                <span>下载 Windows 客户端</span>
              </a>
            ) : (
              <span className="muted">Windows 客户端正在准备</span>
            )}
            {macManifest?.filename ? (
              <a className="button" href="/api/device-client/macos">
                <Download size={17} />
                <span>下载 macOS 客户端（M1 及以上）</span>
              </a>
            ) : (
              <span className="muted">macOS 客户端正在准备</span>
            )}
            {(["amd64", "arm64"] as const).map(arch => ubuntuPackages[arch]?.filename && (
              <a key={arch} className="button" href={`/api/device-client/ubuntu-${arch}`}>
                <Download size={17} /><span>下载 Ubuntu 24.04（{arch}）</span>
              </a>
            ))}
            <Button
              primary
              icon={Plus}
              disabled={!canOperate || !!busy}
              onClick={() => void pair()}
            >
              绑定电脑
            </Button>
          </div>
        </div>
        {manifest?.filename && (
          <p className="device-build-note">
            Windows 64 位{manifest.version ? ` · ${manifest.version}` : ""}
            {manifest.size ? ` · ${size(manifest.size)}` : ""} · 尚无 Windows
            发布者签名；在线更新会验证项目发布签名及文件校验值。权限规则需要 0.10.0 或更高版本。
          </p>
        )}
        {(ubuntuPackages.amd64 || ubuntuPackages.arm64) && (
          <p className="device-build-note">Ubuntu 桌面版 · Intel / AMD 选 amd64，ARM 选 arm64。下载版本：{(["amd64", "arm64"] as const).filter(arch => ubuntuPackages[arch]).map(arch => `${arch} ${ubuntuPackages[arch]?.version || "版本未知"}`).join("、")}。0.4.0 的只读磁盘诊断每次都需本机确认。Ubuntu 0.5.0 起，已同步规则的无人值守设备可免确认运行只读磁盘诊断。连接后可到「权限控制」核对规则是否已生效。</p>
        )}
        {macManifest?.filename && (
          <p className="device-build-note">
            macOS {macManifest.minimumMacOS || "13.0"} 及以上 · Apple Silicon（M1 及以上）
            {macManifest.version ? ` · ${macManifest.version}` : ""}
            {macManifest.size ? ` · ${size(macManifest.size)}` : ""} · {macManifest.signed ? "已使用 Apple Developer ID 签名，尚未公证" : "尚无 Apple 开发者签名及公证"}，Gatekeeper 可能阻止打开。权限规则需要 0.8.12 或更高版本。
          </p>
        )}
        {!canOperate && (
          <p className="device-build-note">
            当前用户组未开放电脑操作权限，请联系管理员。
          </p>
        )}
        {devices === null ? (
          <div className="device-loading" role="status">
            {listUnavailable ? "暂时无法读取电脑，请稍候。" : "正在读取你的电脑…"}
          </div>
        ) : devices.length === 0 ? (
          <Empty
            icon={Laptop}
            title="还没有绑定电脑"
            description="下载客户端后，在这里生成绑定码并填写到客户端。"
          />
        ) : (
          <div className="table-wrap plain">
            <table>
              <thead>
                <tr>
                  <th>电脑</th>
                  <th>连接状态</th>
                  <th>操作权限</th>
                  <th>最近在线</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {devices.map((device) => (
                  <tr
                    key={device.id}
                    className={selected === device.id ? "device-selected" : ""}
                  >
                    <td>
                      <button
                        className="device-name"
                        disabled={!!busy}
                        onClick={() => setSelected(device.id)}
                      >
                        <Laptop size={18} />
                        <span>
                          {device.name}
                          <small>
                            {device.platform} · {device.clientVersion || "—"}
                          </small>
                        </span>
                      </button>
                    </td>
                    <td>
                      <Badge tone={device.online ? "green" : "neutral"}>
                        {device.online ? "在线" : "离线"}
                      </Badge>
                    </td>
                    <td>
                      {device.enabled
                        ? device.unattended
                          ? "无人值守"
                          : device.fullControl
                            ? device.platform !== "macos" ? "普通操作免确认" : "完全控制"
                            : device.platform !== "macos" ? "标准控制" : "普通控制"
                        : "电脑端已关闭"}
                      {device.platform === "ubuntu" && device.online && <small className="device-network-state">{device.desktopAuthorized ? "桌面已授权" : "桌面未授权"}{device.supportsTabControl && (device.browserAuthorized ? " · 网页已授权" : " · 网页未授权")}</small>}
                      <small className="device-network-state">
                        网络代理：{device.platform === "ubuntu" ? "不支持" : !device.online ? "离线" : !device.supportsNetwork ? "需要更新客户端" : device.networkEnabled ? "可用" : device.supportsPermissions ? "不可用（请核对设备权限和控制模式）" : "不可用（旧版需本机开启）"}
                      </small>
                    </td>
                    <td>
                      {device.lastSeenAt ? date(device.lastSeenAt) : "尚未连接"}
                    </td>
                    <td>
                      <div className="device-actions">
                        <button
                          className="icon-button"
                          aria-label={`修改电脑名称 ${device.name}`}
                          title="修改电脑名称"
                          disabled={!canOperate || !!busy}
                          onClick={() => {
                            setRenaming(device);
                            setDeviceName(device.name);
                            setRenameError("");
                          }}
                        >
                          <Pencil size={17} />
                        </button>
                        <Button
                          icon={RefreshCw}
                          disabled={
                            !canOperate ||
                            !device.online ||
                            !device.enabled ||
                            !!busy
                          }
                          onClick={() => void check(device)}
                        >
                          检查连接
                        </Button>
                        <button
                          className="icon-button"
                          aria-label={`解除绑定 ${device.name}`}
                          title="解除绑定"
                          disabled={!!busy}
                          onClick={() => setRevoking(device)}
                        >
                          <Trash2 size={17} />
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {chosen && <section className="panel">
        <div className="panel-title device-panel-title">
          <h2>{chosen.name}</h2>
          <div className="device-actions">
            {chosen.supportsDiskDiagnostics && <Button icon={Shield} disabled={!canOperate || !chosen.online || !chosen.enabled || !!busy || tasks.some(task => active.has(task.state))} onClick={() => void check(chosen, "disk.diagnose")}>只读磁盘诊断</Button>}
            <Button icon={MessageSquare} onClick={onChat}>在聊天中使用</Button>
          </div>
        </div>
            <ClientUpdate
              device={chosen}
              latest={chosen.platform === "ubuntu" ? (ubuntuPackages.amd64?.version === ubuntuPackages.arm64?.version ? ubuntuPackages.amd64?.version : undefined) : chosen.platform === "macos" ? macManifest?.version : latestVersion || manifest?.version}
              busy={!!busy}
              canOperate={canOperate}
              onUpdate={() => void updateClient(chosen)}
            />

      </section>}
      </>}
      {tab !== "连接电脑" && !chosen && <section className="panel device-loading" role="status">
        {listUnavailable ? "暂时无法读取电脑，请刷新后重试。" : devices === null ? "正在读取你的电脑…" : "还没有绑定电脑，请先在「连接电脑」中绑定。"}
      </section>}
      {chosen && (tab === "权限控制" || permissionDevice === chosen.id) && <div hidden={tab !== "权限控制"}>
        <DevicePermissions key={chosen.id} device={chosen} session={session} visible={tab === "权限控制"}
          canOperate={canOperate} onAuthError={onAuthError} onSaved={load} refreshVersion={refreshVersion} />
      </div>}
      {tab === "操作记录" && chosen && (
        <>
          <section className="panel">
            <div className="panel-title device-panel-title">
              <div>
                <h2>{chosen.name} · 操作记录</h2>
                <p>失联时请先核对执行结果，不要重复下发。</p>
              </div>
            </div>
            {!tasks.length ? (
              <div className="device-loading">
                {detailsUnavailable ? "暂时无法读取操作记录，请稍候。" : "还没有操作记录。可以先检查连接，或在聊天中让助手操作这台电脑。"}
              </div>
            ) : (
              <ul className="device-task-list">
                {tasks.map((task) => (
                  <li key={task.id}>
                    <div className="device-task-heading">
                      <strong>{actions[task.action] || task.action}</strong>
                      <Badge
                        tone={
                          task.state === "succeeded"
                            ? "green"
                            : ["failed", "denied"].includes(task.state)
                              ? "red"
                              : active.has(task.state)
                                ? "amber"
                                : "neutral"
                        }
                      >
                        {states[task.state] || task.state}
                      </Badge>
                      <time>{date(task.createdAt)}</time>
                      {active.has(task.state) && (
                        <Button
                          icon={Square}
                          disabled={!!busy || task.cancelRequested}
                          onClick={() => void cancel(task)}
                        >
                          {task.cancelRequested ? "等待停止确认" : "停止"}
                        </Button>
                      )}
                    </div>
                    {task.error && (
                      <p className="device-task-error">{task.error}</p>
                    )}
                    {task.result != null && (
                      <details>
                        <summary>查看结果</summary>
                        <pre>{JSON.stringify(task.result, null, 2)}</pre>
                      </details>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </section>
          <section className="panel">
            <div className="panel-title device-panel-title">
              <div>
                <h2>文件</h2>
                <p>文件通过直连入口分块传输；保存到电脑时受设备规则和本机授权限制。{chosen.platform === "ubuntu" && "Ubuntu 仅支持 HappyNewMah-Share 目录。"}</p>
              </div>
              <label className={`button ${busy ? "device-disabled" : ""}`}>
                <FileUp size={17} />
                <span>上传文件</span>
                <input
                  className="device-file-input"
                  type="file"
                  disabled={!!busy || !canOperate}
                  onChange={(event) => {
                    const file = event.currentTarget.files?.[0];
                    if (file) void upload(file);
                    event.currentTarget.value = "";
                  }}
                />
              </label>
            </div>
            {progress && (
              <div className="device-upload-progress" role="status">
                <span>{progress}</span>
                <Button
                  icon={Square}
                  onClick={() => uploadAbort.current?.abort()}
                >
                  停止上传
                </Button>
              </div>
            )}
            {!files.length ? (
              <div className="device-loading">
                {detailsUnavailable ? "暂时无法读取文件记录，请稍候。" : "电脑传回的文件和待发送文件会显示在这里。"}
              </div>
            ) : (
              <ul className="device-file-list">
                {files.map((file) => (
                  <li key={file.id}>
                    <div>
                      <strong>{file.name}</strong>
                      <small>
                        {size(file.size)} ·{" "}
                        {file.direction === "from_device"
                          ? "来自电脑"
                          : "发往电脑"}{" "}
                        ·{" "}
                        {file.status === "complete"
                          ? "可用"
                          : file.status === "uploading"
                            ? `已上传 ${size(file.offset)}`
                            : file.status}
                      </small>
                    </div>
                    {file.status === "complete" && (
                      <Button
                        icon={Download}
                        disabled={!!busy}
                        onClick={() => void download(file)}
                      >
                        下载文件
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
      </div>
      <dialog
        ref={dialog}
        className="modal device-modal"
        onCancel={() => {
          setPairOpen(false);
          setPairing(null);
        }}
        onClose={() => {
          setPairOpen(false);
          setPairing(null);
        }}
      >
        <div className="modal-header">
          <div className="modal-icon">
            <Laptop size={24} />
          </div>
          <button
            className="icon-button"
            aria-label="关闭绑定窗口"
            onClick={() => setPairOpen(false)}
          >
            <X size={18} />
          </button>
        </div>
        <h2>在客户端输入绑定码</h2>
        <p className="modal-description">
          打开 Windows、macOS 或 Ubuntu
          客户端，将下方绑定码填写进去。绑定后，允许操作开关默认关闭。
        </p>
        {pairing ? (
          <>
            <label className="device-code-label" htmlFor="device-pair-code">
              一次性绑定码
            </label>
            <div className="device-code-row">
              <input
                id="device-pair-code"
                name="device-pair-code"
                readOnly
                value={pairing.code}
                autoComplete="off"
                onFocus={(event) => event.currentTarget.select()}
              />
              <Button icon={Copy} onClick={() => void copyCode()}>
                复制
              </Button>
            </div>
            <p className="device-build-note">
              有效至 {date(pairing.expiresAt)}，请勿将绑定码提供给他人。
            </p>
          </>
        ) : (
          <p role="status">正在生成绑定码…</p>
        )}
        <div className="modal-footer">
          <Button onClick={() => setPairOpen(false)}>完成</Button>
        </div>
      </dialog>
      <dialog
        ref={revokeDialog}
        className="modal device-modal"
        onCancel={() => setRevoking(null)}
        onClose={() => setRevoking(null)}
      >
        <div className="modal-header">
          <div className="modal-icon">
            <Shield size={24} />
          </div>
          <button
            className="icon-button"
            aria-label="关闭解除绑定窗口"
            onClick={() => setRevoking(null)}
          >
            <X size={18} />
          </button>
        </div>
        <h2>解除这台电脑的绑定？</h2>
        <p className="modal-description">
          {revoking?.name}{" "}
          将无法继续连接。尚未执行的操作会取消，已经发生的操作无法撤回。
        </p>
        <div className="modal-footer">
          <Button disabled={!!busy} onClick={() => setRevoking(null)}>
            取消
          </Button>
          <Button primary disabled={!!busy} onClick={() => void revoke()}>
            解除绑定
          </Button>
        </div>
      </dialog>
      <dialog
        ref={renameDialog}
        className="modal device-modal"
        onCancel={(event) => {
          if (busy) event.preventDefault();
          else setRenaming(null);
        }}
        onClose={() => setRenaming(null)}
      >
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void renameDevice();
          }}
        >
          <h2>修改电脑名称</h2>
          <p className="modal-description">
            修改此处显示的名称，方便你和助手辨认这台电脑。
          </p>
          <label className="device-code-label" htmlFor="device-name">
            电脑名称
          </label>
          <input
            id="device-name"
            autoFocus
            value={deviceName}
            maxLength={80}
            required
            disabled={!!busy}
            onChange={(event) => setDeviceName(event.target.value)}
          />
          {renameError && (
            <p className="device-task-error" role="alert">
              {renameError}
            </p>
          )}
          <div className="modal-footer">
            <Button disabled={!!busy} onClick={() => setRenaming(null)}>
              取消
            </Button>
            <button
              className="button primary"
              type="submit"
              disabled={!!busy || !deviceName.trim()}
            >
              {busy === "rename" ? "正在保存…" : "保存名称"}
            </button>
          </div>
        </form>
      </dialog>
    </div>
  );
}

function ClientUpdate({
  device,
  latest,
  busy,
  canOperate,
  onUpdate,
}: {
  device: Device;
  latest?: string;
  busy: boolean;
  canOperate: boolean;
  onUpdate: () => void;
}) {
  if (device.platform === "ubuntu") return (
    <div className="device-update-bar"><div><strong>客户端更新</strong>
      <p>当前 {device.clientVersion}{latest ? ` · 最新 ${latest}` : ""}。请从上方下载对应架构的 .deb 手动更新。</p>
    </div></div>
  );
  const available = newer(latest, device.clientVersion);
  return (
    <div className="device-update-bar">
      <div>
        <strong>客户端更新</strong>
        <p>
          当前 {device.clientVersion}
          {latest ? ` · 最新 ${latest}` : ""}
        </p>
        <p>
          {!device.online
            ? "电脑离线，重新连接后可下发更新。"
            : !device.supportsUpdate
              ? "旧版请先下载新版并运行一次，之后即可在线更新。"
              : device.autoUpdate
                ? "电脑端已允许自动更新，Web 下发后静默升级。"
                : "请在电脑客户端开启“允许自动更新客户端”，或在客户端手动更新。"}
        </p>
        {device.updateMessage &&
          (device.updateState !== "up_to_date" || !available) && (
            <p role="status">{device.updateMessage}</p>
          )}
      </div>
      {device.platform === "macos" && !device.supportsUpdate ? (
        <a className="button" href="/api/device-client/macos">
          <Download size={17} />
          <span>下载 macOS 客户端</span>
        </a>
      ) : <Button
        icon={Download}
        disabled={
          !canOperate ||
          busy ||
          !device.online ||
          !device.supportsUpdate ||
          !device.autoUpdate ||
          !available ||
          ["checking", "downloading", "restarting"].includes(
            device.updateState || "",
          )
        }
        onClick={onUpdate}
      >
        {available ? "更新客户端" : latest ? "已是最新版本" : "更新客户端"}
      </Button>}
    </div>
  );
}
