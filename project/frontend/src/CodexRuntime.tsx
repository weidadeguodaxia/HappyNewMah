import { useResourceRefresh } from "./resourceEvents";
import { useCallback, useEffect, useRef, useState } from "react";
import { RefreshCw, Play, Download, Server } from "lucide-react";
import {
  api,
  ApiError,
  requestKey,
  actionLabels,
  statusLabel,
  errorLabels,
} from "./api";
import { Badge, Button } from "./components";
import type { Operation, Session, User } from "./types";
import NetworkSettings from "./NetworkSettings";
import CodexExtensions from "./CodexExtensions";
import CodexPersonalization from "./CodexPersonalization";

type State = {
  initialized: boolean;
  running: boolean;
  version: string | null;
  startedAt?: number;
  lastError: string | null;
  releases?: {
    releaseId: string;
    recommendedVersion: string;
    versions: string[];
    currentSupported: boolean;
    upgradeAvailable: boolean;
  } | null;
  releasesError?: string;
  modelConfigured?: boolean;
  modelRevision?: string | null;
  modelOptions?: {
    choices: { providerId: string; providerName: string; model: string }[];
    selection: {
      providerId: string;
      providerName: string;
      model: string;
    } | null;
    available: boolean;
  };
};
export default function CodexRuntime({
  session,
  users,
  operations,
  onSubmitted,
}: {
  session: Session;
  users: User[];
  operations: Operation[];
  onSubmitted: () => void;
}) {
  const [owner, setOwner] = useState(session.user.id);
  const [state, setState] = useState<State | null>(null);
  useEffect(() => {
    if (session.user.role !== "admin" && owner !== session.user.id) {
      setState(null);
      setOwner(session.user.id);
    }
  }, [session.user.role, session.user.id, owner]);
  const [error, setError] = useState("");
  const [version, setVersion] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [confirm, setConfirm] = useState<
    "restart" | "upgrade" | "configure" | null
  >(null);
  const [providerChoice, setProviderChoice] = useState("");
  const [defaultModelChoice, setDefaultModelChoice] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const generation = useRef(0);
  const submission = useRef<{ signature: string; key: string } | null>(null);
  const pending = operations.some(
    (o) =>
      o.ownerId === owner && ["queued", "running", "retry"].includes(o.status),
  );
  const latest = operations.find(
    (o) => o.ownerId === owner && o.kind.startsWith("codex_"),
  );
  const allowed =
    session.user.role === "admin" || session.policy.permissions.startProfile;
  const canConfigure =
    session.user.role === "admin" ||
    (session.policy.permissions.editProfile &&
      session.policy.permissions.invokeModel);
  const load = useCallback(async () => {
    const current = ++generation.current;
    try {
      const result = await api<{ codex: State }>(
        `/api/codex/${owner}/status`,
        session,
      );
      if (generation.current === current) {
        setState(result.codex);
        setError("");
      }
    } catch (e) {
      if (generation.current === current) setError((e as Error).message);
    }
  }, [owner, session.csrfToken, session.user.role, session.policy]);
  useEffect(() => {
    setState(null);
    void load();
    return () => {
      generation.current++;
    };
  }, [load]);
  useResourceRefresh(["runtime"], load, owner);
  useEffect(() => {
    setProviderChoice("");
    setDefaultModelChoice("");
    setVersion("");
  }, [owner]);
  useEffect(() => {
    const published = state?.releases;
    setVersion((current) =>
      published?.versions.includes(current)
        ? current
        : published?.recommendedVersion || "",
    );
  }, [
    state?.releases?.recommendedVersion,
    state?.releases?.versions.join(","),
  ]);
  const selected = state?.modelOptions?.selection;
  const providerModels = state?.modelOptions?.choices
    .filter((choice) => choice.providerId === providerChoice)
    .map((choice) => choice.model) || [];
  const savedDefault = selected?.providerId === providerChoice ? selected.model : "";
  const defaultModel = providerModels.includes(defaultModelChoice)
    ? defaultModelChoice
    : providerModels.includes(savedDefault) ? savedDefault : providerModels[0] || "";
  useEffect(() => {
    if (selected) {
      setProviderChoice(selected.providerId);
      setDefaultModelChoice(selected.model);
    }
  }, [owner, selected?.providerId, selected?.model]);
  useEffect(() => {
    if (confirm) dialog.current?.showModal();
  }, [confirm]);
  async function submit(
    action: "initialize" | "restart" | "upgrade" | "configure",
  ) {
    setSubmitting(true);
    setError("");
    const target = owner;
    const body =
      action === "upgrade"
        ? { version: version.trim() }
        : action === "configure"
          ? {
              expectedRevision: state?.modelRevision,
              providerId: providerChoice,
              model: defaultModel,
            }
          : {};
    const signature = JSON.stringify([target, action, body]);
    if (submission.current?.signature !== signature)
      submission.current = { signature, key: requestKey() };
    try {
      await api(`/api/codex/${target}/${action}`, session, {
        method: "POST",
        key: submission.current.key,
        body,
      });
      submission.current = null;
      dialog.current?.close();
      setConfirm(null);
      onSubmitted();
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status > 0 && e.status < 500)
        submission.current = null;
      onSubmitted();
    } finally {
      setSubmitting(false);
    }
  }
  const disabled = submitting || pending || !session.runtimeEnabled || !allowed;
  return (
    <div className="codex-environment-sections">
      <section className="panel codex-runtime" aria-label="Codex 运行环境">
        <div className="codex-toolbar">
          <div>
            <h2>
              <Server size={19} /> Codex 服务
            </h2>
            <p>查看服务状态，管理 Codex 版本与 API 厂商。</p>
          </div>
          <div className="heading-actions">
            {session.user.role === "admin" && (
              <label>
                所属用户
                <select
                  value={owner}
                  disabled={submitting}
                  onChange={(e) => setOwner(e.target.value)}
                >
                  {users.map((user) => (
                    <option key={user.id} value={user.id}>
                      {user.displayName}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <Button
              icon={RefreshCw}
              onClick={() => void load()}
              disabled={submitting}
            >
              核对状态
            </Button>
          </div>
        </div>
        {error && (
          <div className="connection-alert" role="alert">
            {error}
          </div>
        )}
        <div className="codex-status" aria-live="polite">
          <Badge tone={state?.running ? "green" : "neutral"}>
            {state
              ? state.running
                ? "服务运行中"
                : state.initialized
                  ? state.version
                    ? "服务未运行"
                    : "尚未安装 Codex"
                  : "尚未初始化"
              : "正在核对"}
          </Badge>
          <strong>
            {state?.version ? `v${state.version}` : "等待版本信息"}
          </strong>
          {state?.startedAt && (
            <span>
              启动于 {new Date(state.startedAt * 1000).toLocaleString("zh-CN")}
            </span>
          )}
        </div>
        {state?.lastError && (
          <p role="alert">{errorLabels[state.lastError] || state.lastError}</p>
        )}
        <details className="runtime-details runtime-storage-details">
          <summary>运行目录与配置说明</summary>
          <div className="codex-paths">
            <div>
              <span>用户数据与会话</span>
              <code>/runtime/home/.codex</code>
            </div>
            <div>
              <span>工作空间</span>
              <code>/runtime/workspaces</code>
            </div>
            <div>
              <span>公共基础配置 · 只读挂载</span>
              <code>/etc/codex</code>
            </div>
          </div>
          <p className="codex-note">
            首次初始化从官方源下载并校验发行包，安装到用户持久化目录；下载失败可重新初始化，已安装版本不会因容器重建丢失。公共
            config.toml 提供默认配置，用户配置可覆盖；公共 AGENTS.md
            在首次初始化时引用。升级和重启保留用户数据，会中断当前 Codex 任务。
          </p>
        </details>
        <div className="codex-actions codex-maintenance">
          <div className="codex-service-actions">
            <Button
              primary
              icon={Play}
              disabled={
                disabled ||
                !state ||
                state.running ||
                (!state.version && !state.releases)
              }
              onClick={() => void submit("initialize")}
            >
              {state?.version ? "启动环境" : "初始化 / 在线安装"}
            </Button>
            <Button
              icon={RefreshCw}
              disabled={disabled || !state?.version}
              onClick={() => setConfirm("restart")}
            >
              重启 Codex
            </Button>
          </div>
          <div className="codex-upgrade-actions">
            <label>
              目标版本
              <select
                aria-label="Codex 目标版本"
                value={version}
                disabled={submitting || pending || !state?.releases}
                onChange={(e) => setVersion(e.target.value)}
              >
                {!state?.releases && <option value="">等待平台版本清单</option>}
                {state?.releases?.versions.map((item) => (
                  <option key={item} value={item}>
                    v{item}
                    {item === state.releases?.recommendedVersion
                      ? "（推荐）"
                      : ""}
                    {item === state.version ? "（当前）" : ""}
                  </option>
                ))}
              </select>
            </label>
            <Button
              icon={Download}
              disabled={
                disabled ||
                !state?.version ||
                version === state.version ||
                !state.releases?.versions.includes(version)
              }
              onClick={() => setConfirm("upgrade")}
            >
              应用所选版本
            </Button>
          </div>
        </div>
        {state?.releases?.upgradeAvailable && (
          <p className="codex-note" role="status">
            平台已发布经过验证的 v{state.releases.recommendedVersion}
            ，可选择升级。
          </p>
        )}
        {state?.releasesError && (
          <p className="codex-note" role="alert">
            平台版本清单暂不可用，安装与升级已暂停；现有服务和历史仍可使用。
          </p>
        )}
        {state?.version &&
          state.releases &&
          !state.releases.currentSupported && (
            <p className="codex-note" role="status">
              当前版本不在平台支持清单中，请选择已发布版本；系统不会自动切换。
            </p>
          )}
        <p className="codex-note">
          仅提供平台已验证发布的版本。通过网页聊天使用
          Codex，不提供独立终端聊天入口。
          {!state?.version &&
            state?.releases &&
            `首次安装使用 v${state.releases.recommendedVersion}。`}
        </p>
        {!allowed && (
          <p className="codex-note">所属用户组未开放助手运行权限。</p>
        )}
        {latest && (
          <div className="codex-task" aria-live="polite">
            <strong>{actionLabels[latest.kind]}</strong>
            <Badge>{statusLabel[latest.status] || latest.status}</Badge>
            {latest.lastError && (
              <span role="alert">
                {errorLabels[latest.lastError] || latest.lastError}
                ，请核对状态后重试。
              </span>
            )}
          </div>
        )}
        <div className="codex-model panel-inset">
          <h3>API 模型接入</h3>
          <p className="codex-note">选择厂商后，在其模型列表中设置默认大模型。聊天时仍可临时切换模型。</p>
          <p>
            {selected ? (
              <>
                当前厂商：
                <strong>
                  {selected.providerName}
                </strong>{" "}
                ·{" "}
                {state?.modelOptions?.available
                  ? "已配置"
                  : "当前不可用，请检查厂商开关或模型目录"}
              </>
            ) : (
              "尚未选择 Codex 厂商"
            )}
          </p>
          {selected && (
            <p>
              当前默认大模型：<strong>{selected.model}</strong>
              {!state?.modelOptions?.choices.some((choice) =>
                choice.providerId === selected.providerId && choice.model === selected.model,
              ) && "（不可用，请重新选择）"}
            </p>
          )}
          <div className="codex-actions">
            <label>
              模型厂商
              <select
                aria-label="Codex API 厂商"
                value={providerChoice}
                disabled={disabled || !canConfigure}
                onChange={(e) => {
                  setProviderChoice(e.target.value);
                  setDefaultModelChoice("");
                }}
              >
                <option value="">请选择已配置的厂商</option>
                {selected && !state?.modelOptions?.choices.some((choice) => choice.providerId === selected.providerId) && (
                  <option
                    value={selected.providerId}
                  >
                    {selected.providerName}（不可用）
                  </option>
                )}
                {Array.from(new Map(state?.modelOptions?.choices.map((choice) => [choice.providerId, choice])).values()).map((choice) => (
                  <option
                    key={choice.providerId}
                    value={choice.providerId}
                  >
                    {choice.providerName}
                  </option>
                ))}
              </select>
            </label>
            {providerChoice && (
              <label>
                默认大模型
                <select
                  aria-label="Codex 默认大模型"
                  value={defaultModel}
                  disabled={disabled || !canConfigure || !providerModels.length}
                  onChange={(e) => setDefaultModelChoice(e.target.value)}
                >
                  {!providerModels.length && <option value="">该厂商暂无可用模型</option>}
                  {providerModels.map((model) => (
                    <option key={model} value={model}>{model}</option>
                  ))}
                </select>
              </label>
            )}
            <Button
              primary
              disabled={
                disabled ||
                !canConfigure ||
                !state?.initialized ||
                !state?.modelRevision ||
                !defaultModel
              }
              onClick={() => setConfirm("configure")}
            >
              保存厂商与默认模型
            </Button>
          </div>
          <details className="runtime-details runtime-model-details">
            <summary>模型接入说明</summary>
            <p className="codex-note">
              默认模型保存后，进入或刷新聊天页时自动选中；聊天中的临时切换不会修改默认设置。
            </p>
            <p className="codex-note">
              复用大模型管理中保存的厂商、地址和 API Key，无需再次填写或登录
              ChatGPT。
            </p>
            {!state?.modelOptions?.choices.length && (
              <p className="codex-note">
                请先在大模型管理中添加或启用厂商模型。无需开启个人模型队列。
              </p>
            )}
            <p className="codex-note">
              Codex 使用 Responses
              API；模型列表校验成功不代表支持此接口。聊天时可选择该厂商下的模型，厂商密钥由平台加密管理；保存厂商后重启
              Codex 应用配置。
            </p>
            <p className="codex-note">
              已配置与真实调用验证是不同状态；保存后可在 Codex 聊天中使用。
            </p>
          </details>
        </div>
        <dialog
          className="modal"
          ref={dialog}
          onCancel={() => setConfirm(null)}
          onClose={() => setConfirm(null)}
          aria-labelledby="codex-confirm-title"
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (confirm) void submit(confirm);
            }}
          >
            <h2 id="codex-confirm-title">
              {confirm === "configure"
                ? "应用 Codex 厂商与默认模型"
                : confirm === "upgrade"
                  ? `切换至 v${version}`
                  : "重启 Codex 服务"}
            </h2>
            <p className="modal-description">
              这会中断该用户正在执行的 Codex
              任务，用户配置、认证及历史文件会保留。
            </p>
            {error && <p role="alert">{error}</p>}
            <div className="modal-footer">
              <Button
                disabled={submitting}
                onClick={() => {
                  dialog.current?.close();
                  setConfirm(null);
                }}
              >
                取消
              </Button>
              <Button primary type="submit" disabled={submitting}>
                {submitting ? "正在提交…" : "确认执行"}
              </Button>
            </div>
          </form>
        </dialog>
      </section>
      <CodexPersonalization key={`personalization:${owner}`} session={session} owner={owner} />
      <NetworkSettings
        key={`network:${owner}`}
        session={session}
        owner={owner}
      />
      <CodexExtensions
        key={`extensions:${owner}`}
        session={session}
        owner={owner}
      />
    </div>
  );
}
