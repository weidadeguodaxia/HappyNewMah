/* Demo-only account policies and metering. No real billing or authorization. */
"use strict";

const permissionCatalog = [
  ["profileCreate", "创建 Profile", "在组内持有上限内新增"],
  ["profileEdit", "修改配置", "名称、模型与简介"],
  ["profileRun", "启动 Profile", "停止操作始终保留"],
  ["profileDelete", "删除 Profile", "删除自己名下的空间"],
  ["chat", "发起模型调用", "网页、渠道及定时任务"],
  ["channels", "绑定聊天工具", "配置外部聊天入口"],
  ["memoryShare", "开启记忆共享", "仍需要用户明确同意"],
];
const demoRates = Object.freeze({
  input: 2,
  output: 8,
  cacheRead: 0.2,
  cacheWrite: 2.5,
});
let usageOwner = "lin";
let usageWindow = "7d";
let userFilter = "all";

function initializeGovernance(data) {
  if (!data.groups) {
    const permissions = Object.fromEntries(
      permissionCatalog.map(([key]) => [key, true]),
    );
    const quotas = {
      enabled: false,
      tokens5h: 100000,
      tokens7d: 1000000,
      cost5h: 1,
      cost7d: 8,
    };
    data.groups = {
      standard: {
        name: "标准用户",
        description: "日常使用，从三个专属空间开始",
        maxProfiles: 3,
        permissions: { ...permissions },
        quotas: { ...quotas },
      },
      advanced: {
        name: "进阶用户",
        description: "更多空间，支持更密集的协作",
        maxProfiles: 8,
        permissions: { ...permissions },
        quotas: {
          ...quotas,
          tokens5h: 500000,
          tokens7d: 3000000,
          cost5h: 5,
          cost7d: 30,
        },
      },
      trial: {
        name: "体验用户",
        description: "一个空间，体验基础对话能力",
        maxProfiles: 1,
        permissions: { ...permissions, channels: false, memoryShare: false },
        quotas: {
          ...quotas,
          enabled: true,
          tokens5h: 20000,
          tokens7d: 100000,
          cost5h: 0.1,
          cost7d: 0.5,
        },
      },
    };
  }
  for (const [id, user] of Object.entries(data.users)) {
    user.groupId ??= id === "chen" ? "advanced" : "standard";
    user.active ??= true;
    user.email ??= `${id}@example.test`;
  }
  if (!Array.isArray(data.usage)) {
    const now = Date.now();
    data.usage = [
      ["lin", "daily", 0.3, 12500, 3200, 18000, 1500, "网页"],
      ["lin", "coding", 2, 18000, 4800, 12000, 2000, "钉钉"],
      ["lin", "daily", 18, 9000, 2100, 14000, 1000, "飞书"],
      ["lin", "coding", 53, 32000, 7200, 45000, 4000, "网页"],
      ["chen", "research", 1, 41000, 9000, 60000, 3000, "QQ"],
      ["chen", "writing", 30, 18000, 7000, 22000, 2000, "网页"],
    ].map(
      (
        [owner, profileId, hours, input, output, cacheRead, cacheWrite, source],
        index,
      ) =>
        makeUsageRecord(
          owner,
          profileId,
          { input, output, cacheRead, cacheWrite },
          {
            id: `sample-${index}`,
            at: new Date(now - hours * 3600000).toISOString(),
            source,
            groupId: data.users[owner].groupId,
            profileName:
              data.profiles.find((p) => p.id === profileId)?.name || profileId,
          },
        ),
    );
  }
  data.governanceVersion = 1;
}

function profileLimit(owner = currentUser) {
  return state.groups[state.users[owner]?.groupId]?.maxProfiles ?? 0;
}
function policyFor(owner = currentUser) {
  return state.groups[state.users[owner]?.groupId];
}
function allowed(permission, owner = currentUser) {
  return (
    state.users[owner]?.active &&
    policyFor(owner)?.permissions[permission] === true
  );
}
function requirePermission(permission, owner = currentUser) {
  if (state.role === "admin" || allowed(permission, owner)) return true;
  toast(
    state.users[owner]?.active
      ? "当前用户组未开放此权限，请联系管理员"
      : "账户已停用，当前仅可查看与停止操作",
  );
  return false;
}
function governanceActionAllowed(action, p, mode) {
  const map = {
    create: "profileCreate",
    edit: "profileEdit",
    delete: "profileDelete",
    bind: "channels",
    unbind: "channels",
  };
  if (map[action]) return requirePermission(map[action]);
  if (action === "toggle" && p && !p.running) {
    if (!state.users[p.owner]?.active) {
      toast("所属用户已停用，不能启动 Profile");
      return false;
    }
    return requirePermission("profileRun", p.owner);
  }
  if (action === "memory-mode" && mode === "shared")
    return requirePermission("memoryShare");
  return true;
}
function money(value) {
  return `$${value.toFixed(4)}`;
}
function number(value) {
  return new Intl.NumberFormat("en-US").format(value);
}
function compact(value) {
  return value >= 1000000
    ? `${(value / 1000000).toFixed(2)}M`
    : value >= 1000
      ? `${(value / 1000).toFixed(1)}k`
      : String(value);
}
function makeUsageRecord(owner, profileId, counts, extra = {}) {
  const { input = 0, output = 0, cacheRead = 0, cacheWrite = 0 } = counts;
  return {
    id: extra.id || uid(),
    at: extra.at || new Date().toISOString(),
    owner,
    profileId,
    profileName:
      extra.profileName ||
      state.profiles.find((p) => p.id === profileId)?.name ||
      "已删除 Profile",
    groupId: extra.groupId || state.users[owner].groupId,
    model: "演示模型",
    source: extra.source || "网页",
    status: extra.status || "已完成",
    input,
    output,
    cacheRead,
    cacheWrite,
    total: input + output + cacheRead + cacheWrite,
    estimatedCost:
      (input * demoRates.input +
        output * demoRates.output +
        cacheRead * demoRates.cacheRead +
        cacheWrite * demoRates.cacheWrite) /
      1000000,
    currency: "USD",
    priceVersion: "demo-v1",
    metering: "simulated",
    requestId: extra.id || uid(),
  };
}
function usageRows(owner, window = "7d") {
  const cutoff = Date.now() - (window === "5h" ? 5 : 168) * 3600000;
  return state.usage.filter(
    (row) =>
      (owner === "all" || row.owner === owner) &&
      Date.parse(row.at) > cutoff &&
      Date.parse(row.at) <= Date.now(),
  );
}
function sumUsage(rows) {
  return rows.reduce(
    (sum, row) => {
      for (const field of [
        "input",
        "output",
        "cacheRead",
        "cacheWrite",
        "total",
        "estimatedCost",
      ])
        sum[field] += row[field];
      return sum;
    },
    {
      input: 0,
      output: 0,
      cacheRead: 0,
      cacheWrite: 0,
      total: 0,
      estimatedCost: 0,
    },
  );
}
function quotaReason(owner, extra = { total: 0, estimatedCost: 0 }) {
  const quotas = policyFor(owner)?.quotas;
  if (!quotas?.enabled) return "";
  const reserve =
    typeof pending !== "undefined" && pending?.usage?.owner === owner
      ? pending.usage
      : { total: 0, estimatedCost: 0 };
  for (const window of ["5h", "7d"]) {
    const used = sumUsage(usageRows(owner, window));
    for (const [prefix, field, label] of [
      ["tokens", "total", "Token"],
      ["cost", "estimatedCost", "费用"],
    ]) {
      const limit = quotas[`${prefix}${window}`];
      if (
        limit > 0 &&
        (used[field] + reserve[field] >= limit ||
          used[field] + reserve[field] + extra[field] > limit)
      ) {
        const scope = `${window === "5h" ? "5 小时" : "7 天"}${state.role === "admin" ? label : ""}额度不足`;
        return used[field] + reserve[field] >= limit
          ? `${scope}，新的模型调用已暂停`
          : `${scope}，本次调用所需额度超过剩余额度`;
      }
    }
  }
  return "";
}
function callBlocked(owner, extra) {
  if (!state.users[owner]?.active) return "账户已停用，无法发起模型调用";
  if (!allowed("chat", owner)) return "用户组未开放模型调用权限";
  return quotaReason(owner, extra);
}
function settleUsage(record) {
  if (!state.usage.some((item) => item.id === record.id))
    state.usage.push(record);
}
function policyNotice() {
  const group = policyFor();
  const reason = callBlocked(currentUser);
  const over = ownProfiles().length > profileLimit();
  return `<div class="policy-notice ${reason || over ? "warning" : ""}">${icon(reason ? "lock" : "shield")}<span><strong>${esc(group?.name || "未分组")}</strong> · Profile 上限 ${profileLimit()} 个${over ? " · 已有数量超出新上限，保留已有数据，暂停新增" : ""}${reason ? `<br>${esc(reason)}` : ""}</span>${button("查看用量", "nav", "arrow", "small", 'data-view="usage"')}</div>`;
}

function usersPage() {
  const users = Object.entries(state.users).filter(
    ([, user]) => userFilter === "all" || user.groupId === userFilter,
  );
  return (
    intro(
      "PEOPLE & ACCESS",
      "每一位用户，都有合适的空间",
      "管理账户状态、所属用户组和实际使用量。",
      button("创建用户", "user-edit", "plus", "primary"),
    ) +
    `<section class="stats">${stat("平台用户", Object.keys(state.users).length, "平台账户与系统运行账户分离", "users")}${stat("已启用", Object.values(state.users).filter((u) => u.active).length, "停用后阻止新的模型调用", "check")}${stat("用户组", Object.keys(state.groups).length, "每位用户归属一个权限组", "layers")}${stat("近 7 天预估费用", money(sumUsage(usageRows("all")).estimatedCost), "USD · 虚构演示价格", "globe", true)}</section>
    <div class="toolbar"><div class="section-title"><h2>用户列表</h2></div><select class="profile-select" data-governance-change="user-filter" aria-label="筛选用户组"><option value="all">全部用户组</option>${Object.entries(
      state.groups,
    )
      .map(
        ([id, g]) =>
          `<option value="${esc(id)}" ${userFilter === id ? "selected" : ""}>${esc(g.name)}</option>`,
      )
      .join(
        "",
      )}</select></div><div class="table-wrap"><table><thead><tr><th>用户</th><th>所属用户组</th><th>Profiles</th><th>账户状态</th><th>7d Token / 费用</th><th>操作</th></tr></thead><tbody>${users
      .map(([id, user]) => {
        const usage = sumUsage(usageRows(id)),
          count = state.profiles.filter((p) => p.owner === id).length;
        return `<tr><td><div class="table-profile"><span class="avatar">${esc(user.initials)}</span><div><strong>${esc(user.name)}</strong><small>${esc(user.email)}</small></div></div></td><td><span class="group-label">${esc(state.groups[user.groupId].name)}</span></td><td>${count} <span class="small-label">/ ${profileLimit(id)}</span>${count > profileLimit(id) ? '<span class="warning-label">超出上限</span>' : ""}</td><td><span class="status ${user.active ? "" : "off"}"><i class="dot ${user.active ? "" : "gray"}"></i>${user.active ? "已启用" : "已停用"}</span></td><td>${number(usage.total)}<small class="cell-sub">${money(usage.estimatedCost)} USD · 估算</small></td><td><div class="table-actions">${button("编辑", "user-edit", "", "small", `data-id="${id}"`)}${button("用量", "user-usage", "", "small", `data-id="${id}"`)}${button(user.active ? "停用" : "启用", "user-toggle", "", "small", `data-id="${id}"`)}</div></td></tr>`;
      })
      .join(
        "",
      )}</tbody></table>${users.length ? "" : '<div class="empty">这个用户组暂时没有成员。</div>'}</div><div class="notice">${icon("shield")}换组后立即继承新策略，历史用量不清零。降低 Profile 上限不会删除已有数据。用户停用后可由管理员重新启用。</div>`
  );
}
function groupsPage() {
  return (
    intro(
      "POLICIES THAT FIT",
      "用一个用户组，定义使用边界",
      "Profile 数量、功能权限和滚动配额，在这里统一配置。",
      button("创建用户组", "group-edit", "plus", "primary"),
    ) +
    `<div class="group-grid">${Object.entries(state.groups)
      .map(([id, g]) => {
        const members = Object.values(state.users).filter(
          (user) => user.groupId === id,
        ).length;
        return `<article class="panel group-card"><div class="section-heading"><div class="profile-icon ${id === "advanced" ? "lavender" : ""}">${icon("users")}</div><span class="tag">${members} 位用户</span></div><h2>${esc(g.name)}</h2><p class="group-description">${esc(g.description)}</p><div class="group-limit">${g.maxProfiles}<span>Profiles / 用户</span></div><div class="permission-summary">${permissionCatalog.map(([key, label]) => `<span class="${g.permissions[key] ? "" : "unavailable"}">${icon(g.permissions[key] ? "check" : "close")}${label}</span>`).join("")}</div><div class="group-quota"><span>${g.quotas.enabled ? "双窗口限制已启用" : "配额限制未启用"}</span><small>5h：${g.quotas.tokens5h ? compact(g.quotas.tokens5h) + " Token" : "Token 不限"} / ${g.quotas.cost5h ? money(g.quotas.cost5h) : "费用不限"}<br>7d：${g.quotas.tokens7d ? compact(g.quotas.tokens7d) + " Token" : "Token 不限"} / ${g.quotas.cost7d ? money(g.quotas.cost7d) : "费用不限"}</small></div><div class="group-footer">${button("编辑策略", "group-edit", "settings", "small", `data-id="${id}"`)}${button("删除", "group-delete", "trash", "small", `data-id="${id}" ${members || id === "standard" ? 'disabled title="默认组或有成员的组不能删除"' : ""}`)}</div></article>`;
      })
      .join(
        "",
      )}</div><div class="notice">${icon("lock")}用户组授予功能范围，不能授予跨用户数据访问权限；管理员角色独立于用户组。每个用户分别计算额度，不共享组内总额度。</div>`
  );
}
function quotaCard(owner, window) {
  const totals = sumUsage(usageRows(owner, window)),
    q = policyFor(owner).quotas;
  const label = window === "5h" ? "5 小时" : "7 天";
  return `<article class="panel quota-card"><div class="section-heading"><div><div class="eyebrow">ROLLING ${window.toUpperCase()}</div><h2>最近 ${label}</h2></div><span class="tag">${q.enabled ? "限制已启用" : "仅记录用量"}</span></div>${[
    ["tokens", "total", "Token", number],
    ["cost", "estimatedCost", "预估费用 · USD", money],
  ]
    .map(([prefix, field, name, format]) => {
      const limit = q[prefix + window],
        percent = limit > 0 ? Math.min(100, (totals[field] / limit) * 100) : 0;
      return `<div class="quota-metric"><div><span>${name}</span><strong>${format(totals[field])}<small> / ${limit > 0 ? format(limit) : "不限"}</small></strong></div><div class="usage-track ${q.enabled && limit > 0 && totals[field] >= limit ? "exceeded" : ""}"><span style="width:${percent}%"></span></div></div>`;
    })
    .join(
      "",
    )}<p class="quota-caption">随时间滚动释放；${q.enabled ? "任一已启用的上限触发时限制新调用。" : "阈值仅供预览，当前不拦截调用。"}</p></article>`;
}
function userQuotaSummary(owner, window) {
  const q = policyFor(owner)?.quotas;
  if (!q?.enabled) return { percent: null, label: "未启用限制" };
  const totals = sumUsage(usageRows(owner, window));
  const reserved =
    typeof pending !== "undefined" && pending?.usage?.owner === owner
      ? pending.usage
      : { total: 0, estimatedCost: 0 };
  const ratios = [
    ["tokens", "total"],
    ["cost", "estimatedCost"],
  ]
    .filter(([prefix]) => q[prefix + window] > 0)
    .map(
      ([prefix, field]) =>
        (totals[field] + reserved[field]) / q[prefix + window],
    );
  if (!ratios.length) return { percent: null, label: "未设上限" };
  // The tightest active limit controls availability; include in-flight reservations.
  const remaining = Math.max(0, Math.min(1, 1 - Math.max(...ratios)));
  const percent = Math.floor(remaining * 1000) / 10;
  return {
    percent,
    display: remaining > 0 && percent === 0 ? "<0.1%" : `${percent}%`,
    label: remaining === 0 ? "已用尽" : percent < 20 ? "即将用尽" : "额度充足",
  };
}
function userQuotaCard(owner, window) {
  const { percent, label, display } = userQuotaSummary(owner, window);
  const title = window === "5h" ? "5 小时使用限额" : "7 天使用限额";
  return `<article class="panel user-quota-card ${percent !== null && percent < 20 ? "low" : ""}" data-quota-window="${window}">
    <div class="section-heading"><h2>${title}</h2><span class="tag">${label}</span></div>
    <div class="quota-remaining"><strong>${percent === null ? "—" : esc(display)}</strong><span>${percent === null ? "当前不限额" : "剩余"}</span></div>
    ${percent === null ? '<div class="quota-unlimited">可继续使用</div>' : `<div class="usage-track" role="progressbar" aria-label="${title}剩余额度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><span style="width:${percent}%"></span></div>`}
    <p class="quota-caption">${percent === null ? "此窗口未设置有效限制。" : "滚动窗口 · 额度随使用时间逐步恢复"}</p>
  </article>`;
}
function userUsagePage() {
  const reason = callBlocked(currentUser);
  return (
    intro("USAGE & LIMITS", "用量与额度", "查看剩余额度，安排接下来的任务。") +
    `<div class="user-usage"><div class="usage-plan"><span class="group-label">${esc(policyFor()?.name || "未分组")}</span><span>所有 Profiles 共用额度</span></div>
    <div class="quota-grid">${userQuotaCard(currentUser, "5h")}${userQuotaCard(currentUser, "7d")}</div>
    <div class="policy-notice ${reason ? "warning" : ""}">${icon(reason ? "lock" : "shield")}<span><strong>${reason ? esc(reason) : "当前可继续使用"}</strong><br>${reason ? "可等待额度恢复或联系管理员；历史聊天仍可查看。" : "任一窗口额度用尽时，新的模型调用会暂停。单次任务也需要足够的剩余额度。"}</span></div>
    <div class="usage-demo-actions"><span class="small-label">演示数据 · 使用后更新剩余百分比</span>${button("模拟一次使用", "usage-simulate", "plus", "small", `data-id="${currentUser}" ${reason ? "disabled" : ""}`)}</div></div>`
  );
}
function visibleActivityDetail(detail) {
  return state.role !== "admin" && /token|usd|费用|\$/i.test(detail)
    ? "用量已更新 · 可在用量与额度中查看剩余百分比"
    : detail;
}

function usagePage() {
  if (state.role !== "admin") return userUsagePage();
  const admin = state.role === "admin";
  const owner = admin
    ? state.users[usageOwner]
      ? usageOwner
      : Object.keys(state.users)[0]
    : currentUser;
  const user = state.users[owner],
    rows = usageRows(owner, usageWindow).sort(
      (a, b) => Date.parse(b.at) - Date.parse(a.at),
    );
  const total = sumUsage(rows),
    inputTotal = total.input + total.cacheRead + total.cacheWrite;
  const reason = callBlocked(owner);
  const selector = admin
    ? `<select class="profile-select" data-governance-change="usage-owner" aria-label="查看用户用量">${Object.entries(
        state.users,
      )
        .map(
          ([id, u]) =>
            `<option value="${id}" ${owner === id ? "selected" : ""}>${esc(u.name)} · ${esc(state.groups[u.groupId].name)}</option>`,
        )
        .join("")}</select>`
    : "";
  return (
    intro(
      "EVERY TOKEN, ACCOUNTED FOR",
      "每一次消耗，都有迹可循",
      `${esc(user.name)} · 输入、输出与缓存分开记录，费用有据可查。`,
      selector,
    ) +
    `<div class="toolbar"><div class="filter-tabs">${[
      ["5h", "最近 5 小时"],
      ["7d", "最近 7 天"],
    ]
      .map(
        ([id, label]) =>
          `<button class="${usageWindow === id ? "active" : ""}" data-action="usage-window" data-window="${id}">${label}</button>`,
      )
      .join(
        "",
      )}</div><span class="demo-badge">模拟计量 · 非真实账单</span></div>
    <section class="stats">${stat("总 Token", compact(total.total), `输入 ${number(inputTotal)} · 输出 ${number(total.output)}`, "layers")}${stat("缓存读取 Token", compact(total.cacheRead), `命中率 ${inputTotal ? ((total.cacheRead / inputTotal) * 100).toFixed(1) : "0.0"}% · 已包含在输入中`, "memory")}${stat("缓存写入 Token", compact(total.cacheWrite), "按独立类别估算费用，不重复加总", "folder")}${stat("预估费用 · USD", money(total.estimatedCost), "演示价格 demo-v1 · 不代表实际账单", "globe", true)}</section>
    <div class="quota-grid">${quotaCard(owner, "5h")}${quotaCard(owner, "7d")}</div>
    <div class="policy-notice ${reason ? "warning" : ""}">${icon(reason ? "lock" : "shield")}<span><strong>${reason ? esc(reason) : "当前未触发调用限制"}</strong><br>${reason ? "历史聊天、用量查看和停止任务仍可用。" : "所有 Profile 与入口合并计算；每次调用仍需检查本次预算是否足够。"}</span>${admin ? button("编辑组策略", "group-edit", "settings", "small", `data-id="${user.groupId}"`) : ""}</div>
    <div class="section-heading" style="margin-top:28px"><div class="section-title"><h2>调用明细</h2><span class="hint">${rows.length} 条</span></div>${button("模拟一次调用 +20k Token", "usage-simulate", "plus", "small", `data-id="${owner}" ${reason ? "disabled" : ""}`)}</div><div class="table-wrap"><table><thead><tr><th>调用时间 / 入口</th><th>Profile / 模型</th><th>普通输入</th><th>输出</th><th>缓存读取</th><th>缓存写入</th><th>预估 USD</th><th>状态</th></tr></thead><tbody>${rows
      .slice(0, 50)
      .map(
        (row) =>
          `<tr><td>${new Date(row.at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })}<small class="cell-sub">${esc(channelLabel(row.source))} · UTC+8</small></td><td>${esc(row.profileName)}<small class="cell-sub">${esc(row.model)}</small></td><td>${number(row.input)}</td><td>${number(row.output)}</td><td>${number(row.cacheRead)}</td><td>${number(row.cacheWrite)}</td><td>${money(row.estimatedCost)}</td><td><span class="tag">${esc(row.status)}</span></td></tr>`,
      )
      .join(
        "",
      )}</tbody></table>${rows.length ? "" : '<div class="empty">这个统计窗口内还没有调用记录。</div>'}</div>
    <div class="notice">${icon("memory")}总 Token = 普通输入 + 缓存读取 + 缓存写入 + 输出。缓存命中率 = 缓存读取 / 全部输入。这里展示的是 Token 数量，并非缓存存储容量。</div><details class="price-details"><summary>查看演示价格与计量说明</summary><p>虚构单价（USD / 百万 Token）：普通输入 $2.00、输出 $8.00、缓存读取 $0.20、缓存写入 $2.50。每条明细保留计价版本 demo-v1。并非任何供应商的真实报价，不产生实际费用。</p><p>真实接入需以供应商返回 usage 为依据，并适配输入、缓存与推理 Token 的口径；缺失计量或价格应标记未知，不按 0 处理。示例和模拟聊天使用本地数据，未接入 Hermes。</p></details>`
  );
}

function userDialog(id) {
  const user = state.users[id];
  if (id && !user) return;
  showDialog(
    user ? "编辑用户" : "创建一个新用户",
    "每位用户只归属一个权限组，保存后继承该组策略。",
    `<form id="user-form" data-id="${id || ""}"><label class="form-field">显示名称<input name="displayName" value="${esc(user?.name || "")}" maxlength="30" required></label><label class="form-field">演示邮箱<input type="email" name="email" value="${esc(user?.email || "")}" maxlength="120" placeholder="name@example.test" required></label><label class="form-field">所属用户组<select name="groupId">${Object.entries(
      state.groups,
    )
      .map(
        ([key, g]) =>
          `<option value="${key}" ${user?.groupId === key ? "selected" : ""}>${esc(g.name)} · 最多 ${g.maxProfiles} 个 Profiles</option>`,
      )
      .join(
        "",
      )}</select></label><label class="check-label"><input type="checkbox" name="active" ${!user || user.active ? "checked" : ""}>启用这个账户</label><div class="notice">${icon("shield")}换组不会清空历史用量。若新上限低于现有 Profile 数量，保留原有数据，只暂停新增。此处不创建真实登录凭证。</div>${dialogFooter(user ? "保存用户" : "创建用户")}</form>`,
  );
}
function groupDialog(id) {
  const existing = state.groups[id];
  if (id && !existing) return;
  const g = existing || {
    name: "",
    description: "",
    maxProfiles: 3,
    permissions: Object.fromEntries(
      permissionCatalog.map(([key]) => [key, true]),
    ),
    quotas: {
      enabled: false,
      tokens5h: 100000,
      tokens7d: 1000000,
      cost5h: 1,
      cost7d: 8,
    },
  };
  showDialog(
    existing ? `编辑 ${esc(g.name)}` : "创建用户组",
    "策略适用于组内每一位用户，额度按用户分别计算。",
    `<form id="group-form" data-id="${id || ""}"><label class="form-field">用户组名称<input name="groupName" value="${esc(g.name)}" required maxlength="30"></label><label class="form-field">简介<input name="description" value="${esc(g.description)}" maxlength="70"></label><label class="form-field">每人最多持有 Profiles<input type="number" name="maxProfiles" min="0" max="1000" step="1" value="${g.maxProfiles}" required></label><h3 class="form-section-title">功能权限</h3><div class="permission-editor">${permissionCatalog.map(([key, label, caption]) => `<label><input type="checkbox" name="permission-${key}" ${g.permissions[key] ? "checked" : ""}><span>${label}<small>${caption}</small></span></label>`).join("")}</div><h3 class="form-section-title">模型调用配额</h3><label class="check-label"><input type="checkbox" name="quotaEnabled" ${g.quotas.enabled ? "checked" : ""}>启用超限限制（任一 Token 或费用上限触发即限制）</label><div class="quota-form-grid">${[
      ["5h", "滚动 5 小时"],
      ["7d", "滚动 7 天"],
    ]
      .map(
        ([window, label]) =>
          `<div><strong>${label}</strong><label class="form-field">Token 上限<input type="number" name="tokens${window}" min="0" max="1000000000000" step="1" value="${g.quotas["tokens" + window]}" required></label><label class="form-field">预估费用上限 · USD<input type="number" name="cost${window}" min="0" max="1000000" step="0.0001" value="${g.quotas["cost" + window]}" required></label></div>`,
      )
      .join(
        "",
      )}</div><div class="notice">${icon("clock")}配额字段填 0 表示该项不限制；Profile 上限填 0 则禁止新增。降低阈值立即作用于后续请求，不删除既有数据。演示按预估 USD 限制，非实际账单。</div>${dialogFooter("保存策略")}</form>`,
  );
}
function handleGovernanceAction(action, data) {
  if (
    ![
      "user-edit",
      "user-toggle",
      "user-usage",
      "group-edit",
      "group-delete",
      "usage-window",
      "usage-simulate",
    ].includes(action)
  )
    return false;
  if (
    !["usage-window", "usage-simulate"].includes(action) &&
    state.role !== "admin"
  )
    return true;
  const id = data.id;
  if (action === "user-edit") userDialog(id);
  if (action === "group-edit") groupDialog(id);
  if (action === "user-usage") {
    if (state.users[id]) {
      usageOwner = id;
      navigate("usage");
    }
  }
  if (action === "usage-window") {
    usageWindow = data.window === "5h" ? "5h" : "7d";
    render();
  }
  if (action === "user-toggle" && state.users[id]) {
    const user = state.users[id];
    user.active = !user.active;
    if (!user.active) {
      if (pending?.usage?.owner === id) cancelReply(false);
      state.profiles
        .filter((p) => p.owner === id)
        .forEach((p) => (p.running = false));
    }
    notify(
      `${user.name}已${user.active ? "启用" : "停用"}`,
      "users",
      id,
      "审计 · 账户状态变更",
    );
    render();
    toast("用户状态已更新（演示）");
  }
  if (action === "group-delete") {
    if (!state.groups[id]) return true;
    if (
      id === "standard" ||
      Object.values(state.users).some((u) => u.groupId === id)
    ) {
      toast("默认组或有成员的用户组不能删除");
      return true;
    }
    showDialog(
      "删除这个用户组？",
      esc(state.groups[id].name),
      `<form id="group-delete-form" data-id="${id}"><div class="dialog-summary">只有没有成员的非默认组可以删除。历史计量保留当时的组标识，不会被删除。</div>${dialogFooter("确认删除", true)}</form>`,
    );
  }
  if (action === "usage-simulate") {
    const owner = state.role === "admin" ? id : currentUser;
    const profile = state.profiles.find((p) => p.owner === owner && p.running);
    if (!profile) {
      toast("这个用户没有运行中的 Profile");
      return true;
    }
    const row = makeUsageRecord(
      owner,
      profile.id,
      { input: 10000, output: 5000, cacheRead: 4000, cacheWrite: 1000 },
      { source: "模拟调用" },
    );
    const reason = callBlocked(owner, row);
    if (reason) {
      toast(reason);
      return true;
    }
    settleUsage(row);
    notify("新增一条模拟调用记录", "layers", owner, "用量 · 20,000 Token");
    render();
    toast(
      state.role === "admin"
        ? `已记录 20,000 Token，预估 ${money(row.estimatedCost)} USD（演示）`
        : "已模拟一次使用，剩余额度已更新",
    );
  }
  return true;
}
function handleGovernanceSubmit(form, data) {
  if (!["user-form", "group-form", "group-delete-form"].includes(form.id))
    return false;
  if (state.role !== "admin") return true;
  const id = form.dataset.id;
  if (form.id === "user-form") {
    const name = String(data.get("displayName")).trim(),
      email = String(data.get("email")).trim().toLowerCase(),
      groupId = String(data.get("groupId"));
    if (!name || !state.groups[groupId] || (id && !state.users[id]))
      return true;
    if (
      Object.entries(state.users).some(
        ([key, u]) => key !== id && u.email.toLowerCase() === email,
      )
    ) {
      toast("这个邮箱已被使用");
      return true;
    }
    const userId = id || `u-${uid().slice(0, 8)}`,
      old = state.users[userId];
    state.users[userId] = {
      ...(old || { mode: "independent", shared: [] }),
      name,
      email,
      groupId,
      initials: name.slice(0, 2).toUpperCase(),
      active: data.has("active"),
    };
    if (!state.users[userId].active) {
      if (pending?.usage?.owner === userId) cancelReply(false);
      state.profiles
        .filter((p) => p.owner === userId)
        .forEach((p) => (p.running = false));
    }
    notify(`${name}的账户信息已保存`, "users", userId, "审计 · 用户管理");
  }
  if (form.id === "group-form") {
    const name = String(data.get("groupName")).trim(),
      maxProfiles = Number(data.get("maxProfiles"));
    if (
      !name ||
      (id && !state.groups[id]) ||
      !Number.isInteger(maxProfiles) ||
      maxProfiles < 0 ||
      maxProfiles > 1000
    )
      return true;
    if (
      Object.entries(state.groups).some(
        ([key, g]) => key !== id && g.name === name,
      )
    ) {
      toast("用户组名称已存在");
      return true;
    }
    const quotas = { enabled: data.has("quotaEnabled") };
    for (const key of ["tokens5h", "tokens7d", "cost5h", "cost7d"]) {
      const value = Number(data.get(key));
      if (
        !Number.isFinite(value) ||
        value < 0 ||
        (key.startsWith("tokens") && !Number.isSafeInteger(value))
      )
        return true;
      quotas[key] = value;
    }
    if (
      quotas.enabled &&
      ![quotas.tokens5h, quotas.tokens7d, quotas.cost5h, quotas.cost7d].some(
        (v) => v > 0,
      )
    ) {
      toast("启用限制时至少设置一个大于 0 的额度");
      return true;
    }
    state.groups[id || `g-${uid().slice(0, 8)}`] = {
      name,
      description: String(data.get("description")).trim(),
      maxProfiles,
      permissions: Object.fromEntries(
        permissionCatalog.map(([key]) => [key, data.has(`permission-${key}`)]),
      ),
      quotas,
    };
    notify(
      `${name}的策略已保存`,
      "shield",
      currentUser,
      "审计 · 用户组策略变更",
    );
  }
  if (form.id === "group-delete-form") {
    if (
      id === "standard" ||
      !state.groups[id] ||
      Object.values(state.users).some((u) => u.groupId === id)
    ) {
      toast("此用户组不能删除");
      return true;
    }
    const name = state.groups[id].name;
    delete state.groups[id];
    notify(`${name}已删除`, "trash");
  }
  closeDialog();
  render();
  toast("已保存，后续操作按最新策略执行");
  return true;
}

document.addEventListener("change", (event) => {
  const type = event.target.dataset.governanceChange;
  if (!type || state.role !== "admin") return;
  if (type === "usage-owner" && state.users[event.target.value])
    usageOwner = event.target.value;
  if (
    type === "user-filter" &&
    (event.target.value === "all" || state.groups[event.target.value])
  )
    userFilter = event.target.value;
  render();
});
