import type { Session } from "./types";
export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
    public code: string,
  ) {
    super(message);
  }
}
export function isConnectionError(error: unknown): boolean {
  return error instanceof ApiError && (error.code === "NETWORK_ERROR" || error.code === "PLATFORM_UNAVAILABLE");
}
function connectionLost() {
  window.dispatchEvent(new Event("platform-connection-lost"));
}
export async function api<T>(
  path: string,
  session: Session | null,
  options: {
    method?: string;
    body?: unknown;
    key?: string;
    signal?: AbortSignal;
  } = {},
): Promise<T> {
  const { method = "GET", body, key, signal } = options;
  const headers: Record<string, string> = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (session && method !== "GET") headers["X-CSRF-Token"] = session.csrfToken;
  if (key) headers["Idempotency-Key"] = key;
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
  } catch (error) {
    if ((error as Error).name === "AbortError") throw error;
    connectionLost();
    throw new ApiError(
      "连接暂时中断，请检查网络后重试。已提交任务可在任务中心核对。",
      0,
      "NETWORK_ERROR",
    );
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const unavailable = [502, 503, 504].includes(response.status) && !data.error?.message;
    if (unavailable) connectionLost();
    throw new ApiError(
      data.error?.message || "服务暂时不可用，请稍后重试。",
      response.status,
      unavailable ? "PLATFORM_UNAVAILABLE" : data.error?.code || "UNKNOWN",
    );
  }
  return data as T;
}
export const codexPermissionLabels = {
  editProfile: "配置 Codex 模型",
  startProfile: "运行 Codex",
  invokeModel: "调用模型",
};
export const permissionLabels = {
  createProfile: "创建 Profile",
  editProfile: "编辑配置",
  startProfile: "启动 Profile",
  deleteProfile: "删除 Profile",
  invokeModel: "调用模型",
  bindChannels: "绑定渠道",
  shareMemory: "共享记忆",
};
export const statusLabel: Record<string, string> = {
  reserved: "名额已预留",
  creating: "创建中",
  running: "运行中",
  stopped: "已停止",
  deleting: "删除中",
  cleanup_failed: "等待清理",
  queued: "等待执行",
  retry: "等待核对",
  succeeded: "已完成",
  failed: "执行失败",
  cancelled: "已取消",
  active: "已启用",
  disabled: "已停用",
  ready: "运行中",
  pending: "待初始化",
  unknown: "待核对",
};
export const actionLabels: Record<string, string> = {
  codex_configure: "应用 Codex API 厂商",
  codex_initialize: "初始化 Codex 环境",
  codex_restart: "重启 Codex",
  codex_upgrade: "升级 Codex CLI",
  init_runtime: "初始化运行环境",
  create_profile: "创建 Profile",
  configure_profile: "保存 Profile 配置",
  apply_feishu: "接入飞书",
  start_profile: "启动 Gateway",
  stop_profile: "停止 Gateway",
  delete_profile: "删除子 Profile",
  reconcile_runtime: "核对运行状态",
  stop_runtime: "停止用户容器",
};
export const phaseLabels: Record<string, string> = {
  installing_codex: "在线下载、校验并安装 Codex",
  codex_configure: "保存并加载 Codex 厂商",
  codex_initialize: "核对 Codex 服务",
  codex_restart: "重启 Codex 服务",
  codex_upgrade: "下载并升级 Codex",
  queued: "等待执行",
  capabilities: "核对宿主能力",
  ensuring_container: "准备用户容器",
  reconciling: "核对原生状态",
  creating_profile: "创建原生实例",
  configuring_profile: "保存配置",
  verifying_configuration: "读回配置",
  stopping_hermes: "停止 Hermes",
  applying_feishu: "应用飞书配置",
  restarting_hermes: "重启 Hermes",
  connecting_feishu: "连接飞书",
  starting_profile: "启动 Gateway",
  stopping_profile: "停止 Gateway",
  deleting_profile: "清理原生实例",
  verifying: "核验执行结果",
  stopping_container: "停止容器",
  completed: "处理完成",
};
export const errorLabels: Record<string, string> = {
  CODEX_VERSION_NOT_PINNED: "旧任务没有固定版本，请核对运行状态后重新提交",
  CODEX_VERSION_NOT_APPROVED: "该 Codex 版本尚未通过开发者验证并发布",
  CHAT_CONCURRENCY_LIMIT: "已达到同时工作的会话上限，请等待一个任务结束后再发送",
  CODEX_CHAT_MIGRATION_REQUIRED: "会话尚需迁移，请在 Codex 运行环境中完成初始化后重试",
  HOST_CODEX_VERSION_NOT_APPROVED: "宿主拒绝安装尚未发布的 Codex 版本",
  CODEX_RELEASES_UNAVAILABLE: "暂时无法读取已发布版本，请联系管理员核对发布材料",
  CODEX_NOT_INSTALLED: "尚未安装 Codex，请点击初始化在线安装",
  HOST_CODEX_MODEL_CONFLICT: "Codex 配置已变更，请核对状态后重新保存",
  CODEX_MODEL_NOT_CONFIRMED: "Codex 模型配置未确认，请核对实际状态",
  HOST_CODEX_DOWNLOAD_FAILED: "官方版本下载或完整性校验失败，原版本保留",
  HOST_CODEX_OPERATION_FAILED: "Codex 操作未确认完成，请核对实际状态",
  HOST_CODEX_UNSUPPORTED: "运行镜像尚未启用 Codex",
  CODEX_NOT_RUNNING: "Codex 服务未成功启动，请检查用户和公共配置",
  RUNTIME_NOT_INITIALIZED: "请先初始化 Codex 运行环境",
  CODEX_PROCESS_EXITED: "Codex 进程已退出，请检查配置后重启",
  CODEX_START_FAILED: "Codex 启动失败，请检查用户和公共配置",
  PROFILE_CONFIGURATION_REQUIRED: "请先编辑并保存 Profile 配置，再启动 Gateway",
  CONFIGURATION_UNSUPPORTED: "宿主尚未安装配置扩展，请联系管理员完成部署",
  CONFIGURATION_REQUIRES_STOPPED: "请先停止 Gateway 再保存配置",
  CONFIGURATION_RECOVERY_REQUIRED:
    "配置文件与配置状态不一致，需要管理员恢复处理",
  CONFIGURATION_FORMAT_UNSUPPORTED:
    "现有配置格式暂不支持网页编辑，请联系管理员转换后重试",
  CONFIGURATION_NOT_CONFIRMED: "配置读回与保存结果不一致，请重新读取后核对",
  HOST_CONFIGURATION_CONFLICT: "配置已被其他操作修改，请重新读取后提交",
  HOST_CONFIGURATION_REQUIRES_STOPPED: "Gateway 已在运行，请先停止再保存配置",
  HOST_CONFIGURATION_RECOVERY_REQUIRED: "原生配置需要恢复处理，现有文件已保留",
  HOST_CONFIGURATION_FORMAT_UNSUPPORTED: "现有配置格式暂不支持网页编辑",
  HOST_CONFIGURATION_BOOTSTRAP_REQUIRED: "首次配置需要已部署的受控模型代理",
  HOST_CONFIGURATION_NOT_CONFIRMED:
    "原生配置尚未确认，请重新读取配置并核对任务结果",
  HOST_CONFIGURATION_IDEMPOTENCY_CONFLICT:
    "配置任务参数不一致，请核对历史任务后重新提交",
  INVALID_CONFIGURATION_RESPONSE:
    "配置响应无法核验，请联系管理员检查宿主扩展版本",
  HOST_CONFIGURATION_UNAVAILABLE:
    "暂时无法读取原生配置，请核对宿主扩展与配置文件",
  PROFILE_RECONCILIATION_REQUIRED: "宿主记录与原生实例不一致，需要恢复处理",
  RUNTIME_RECOVERY_REQUIRED: "运行容器需要恢复核对",
  GATEWAY_START_FAILED:
    "Gateway 启动失败且已确认未运行，请核对配置或联系管理员查看宿主诊断",
  HOST_DOCKER_FAILED:
    "宿主执行失败，正在核对实际状态；此错误不一定表示 Docker 服务故障",
  HOST_RUNTIME_REJECTED: "运行端拒绝操作，请检查 Profile 是否已配置",
  PROFILE_NOT_OBSERVED: "未确认原生 Profile 状态",
  PROFILE_PROCESS_FAILED: "Gateway 进程异常",
  PROFILE_STATE_NOT_CONFIRMED: "进程状态尚未确认",
  CONTROLLER_TIMEOUT: "宿主响应超时，等待重新核对",
  HOST_RUNNING_PROFILE_LIMIT: "已达到宿主运行数量限制",
  MODEL_SELECTION_REQUIRED: "请选择大模型配置",
  MODEL_QUEUE_DISABLED: "个人模型队列已关闭，请开启队列或指定大模型",
  MODEL_SELECTION_UNAVAILABLE: "指定模型已失效或厂商已禁用，请重新选择",
  INVALID_MODEL_SELECTION: "请选择自动调用或指定一个大模型配置",
  PERMISSION_DENIED: "当前用户组不允许此操作",
  AUTHORIZATION_REVOKED: "账户授权已变更，请重新提交",
  RUNTIME_STOPPED: "用户容器已停止，请先恢复运行环境",
};
export function date(value: string | null) {
  return value
    ? new Date(value).toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      })
    : "尚未观测";
}
export function profileStatus(p: {
  nativeName: string | null;
  status: string;
  stateVerified: boolean;
  lastError: string | null;
}) {
  return p.nativeName &&
    ["running", "stopped"].includes(p.status) &&
    !p.stateVerified
    ? p.lastError === "PROFILE_PROCESS_FAILED"
      ? "进程异常"
      : "状态待核对"
    : statusLabel[p.status] || p.status;
}

export function requestKey() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join(
    "",
  );
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
