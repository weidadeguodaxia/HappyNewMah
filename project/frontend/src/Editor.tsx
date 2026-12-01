import { useEffect, useRef, useState, type FormEvent } from "react";
import { X } from "lucide-react";
import { api, ApiError, requestKey, codexPermissionLabels } from "./api";
import type { Session, Data, DialogState, Permissions } from "./types";
import { Button } from "./components";
export default function Editor({
  dialog,
  session,
  data,
  close,
  done,
  onAuthError,
}: {
  dialog: DialogState;
  session: Session;
  data: Data;
  close: () => void;
  done: (message: string) => Promise<void>;
  onAuthError: (e: unknown) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null),
    key = useRef(requestKey()),
    submitted = useRef<string | null>(null);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const { kind, user: u, group: g } = dialog;
  useEffect(() => {
    const d = ref.current;
    d?.showModal();
    return () => d?.close();
  }, []);
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    setError("");
    setBusy(true);
    try {
      let path = "",
        method = "POST",
        body: Record<string, unknown> = {},
        message = "已保存";
      if (kind === "user") {
        path = u ? `/api/admin/users/${u.id}` : "/api/admin/users";
        method = u ? "PATCH" : "POST";
        body = {
          displayName: String(f.get("displayName")).trim(),
          role: f.get("role"),
          groupId: f.get("groupId"),
        };
        if (u) body.status = f.get("status");
        else body.username = String(f.get("username")).trim();
        if (f.get("password")) body.password = f.get("password");
      } else if (kind === "group") {
        path = g ? `/api/admin/groups/${g.id}` : "/api/admin/groups";
        method = g ? "PATCH" : "POST";
        body = {
          name: String(f.get("name")).trim(),
          profileLimit: g?.profileLimit ?? 0,
          openSessionLimit: Number(f.get("openSessionLimit")),
          permissions: {
            createProfile: false,
            deleteProfile: false,
            bindChannels: false,
            shareMemory: false,
            ...Object.fromEntries(
              Object.keys(codexPermissionLabels).map((k) => [k, f.has(k)]),
            ),
          },
        };
      } else if (kind === "deleteGroup" && g) {
        path = `/api/admin/groups/${g.id}`;
        method = "DELETE";
      } else throw new Error("不支持的操作");
      const stable = JSON.stringify({ path, method, body });
      if (submitted.current && submitted.current !== stable)
        throw new Error(
          "上次请求结果尚未确认，请使用原参数重试或关闭后刷新核对。",
        );
      submitted.current = stable;
      await api(path, session, { method, body, key: key.current });
      await done(message);
    } catch (e) {
      setError((e as Error).message);
      if (e instanceof ApiError && e.status === 401) onAuthError(e);
    } finally {
      setBusy(false);
    }
  }
  return (
    <dialog ref={ref} className="modal" onCancel={close}>
      <div className="modal-header">
        <h2>
          {kind === "user"
            ? u
              ? "编辑用户"
              : "添加用户"
            : kind === "group"
              ? "用户组策略"
              : "删除空用户组"}
        </h2>
        <button className="icon-button" onClick={close} aria-label="关闭">
          <X size={18} />
        </button>
      </div>
      <form onSubmit={submit}>
        <fieldset disabled={busy}>
          {kind === "user" && (
            <>
              {!u && (
                <label>
                  用户名
                  <input
                    name="username"
                    required
                    minLength={3}
                    maxLength={64}
                    pattern="[a-z0-9][a-z0-9_.-]{2,63}"
                    placeholder="小写字母、数字、点或短横线"
                    autoComplete="off"
                  />
                </label>
              )}
              <label>
                显示名称
                <input
                  name="displayName"
                  defaultValue={u?.displayName}
                  required
                  maxLength={80}
                />
              </label>
              <label>
                {u ? "重置密码（留空保留原密码）" : "初始密码"}
                <input
                  name="password"
                  type="password"
                  required={!u}
                  minLength={12}
                  maxLength={256}
                  autoComplete="new-password"
                  placeholder="至少 12 个字符"
                />
              </label>
              <div className="form-row">
                <label>
                  角色
                  <select name="role" defaultValue={u?.role || "user"}>
                    <option value="user">普通用户</option>
                    <option value="admin">管理员</option>
                  </select>
                </label>
                <label>
                  所属组
                  <select
                    name="groupId"
                    defaultValue={
                      u?.groupId || data.groups.find((g) => g.isDefault)?.id
                    }
                  >
                    {data.groups.map((g) => (
                      <option key={g.id} value={g.id}>
                        {g.name}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              {u && (
                <label>
                  账户状态
                  <select name="status" defaultValue={u.status}>
                    <option value="active">已启用</option>
                    <option value="disabled">已停用</option>
                  </select>
                </label>
              )}
            </>
          )}
          {kind === "group" && (
            <>
              <label>
                组名称
                <input
                  name="name"
                  defaultValue={g?.name}
                  required
                  maxLength={80}
                />
              </label>
              <label>
                同时工作的会话上限
                <select name="openSessionLimit" defaultValue={g?.openSessionLimit ?? 3}>
                  {[1, 2, 3, 4, 5].map((limit) => (
                    <option key={limit} value={limit}>{limit} 个</option>
                  ))}
                </select>
                <small>只计算正在执行任务的会话；管理员账户固定最多 5 个。</small>
              </label>
              <div className="checkbox-grid">
                {Object.entries(codexPermissionLabels).map(([key, label]) => (
                  <label key={key} className="checkbox-label">
                    <input
                      type="checkbox"
                      name={key}
                      defaultChecked={
                        g ? g.permissions[key as keyof Permissions] : true
                      }
                    />
                    <span>{label}</span>
                  </label>
                ))}
              </div>
            </>
          )}
          {kind === "deleteGroup" && (
            <p>确认删除用户组「{g?.name}」？默认组和有成员的组不可删除。</p>
          )}
        </fieldset>
        {error && (
          <div className="form-error" role="alert">
            {error}
          </div>
        )}
        <div className="modal-footer">
          <Button disabled={busy} onClick={close}>
            取消
          </Button>
          <Button primary type="submit" disabled={busy}>
            {busy ? "正在提交…" : "确认保存"}
          </Button>
        </div>
      </form>
    </dialog>
  );
}
