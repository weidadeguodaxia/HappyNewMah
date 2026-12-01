import { useEffect, useState, type FormEvent } from "react";
import { Plus, RefreshCw, Server, Trash2, X } from "lucide-react";
import { api, ApiError, date } from "./api";
import { Badge, Button, Empty } from "./components";
import type { Session } from "./types";

type Provider = {
  id: string;
  kind: string;
  name: string;
  baseUrl?: string;
  managed?: boolean;
  hasKey: boolean;
  models: string[];
  enabled: boolean;
  validatedAt: string;
};
type ModelState = {
  revision: number;
  routingActive: boolean;
  credentialStorageReady: boolean;
  providers: Provider[];
  presets: { kind: string; name: string; baseUrl: string }[];
};
export default function ModelManagement({
  session,
  notify,
  onAuthError,
}: {
  session: Session;
  notify: (text: string) => void;
  onAuthError: (error: unknown) => void;
}) {
  const [state, setState] = useState<ModelState | null>(null);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState<Provider | "new" | null>(null);
  const [kind, setKind] = useState("qwen");
  const [label, setLabel] = useState("阿里千问");
  const [url, setUrl] = useState(
    "https://dashscope.aliyuncs.com/compatible-mode/v1",
  );
  const [manual, setManual] = useState("");
  const [query, setQuery] = useState("");
  const [removing, setRemoving] = useState<string | null>(null);
  const permitted =
    session.user.role === "admin" || session.policy.permissions.invokeModel;
  function apply(value: ModelState) {
    setState(value);
    setProviders(value.providers);
    setDirty(false);
  }
  function failed(e: unknown) {
    setError((e as Error).message);
    if (e instanceof ApiError && e.status === 401) onAuthError(e);
  }
  async function load() {
    setBusy(true);
    setError("");
    try {
      apply(await api<ModelState>("/api/models", session));
    } catch (e) {
      failed(e);
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    if (permitted) void load();
  }, [session.user.id, permitted]);
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
  function edit(provider: Provider | "new") {
    if (provider !== "new" && provider.managed) return;
    setError("");
    setEditing(provider);
    setManual("");
    setKind(provider === "new" ? "qwen" : provider.kind);
    setLabel(provider === "new" ? "阿里千问" : provider.name);
    setUrl(
      provider === "new"
        ? "https://dashscope.aliyuncs.com/compatible-mode/v1"
        : provider.baseUrl || "",
    );
  }
  async function validate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!state) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    setBusy(true);
    setError("");
    try {
      const exists = editing && editing !== "new";
      const fresh = await api<ModelState>(
        exists
          ? `/api/models/providers/${editing.id}`
          : "/api/models/providers",
        session,
        {
          method: exists ? "PATCH" : "POST",
          body: {
            expectedRevision: state.revision,
            kind,
            name: label,
            baseUrl: url,
            apiKey: String(values.get("apiKey") || ""),
            modelIds: manual.split(/[\s,，]+/).filter(Boolean),
          },
        },
      );
      form.reset();
      apply(fresh);
      setEditing(null);
      setManual("");
      notify("厂商校验通过，已读取模型。请在 Codex 运行环境中选择并应用厂商。");
    } catch (e) {
      failed(e);
    } finally {
      setBusy(false);
    }
  }
  async function save() {
    if (!state) return;
    setBusy(true);
    setError("");
    try {
      apply(
        await api<ModelState>("/api/models/provider-state", session, {
          method: "POST",
          body: {
            expectedRevision: state.revision,
            providers: providers.filter((p) => !p.managed).map((p) => ({ id: p.id, enabled: p.enabled })),
          },
        }),
      );
      notify("厂商开关已保存。请在 Codex 运行环境中选择并应用厂商。");
    } catch (e) {
      failed(e);
    } finally {
      setBusy(false);
    }
  }
  async function verifyManaged() {
    setBusy(true);
    setError("");
    try {
      const result = await api<{ modelCount: number }>("/api/me/autollm/verify", session, { method: "POST", body: {} });
      notify(`已更新 AutoLLM 目录，共 ${result.modelCount} 个可用模型。`);
      await load();
    } catch (e) {
      failed(e);
    } finally {
      setBusy(false);
    }
  }
  async function remove(id: string) {
    if (!state) return;
    setBusy(true);
    setError("");
    try {
      apply(
        await api<ModelState>(`/api/models/providers/${id}`, session, {
          method: "DELETE",
          body: { expectedRevision: state.revision },
        }),
      );
      setRemoving(null);
      notify("厂商及其模型选择已删除。");
    } catch (e) {
      failed(e);
    } finally {
      setBusy(false);
    }
  }
  if (!permitted)
    return (
      <Empty
        title="暂未开放模型调用"
        description="请联系管理员为所属用户组开放模型调用。"
        icon={Server}
      />
    );
  return (
    <div className="model-management">
      <section className="panel">
        <div className="panel-title">
          <div>
            <h2>大模型配置管理</h2>
            <p>
              在 Codex 运行环境中选择平台 AutoLLM 或自己的模型厂商。
            </p>
          </div>
          <Button
            icon={RefreshCw}
            onClick={() => void load()}
            disabled={busy || dirty || !!editing}
          >
            刷新
          </Button>
        </div>
        {error && (
          <p className="form-error model-error" role="alert">
            {error}
          </p>
        )}
        {!state ? (
          <p className="section-note">
            {busy ? "正在读取模型配置…" : "读取失败，请刷新重试。"}
          </p>
        ) : (
          <>
            <div className="model-save-bar">
              <span>{dirty ? "有未保存的厂商开关" : "厂商开关已保存"}</span>
              <Button
                primary
                onClick={() => void save()}
                disabled={busy || !dirty || !!editing}
              >
                {busy ? "正在处理…" : "保存厂商开关"}
              </Button>
            </div>
          </>
        )}
      </section>
      {state && (
        <div className="model-columns">
          <section className="panel model-catalog">
            <div className="panel-title">
              <div>
                <h2>模型厂商</h2>
                <p>校验凭据并读取可用模型目录。</p>
              </div>
              <Button
                icon={Plus}
                onClick={() => edit("new")}
                disabled={
                  busy || dirty || !!editing || !state.credentialStorageReady
                }
              >
                添加厂商
              </Button>
            </div>
            {!state.credentialStorageReady && (
              <p className="form-error model-error">
                凭据加密存储尚未就绪，请联系管理员。
              </p>
            )}
            {editing && (
              <form className="settings-form provider-form" onSubmit={validate}>
                <div className="provider-form-title">
                  <h3>
                    {editing === "new" ? "添加模型厂商" : "编辑并重新校验"}
                  </h3>
                  <button
                    type="button"
                    className="icon-button"
                    aria-label="取消编辑厂商"
                    disabled={busy}
                    onClick={() => {
                      setEditing(null);
                      setManual("");
                    }}
                  >
                    <X size={18} />
                  </button>
                </div>
                <label>
                  厂商类型
                  <select
                    value={kind}
                    disabled={busy}
                    onChange={(e) => {
                      const preset = state.presets.find(
                        (p) => p.kind === e.target.value,
                      )!;
                      setKind(preset.kind);
                      setLabel(preset.name);
                      setUrl(preset.baseUrl);
                    }}
                  >
                    {state.presets.map((p) => (
                      <option value={p.kind} key={p.kind}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  配置名称
                  <input
                    value={label}
                    onChange={(e) => setLabel(e.target.value)}
                    required
                    maxLength={80}
                    disabled={busy}
                  />
                </label>
                <label>
                  API Base URL
                  <input
                    type="url"
                    value={url}
                    onChange={(e) => setUrl(e.target.value)}
                    placeholder="https://api.example.com/v1"
                    required
                    maxLength={512}
                    disabled={busy}
                  />
                  <small>
                    填写 API 前缀，不包含 /chat/completions。支持内网和公网
                    HTTPS 地址，无需地址授权。
                  </small>
                </label>
                <label>
                  API Key
                  <input
                    name="apiKey"
                    type="password"
                    autoComplete="off"
                    required={editing === "new"}
                    maxLength={4096}
                    placeholder={
                      editing === "new"
                        ? "请输入厂商 API Key"
                        : "留空保留已保存密钥"
                    }
                    disabled={busy}
                  />
                  <small>密钥加密保存，页面不会回显。</small>
                </label>
                <label>
                  手动模型 ID（可选）
                  <textarea
                    value={manual}
                    onChange={(e) => setManual(e.target.value)}
                    disabled={busy}
                    rows={2}
                    placeholder="厂商不支持模型列表时填写，多个 ID 用逗号或换行分隔"
                  />
                  <small>
                    留空时获取厂商模型列表；手动填写时逐个发起最小输出的真实调用校验，会产生少量用量。
                  </small>
                </label>
                <Button primary type="submit" disabled={busy}>
                  {busy ? "正在连接校验…" : "校验并保存厂商"}
                </Button>
              </form>
            )}
            {!providers.length && !editing && (
              <Empty
                title="还没有模型厂商"
                description="添加阿里千问、DeepSeek、Kimi、GLM 或自定义兼容接口。"
                icon={Server}
              />
            )}
            {providers.length > 0 && (
              <label className="model-search">
                搜索模型
                <input
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="按模型名称搜索"
                />
              </label>
            )}
            {providers.map((p) => (
              <article className="model-provider" key={p.id}>
                <div className="provider-heading">
                  <div>
                    <h3>{p.name}</h3>
                    <small>列表校验于 {date(p.validatedAt)}</small>
                  </div>
                  <Badge tone={p.enabled ? "green" : "neutral"}>
                    {p.managed ? "平台托管" : p.enabled ? "厂商启用" : "厂商禁用"}
                  </Badge>
                </div>
                {p.managed ? <>
                  <p className="model-url">凭证由平台管理。重新校验只检查模型目录，不产生推理用量。</p>
                  <div className="provider-controls">
                    <Button icon={RefreshCw} onClick={() => void verifyManaged()} disabled={busy || dirty || !!editing}>重新校验</Button>
                  </div>
                </> : <>
                <p className="model-url">{p.baseUrl}</p>
                <div className="provider-controls">
                  <label className="checkbox-label">
                    <input
                      type="checkbox"
                      aria-label={`启用厂商 ${p.name}`}
                      checked={p.enabled}
                      disabled={busy || !!editing}
                      onChange={(e) => {
                        setProviders((old) =>
                          old.map((x) =>
                            x.id === p.id
                              ? { ...x, enabled: e.target.checked }
                              : x,
                          ),
                        );
                        setDirty(true);
                      }}
                    />
                    启用厂商
                  </label>
                  <Button
                    onClick={() => edit(p)}
                    disabled={busy || dirty || !!editing}
                  >
                    编辑 / 重新校验
                  </Button>
                  <button
                    className="icon-button"
                    aria-label={`删除厂商 ${p.name}`}
                    disabled={busy || dirty || !!editing}
                    onClick={() => setRemoving(p.id)}
                  >
                    <Trash2 size={16} />
                  </button>
                </div>
                </>}
                {removing === p.id && (
                  <div className="model-delete-confirm">
                    <p>删除后会移除此厂商的密钥和所有模型选择。</p>
                    <Button onClick={() => setRemoving(null)} disabled={busy}>
                      取消
                    </Button>
                    <Button onClick={() => void remove(p.id)} disabled={busy}>
                      确认删除厂商
                    </Button>
                  </div>
                )}
                <div className="model-options">
                  {p.models
                    .filter((m) =>
                      m.toLowerCase().includes(query.toLowerCase()),
                    )
                    .map((m) => (
                      <label className="checkbox-label" key={m}>
                        <span>{m}</span>
                      </label>
                    ))}
                </div>
              </article>
            ))}
          </section>
        </div>
      )}
    </div>
  );
}
