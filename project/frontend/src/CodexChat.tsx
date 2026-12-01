import { useResourceRefresh } from "./resourceEvents";
import { useCallback, useEffect, useRef, useState } from "react";
import { api, isConnectionError } from "./api";
import OnlineChat from "./OnlineChat";
import { Info, Server } from "lucide-react";
import { Empty } from "./components";
import type { Session, User } from "./types";

type State = {
  historyStore?: "platform";
  running: boolean;
  initialized: boolean;
  modelOptions?: {
    available: boolean;
    choices: { providerId: string; providerName: string; model: string }[];
    selection: { providerId: string; model: string } | null;
  };
};
export default function CodexChat({
  session,
  users,
  onAuthError,
  onOpenRuntime,
  onOpenModels,
}: {
  session: Session;
  users: User[];
  onAuthError: (error: unknown) => void;
  onOpenRuntime: () => void;
  onOpenModels: () => void;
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
  const [chatError, setChatError] = useState("");
  const [sessionError, setSessionError] = useState("");
  const retryChat = useRef<(() => void) | null>(null);
  const generation = useRef(0);
  const load = useCallback(async () => {
    const version = ++generation.current;
    try {
      const value = await api<{ codex: State }>(
        `/api/codex/${owner}/status?view=chat`,
        session,
      );
      if (version === generation.current) {
        setState(value.codex);
        setError("");
      }
    } catch (e) {
      if (version === generation.current) {
        if (isConnectionError(e)) return;
        setError((e as Error).message);
        onAuthError(e);
      }
    }
  }, [owner, session.csrfToken, session.user.role, session.policy, onAuthError]);
  useResourceRefresh(["runtime"], load, owner);
  useEffect(() => {
    setState(null);
    setError("");
    setChatError("");
    setSessionError("");
    void load();
    return () => {
      generation.current++;
    };
  }, [load]);
  const readOnly = owner !== session.user.id;
  const name = readOnly
    ? `${users.find((u) => u.id === owner)?.displayName || "用户"}的 Codex`
    : "我的 Codex";
  const missingModels = state && !state.modelOptions?.choices?.length;
  const missingSelection =
    state && !missingModels && !state.modelOptions?.available;
  const statusMessages = [error, chatError, sessionError, state && !state.running ? "运行环境未就绪，仍可阅读已同步的历史。" : ""].filter(Boolean) as string[];
  const status = statusMessages.length ? "异常" : state?.historyStore ? "历史可读" : state ? "正常" : "检查中";
  return (
    <div className="codex-chat">
      <div className="codex-chat-toolbar panel">
        <div>
          <div className="codex-chat-heading">
            <strong>工作空间</strong>
            <span className={`codex-chat-status ${status === "异常" ? "is-error" : status === "正常" ? "is-ready" : ""}`} role="status" aria-label={`Codex 状态：${status}`}>
              <span className="codex-status-dot" aria-hidden="true" />
            </span>
            <span className="codex-status-info">
              <button type="button" aria-label={sessionError || chatError || error ? "查看工作空间状态，点击刷新" : "查看 Codex 状态"} aria-describedby="codex-status-detail" onClick={() => { if (error) void load(); if (sessionError || chatError) retryChat.current?.(); }}><Info size={16} /></button>
              <span id="codex-status-detail" role="tooltip">
                <span>Codex 状态：{status}</span>
                {[...new Set(statusMessages)].map((message) => <span key={message}>{message}</span>)}
                {(error || chatError || sessionError) && <span>点击图标刷新状态和会话</span>}
              </span>
            </span>
          </div>
          {readOnly && <p>管理员只读查看</p>}
        </div>
        {session.user.role === "admin" && (
          <label>
            所属用户
            <select
              aria-label="Codex 聊天所属用户"
              value={owner}
              onChange={(e) => setOwner(e.target.value)}
            >
              {users.map((u) => (
                <option key={u.id} value={u.id}>
                  {u.displayName}
                </option>
              ))}
            </select>
          </label>
        )}
        <button className="button" onClick={onOpenRuntime}>
          管理运行环境
        </button>
      </div>
      {!error && !state && (
        <div className="codex-chat-loading" role="status">
          <span className="codex-chat-loading-spinner" aria-hidden="true" />
          <span>正在打开聊天工作区…</span>
        </div>
      )}
      {(missingModels || missingSelection) && (
        <div role="alert" className="chat-service-error">
          <span>
            {readOnly
              ? "该用户尚未配置可用的 Codex 模型，已有会话仍可查看。"
              : missingModels
                ? "还没有可用的大模型。请先添加或启用厂商模型，再为 Codex 选择并应用厂商；已有会话仍可查看。"
                : "尚未为 Codex 应用可用厂商。请到运行环境选择并保存厂商；已有会话仍可查看。"}
          </span>
          {!readOnly && missingModels && (
            <button className="button primary" onClick={onOpenModels}>
              前往大模型管理
            </button>
          )}
          {!readOnly && missingSelection && (
            <button className="button primary" onClick={onOpenRuntime}>
              前往选择 Codex 厂商
            </button>
          )}
        </div>
      )}
      {state && !state.running && !state.historyStore && (
        <div className="panel codex-chat-empty">
          <Empty
            title="Codex 运行环境尚未启动"
            description="请先在 Codex 运行环境初始化或启动服务，然后返回聊天。"
            icon={Server}
          >
            <button className="button primary" onClick={onOpenRuntime}>
              打开运行环境
            </button>
          </Empty>
        </div>
      )}
      {state && (state.running || state.historyStore) && (
        <>
          {readOnly && (
            <p className="codex-note">
              正在只读查看其他用户的会话；访问会记录审计。
            </p>
          )}
          <OnlineChat
            key={owner}
            profiles={[
              {
                id: owner,
                displayName: name,
                avatarIcon: "bot",
                status: "running",
              },
            ]}
            session={session}
            onAuthError={onAuthError}
            onServiceError={setChatError}
            onSessionError={setSessionError}
            retryRef={retryChat}
            platformHistory={state.historyStore === "platform"}
            runtimeOffline={!state.running}
            readOnly={readOnly || !state.running}
            modelName={state.modelOptions?.selection?.model}
            modelScope={state.modelOptions?.selection?.providerId}
            modelChoices={state.modelOptions?.choices.filter(
              (choice) => choice.providerId === state.modelOptions?.selection?.providerId,
            ).map((choice) => choice.model)}
            canSend={
              !error &&
              !!state.modelOptions?.available &&
              session.policy.permissions.invokeModel &&
              session.policy.permissions.startProfile
            }
          />
        </>
      )}
    </div>
  );
}
