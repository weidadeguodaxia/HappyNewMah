import { useState } from "react";
import { api, ApiError } from "./api";
import { avatarChoices, avatarFor } from "./ProfileAvatar";
import type { Profile, Session } from "./types";

export default function ProfileAppearance({ profile, session, done, onAuthError }: {
  profile: Profile; session: Session; done: (message: string) => Promise<void>; onAuthError: (error: unknown) => void;
}) {
  const [selected, setSelected] = useState(profile.avatarIcon || "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save() {
    if (busy) return;
    setBusy(true); setError("");
    try {
      await api(`/api/profiles/${profile.id}/appearance`, session, { method: "PATCH", body: { avatarIcon: selected || null } });
      await done("助手头像已保存");
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally { setBusy(false); }
  }
  return <section className="profile-appearance" aria-label="助手头像设置">
    <h3>助手头像</h3><p>在聊天列表、聊天标题和助手消息中使用。默认按助手生成，也可选择喜欢的图标。</p>
    <div className="avatar-options" role="group" aria-label="选择助手头像">
      <button type="button" className={!selected ? "selected" : ""} aria-pressed={!selected} disabled={busy} onClick={() => setSelected("")}>自动</button>
      {avatarChoices.map(({ id, label, icon: Icon }) => <button key={id} type="button" className={selected === id ? "selected" : ""} aria-label={label} title={label} aria-pressed={selected === id} disabled={busy} onClick={() => setSelected(id)}><Icon size={22} /></button>)}
    </div>
    <small>当前：{selected ? avatarChoices.find((a) => a.id === selected)?.label : `自动 · ${avatarFor({ ...profile, avatarIcon: null }).label}`}</small>
    {error && <p className="form-error" role="alert">{error}</p>}
    <button type="button" className="button" disabled={busy || selected === (profile.avatarIcon || "")} onClick={save}>{busy ? "保存中…" : "保存头像"}</button>
  </section>;
}
