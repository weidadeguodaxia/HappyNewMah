import { useState, type FormEvent } from "react";
import {
  ArrowDownLeft,
  ArrowRight,
  FolderOpen,
  Layers3,
  LoaderCircle,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { api } from "./api";
import type { Session } from "./types";
import { Mark, Button } from "./components";
export default function Login({ onLogin }: { onLogin: (s: Session) => void }) {
  const [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    setBusy(true);
    setError("");
    try {
      onLogin(
        await api<Session>("/api/login", null, {
          method: "POST",
          body: {
            username: String(f.get("username")).trim(),
            password: f.get("password"),
          },
        }),
      );
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <main className="login-page">
      <section className="login-story">
        <div className="login-brand">
          <Mark />
          <span>HappyNewMah</span>
        </div>
        <div className="story-copy">
          <span className="eyebrow">YOUR PERSONAL AI WORKSPACE</span>
          <h1>
            给每一个想法，
            <br />
            一个专注的空间。
          </h1>
          <p>
            让不同的助手各司其职。
            <br />
            在一个安静、有序的工作台，管理你的 AI。
          </p>
          <div className="story-visual" aria-hidden="true">
            <div className="orbit orbit-one" />
            <div className="orbit orbit-two" />
            <div className="visual-center">
              <Layers3 size={42} strokeWidth={1.3} />
            </div>
            <div className="visual-note note-a">
              <Sparkles size={17} />
              <span>灵感与探索</span>
            </div>
            <div className="visual-note note-b">
              <FolderOpen size={17} />
              <span>独立的工作空间</span>
            </div>
            <div className="visual-note note-c">
              <ShieldCheck size={17} />
              <span>属于你的助手</span>
            </div>
            <span className="orbit-dot dot-a" />
            <span className="orbit-dot dot-b" />
          </div>
        </div>
        <div className="story-footer">
          <span className="online-dot" />
          为专注而设计 · 为你而运行<span>H / M</span>
        </div>
      </section>
      <section className="login-panel">
        <div className="login-top">
          CODEX WORKSPACE <span>管理平台</span>
        </div>
        <div className="login-form">
          <div className="welcome-symbol">
            <ArrowDownLeft size={24} />
          </div>
          <span className="eyebrow">WELCOME BACK</span>
          <h2>欢迎回到工作空间</h2>
          <p>登录你的账户，继续今天的探索。</p>
          <form onSubmit={submit}>
            <label>
              用户名
              <input
                name="username"
                autoComplete="username"
                placeholder="输入你的用户名"
                required
                maxLength={64}
                disabled={busy}
              />
            </label>
            <label>
              密码
              <input
                name="password"
                type="password"
                autoComplete="current-password"
                placeholder="输入密码"
                required
                maxLength={256}
                disabled={busy}
              />
            </label>
            {error && (
              <div className="form-error" role="alert">
                {error}
              </div>
            )}
            <Button
              type="submit"
              primary
              disabled={busy}
              icon={busy ? LoaderCircle : ArrowRight}
            >
              {busy ? "正在登录…" : "进入工作台"}
            </Button>
          </form>
          <div className="login-help">
            <ShieldCheck size={16} />
            <span>使用管理员分配的账户。无法登录时，请联系管理员。</span>
          </div>
        </div>
        <footer>
          HappyNewMah <span>一个空间，多个可能。</span>
        </footer>
      </section>
    </main>
  );
}
