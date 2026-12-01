"use strict";

const app = document.querySelector("#app");
const dialog = document.querySelector("#dialog");
const notice = document.querySelector("#notice");
const permissions = {
  createProfile: "创建 Profile",
  editProfile: "编辑配置",
  startProfile: "启动 Profile",
  deleteProfile: "删除 Profile",
  invokeModel: "发起模型调用",
  bindChannels: "绑定聊天工具",
  shareMemory: "开启记忆共享",
};
const state = {
  session: null,
  tab: "profiles",
  profiles: [],
  runtimes: [],
  operations: [],
  users: [],
  groups: [],
  events: [],
  ownerFilter: "",
  loading: false,
};
let noticeTimer;
let loadVersion = 0;
let runtimeRefreshTimer;
const escape = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (char) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        char
      ],
  );
const date = (value) =>
  value && Number.isFinite(new Date(value).getTime())
    ? new Date(value).toLocaleString("zh-CN", { hour12: false })
    : "—";
const isAdmin = () => state.session?.user.role === "admin";
const groupName = (id) =>
  state.groups.find((group) => group.id === id)?.name || "—";
const userName = (id) =>
  state.users.find((user) => user.id === id)?.displayName ||
  (state.session?.user.id === id ? state.session.user.displayName : id);
const statusNames = {
  reserved: "名额已预留",
  creating: "正在创建",
  stopped: "已停止",
  running: "运行中",
  deleting: "正在删除",
  failed: "待处理",
  active: "已启用",
  disabled: "已停用",
};

function announce(message) {
  clearTimeout(noticeTimer);
  notice.textContent = message;
  notice.hidden = false;
  noticeTimer = setTimeout(() => {
    notice.hidden = true;
  }, 5000);
}

async function api(path, { method = "GET", body, key } = {}) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && state.session?.csrfToken)
    headers["X-CSRF-Token"] = state.session.csrfToken;
  if (key) headers["Idempotency-Key"] = key;
  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Error(
      "连接失败，请检查网络后重试。已提交的预留请求请在当前窗口重试，以避免重复申请。",
    );
  }
  let data;
  try {
    data = await response.json();
  } catch {
    data = {};
  }
  if (!response.ok) {
    if (response.status === 401 && state.session) {
      clearSession();
      renderLogin("登录已失效，请重新登录。");
    }
    const error = new Error(
      data.error?.message || `请求失败（${response.status}），请稍后重试。`,
    );
    error.status = response.status;
    error.code = data.error?.code;
    throw error;
  }
  return data;
}

function clearSession() {
  loadVersion += 1;
  state.session = null;
  clearTimeout(runtimeRefreshTimer);
  state.profiles = [];
  state.runtimes = [];
  state.operations = [];
  state.users = [];
  state.groups = [];
  state.events = [];
  state.tab = "profiles";
  state.ownerFilter = "";
  dialog.close();
  dialog.replaceChildren();
}

function renderLogin(message = "") {
  app.innerHTML = `<div class="login-page"><section class="login-intro"><div class="brand"><span class="brand-mark">H</span>HappyNewMah</div><h1>你的 Hermes 工作台<br>从这里开始。</h1><p>统一管理账户、用户组、默认助手和子 Profile；可用的运行能力以登录后的状态为准。</p></section><main class="login-form-wrap"><div class="login-card"><h2>登录平台</h2><p class="muted">使用管理员为你创建的账户登录。此页面连接真实平台数据。</p><form id="login-form" class="form-grid"><label>用户名<input name="username" autocomplete="username" required maxlength="64" autofocus /></label><label>密码<input name="password" type="password" autocomplete="current-password" required maxlength="256" /></label><div class="error" role="alert">${escape(message)}</div><button type="submit" class="primary">登录</button><p class="help muted">管理员可查看平台资源与相关内容。账户或密码不可用时，请联系平台管理员。</p></form></div></main></div>`;
  document
    .querySelector("#login-form")
    .addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      const submit = form.querySelector("[type=submit]");
      const values = new FormData(form);
      submit.disabled = true;
      submit.textContent = "正在登录…";
      form.querySelector(".error").textContent = "";
      try {
        state.session = await api("/api/login", {
          method: "POST",
          body: {
            username: values.get("username").trim(),
            password: values.get("password"),
          },
        });
        form.reset();
        clearTimeout(noticeTimer);
        notice.hidden = true;
        await loadView();
      } catch (error) {
        form.querySelector(".error").textContent = error.message;
        form.elements.password.value = "";
        form.elements.password.focus();
      } finally {
        submit.disabled = false;
        submit.textContent = "登录";
      }
    });
}

function shell(content) {
  if (!state.session) return;
  const user = state.session.user;
  const tabs = [
    ["profiles", "Profile 工作台"],
    ["account", "我的账户"],
  ];
  if (isAdmin())
    tabs.push(
      ["users", "用户管理"],
      ["groups", "用户组与权限"],
      ["audit", "操作审计"],
    );
  app.innerHTML = `<div class="shell"><aside class="sidebar"><div class="brand"><span class="brand-mark">H</span>HappyNewMah</div><div class="nav-caption">工作空间</div><nav class="navigation" aria-label="主导航">${tabs.map(([key, name]) => `<button type="button" data-tab="${key}" class="${state.tab === key ? "active" : ""}" ${state.tab === key ? 'aria-current="page"' : ""}>${name}</button>`).join("")}</nav><div class="sidebar-footer">${state.session.runtimeEnabled ? "运行管理 · P2" : "平台基础版 · P1"}<br><small>真实登录与权限管理<br>在线聊天与渠道尚未开放</small></div></aside><main class="workspace"><header class="topbar"><span class="eyebrow">HERMES WORKSPACE</span><div class="account"><span class="account-name">${escape(user.displayName)} · ${isAdmin() ? "管理员" : "普通用户"}</span><button type="button" class="small" id="logout">退出登录</button></div></header><div class="stage-note"><strong>${state.session.runtimeEnabled ? "当前阶段：离线运行管理" : "当前阶段：平台基础能力"}</strong><br>${state.session.runtimeEnabled ? "先初始化用户运行环境，再确认创建预留的子 Profile。容器保持离线；Gateway 进程运行不代表模型或渠道已连通。" : "运行管理未启用，Profile 申请仅预留名额。正式创建需单独确认。"}</div>${content}</main></div>`;
  app.querySelectorAll("[data-tab]").forEach((button) =>
    button.addEventListener("click", () => {
      state.tab = button.dataset.tab;
      loadView();
    }),
  );
  app.querySelector("#logout").addEventListener("click", async (event) => {
    event.currentTarget.disabled = true;
    try {
      await api("/api/logout", { method: "POST", body: {} });
      clearSession();
      renderLogin();
      announce("已退出登录");
    } catch (error) {
      announce(error.message);
      if (state.session) event.target.disabled = false;
    }
  });
}

async function loadView() {
  clearTimeout(runtimeRefreshTimer);
  const version = ++loadVersion;
  const tab = state.tab;
  shell('<div class="loading" role="status">正在读取平台数据…</div>');
  try {
    const session = await api("/api/session");
    if (version !== loadVersion) return;
    state.session = session;
    if (!isAdmin() && ["users", "groups", "audit"].includes(tab)) {
      state.tab = "profiles";
      return loadView();
    }
    const tasks = [];
    if (tab === "profiles") {
      tasks.push(api("/api/profiles").then(data => ({ profiles: data.profiles.map(p => ({ ...p, kind: p.kind || "child" })) })));
      // Static assets can update before a running P1 server is restarted.
      // Only use P2 APIs when the authenticated session advertises them.
      if (session.runtimeEnabled) tasks.push(
        api("/api/runtimes").then(data => ({ runtimes: data.runtimes })),
        api("/api/operations").then(data => ({ operations: data.operations })),
      );
      else { state.runtimes = []; state.operations = []; }
    }
    if (isAdmin() && ["users", "groups", "profiles"].includes(tab)) {
      tasks.push(
        api("/api/admin/users").then((data) => ({ users: data.users })),
      );
      tasks.push(
        api("/api/admin/groups").then((data) => ({ groups: data.groups })),
      );
    }
    if (tab === "audit")
      tasks.push(
        api("/api/admin/audit").then((data) => ({ events: data.events })),
      );
    const results = await Promise.all(tasks);
    if (version !== loadVersion || !state.session) return;
    results.forEach((result) => Object.assign(state, result));
    renderView();
    if (tab === "profiles" && state.operations.some(op => ["queued", "running", "retry"].includes(op.status))) {
      const refresh = () => {
        if (dialog.open) runtimeRefreshTimer = setTimeout(refresh, 2000);
        else loadView();
      };
      runtimeRefreshTimer = setTimeout(refresh, 2000);
    }
  } catch (error) {
    if (version !== loadVersion || !state.session) return;
    shell(
      `<div class="error data-error" role="alert">${escape(error.message)}</div><button type="button" id="retry">重新加载</button>`,
    );
    app.querySelector("#retry").addEventListener("click", loadView);
  }
}

function renderView() {
  const renders = {
    profiles: renderProfiles,
    account: renderAccount,
    users: renderUsers,
    groups: renderGroups,
    audit: renderAudit,
  };
  renders[state.tab]();
}

function profileStatusLabel(profile) {
  if (profile.nativeName && ["running", "stopped"].includes(profile.status) &&
      (profile.stateVerified === false || profile.lastError)) {
    return profile.lastError === "PROFILE_PROCESS_FAILED" ? "进程异常" : "状态待核对";
  }
  return statusNames[profile.status] || profile.status;
}

function renderProfiles() {
  const profiles = state.ownerFilter ? state.profiles.filter(p => p.ownerId === state.ownerFilter) : state.profiles;
  const canCreate = isAdmin() || state.session.policy?.permissions?.createProfile;
  const enabled = state.session.runtimeEnabled;
  const ownerId = state.ownerFilter || state.session.user.id;
  const runtime = state.runtimes.find(r => r.ownerId === ownerId);
  const operations = state.operations.filter(o => !state.ownerFilter || o.ownerId === state.ownerFilter);
  const busy = id => state.operations.some(o => o.ownerId === id && ["queued", "running", "retry"].includes(o.status));
  const controls = p => {
    if (!enabled || busy(p.ownerId)) return "";
    if (p.status === "reserved") return canCreate ? `<button type="button" class="small primary" data-runtime-action="create" data-profile="${escape(p.id)}">确认正式创建</button>` : "";
    if (!p.nativeName) return "";
    return `${p.status === "creating" ? `<button type="button" class="small" data-runtime-action="create" data-profile="${escape(p.id)}">重试创建</button>` : ""}
      ${["stopped", "running"].includes(p.status) ? `<button type="button" class="small" data-runtime-action="${p.status === "running" ? "stop" : "start"}" data-profile="${escape(p.id)}">${p.status === "running" ? "停止 Gateway" : "启动 Gateway"}</button>` : ""}
      ${p.kind === "child" ? `<button type="button" class="small danger" data-runtime-action="delete" data-profile="${escape(p.id)}">删除子 Profile</button>` : ""}`;
  };
  shell(`<section class="heading"><div><h1>Profile 工作台</h1><p class="muted">${isAdmin() ? "查看全平台归属，按所有者管理运行环境。" : "管理你的默认助手和子 Profile。"}</p></div><div class="inline-actions">${isAdmin() ? `<select id="owner-filter" class="profile-filter" aria-label="按所有者筛选"><option value="">全部所有者</option>${state.users.map(u => `<option value="${escape(u.id)}" ${state.ownerFilter === u.id ? "selected" : ""}>${escape(u.displayName)}</option>`).join("")}</select>` : ""}<button type="button" id="refresh">刷新</button><button type="button" class="primary" id="new-profile" ${canCreate ? "" : "disabled"}>＋ 预留子 Profile</button></div></section>
  <div class="summary"><div class="stat"><span>默认助手 / 子 Profile</span><strong>${profiles.filter(p => p.kind === "default").length} / ${profiles.filter(p => p.kind === "child").length}</strong><span>创建中、停止与未清理记录仍占子名额</span></div>${!isAdmin() ? `<div class="stat"><span>每人子 Profile 上限</span><strong>${escape(state.session.policy.profileLimit)}</strong><span>default 不占名额；标准组 default + 3</span></div>` : ""}</div>
  ${enabled ? `<article class="card runtime-card"><h2>${escape(userName(ownerId))}的运行环境</h2><p>${runtime ? `容器：${escape(({pending:"待初始化",ready:"运行中",stopped:"已停止",unknown:"待核对"})[runtime.state])} · ${runtime.stale ? "观测已过期" : "最近已核对"} · ${escape(date(runtime.observedAt))}` : "尚未初始化；此操作会创建该用户的专属容器和唯一 default。"}</p>${runtime?.lastError ? `<p class="error">运行待处理：${escape(runtime.lastError)}</p>` : ""}${runtime?.capabilities?.limits ? `<p class="help muted">宿主保护：总 Profile ${escape(runtime.capabilities.limits.max_profiles)}（含 default），子 Profile ${escape(runtime.capabilities.limits.max_named_profiles)}，运行或自启 ${escape(runtime.capabilities.limits.max_running)}。创建同时受组策略限制。</p>` : ""}<div class="actions group-actions"><button type="button" data-environment="initialize" ${busy(ownerId) || !canCreate ? "disabled" : ""}>${runtime ? "初始化 / 恢复容器" : "初始化运行环境"}</button>${runtime ? `<button type="button" data-environment="reconcile" ${busy(ownerId) ? "disabled" : ""}>核对真实状态</button>` : ""}</div></article>` : ""}
  ${profiles.length ? `<div class="cards">${profiles.map(p => `<article class="card"><div class="card-top"><h3>${escape(p.displayName)}</h3><span class="badge warning">${escape(profileStatusLabel(p))}</span></div><dl><dt>类型</dt><dd>${p.kind === "default" ? "默认 default（不占子名额）" : "子 Profile"}</dd>${isAdmin() ? `<dt>所有者</dt><dd>${escape(userName(p.ownerId))}</dd>` : ""}<dt>原生名称</dt><dd class="profile-id">${escape(p.nativeName || "尚未正式创建")}</dd><dt>最近观测</dt><dd>${escape(date(p.observedAt))}${p.observedAt && Date.now() - new Date(p.observedAt).getTime() > 60000 ? "（已过期）" : ""}</dd></dl><p class="footnote">${p.status === "reserved" ? "仅预留名额。确认正式创建后才会操作 Hermes。" : "显示最近一次核对的进程状态；模型与渠道连通尚未验证。"}${p.lastError ? ` 待处理：${escape(p.lastError)}` : ""}</p><div class="actions group-actions">${controls(p)}${p.status === "reserved" && (isAdmin() || state.session.policy?.permissions?.deleteProfile) ? `<button type="button" class="small danger" data-cancel-profile="${escape(p.id)}">取消预留</button>` : ""}</div></article>`).join("")}</div>` : '<div class="empty">还没有 Profile 记录。可以初始化 default 或预留子 Profile 名额。</div>'}
  ${operations.length ? `<section class="runtime-jobs"><h2>最近运行任务</h2><div class="table-wrap"><table><thead><tr><th>操作</th><th>所有者</th><th>状态 / 阶段</th><th>错误</th></tr></thead><tbody>${operations.slice(0, 20).map(o => `<tr><td>${escape(({init_runtime:"初始化环境",create_profile:"创建 Profile",start_profile:"启动 Gateway",stop_profile:"停止 Gateway",delete_profile:"删除子 Profile",reconcile_runtime:"状态核对",stop_runtime:"停用后停止容器"})[o.kind] || o.kind)}</td><td>${escape(userName(o.ownerId))}</td><td>${escape(({queued:"排队中",running:"执行中",retry:"等待核对重试",succeeded:"完成",failed:"失败"})[o.status] || o.status)} / ${escape(o.phase)}</td><td>${escape(o.lastError || "—")}</td></tr>`).join("")}</tbody></table></div></section>` : ""}<p class="refresh-note">删除子 Profile 经原生删除确认后释放名额，workspace 默认保留。配置编辑、聊天与渠道尚未开放。</p>`);
  app.querySelector("#new-profile").addEventListener("click", profileDialog);
  app.querySelector("#refresh").addEventListener("click", loadView);
  app.querySelector("#owner-filter")?.addEventListener("change", event => { state.ownerFilter = event.target.value; renderProfiles(); });
  app.querySelectorAll("[data-cancel-profile]").forEach(button => button.addEventListener("click", () => cancelProfileDialog(state.profiles.find(p => p.id === button.dataset.cancelProfile))));
  app.querySelectorAll("[data-runtime-action]").forEach(button => button.addEventListener("click", () => runtimeDialog(button.dataset.runtimeAction, state.profiles.find(p => p.id === button.dataset.profile))));
  app.querySelectorAll("[data-environment]").forEach(button => button.addEventListener("click", () => runtimeDialog(button.dataset.environment, null, ownerId)));
}

function runtimeDialog(action, profile, ownerId) {
  const titles = {initialize:"初始化 / 恢复运行环境",reconcile:"核对真实状态",create:"确认正式创建",start:"启动 Gateway",stop:"停止 Gateway",delete:"删除子 Profile"};
  const key = crypto.randomUUID();
  openForm({
    title: titles[action],
    description: action === "delete" ? `确认删除“${profile.displayName}”？先停止并删除原生 Profile；workspace 保留，删除确认后释放子名额。` : action === "create" ? `确认正式创建“${profile.displayName}”？这会在所有者容器中创建原生 Profile，使用已预留的名额。` : "任务将在后台执行，页面显示任务进度。当前容器为离线网络。",
    fields: "",
    submitLabel: "确认提交",
    submit: () => api(profile ? `/api/profiles/${encodeURIComponent(profile.id)}/${action}` : `/api/runtime/${action}`, {method:"POST", body:profile ? {} : {ownerId}, key}),
    success: "任务已提交，请查看进度",
  });
}

function renderAccount() {
  const user = state.session.user;
  shell(
    `<section class="heading"><div><h1>我的账户</h1><p class="muted">账户身份与权限由平台管理员维护。</p></div><button type="button" id="refresh">刷新</button></section><article class="card"><h2>${escape(user.displayName)}</h2><dl class="details"><dt>用户名</dt><dd>${escape(user.username)}</dd><dt>角色</dt><dd>${isAdmin() ? "管理员" : "普通用户"}</dd><dt>账户状态</dt><dd>${escape(statusNames[user.status] || user.status)}</dd></dl><p class="footnote">平台管理员可以查看 Profile、聊天记录与记忆。内容功能尚未接入；运行任务状态请查看工作台。</p></article>`,
  );
  app.querySelector("#refresh").addEventListener("click", loadView);
}

function renderUsers() {
  shell(
    `<section class="heading"><div><h1>用户管理</h1><p class="muted">每个账户归属一个用户组，停用后登录会话失效；已有运行环境会另行提交停止任务，结果请查看 Profile 工作台。</p></div><button type="button" class="primary" id="new-user">＋ 创建用户</button></section><div class="table-wrap"><table><thead><tr><th>账户</th><th>显示名称</th><th>角色</th><th>所属组</th><th>状态</th><th>操作</th></tr></thead><tbody>${state.users.map((user) => `<tr><td>${escape(user.username)}</td><td class="wrappable">${escape(user.displayName)}</td><td>${user.role === "admin" ? "管理员" : "普通用户"}</td><td>${escape(groupName(user.groupId))}</td><td><span class="badge ${user.status === "disabled" ? "disabled" : ""}">${escape(statusNames[user.status] || user.status)}</span></td><td><button type="button" class="small" data-edit-user="${escape(user.id)}">编辑账户</button></td></tr>`).join("")}</tbody></table></div>`,
  );
  app.querySelector("#new-user").addEventListener("click", () => userDialog());
  app
    .querySelectorAll("[data-edit-user]")
    .forEach((button) =>
      button.addEventListener("click", () =>
        userDialog(
          state.users.find((user) => user.id === button.dataset.editUser),
        ),
      ),
    );
}

function renderGroups() {
  shell(
    `<section class="heading"><div><h1>用户组与权限</h1><p class="muted">组策略对后续操作立即生效，换组不会清空历史记录。</p></div><button type="button" class="primary" id="new-group">＋ 创建用户组</button></section><div class="cards">${state.groups
      .map(
        (group) =>
          `<article class="card"><div class="card-top"><h3>${escape(group.name)}</h3>${group.isDefault ? '<span class="badge">默认组</span>' : ""}</div><dl><dt>子 Profile 上限</dt><dd>每人 ${escape(group.profileLimit)} 个子 Profile，另有 default</dd><dt>成员数</dt><dd>${escape(group.memberCount ?? "—")}</dd><dt>策略版本</dt><dd>${escape(group.policyVersion)}</dd></dl><div class="permission-tags group-permissions">${
            Object.entries(permissions)
              .filter(([key]) => group.permissions?.[key])
              .map(([, label]) => `<span>${label}</span>`)
              .join("") || "<span>未开放新增操作权限</span>"
          }</div><p class="footnote">运行、聊天及共享权限将由后续功能使用。上限 0 表示不能新增。</p><div class="actions group-actions"><button type="button" class="small" data-edit-group="${escape(group.id)}">编辑策略</button><button type="button" class="small danger" data-delete-group="${escape(group.id)}" ${group.isDefault || Number(group.memberCount) > 0 ? "disabled" : ""}>删除空组</button></div></article>`,
      )
      .join(
        "",
      )}</div><p class="refresh-note">默认组和有成员的组不能删除。降低持有上限不会删除现有 Profile。</p>`,
  );
  app
    .querySelector("#new-group")
    .addEventListener("click", () => groupDialog());
  app
    .querySelectorAll("[data-edit-group]")
    .forEach((button) =>
      button.addEventListener("click", () =>
        groupDialog(
          state.groups.find((group) => group.id === button.dataset.editGroup),
        ),
      ),
    );
  app
    .querySelectorAll("[data-delete-group]")
    .forEach((button) =>
      button.addEventListener("click", () =>
        deleteGroupDialog(
          state.groups.find((group) => group.id === button.dataset.deleteGroup),
        ),
      ),
    );
}

function renderAudit() {
  shell(
    `<section class="heading"><div><h1>操作审计</h1><p class="muted">查看账户、策略和 Profile 预留的操作记录。</p></div><button type="button" id="refresh">刷新</button></section>${state.events.length ? `<div class="table-wrap"><table><thead><tr><th>时间</th><th>操作</th><th>操作者</th><th>目标</th></tr></thead><tbody>${state.events.map((event) => `<tr><td>${escape(date(event.createdAt))}</td><td>${escape(event.action)}</td><td class="wrappable profile-id">${escape(event.actorId || "系统")}</td><td class="wrappable profile-id">${escape(event.targetId || "—")}</td></tr>`).join("")}</tbody></table></div>` : '<div class="empty">暂时没有操作审计记录。</div>'}`,
  );
  app.querySelector("#refresh").addEventListener("click", loadView);
}

function openForm({
  title,
  description = "",
  fields,
  submitLabel = "保存",
  submit,
  success,
}) {
  dialog.innerHTML = `<div class="dialog-inner"><div class="dialog-header"><h2 id="dialog-title">${escape(title)}</h2><button type="button" data-close aria-label="关闭对话框">×</button></div>${description ? `<p class="dialog-description">${escape(description)}</p>` : ""}<form class="form-grid">${fields}<div class="error" role="alert"></div><div class="dialog-footer"><button type="button" data-close>取消</button><button type="submit" class="primary">${escape(submitLabel)}</button></div></form></div>`;
  dialog
    .querySelectorAll("[data-close]")
    .forEach((button) =>
      button.addEventListener("click", () => dialog.close()),
    );
  dialog.showModal();
  dialog.querySelector("form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const controls = [...dialog.querySelectorAll("button, input, select")];
    const previousDisabled = controls.map((control) => control.disabled);
    controls.forEach((control) => {
      control.disabled = true;
    });
    form.querySelector(".error").textContent = "";
    const preventClose = (cancelEvent) => cancelEvent.preventDefault();
    dialog.addEventListener("cancel", preventClose);
    try {
      await submit(values);
      dialog.close();
      dialog.replaceChildren();
      announce(success || "已保存");
      if (state.session) await loadView();
    } catch (error) {
      form.querySelector(".error").textContent = error.message;
    } finally {
      dialog.removeEventListener("cancel", preventClose);
      controls.forEach((control, index) => {
        control.disabled = previousDisabled[index];
      });
    }
  });
}

function profileDialog() {
  const key = crypto.randomUUID();
  let submittedBody;
  openForm({
    title: "预留 Profile 名额",
    description:
      "此操作只预留一个子 Profile 名额。随后需单独确认正式创建；default 不占名额。",
    fields: `<label>显示名称<input name="displayName" required maxlength="80" placeholder="例如：日常助手" /></label>${
      isAdmin()
        ? `<label>所有者<select name="ownerId" required><option value="">请选择账户</option>${state.users
            .filter((user) => user.status === "active")
            .map(
              (user) =>
                `<option value="${escape(user.id)}">${escape(user.displayName)}（${escape(user.username)}）</option>`,
            )
            .join(
              "",
            )}</select></label><p class="help muted">代建同样受所有者的用户组权限与持有上限约束。</p>`
        : ""
    }`,
    submitLabel: "确认预留",
    submit: async (values) => {
      const body = { displayName: values.get("displayName").trim() };
      if (isAdmin()) body.ownerId = values.get("ownerId");
      if (
        submittedBody &&
        JSON.stringify(body) !== JSON.stringify(submittedBody)
      ) {
        throw new Error(
          "上次请求结果尚未确认，请保留原参数重试；如需修改，请关闭窗口并刷新列表确认结果。",
        );
      }
      submittedBody = body;
      try {
        await api("/api/profiles", { method: "POST", body, key });
      } catch (error) {
        if (error.status && error.status < 500 && error.status !== 409)
          submittedBody = undefined;
        throw error;
      }
    },
    success: "子 Profile 名额已预留，可在工作台确认正式创建",
  });
}

function cancelProfileDialog(profile) {
  openForm({
    title: "取消 Profile 预留",
    description: `确认取消“${profile.displayName}”的名额预留？该记录尚未创建 Hermes 运行数据，取消后将释放名额并保留操作审计。`,
    fields: "",
    submitLabel: "确认取消预留",
    submit: () =>
      api(`/api/profiles/${encodeURIComponent(profile.id)}/reservation`, {
        method: "DELETE",
      }),
    success: "预留已取消，名额已释放",
  });
}

function userDialog(user) {
  openForm({
    title: user ? "编辑账户" : "创建用户",
    description: user
      ? "修改角色、所属组或状态后，后续操作按最新权限校验。修改密码会使现有登录会话失效。"
      : "创建后请通过安全方式将登录信息交给用户。",
    fields: `${!user ? '<label>用户名<input name="username" required minlength="3" maxlength="64" autocomplete="off" /></label>' : ""}<label>显示名称<input name="displayName" required maxlength="80" value="${escape(user?.displayName || "")}" /></label><label>${user ? "设置新密码（留空则不修改）" : "初始密码"}<input name="password" type="password" autocomplete="new-password" minlength="12" maxlength="256" ${user ? "" : "required"} /></label><p class="help muted">密码至少 12 个字符。</p><label>角色<select name="role"><option value="user" ${user?.role !== "admin" ? "selected" : ""}>普通用户</option><option value="admin" ${user?.role === "admin" ? "selected" : ""}>管理员</option></select></label><label>所属用户组<select name="groupId" required>${state.groups.map((group) => `<option value="${escape(group.id)}" ${(user ? user.groupId === group.id : group.isDefault) ? "selected" : ""}>${escape(group.name)}</option>`).join("")}</select></label>${user ? `<label>账户状态<select name="status"><option value="active" ${user.status === "active" ? "selected" : ""}>已启用</option><option value="disabled" ${user.status === "disabled" ? "selected" : ""}>已停用</option></select></label>` : ""}`,
    submit: async (values) => {
      const body = {
        displayName: values.get("displayName").trim(),
        role: values.get("role"),
        groupId: values.get("groupId"),
      };
      if (values.get("password")) body.password = values.get("password");
      if (user) body.status = values.get("status");
      else body.username = values.get("username").trim();
      await api(
        user
          ? `/api/admin/users/${encodeURIComponent(user.id)}`
          : "/api/admin/users",
        { method: user ? "PATCH" : "POST", body },
      );
    },
    success: user ? "账户已更新" : "用户已创建",
  });
}

function groupDialog(group) {
  openForm({
    title: group ? "编辑用户组策略" : "创建用户组",
    description:
      "每人的子 Profile 上限独立计算，default 不占名额。降低上限会保留现有实例，并禁止超限用户继续新增。",
    fields: `<label>组名称<input name="name" required maxlength="80" value="${escape(group?.name || "")}" /></label><label>每人子 Profile 上限（不含 default）<input name="profileLimit" type="number" required min="0" max="10000" step="1" value="${escape(group?.profileLimit ?? 3)}" /></label><p class="help muted">0 表示不能新增子 Profile，default 不计入。</p><fieldset><legend>功能权限</legend>${Object.entries(
      permissions,
    )
      .map(
        ([key, label]) =>
          `<label class="check"><input name="${key}" type="checkbox" ${group ? (group.permissions?.[key] ? "checked" : "") : "checked"} />${label}</label>`,
      )
      .join(
        "",
      )}</fieldset><p class="help muted">这些策略不授予跨用户访问权。聊天、绑定和记忆能力仍待后续接入。</p>`,
    submit: async (values) => {
      const body = {
        name: values.get("name").trim(),
        profileLimit: Number(values.get("profileLimit")),
        permissions: Object.fromEntries(
          Object.keys(permissions).map((key) => [key, values.has(key)]),
        ),
      };
      await api(
        group
          ? `/api/admin/groups/${encodeURIComponent(group.id)}`
          : "/api/admin/groups",
        { method: group ? "PATCH" : "POST", body },
      );
    },
    success: group ? "用户组策略已更新" : "用户组已创建",
  });
}

function deleteGroupDialog(group) {
  openForm({
    title: "删除空用户组",
    description: `确认删除“${group.name}”？平台会重新确认该组不是默认组且没有成员。`,
    fields: "",
    submitLabel: "确认删除",
    submit: () =>
      api(`/api/admin/groups/${encodeURIComponent(group.id)}`, {
        method: "DELETE",
      }),
    success: "用户组已删除",
  });
}

(async () => {
  try {
    state.session = await api("/api/session");
    await loadView();
  } catch (error) {
    renderLogin(error.status === 401 ? "" : error.message);
  }
})();
