import { useResourceRefresh } from "./resourceEvents";
import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  ArrowLeft,
  Check,
  ExternalLink,
  Info,
  LoaderCircle,
  MessageSquare,
  RefreshCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { api, ApiError, requestKey, statusLabel } from "./api";
import { Button, Badge } from "./components";
import type { Operation, Profile, Session } from "./types";

export interface FeishuBinding {
  id: string;
  appId: string;
  secretConfigured: boolean;
  nativeConfigured: boolean;
  allowedUsers: string[];
  groupPolicy: "open" | "allowlist" | "disabled";
  enabled: boolean;
  version: number;
  configurationStatus: "saved";
  applicationStatus: "pending" | "applied";
  connectionStatus: "not_checked" | "verified";
  connectionVerifiedAt: string | null;
}
interface Snapshot {
  operation: Operation | null;
  binding: FeishuBinding | null;
  version: number;
  capabilities: {
    credentialStorageReady: boolean;
    applySupported: boolean;
    connectionTestSupported: boolean;
  };
  gatewayStatus: string;
  gatewayStateVerified: boolean;
}
interface CheckResult {
  connectionStatus: "blocked";
  connectionAttempted: boolean;
  checks: {
    id: string;
    status: "passed" | "required" | "not_checked";
    message: string;
  }[];
}
const steps = ["准备应用", "凭据授权", "访问范围", "核对保存"];
const appIdPattern = /^cli_[A-Za-z0-9]{8,64}$/;
const groupPolicyLabel = (policy?: FeishuBinding["groupPolicy"]) => ({ open: "允许符合访问范围的用户 @使用", allowlist: "仅名单用户", disabled: "禁用" })[policy || "allowlist"];
const setupPhase = (phase?: string) => ({
  queued: "等待开始", capabilities: "检查运行环境", reconciling: "核对运行状态",
  stopping_hermes: "正在停止 Hermes", applying_feishu: "正在应用飞书配置",
  restarting_hermes: "正在重启 Hermes", connecting_feishu: "正在连接飞书", verifying: "正在核对运行状态",
} as Record<string, string>)[phase || ""] || "正在处理";
const setupError = (code: string | null) => ({
  FEISHU_CONNECTION_TIMEOUT: "飞书长连接未在规定时间内建立。请检查应用凭据、权限、事件订阅与发布状态，再重试。",
  FEISHU_UNSUPPORTED: "当前运行环境尚未安装飞书接入组件，请联系管理员。",
  HOST_FEISHU_EGRESS_UNAVAILABLE: "飞书网络出口尚未就绪，请联系管理员。",
  HOST_FEISHU_CUSTOM_POLICY: "当前 Hermes 有额外访问规则，请联系管理员处理后重试。",
  FEISHU_GATEWAY_STOPPED: "Hermes 启动后停止，请检查运行状态后重试。",
  PERMISSION_DENIED: "当前账户没有启动 Hermes 的权限。",
} as Record<string, string>)[code || ""] || `接入未完成（${code || "未知错误"}），请检查运行状态后重试。`;
const userPattern = /^ou_[A-Za-z0-9_-]{3,125}$/;

export default function FeishuWizard({
  profile,
  session,
  close,
  onAuthError,
}: {
  profile: Profile;
  session: Session;
  close: () => void;
  onAuthError: (error: unknown) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const key = useRef(requestKey());
  const submitted = useRef<{
    path: string;
    method: string;
    body: unknown;
  } | null>(null);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState(0);
  const [prepared, setPrepared] = useState(false);
  const [appId, setAppId] = useState("");
  const [secret, setSecret] = useState("");
  const [keepSecret, setKeepSecret] = useState(false);
  const [usersText, setUsersText] = useState("");
  const [accessMode, setAccessMode] = useState<"specified" | "all">("specified");
  const [groupPolicy, setGroupPolicy] = useState<FeishuBinding["groupPolicy"]>("allowlist");
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  const [checks, setChecks] = useState<CheckResult | null>(null);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [setupSubmitting, setSetupSubmitting] = useState(false);
  const setupKey = useRef(requestKey());
  const activeSetup = !!snapshot?.operation && ["queued", "running", "retry"].includes(snapshot.operation.status);
  const path = `/api/profiles/${profile.id}/channels/feishu`;
  const users = usersText.split(/[\s,，]+/).filter(Boolean);
  function report(error: unknown) {
    setError((error as Error).message);
    if (error instanceof ApiError && error.status === 401) onAuthError(error);
  }
  async function load(signal?: AbortSignal) {
    setLoading(true);
    setError("");
    try {
      const value = await api<Snapshot>(path, session, { signal });
      if (signal?.aborted) return;
      setSnapshot(value);
      setAppId(value.binding?.appId || "");
      setUsersText(value.binding?.allowedUsers.join("\n") || "");
      setAccessMode(value.binding && !value.binding.allowedUsers.length ? "all" : "specified");
      setGroupPolicy(value.binding?.groupPolicy || "allowlist");
      setKeepSecret(!!value.binding?.secretConfigured);
      setSecret("");
      setEnabled(value.binding?.enabled ?? true);
      setStep(0);
      setPrepared(false);
      setSaved(!!value.binding && !!value.operation);
      setChecks(null);
      setConfirmRemove(false);
      submitted.current = null;
      key.current = requestKey();
    } catch (error) {
      if (!signal?.aborted) report(error);
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }
  useEffect(() => {
    dialog.current?.showModal();
    const controller = new AbortController();
    void load(controller.signal);
    return () => {
      controller.abort();
      dialog.current?.close();
    };
  }, []);
  useEffect(() => {
    if (!loading) title.current?.focus();
  }, [step, saved, loading]);
  useResourceRefresh(["operations"], async () => {
    try { setSnapshot(await api<Snapshot>(path, session)); }
    catch (error) { report(error); }
  }, session.user.id, activeSetup);
  async function startSetup() {
    if (!snapshot?.binding || setupSubmitting || activeSetup) return;
    setSetupSubmitting(true);
    setError("");
    try {
      const result = await api<{ operation: Operation }>(path + "/apply", session, {
        method: "POST", body: { expectedVersion: snapshot.version }, key: setupKey.current,
      });
      setSnapshot({ ...snapshot, operation: result.operation });
      setupKey.current = requestKey();
    } catch (error) { report(error); }
    finally { setSetupSubmitting(false); }
  }
  function next() {
    setError("");
    if (step === 0 && !prepared)
      return setError("请确认已了解应用准备要求，再继续。");
    if (step === 1) {
      if (!appIdPattern.test(appId.trim()))
        return setError("请输入 cli_ 开头的飞书 App ID。");
      if (keepSecret && appId.trim() !== snapshot?.binding?.appId)
        return setError("更换 App ID 后，请填写新的 App Secret。");
      if (!keepSecret && !/^[A-Za-z0-9_-]{16,256}$/.test(secret))
        return setError("请输入 16—256 位的 App Secret。");
    }
    if (
      step === 2 && accessMode === "specified" &&
      (!users.length ||
        users.length > 50 ||
        users.some((user) => !userPattern.test(user)) ||
        new Set(users).size !== users.length)
    )
      return setError(
        "请填写 1—50 个不重复的飞书用户 Open ID，格式为 ou_ 开头；不支持留空或通配符。",
      );
    setStep((value) => Math.min(3, value + 1));
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    if (step < 3) {
      next();
      return;
    }
    if (!snapshot || busy) return;
    setBusy(true);
    setError("");
    const body = {
      expectedVersion: snapshot.version,
      appId: appId.trim(),
      secretAction: keepSecret ? "keep" : "replace",
      ...(!keepSecret ? { appSecret: secret } : {}),
      allowedUsers: accessMode === "all" ? [] : [...users].sort(),
      groupPolicy,
      enabled,
    };
    const attempt = { path, method: "POST", body };
    try {
      if (
        submitted.current &&
        JSON.stringify(submitted.current) !== JSON.stringify(attempt)
      )
        throw new Error(
          "上次保存结果尚未确认，请按原参数重试，或重新读取已保存配置后编辑。",
        );
      submitted.current = attempt;
      const value = await api<Snapshot>(path, session, {
        method: "POST",
        body,
        key: key.current,
      });
      setSnapshot(value);
      setSecret("");
      setKeepSecret(true);
      setSaved(true);
      setChecks(null);
      submitted.current = null;
      key.current = requestKey();
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }
  async function check() {
    setBusy(true);
    setError("");
    try {
      setChecks(
        await api<CheckResult>(path + "/prerequisites", session, {
          method: "POST",
          body: {},
        }),
      );
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }
  async function remove() {
    if (!snapshot) return;
    setBusy(true);
    setError("");
    const attempt = {
      path,
      method: "DELETE",
      body: { expectedVersion: snapshot.version },
    };
    try {
      if (
        submitted.current &&
        JSON.stringify(submitted.current) !== JSON.stringify(attempt)
      )
        throw new Error("上次请求结果尚未确认，请先重新读取配置。");
      submitted.current = attempt;
      const value = await api<Snapshot>(path, session, {
        method: "DELETE",
        body: attempt.body,
        key: key.current,
      });
      setSnapshot(value);
      setSecret("");
      setKeepSecret(false);
      setSaved(false);
      setStep(0);
      setAppId("");
      setUsersText("");
      setAccessMode("specified");
      setGroupPolicy("allowlist");
      setPrepared(false);
      setChecks(null);
      setConfirmRemove(false);
      submitted.current = null;
      key.current = requestKey();
    } catch (error) {
      report(error);
    } finally {
      setBusy(false);
    }
  }
  const returnToEdit = () => {
    setSaved(false);
    setChecks(null);
    setStep(0);
    setPrepared(false);
  };
  return (
    <dialog
      ref={dialog}
      className="modal feishu-wizard"
      aria-labelledby="feishu-title"
      onCancel={(event) => {
        if (busy) event.preventDefault();
        else close();
      }}
      onClick={(event) => {
        if (event.target === dialog.current && !busy) close();
      }}
    >
      <div className="modal-header">
        <span className="modal-icon">
          <MessageSquare size={22} />
        </span>
        <button
          type="button"
          className="icon-button"
          aria-label="关闭飞书向导"
          disabled={busy}
          onClick={close}
        >
          <X size={20} />
        </button>
      </div>
      <h2 id="feishu-title" ref={title} tabIndex={-1}>
        {saved ? "飞书配置已保存" : "飞书接入向导"}
      </h2>
      <p className="modal-description">
        为 <strong>{profile.displayName}</strong> 配置飞书企业自建应用 ·
        WebSocket 长连接
      </p>
      {loading ? (
        <p role="status">正在读取飞书配置…</p>
      ) : snapshot ? (
        <>
          <div className="feishu-status-strip" aria-label="飞书接入状态">
            <span>
              平台配置{" "}
              <Badge tone={snapshot.binding ? "green" : "neutral"}>
                {snapshot.binding ? "已保存" : "未保存"}
              </Badge>
            </span>
            <span>
              Hermes 应用 <Badge>{snapshot.binding?.applicationStatus === "applied" ? "已应用" : "待接入"}</Badge>
            </span>
            <span>
              飞书连接 <Badge>{snapshot.binding?.connectionStatus === "verified" ? "曾验证" : "未验证"}</Badge>
            </span>
          </div>
          {!snapshot.capabilities.credentialStorageReady && (
            <div className="form-error" role="alert">
              凭据存储尚未就绪，请联系管理员配置后再保存。你可以先查看准备步骤。
            </div>
          )}
          {saved ? (
            <>
              <div className="confirmation-note">
                <Info size={19} />
                <span>
                  {activeSetup ? "正在配置飞书并重启 Hermes，请稍等。系统会确认飞书连接后显示结果。" :
                    snapshot.operation?.status === "failed" ? "飞书接入未完成，请检查配置和接入条件后重试。" :
                    snapshot.binding?.connectionStatus === "verified" ? "飞书接入成功，Hermes 已重启并验证飞书长连接。" :
                    snapshot.binding?.applicationStatus === "applied" ? "配置已应用到 Hermes，飞书连接尚未验证。" :
                    "配置和加密凭据已保存到平台。点击开始配置以应用并连接飞书。"}
                </span>
              </div>
              {snapshot.operation?.status === "failed" && <div className="form-error" role="alert">
                {setupError(snapshot.operation.lastError)}
              </div>}
              {activeSetup && <p role="status">{setupPhase(snapshot.operation?.phase)}，请稍等…</p>}
              <dl className="details feishu-review">
                <dt>目标 Profile</dt>
                <dd>{profile.displayName}</dd>
                <dt>App ID</dt>
                <dd className="mono">{snapshot.binding?.appId}</dd>
                <dt>访问范围</dt>
                <dd>{snapshot.binding?.allowedUsers.length ? `${snapshot.binding.allowedUsers.length} 位指定用户` : "所有可访问机器人的用户"}；群聊：{groupPolicyLabel(snapshot.binding?.groupPolicy)}</dd>
                <dt>Gateway</dt>
                <dd>
                  {snapshot.gatewayStateVerified
                    ? statusLabel[snapshot.gatewayStatus] ||
                      snapshot.gatewayStatus
                    : "状态待核对"}
                </dd>
              </dl>
              {checks && (
                <div className="feishu-checks" aria-live="polite">
                  <h3>接入条件检查</h3>
                  <p>本次未向飞书发起连接，不校验凭据真实性。</p>
                  <ul>
                    {checks.checks.map((item) => (
                      <li key={item.id}>
                        <Badge
                          tone={item.status === "passed" ? "green" : "amber"}
                        >
                          {item.status === "passed"
                            ? "通过"
                            : item.status === "not_checked"
                              ? "未验证"
                              : "待完成"}
                        </Badge>
                        <span>{item.message}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {confirmRemove && (
                <div className="confirmation-note destructive">
                  <Info size={18} />
                  <span>
                    确认移除这份待应用配置和平台保存的凭据？尚无原生渠道绑定，此操作不会停止
                    Gateway。
                  </span>
                </div>
              )}
              <div className="modal-footer feishu-footer">
                {confirmRemove ? (
                  <>
                    <Button
                      disabled={busy}
                      onClick={() => setConfirmRemove(false)}
                    >
                      返回
                    </Button>
                    <Button
                      className="destructive-button"
                      disabled={busy}
                      onClick={() => void remove()}
                    >
                      确认移除待应用配置
                    </Button>
                  </>
                ) : (
                  <>
                    <Button disabled={busy || activeSetup || setupSubmitting} onClick={returnToEdit}>
                      修改配置
                    </Button>
                    <Button
                      disabled={busy || activeSetup || setupSubmitting || snapshot.binding?.nativeConfigured}
                      onClick={() => setConfirmRemove(true)}
                    >
                      移除待应用配置
                    </Button>
                    <Button disabled={busy || activeSetup || setupSubmitting} icon={ShieldCheck} onClick={() => void check()}>
                      检查接入条件
                    </Button>
                    {snapshot.capabilities.applySupported && <Button primary disabled={busy || activeSetup || setupSubmitting || !snapshot.binding?.enabled}
                      icon={activeSetup || setupSubmitting ? LoaderCircle : undefined} onClick={() => void startSetup()}>
                      {activeSetup || setupSubmitting ? "正在配置" : snapshot.operation?.status === "failed" ? "重新开始配置" : "开始配置"}
                    </Button>}
                  </>
                )}
              </div>
            </>
          ) : (
            <form onSubmit={save}>
              <ol className="feishu-steps" aria-label="接入步骤">
                {steps.map((label, index) => (
                  <li
                    key={label}
                    className={
                      index === step
                        ? "current"
                        : index < step
                          ? "complete"
                          : ""
                    }
                    aria-current={index === step ? "step" : undefined}
                  >
                    <b>{index < step ? <Check size={13} /> : index + 1}</b>
                    <span>{label}</span>
                  </li>
                ))}
              </ol>
              <fieldset disabled={busy} className="form-fields">
                {step === 0 && (
                  <div className="feishu-preparation">
                    {snapshot.binding && (
                      <div className="confirmation-note">
                        <Info size={18} />
                        <span>
                          已读取现有配置。继续向导可保留已有凭据；最后确认前不会改动。
                        </span>
                      </div>
                    )}
                    <h3>先准备一个飞书机器人</h3>
                    <ol>
                      <li>
                        在飞书开放平台创建<strong>企业自建应用</strong>
                        ，开启机器人能力。
                      </li>
                      <li>
                        准备应用的 App ID 和 App Secret；为不同 Profile
                        使用独立应用。
                      </li>
                      <li>
                        在权限管理中按实际需求申请消息接收和机器人发消息权限，例如{" "}
                        <code>im:message:send_as_bot</code>。
                      </li>
                      <li>
                        在事件与回调中选择<strong>长连接</strong>
                        ，添加接收消息事件 <code>im.message.receive_v1</code>
                        ；连接就绪后完成配置核验及应用版本发布，并设置可用范围。
                      </li>
                    </ol>
                    <div className="feishu-links">
                      <a
                        href="https://open.feishu.cn/app"
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        飞书开放平台 <ExternalLink size={13} />
                      </a>
                      <a
                        href="https://hermes-agent.nousresearch.com/docs/user-guide/messaging/feishu"
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        Hermes 飞书接入说明 <ExternalLink size={13} />
                      </a>
                    </div>
                    <label className="checkbox-label">
                      <input
                        type="checkbox"
                        checked={prepared}
                        onChange={(event) => setPrepared(event.target.checked)}
                      />
                      <span>我已了解应用准备和发布要求</span>
                    </label>
                  </div>
                )}
                {step === 1 && (
                  <>
                    <label>
                      App ID
                      <input
                        aria-label="App ID"
                        aria-describedby="feishu-app-id-help"
                        value={appId}
                        onChange={(event) => setAppId(event.target.value)}
                        autoComplete="off"
                        placeholder="cli_…"
                        maxLength={68}
                        spellCheck={false}
                      />
                      <small id="feishu-app-id-help">
                        应用后台 → 凭证与基础信息。
                      </small>
                    </label>
                    {snapshot.binding?.secretConfigured && (
                      <label className="checkbox-label">
                        <input
                          type="checkbox"
                          checked={keepSecret}
                          onChange={(event) => {
                            setKeepSecret(event.target.checked);
                            setSecret("");
                          }}
                        />
                        <span>保留已保存的 App Secret</span>
                      </label>
                    )}
                    {!keepSecret && (
                      <label>
                        App Secret
                        <input
                          type="password"
                          aria-label="App Secret"
                          aria-describedby="feishu-app-secret-help"
                          value={secret}
                          onChange={(event) => setSecret(event.target.value)}
                          autoComplete="new-password"
                          maxLength={256}
                          spellCheck={false}
                        />
                        <small id="feishu-app-secret-help">
                          仅在保存时发送；已有密钥不会回传或在摘要中显示。
                        </small>
                      </label>
                    )}
                    <div className="confirmation-note">
                      <ShieldCheck size={18} />
                      <span>
                        国内飞书 · WebSocket
                        长连接。此步骤仅校验字段格式，凭据有效性需后续连接验证。
                      </span>
                    </div>
                  </>
                )}
                {step === 2 && (
                  <>
                    <label>私聊访问范围
                      <select aria-label="私聊访问范围" value={accessMode} onChange={(event) => {
                        const mode = event.target.value as "specified" | "all";
                        setAccessMode(mode);
                        setGroupPolicy(mode === "all" ? "open" : "allowlist");
                      }}>
                        <option value="specified">仅指定用户</option>
                        <option value="all">所有可访问机器人的用户</option>
                      </select>
                      <small>选择所有用户后，能访问机器人的用户都可能使用它。</small>
                    </label>
                    {accessMode === "specified" && <label>
                      允许使用的飞书用户 Open ID
                      <textarea value={usersText} onChange={(event) => setUsersText(event.target.value)} rows={5}
                        placeholder={"ou_…\nou_…"} maxLength={6500} spellCheck={false} />
                      <small>每行一个，也可用逗号分隔；最多 50 位用户。此 ID 对应当前应用，不使用昵称、手机号或邮箱。</small>
                    </label>}
                    <label>群聊访问策略
                      <select aria-label="群聊访问策略" value={groupPolicy} onChange={(event) => setGroupPolicy(event.target.value as FeishuBinding["groupPolicy"])}>
                        <option value="open">允许符合访问范围的用户 @机器人</option>
                        <option value="allowlist">仅名单用户 @机器人可用</option>
                        <option value="disabled">禁用群聊</option>
                      </select>
                      <small>群聊默认需要 @机器人，仍受私聊访问范围的用户授权约束；仅名单模式下没有名单时，群聊消息将被拒绝。</small>
                    </label>
                    <label className="checkbox-label">
                      <input
                        type="checkbox"
                        checked={enabled}
                        onChange={(event) => setEnabled(event.target.checked)}
                      />
                      <span>配置应用到 Hermes 后启用此渠道</span>
                    </label>
                    <div className="confirmation-note">
                      <Info size={18} />
                      <span>
                        当前保存访问范围、群聊策略和启用意向；实际授权须在原生渠道接入时验证。
                      </span>
                    </div>
                  </>
                )}
                {step === 3 && (
                  <>
                    <h3>核对即将保存的配置</h3>
                    <dl className="details feishu-review">
                      <dt>目标 Profile</dt>
                      <dd>{profile.displayName}</dd>
                      <dt>平台</dt>
                      <dd>国内飞书 · 企业自建应用</dd>
                      <dt>接入方式</dt>
                      <dd>WebSocket 长连接</dd>
                      <dt>App ID</dt>
                      <dd className="mono">{appId.trim()}</dd>
                      <dt>App Secret</dt>
                      <dd>
                        {keepSecret
                          ? "保留已有凭据"
                          : "保存新凭据（不显示内容）"}
                      </dd>
                      <dt>应用后启用</dt>
                      <dd>{enabled ? "是" : "否"}</dd>
                      <dt>允许用户</dt>
                      <dd>
                        {accessMode === "all" ? "所有可访问机器人的用户" : <ul className="feishu-user-list">
                          {users.map((user) => (
                            <li key={user} className="mono">
                              {user}
                            </li>
                          ))}
                        </ul>}
                      </dd>
                      <dt>群聊策略</dt>
                      <dd>{groupPolicyLabel(groupPolicy)}</dd>
                    </dl>
                    <div className="confirmation-note">
                      <Info size={18} />
                      <span>
                        确认后保存到平台。接下来点击“开始配置”，系统将应用配置、重启 Hermes 并检查飞书连接。
                      </span>
                    </div>
                  </>
                )}
              </fieldset>
              <div className="modal-footer feishu-footer">
                <Button
                  disabled={busy}
                  onClick={() => {
                    if (step) {
                      setStep(step - 1);
                      setError("");
                    } else close();
                  }}
                  icon={step ? ArrowLeft : undefined}
                >
                  {step ? "上一步" : "取消"}
                </Button>
                {snapshot.binding && step === 0 && (
                  <Button disabled={busy} onClick={() => setSaved(true)}>
                    查看已保存配置
                  </Button>
                )}
                <Button
                  primary
                  type="submit"
                  disabled={
                    busy ||
                    (step === 3 &&
                      !snapshot.capabilities.credentialStorageReady)
                  }
                  icon={busy ? LoaderCircle : undefined}
                >
                  {busy ? "正在保存…" : step === 3 ? "确认保存配置" : "下一步"}
                </Button>
              </div>
            </form>
          )}
        </>
      ) : (
        <Button onClick={() => void load()} icon={RefreshCw}>
          重新读取配置
        </Button>
      )}
      {error && (
        <div className="form-error" role="alert">
          {error}
        </div>
      )}
      {error && snapshot && (
        <Button disabled={busy} onClick={() => void load()} icon={RefreshCw}>
          重新读取已保存配置
        </Button>
      )}
    </dialog>
  );
}
