import { useCallback, useEffect, useRef, useState } from "react";
import { RefreshCw, SlidersHorizontal } from "lucide-react";
import { api } from "./api";
import { Badge, Button } from "./components";
import type { Session } from "./types";

type Settings = {
  personalization: { content: string; revision: string; source: "personal" | "missing"; overridePresent: boolean };
  canEdit: boolean;
  maxBytes: number;
};

export default function CodexPersonalization({ session, owner, platform = false }: { session: Session; owner: string; platform?: boolean }) {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [reloadConfirm, setReloadConfirm] = useState(false);
  const generation = useRef(0);
  const title = platform ? "全局 AGENTS.md" : "个性化设置";
  const requestSettings = useCallback(async (body?: { content: string; expectedRevision: string }): Promise<Settings> => {
    const options = body ? { method: "PUT", body } : {};
    if (!platform) return api<Settings>(`/api/codex/${owner}/personalization`, session, options);
    const value = await api<{ guidance: { content: string; revision: string }; maxBytes: number }>("/api/admin/global-agents", session, options);
    return { personalization: { ...value.guidance, source: "personal", overridePresent: false }, canEdit: session.user.role === "admin", maxBytes: value.maxBytes };
  }, [owner, platform, session.csrfToken, session.user.role, session.policy]);
  const load = useCallback(async () => {
    const current = ++generation.current;
    setBusy(true); setError(""); setNotice(""); setReloadConfirm(false);
    try {
      const value = await requestSettings();
      if (current !== generation.current) return;
      setSettings(value); setDraft(value.personalization.content);
    } catch (e) { if (current === generation.current) setError((e as Error).message); }
    finally { if (current === generation.current) setBusy(false); }
  }, [requestSettings]);
  useEffect(() => {
    setSettings(null); setDraft(""); void load();
    return () => { generation.current++; };
  }, [load]);
  async function save() {
    if (!settings) return;
    const current = ++generation.current;
    setBusy(true); setError(""); setNotice(""); setReloadConfirm(false);
    try {
      const value = await requestSettings({ content: draft, expectedRevision: settings.personalization.revision });
      if (current !== generation.current) return;
      setSettings(value); setDraft(value.personalization.content);
      setNotice(platform ? "全局指引已保存，对后续模型请求生效。" : "个性化设置已保存。请新建会话加载个人补充，全局指引始终独立应用。");
    } catch (e) { if (current === generation.current) setError((e as Error).message); }
    finally { if (current === generation.current) setBusy(false); }
  }
  const dirty = !!settings && draft !== settings.personalization.content;
  const bytes = new TextEncoder().encode(draft).length;
  const tooLarge = !!settings && bytes > settings.maxBytes;
  return <section className="panel extension-network-panel personalization-panel" aria-label={title}>
    <div className="panel-title"><div><h2><SlidersHorizontal size={18} /> {title}</h2><p>{platform ? "管理员统一维护的全站指引，优先于用户和项目中的补充规则。" : "补充你的语言、回答方式与协作偏好，与管理员全局指引共同生效。"}</p></div>
      <Button icon={RefreshCw} disabled={busy} onClick={() => dirty ? setReloadConfirm(true) : void load()}>重新读取</Button>
    </div>
    <div className="personalization-content">
      {error && <div className="connection-alert" role="alert">{error}</div>}
      {notice && <p className="extension-notice" role="status">{notice}</p>}
      {reloadConfirm && <div className="personalization-reload" role="alert"><p>重新读取会替换尚未保存的草稿。</p><Button onClick={() => setReloadConfirm(false)}>保留草稿</Button><Button onClick={() => void load()}>丢弃草稿并重新读取</Button></div>}
      {settings ? <>
        <div className="network-summary"><Badge>{platform ? "管理员专属" : settings.personalization.source === "personal" ? "个人补充" : "尚未设置个人补充"}</Badge>{dirty && <span>有未保存的修改</span>}</div>
        {settings.personalization.overridePresent && <p className="connection-alert" role="alert">检测到 AGENTS.override.md，Codex 会优先读取它作为个人指引；它无法替换平台全局指引。</p>}
        <label className="personalization-editor">{platform ? "管理员全局指引（AGENTS.md）" : "个人补充指引（AGENTS.md）"}
          <textarea rows={12} spellCheck={false} value={draft} readOnly={!settings.canEdit} disabled={busy}
            placeholder="例如：使用中文回答，先说明结论；修改代码前阅读相关文件，保持改动精简。"
            onChange={e => { setDraft(e.target.value); setNotice(""); }} aria-describedby="personalization-help personalization-size" />
        </label>
        <div className="personalization-actions"><span id="personalization-size" role={tooLarge ? "alert" : undefined}>{bytes.toLocaleString()} / {settings.maxBytes.toLocaleString()} 字节{tooLarge ? "，已超出限制" : ""}</span>
          {settings.canEdit && <Button primary disabled={busy || !dirty || tooLarge} onClick={() => void save()}>{busy ? "正在保存…" : platform ? "保存全局指引" : "保存个性化设置"}</Button>}
        </div>
        <p className="section-note" id="personalization-help">{platform ? "全局指引保存在管理端，由服务端向模型请求注入，不写入用户容器。保存无需重启 Codex，已发出的请求不变。" : "这里只显示你自己的补充内容，留空仍会应用管理员全局指引。个人与项目规则均不能撤销全局指引。保存后请新建会话加载个人补充。"}</p>
        {platform && <p className="section-note">普通用户无法从设置接口或容器文件读取正文。模型仍可能复述上下文，请勿填写密钥等机密；实际权限由平台代码执行。</p>}
        {!settings.canEdit && <p className="section-note">当前为只读状态，仅本人且具有配置权限时可修改。</p>}
      </> : !error && <p role="status">正在读取个性化设置…</p>}
    </div>
  </section>;
}
