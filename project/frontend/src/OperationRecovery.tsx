import { Button } from "./components";
import { actionLabels, date, errorLabels, profileStatus } from "./api";
import type { Data, DialogState, Operation, Session } from "./types";

/** Recovery always submits a new, authorized operation against the original owner. */
export default function OperationRecovery({
  operation, data, session, ownerName, busy, open, close,
}: {
  operation: Operation;
  data: Data;
  session: Session;
  ownerName: string;
  busy: boolean;
  open: (dialog: DialogState) => void;
  close: () => void;
}) {
  const profile = data.profiles.find((p) => p.id === operation.profileId);
  const owner = data.users.find((user) => user.id === operation.ownerId);
  const disabled = !session.runtimeEnabled || busy || owner?.status === "disabled";
  const admin = session.user.role === "admin";
  const blocked = [
    "PROFILE_RECONCILIATION_REQUIRED", "CONFIGURATION_RECOVERY_REQUIRED",
    "HOST_CONFIGURATION_RECOVERY_REQUIRED",
  ].includes(operation.lastError || "");
  let retry: DialogState["kind"] | undefined;
  if (!blocked && profile) {
    if (operation.kind === "create_profile" && profile.kind === "child" &&
        ["reserved", "creating"].includes(profile.status) &&
        (admin || session.policy.permissions.createProfile)) retry = "create";
    if (profile.nativeName && !["reserved", "deleted", "failed_cleaned"].includes(profile.status)) {
      if (operation.kind === "start_profile" && operation.lastError === "PROFILE_CONFIGURATION_REQUIRED" &&
          (admin || session.policy.permissions.editProfile)) retry = "configure";
      else if (operation.kind === "start_profile" && operation.lastError !== "PROFILE_CONFIGURATION_REQUIRED" &&
          (admin || session.policy.permissions.startProfile)) retry = "start";
      if (operation.kind === "stop_profile") retry = "stop";
      if (operation.kind === "delete_profile" && profile.kind === "child" &&
          (admin || session.policy.permissions.deleteProfile)) retry = "delete";
      if (operation.kind === "configure_profile" &&
          ["running", "stopped"].includes(profile.status) &&
          data.runtimes.some((r) => r.ownerId === operation.ownerId &&
            r.capabilities.profileConfigurationVersion === 1) &&
          (admin || session.policy.permissions.editProfile)) retry = "configure";
    }
  }
  return (
    <section className="operation-recovery" aria-label="失败任务处理">
      <h3>失败任务处理</h3>
      <p>{ownerName} · {profile?.displayName || "用户运行环境"}</p>
      <p>{errorLabels[operation.lastError || ""] || operation.lastError || "任务未完成"}</p>
      <p>最后更新 {date(operation.updatedAt)}。历史失败记录会保留，恢复操作另建任务。</p>
      {profile && <p>当前 Profile：{profileStatus(profile)}</p>}
      <p>先核对实际状态；核对不会启动容器。重新操作将再次检查权限和当前状态。</p>
      {blocked && <p className="form-error">需由运维检查宿主记录或原生配置。平台不会自动清理记录、释放名额或覆盖配置。</p>}
      {operation.kind === "stop_runtime" && <p>账户停用的停止任务需由管理员核查容器；恢复环境可能启动服务，请勿用于重试停止。</p>}
      {busy && <p role="status">该用户已有任务处理中，请完成后刷新核对。</p>}
      {owner?.status === "disabled" && <p>所属账户已停用，请由管理员处理账户和运行环境。</p>}
      <div className="recovery-actions">
        <Button disabled={disabled} onClick={() => open({ kind: "reconcile", ownerId: operation.ownerId })}>核对任务所属环境</Button>
        {operation.kind !== "stop_runtime" && !blocked &&
          (admin || (session.policy.permissions.createProfile && session.policy.permissions.startProfile)) && (
          <Button disabled={disabled} onClick={() => open({ kind: "initialize", ownerId: operation.ownerId })}>恢复任务所属环境</Button>
        )}
        {retry && <Button disabled={disabled} onClick={() => open({ kind: retry, profile, ownerId: operation.ownerId })}>
          {retry === "configure" ? "重新读取并编辑配置" : `重新${actionLabels[operation.kind] || "提交操作"}`}
        </Button>}
        <Button onClick={close}>关闭</Button>
      </div>
    </section>
  );
}
