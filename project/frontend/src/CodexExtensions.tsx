import { useCallback, useEffect, useRef, useState } from "react";
import { Download, Package, RefreshCw, Upload, Wrench, X } from "lucide-react";
import { api, requestKey } from "./api";
import { Badge, Button } from "./components";
import type { Session } from "./types";
import "./CodexExtensions.css";

type Skill = {
  id: string; name: string; description: string; repository: string; sourcePath: string;
  commit: string; enabled: boolean; present?: boolean; recognized: boolean | null; state: string; dependencies: string[];
};
type DependencyRepair = { state: "queued" | "running" | "completed" | "failed"; message: string;
  steps: { name: string; state: string; message: string }[] };
type Catalog = { repository: string; title: string; description: string; skills: string[] };
type State = { revision: string; installed: Skill[]; provided: { name: string; description: string }[];
  discoveryChecked: boolean; defaultsInitialized: boolean; canManage: boolean; catalog: Catalog[];
  maxUploadBytes: number; uploadChunkBytes: number; dependencyRepair?: DependencyRepair | null };
type Preview = { repository: string; commit: string; archiveSha256: string; uploadId?: string;
  pluginBundle: boolean; skills: { name: string; description: string; path: string }[] };
const states: Record<string, string> = {
  disabled: "已停用", missing: "文件缺失", ready: "已识别", installed: "已安装 · 待识别", needs_dependency: "需要依赖",
};
const repairStates: Record<string, string> = {
  queued: "排队中", running: "进行中", completed: "已完成", failed: "失败", pending: "待处理", skipped: "已跳过", unresolved: "未解决",
};
function repairInProgress(repair: DependencyRepair | null) {
  return repair?.state === "queued" || repair?.state === "running";
}
function validRepair(value: unknown): value is DependencyRepair {
  if (!value || typeof value !== "object") return false;
  const repair = value as DependencyRepair;
  return ["queued", "running", "completed", "failed"].includes(repair.state) && typeof repair.message === "string"
    && Array.isArray(repair.steps) && repair.steps.every((step) => step && typeof step.name === "string"
      && typeof step.state === "string" && typeof step.message === "string");
}

export default function CodexExtensions({ session, owner }: { session: Session; owner: string }) {
  const base = `/api/codex/${owner}/extensions`;
  const [state, setState] = useState<State | null>(null);
  const [tab, setTab] = useState<"installed" | "add">("installed");
  const [repository, setRepository] = useState("");
  const [ref, setRef] = useState("");
  const [folder, setFolder] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [readme, setReadme] = useState<{ name: string; content: string } | null>(null);
  const [removing, setRemoving] = useState<Skill | null>(null);
  const [updating, setUpdating] = useState<Skill | null>(null);
  const [repair, setRepair] = useState<DependencyRepair | null>(null);
  const repairRef = useRef<DependencyRepair | null>(null);
  const submittingRepair = useRef(false);
  const listRequest = useRef(0);
  const dialog = useRef<HTMLDialogElement>(null);
  const generation = useRef(0);
  const fileInput = useRef<HTMLInputElement>(null);
  const repairBusy = repairInProgress(repair);
  const editable = Boolean(state?.canManage) && !busy && !repairBusy;
  const unresolved = state?.installed.filter((item) => item.enabled && item.present !== false && item.state === "needs_dependency") ?? [];
  const imagegenCheck = state?.installed.some((item) => item.enabled && item.name.startsWith("imagegen-")) ?? false;

  const load = useCallback(async (signal?: AbortSignal) => {
    const current = generation.current;
    const request = ++listRequest.current;
    try {
      const value = await api<State>(base, session, { signal });
      if (generation.current !== current || request !== listRequest.current || signal?.aborted) return;
      setState(value);
      if (value.dependencyRepair != null && !validRepair(value.dependencyRepair)) {
        setError("依赖修复状态格式无效，无法确认结果，请刷新列表重试。");
      } else if (value.dependencyRepair == null && repairInProgress(repairRef.current)) {
        setError("列表响应缺少依赖修复状态，尚无法确认结果；将继续查询，请勿重复提交。");
      } else {
        repairRef.current = value.dependencyRepair ?? repairRef.current;
        setRepair(repairRef.current); setError("");
      }
    } catch (e) {
      if (generation.current === current && request === listRequest.current && !signal?.aborted) setError((e as Error).message);
    }
  }, [base, session.csrfToken]);
  useEffect(() => {
    generation.current++;
    setState(null); setPreview(null); setSelected([]); setError(""); setNotice(""); setBusy("");
    setRepair(null); repairRef.current = null; submittingRepair.current = false;
    setReadme(null); setRemoving(null); setUpdating(null);
    const controller = new AbortController();
    void load(controller.signal);
    return () => { generation.current++; controller.abort(); };
  }, [load]);
  useEffect(() => {
    if (!repairBusy) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      await load(controller.signal);
      if (!controller.signal.aborted) timer = setTimeout(() => void poll(), 3000);
    };
    timer = setTimeout(() => void poll(), 3000);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [load, repairBusy]);
  useEffect(() => {
    if (readme || removing || updating) dialog.current?.showModal();
    else dialog.current?.close();
  }, [readme, removing, updating]);

  async function perform(path: string, body: unknown = {}, method = "POST", message = "操作完成，请核对最新状态。") {
    if (!editable || submittingRepair.current || repairInProgress(repairRef.current)) return;
    const current = generation.current;
    setBusy(path); setError(""); setNotice("");
    try {
      await api(base + path, session, { method, body });
      if (current !== generation.current) return;
      setNotice(message); setRemoving(null); setUpdating(null);
      await load();
    } catch (e) {
      if (current === generation.current) { await load(); if (current === generation.current) setError((e as Error).message); }
    } finally { if (current === generation.current) setBusy(""); }
  }
  async function resolveDependencies() {
    if (!editable || !unresolved.length || submittingRepair.current || repairInProgress(repairRef.current)) return;
    const current = generation.current;
    submittingRepair.current = true; listRequest.current++;
    setBusy("resolve-dependencies"); setError(""); setNotice("");
    try {
      const value = await api<{ dependencyRepair: DependencyRepair }>(base + "/resolve-dependencies", session, { method: "POST", body: {} });
      if (current !== generation.current) return;
      if (!validRepair(value.dependencyRepair)) throw new Error("依赖修复响应缺少有效任务状态，请刷新列表核对，不能确认已解决。");
      repairRef.current = value.dependencyRepair; setRepair(value.dependencyRepair);
      setRemoving(null); setUpdating(null);
      if (!repairInProgress(value.dependencyRepair)) await load();
    } catch (e) {
      if (current === generation.current) {
        await load();
        if (current === generation.current) setError((e as Error).message);
      }
    } finally {
      if (current === generation.current) { submittingRepair.current = false; setBusy(""); }
    }
  }
  async function inspectRepository(source = repository) {
    if (!editable || submittingRepair.current || repairInProgress(repairRef.current)) return;
    const current = generation.current;
    setBusy("preview"); setError(""); setNotice(""); setPreview(null);
    try {
      const value = await api<Preview>(base + "/preview", session, {
        method: "POST", body: { repository: source.trim(), ...(ref.trim() ? { ref: ref.trim() } : {}), ...(folder.trim() ? { path: folder.trim() } : {}) },
      });
      if (current !== generation.current) return;
      setPreview(value); setSelected(value.skills.map((s) => s.path));
    } catch (e) { if (current === generation.current) setError((e as Error).message); }
    finally { if (current === generation.current) setBusy(""); }
  }
  async function inspectZip(file: File) {
    if (!editable || submittingRepair.current || repairInProgress(repairRef.current)) return;
    if (!state || file.size < 1 || file.size > state.maxUploadBytes) { setError("请选择不超过 64 MiB 的 ZIP 安装包。"); return; }
    const current = generation.current;
    setBusy("upload"); setError(""); setNotice(""); setPreview(null);
    try {
      const uploadId = requestKey();
      const bytes = new Uint8Array(await file.arrayBuffer());
      for (let offset = 0; offset < bytes.length; offset += state.uploadChunkBytes) {
        if (current !== generation.current) return;
        const chunk = bytes.subarray(offset, Math.min(bytes.length, offset + state.uploadChunkBytes));
        const data = btoa(String.fromCharCode(...chunk));
        await api(base + "/upload", session, { method: "POST", body: { uploadId, offset, data } });
        if (current === generation.current) setBusy(`上传 ${Math.round((offset + chunk.length) / bytes.length * 100)}%`);
      }
      const value = await api<Preview>(base + "/upload-preview", session, { method: "POST", body: { uploadId } });
      if (current !== generation.current) return;
      setPreview(value); setSelected(value.skills.map((s) => s.path));
    } catch (e) { if (current === generation.current) setError((e as Error).message); }
    finally { if (current === generation.current) setBusy(""); if (fileInput.current) fileInput.current.value = ""; }
  }
  async function showReadme(item: Skill) {
    const current = generation.current;
    setBusy("readme"); setError("");
    try {
      const value = await api<{ name: string; content: string }>(base + `/${item.id}/readme`, session);
      if (current === generation.current) setReadme(value);
    } catch (e) { if (current === generation.current) setError((e as Error).message); }
    finally { if (current === generation.current) setBusy(""); }
  }
  function closeDialog() { if (!busy) { setReadme(null); setRemoving(null); setUpdating(null); } }

  return <section className="panel codex-extensions" aria-label="插件与 Skills">
    <div className="codex-toolbar">
      <div><h2><Package size={19} /> 插件与 Skills</h2><p>为你的 Codex 添加工作流程与专业能力，供普通聊天和所有项目使用。</p></div>
      <Button icon={RefreshCw} disabled={Boolean(busy)} onClick={() => void load()}>刷新列表</Button>
    </div>
    <div className="extension-tabs-row"><div className="extension-tabs" role="tablist" aria-label="扩展管理">
      <button role="tab" aria-selected={tab === "installed"} onClick={() => setTab("installed")}>已安装{state ? ` (${state.installed.length})` : ""}</button>
      <button role="tab" aria-selected={tab === "add"} onClick={() => setTab("add")}>添加能力</button>
    </div>{tab === "installed" && (unresolved.length > 0 || repairBusy) && <><Button primary icon={Wrench} disabled={!editable} onClick={() => void resolveDependencies()}>一键解决</Button>
      {imagegenCheck && <p className="extension-repair-cost">将使用已配置上游验证生图能力，可能产生少量模型费用。如需验证，修复检查会真实生成 1 次最小图，不存项目。</p>}</>}</div>
    {error && <p className="connection-alert" role="alert">{error}</p>}
    {notice && <p className="extension-notice" role="status">{notice}</p>}
    {repair && <div className="extension-notice extension-repair" role={repair.state === "failed" ? "alert" : "status"}>
      <strong>依赖修复 · {repairStates[repair.state]}</strong><p>{repair.message}</p>
      {repair.steps.length > 0 && <ul>{repair.steps.map((step, index) => <li key={`${step.name}-${index}`}><strong>{step.name} · {repairStates[step.state] || step.state}</strong>{step.message && <span>：{step.message}</span>}</li>)}</ul>}
      {repair.state === "completed" && <p>{unresolved.length > 0 ? "任务已结束，请以最新列表和阶段结果核对是否解决；任务结束不代表所有依赖均已可用。" : "所需依赖已验证可用。"}</p>}
      {!repairBusy && unresolved.length > 0 && <p>仍有未解决的 Skills：{unresolved.map((item) => item.name).join("、")}。请核对依赖提示后重试。</p>}
    </div>}
    {busy && <p className="codex-note" role="status">{busy.startsWith("上传") ? busy : "正在处理，请稍候…"}</p>}
    {!state && !error && <p className="codex-note">正在读取扩展状态…</p>}
    {state && !state.canManage && <p className="codex-note">{owner !== session.user.id ? "查看其他用户的扩展为只读。" : "当前未开放扩展安装管理权限。"}</p>}
    {state && tab === "installed" && <>
      {!state.installed.length && <div className="extension-empty"><h3>还没有个人安装的 Skill</h3><p>可以安装默认设计与开发套件，也可以添加自己的 GitHub 仓库。</p><Button primary icon={Download} disabled={!editable} onClick={() => void perform("/defaults", { expectedRevision: state.revision }, "POST", "默认套件已安装，请查看每项能力的识别和依赖状态。")}>安装默认套件</Button></div>}
      <div className="extension-list">{state.installed.map((item) => <article className="extension-item" key={item.id}>
        <div className="extension-item-title"><h3>{item.name}</h3><Badge tone={item.state === "ready" ? "green" : item.state === "needs_dependency" ? "amber" : "neutral"}>{states[item.state] || item.state}</Badge></div>
        <p className="extension-description" title={item.description}>{item.description}</p>
        <small className="extension-source">{item.repository} · {item.repository.startsWith("upload/") ? "ZIP 上传" : item.commit.slice(0, 10)}</small>
        {item.dependencies.length > 0 && <ul className="extension-dependencies">{item.dependencies.map((d) => <li key={d}>{d}</li>)}</ul>}
        <div className="extension-actions">
          <Button disabled={Boolean(busy)} onClick={() => void showReadme(item)}>查看说明</Button>
          <Button disabled={!editable} onClick={() => void perform(`/${item.id}`, { enabled: !item.enabled, expectedRevision: state.revision }, "PATCH")}>{item.enabled ? "停用" : "启用"}</Button>
          {!item.repository.startsWith("upload/") && <Button disabled={!editable} onClick={() => setUpdating(item)}>更新至最新</Button>}
          <Button className="extension-remove" disabled={!editable} onClick={() => setRemoving(item)}>卸载</Button>
        </div>
      </article>)}</div>
      {state.installed.length > 0 && <div className="extension-actions"><Button icon={Download} disabled={!editable} onClick={() => void perform("/defaults", { expectedRevision: state.revision }, "POST", "缺少的默认 Skill 已补齐，已有版本保持。")}>补齐默认套件</Button></div>}
      {!state.discoveryChecked && <p className="codex-note">暂时无法核验 Codex 的技能发现结果。安装文件状态与实际识别分别显示。</p>}
      <p className="codex-note">安装和启停后请在新会话使用；没有识别时可手动重启 Codex。此处不会自动中断正在执行的任务。</p>
      {state.provided.length > 0 && <details className="extension-provided"><summary>平台与系统提供 ({state.provided.length})</summary>{state.provided.map((item) => <div key={item.name}><strong>{item.name}</strong><p>{item.description}</p></div>)}</details>}
    </>}
    {state && tab === "add" && <>
      <div className="panel-inset extension-add">
        <h3>从 GitHub 添加</h3><p className="codex-note">支持公开仓库，可预览并选择多个 Skill。插件包当前导入其中的 Skills，Hooks 和 MCP 连接不会自动启用。</p>
        <form onSubmit={(e) => { e.preventDefault(); void inspectRepository(); }}>
          <div className="form-fields"><label>仓库地址<input id="extension-repository" autoComplete="off" placeholder="https://github.com/owner/repository" value={repository} disabled={!editable} onChange={(e) => setRepository(e.target.value)} /></label>
          <div className="extension-optional"><label>分支 / 提交（选填）<input id="extension-ref" placeholder="默认使用当前主分支" value={ref} disabled={!editable} onChange={(e) => setRef(e.target.value)} /></label>
          <label>目录（选填）<input id="extension-path" placeholder="例如 skills/my-skill" value={folder} disabled={!editable} onChange={(e) => setFolder(e.target.value)} /></label></div></div>
          <div className="extension-actions"><Button primary type="submit" disabled={!editable || !repository.trim()}>预览仓库</Button>
          <Button icon={Upload} disabled={!editable} onClick={() => fileInput.current?.click()}>上传 ZIP</Button>
          <input ref={fileInput} type="file" accept=".zip,application/zip" hidden disabled={!editable} onChange={(e) => { const file = e.target.files?.[0]; if (file) void inspectZip(file); }} /></div>
        </form>
      </div>
      {preview && <div className="panel-inset extension-preview"><h3>选择要安装的 Skills</h3><p className="extension-source">{preview.uploadId ? "ZIP 安装包" : `${preview.repository} · ${preview.commit.slice(0, 10)}`}</p>
        {preview.pluginBundle && <p className="codex-note">检测到插件包。本次仅安装所选 Skills，插件 Hooks 与 MCP 尚未启用。</p>}
        {!preview.skills.length && <p>此来源没有找到有效的 SKILL.md。</p>}
        {preview.skills.map((item) => <label className="extension-choice" key={item.path}><input type="checkbox" checked={selected.includes(item.path)} disabled={!editable} onChange={(e) => setSelected((old) => e.target.checked ? [...old, item.path] : old.filter((p) => p !== item.path))} /><span><strong>{item.name}</strong><small>{item.description}</small><code>{item.path}</code></span></label>)}
        <Button primary icon={Download} disabled={!editable || !selected.length || selected.length > 24} onClick={() => void perform(preview.uploadId ? "/upload-install" : "/install", { ...(preview.uploadId ? { uploadId: preview.uploadId } : { repository: preview.repository, commit: preview.commit, archiveSha256: preview.archiveSha256 }), paths: selected, expectedRevision: state.revision }, "POST", "所选 Skills 已安装，请查看识别与依赖状态。")}>安装所选 ({selected.length})</Button>
      </div>}
      <div className="extension-catalog"><div className="extension-catalog-title"><h3>默认套件</h3><Button icon={Download} disabled={!editable} onClick={() => void perform("/defaults", { expectedRevision: state.revision }, "POST", "默认套件已安装，已有版本保持。")}>一键安装套件</Button></div><p className="codex-note">新用户初始化时自动安装固定版本。已有用户可主动安装；更新和卸载由你决定。</p>
      <div className="extension-catalog-grid">{state.catalog.map((item) => <article className="extension-item" key={item.repository}><h3>{item.title}</h3><p>{item.description}</p><small className="extension-source">{item.skills.join(" · ")}</small><Button disabled={!editable} onClick={() => { setRepository(`https://github.com/${item.repository}`); setRef(""); setFolder(""); setPreview(null); }}>填入仓库地址</Button></article>)}</div></div>
    </>}
    <dialog className="modal extension-dialog" ref={dialog} onCancel={(e) => { if (busy) e.preventDefault(); else closeDialog(); }} onClose={closeDialog} aria-labelledby="extension-dialog-title">
      <div><h2 id="extension-dialog-title">{readme?.name || (removing ? `卸载 ${removing.name}` : updating ? `更新 ${updating.name}` : "扩展详情")}</h2>
      {readme ? <pre className="extension-readme">{readme.content}</pre> : <p className="modal-description">{removing ? "将移除此 Skill 的安装目录，已有聊天、项目文件和工作成果会保留。" : "从原 GitHub 仓库获取当前主分支的最新版本；有本地修改时会停止更新。不会自动重启 Codex。"}</p>}
      {error && <p role="alert">{error}</p>}
      <div className="modal-footer"><Button icon={readme ? X : undefined} disabled={Boolean(busy)} onClick={closeDialog}>{readme ? "关闭" : "取消"}</Button>
      {removing && state && <Button primary disabled={!editable} onClick={() => void perform(`/${removing.id}`, { expectedRevision: state.revision }, "DELETE", "Skill 已卸载。")}>确认卸载</Button>}
      {updating && state && <Button primary disabled={!editable} onClick={() => void perform(`/${updating.id}/update`, { expectedRevision: state.revision }, "POST", "更新完成，请在新会话中使用。")}>确认更新</Button>}</div></div>
    </dialog>
  </section>;
}
