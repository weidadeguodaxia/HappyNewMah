import { useState, type FormEvent } from "react";
import { KeyRound } from "lucide-react";
import { api, ApiError } from "./api";
import { Button } from "./components";
import type { Session } from "./types";

export default function PasswordChange({
  session,
  changed,
  onAuthError,
}: {
  session: Session;
  changed: () => void;
  onAuthError: (error: unknown) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const currentPassword = String(values.get("currentPassword"));
    const newPassword = String(values.get("newPassword"));
    if (newPassword !== values.get("confirmPassword")) {
      setError("两次输入的新密码不一致");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await api("/api/account/password", session, {
        method: "POST",
        body: { currentPassword, newPassword },
      });
      form.reset();
      changed();
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="panel password-panel">
      <div className="panel-title">
        <div>
          <h2>修改密码</h2>
          <p>修改成功后，所有设备需使用新密码重新登录。</p>
        </div>
        <KeyRound size={24} />
      </div>
      <form className="settings-form" onSubmit={submit}>
        <label>
          当前密码
          <input
            name="currentPassword"
            type="password"
            autoComplete="current-password"
            required
            maxLength={256}
            disabled={busy}
          />
        </label>
        <label>
          新密码
          <input
            name="newPassword"
            type="password"
            autoComplete="new-password"
            required
            minLength={12}
            maxLength={256}
            disabled={busy}
          />
          <small>至少 12 个字符，建议包含字母、数字和符号。</small>
        </label>
        <label>
          确认新密码
          <input
            name="confirmPassword"
            type="password"
            autoComplete="new-password"
            required
            minLength={12}
            maxLength={256}
            disabled={busy}
          />
        </label>
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        <Button primary type="submit" disabled={busy}>
          {busy ? "正在修改…" : "确认修改密码"}
        </Button>
      </form>
    </section>
  );
}
