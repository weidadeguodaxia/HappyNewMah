/* Interface prototype: all data and actions stay in this browser. */
"use strict";

const paths = {
  grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
  layers: '<path d="m12 3 10 5-10 5L2 8zM2 12l10 5 10-5M2 16l10 5 10-5"/>',
  chat: '<path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H4l-3 2 1.8-5A8.5 8.5 0 1 1 21 11.5Z"/><path d="M7 10h9M7 14h5"/>',
  memory:
    '<path d="M9 18h6M9 21h6M8 15a7 7 0 1 1 8 0c-1 .8-1 1.5-1 3H9c0-1.5 0-2.2-1-3Z"/><path d="m10 8 2 2 2-2M12 10v5"/>',
  link: '<path d="m10 13 4-4M8 15l-2 2a4 4 0 0 1-6-6l5-5a4 4 0 0 1 6 0m2 2 2-2a4 4 0 0 1 6 6l-5 5a4 4 0 0 1-6 0" transform="translate(1 1)"/>',
  shield:
    '<path d="m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6z"/><path d="m8 12 3 3 5-6"/>',
  arrow: '<path d="M5 12h14m-5-5 5 5-5 5"/>',
  chevron: '<path d="m9 5 7 7-7 7"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  bell: '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4"/>',
  leaf: '<path d="M19 3c-10-1-16 3-15 9 1 8 15 8 15-9ZM5 19 16 8M9 15V9M9 15h6"/>',
  code: '<path d="m7 7-5 5 5 5m10-10 5 5-5 5m-3-13-4 19"/>',
  book: '<path d="M12 5c-3-3-7-3-10-2v16c4-1 7-1 10 2 3-3 6-3 10-2V3c-4-1-7-1-10 2Zm0 0v16"/>',
  folder: '<path d="M3 5h7l2 3h9v12H3z"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  settings:
    '<path d="M4 6h16M4 12h16M4 18h16"/><circle cx="8" cy="6" r="2" fill="currentColor"/><circle cx="16" cy="12" r="2" fill="currentColor"/><circle cx="9" cy="18" r="2" fill="currentColor"/>',
  power: '<path d="M12 2v10M6 5a9 9 0 1 0 12 0"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  swap: '<path d="M4 7h15m-4-4 4 4-4 4M20 17H5m4-4-4 4 4 4"/>',
  lock: '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V6a4 4 0 0 1 8 0v4M12 14v3"/>',
  share:
    '<circle cx="5" cy="12" r="3"/><circle cx="18" cy="5" r="3"/><circle cx="18" cy="19" r="3"/><path d="m8 10 7-4M8 14l7 4"/>',
  users:
    '<circle cx="9" cy="7" r="4"/><path d="M2 21v-3a7 7 0 0 1 14 0v3M17 3a4 4 0 0 1 0 8m1 4c4 0 4 4 4 6"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
  send: '<path d="m3 3 18 9-18 9 3-9zM6 12h15"/>',
  globe:
    '<circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3 12h18"/>',
  trash: '<path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7"/>',
  menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  sparkles:
    '<path d="m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5ZM20 2v4m-2-2h4"/>',
};
const icon = (name, cls = "") =>
  `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true">${paths[name] || paths.grid}</svg>`;
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (char) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        char
      ],
  );
const key = "happynewmah-demo-v1";
const currentUser = "lin";
const uid = () =>
  globalThis.crypto?.randomUUID?.() ||
  `demo-${Date.now()}-${Math.random().toString(36).slice(2)}`;
const platforms = domesticPlatforms;

function seed() {
  const profile = (
    id,
    owner,
    name,
    description,
    style,
    symbol,
    running,
    channels,
    memories,
  ) => ({
    id,
    owner,
    name,
    description,
    style,
    symbol,
    running,
    channels,
    model: "默认模型",
    memories: memories.map(([topic, value]) => ({
      topic,
      value,
      source: name,
    })),
    sessions: [
      { id: `${id}-welcome`, title: "新的对话", messages: [] },
      {
        id: `${id}-history`,
        title: "上次的灵感整理",
        messages: [
          { role: "user", text: "帮我整理一下今天的想法。" },
          {
            role: "assistant",
            text: "我们可以从目标、待办和需要进一步探索的问题三个部分开始整理。\n\n这是一段演示聊天记录。",
          },
        ],
      },
    ],
  });
  return {
    version: 1,
    role: "user",
    users: {
      lin: { name: "林一", initials: "LY", mode: "independent", shared: [] },
      chen: { name: "陈然", initials: "CR", mode: "independent", shared: [] },
    },
    profiles: [
      profile(
        "daily",
        "lin",
        "日常灵感",
        "生活里的想法，都有一个好去处。",
        "",
        "leaf",
        true,
        ["feishu"],
        [
          ["称呼", "叫我林一就好"],
          ["回复风格", "简洁直接，先给结论"],
          ["生活偏好", "喜欢自然、散步和手冲咖啡"],
        ],
      ),
      profile(
        "coding",
        "lin",
        "代码搭子",
        "一起写代码，也一起解决难题。",
        "lavender",
        "code",
        true,
        ["dingtalk"],
        [
          ["项目", "正在构建 HappyNewMah"],
          ["回复风格", "分步骤说明，附带示例"],
          ["开发习惯", "优先使用简单、可维护的实现"],
        ],
      ),
      profile(
        "research",
        "chen",
        "研究笔记",
        "把问题研究透，把灵感留下来。",
        "blue",
        "book",
        true,
        ["qqbot"],
        [["研究方向", "人机协作与交互设计"]],
      ),
      profile(
        "writing",
        "chen",
        "文字工坊",
        "让每一个表达，都更接近心意。",
        "peach",
        "sparkles",
        false,
        [],
        [["写作偏好", "自然、具体，少用修饰词"]],
      ),
    ],
    activities: [
      {
        owner: "lin",
        title: "日常灵感已连接飞书",
        detail: "聊天工具 · 模拟连接成功",
        time: "刚刚",
        symbol: "link",
      },
      {
        owner: "lin",
        title: "代码搭子已就绪",
        detail: "Profile · 开始一段新的合作",
        time: "12 分钟前",
        symbol: "power",
      },
      {
        owner: "lin",
        title: "一切从独立记忆开始",
        detail: "记忆空间 · 仅你名下可见",
        time: "今天",
        symbol: "memory",
      },
      {
        owner: "chen",
        title: "研究笔记已启动",
        detail: "Profile · 陈然",
        time: "今天",
        symbol: "power",
      },
    ],
  };
}

let state;
try {
  const stored = JSON.parse(localStorage.getItem(key));
  state =
    stored?.version === 1 &&
    Array.isArray(stored.profiles) &&
    stored.users?.lin &&
    stored.users?.chen &&
    Array.isArray(stored.activities)
      ? stored
      : seed();
} catch {
  state = seed();
}
initializeGovernance(state);
let view = state.role === "admin" ? "admin" : "overview";
let selectedProfile = "daily";
let selectedSession = "";
let profileFilter = "all";
let searchQuery = "";
let adminOwner = "all";
let mobileOpen = false;
let toastTimer;
let pending = null;
let migrationBusy = false;
let memoryPreview = [];
let storageWarningShown = false;
const app = document.querySelector("#app");
const dialog = document.querySelector("#dialog");
const me = () => state.users[currentUser];
const ownProfiles = () => state.profiles.filter((p) => p.owner === currentUser);
const visibleProfiles = () =>
  state.role === "admin" ? state.profiles : ownProfiles();
const getProfile = (id) => visibleProfiles().find((p) => p.id === id);
const memoriesFor = (p) =>
  state.users[p.owner].mode === "shared"
    ? state.users[p.owner].shared
    : p.memories;
const save = () => {
  try {
    localStorage.setItem(key, JSON.stringify(state));
  } catch {
    if (!storageWarningShown) {
      storageWarningShown = true;
      toast("浏览器存储不可用，演示数据将在刷新后重置");
    }
  }
};
const notify = (
  title,
  symbol = "check",
  owner = currentUser,
  detail = "工作台 · 演示操作",
) => {
  state.activities.unshift({ owner, title, symbol, detail, time: "刚刚" });
  state.activities = state.activities.slice(0, 30);
  save();
};
function toast(message) {
  const element = document.querySelector("#toast");
  element.textContent = message;
  element.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => element.classList.remove("visible"), 3400);
}
const status = (p) =>
  `<span class="status ${p.running ? "" : "off"}"><i class="dot ${p.running ? "" : "gray"}"></i>${p.running ? "运行中" : "已停止"}</span>`;
const profileIcon = (p) =>
  `<div class="profile-icon ${esc(p.style)}">${icon(p.symbol)}</div>`;
const button = (label, action, symbol, classes = "", extra = "") =>
  `<button type="button" class="button ${classes}" data-action="${action}" ${extra}>${symbol ? icon(symbol) : ""}${label}</button>`;
const navItems = [
  ["overview", "grid", "工作台"],
  ["profiles", "layers", "我的 Profiles"],
  ["chat", "chat", "在线聊天"],
  ["memory", "memory", "记忆空间"],
  ["channels", "link", "聊天工具"],
  ["usage", "layers", "用量与额度"],
];
const adminNavItems = [
  ["admin", "shield", "管理员总览"],
  ["users", "users", "用户管理"],
  ["groups", "layers", "用户组与权限"],
  ["usage", "clock", "用量与额度"],
  ["channels", "link", "聊天工具"],
];
const titleFor = () =>
  [...adminNavItems, ...navItems].find((item) => item[0] === view)?.[2] ||
  "工作台";

function navigate(next) {
  if (state.role === "admin" && ["memory", "chat"].includes(next))
    return toast("管理员可通过总览查看用户的聊天与记忆");
  if (["admin", "users", "groups"].includes(next) && state.role !== "admin")
    return;
  view = next;
  mobileOpen = false;
  render();
  window.scrollTo(0, 0);
}

function render() {
  if (!getProfile(selectedProfile))
    selectedProfile = visibleProfiles()[0]?.id || "";
  const content = {
    overview: overview,
    profiles: profilesPage,
    chat: chatPage,
    memory: memoryPage,
    channels: channelsPage,
    admin: adminPage,
    users: usersPage,
    groups: groupsPage,
    usage: usagePage,
  };
  app.innerHTML = `<div class="shell">
    <aside class="sidebar ${mobileOpen ? "open" : ""}" aria-label="主导航">
      <button class="icon-button close-sidebar" data-action="mobile" aria-label="关闭导航">${icon("close")}</button>
      <div class="brand"><span class="brand-mark">H</span><div><div class="brand-name">HappyNewMah<span style="color:#8bb8fa">.</span></div><small>YOUR HERMES SPACE</small></div></div>
      <div class="nav-caption">${state.role === "admin" ? "ADMIN WORKSPACE" : "WORKSPACE"}</div>
      <nav class="nav-list">${(state.role === "admin"
        ? adminNavItems
        : navItems
      )
        .map(
          ([id, symbol, title]) =>
            `<button class="nav-item ${view === id ? "active" : ""}" data-action="nav" data-view="${id}" ${view === id ? 'aria-current="page"' : ""}>${icon(symbol)}${title}${id === "profiles" ? `<span class="count">${ownProfiles().length}</span>` : ""}</button>`,
        )
        .join("")}</nav>
      <div class="sidebar-bottom"><div class="side-note"><div class="mini-heading">${icon("sparkles")}给灵感，一个自己的空间</div><p>各自专注，也能彼此记得。<br>你的 Hermes，由你来定义。</p><button data-action="about">认识这个工作台 ${icon("arrow")}</button></div>
      <div class="account"><div class="avatar">${state.role === "admin" ? "AD" : "LY"}</div><div class="account-name">${state.role === "admin" ? "管理员" : esc(me().name)}<small>${state.role === "admin" ? "全平台管理空间" : "个人工作空间"}</small></div><button data-action="role" aria-label="切换演示身份" title="切换演示身份">${icon("swap")}</button></div></div>
    </aside><div class="scrim" data-action="mobile"></div>
    <div class="main"><header class="topbar"><button class="icon-button mobile-menu" data-action="mobile" aria-label="打开导航">${icon("menu")}</button><div class="breadcrumb"><span>我的空间</span>${icon("chevron")}<strong>${titleFor()}</strong></div><div class="top-actions"><form id="global-search" class="search-box">${icon("search")}<input name="query" aria-label="搜索 Profiles" placeholder="搜索你的 Profiles…" value="${esc(searchQuery)}"><kbd>↵</kbd></form><span class="demo-badge">DEMO</span><button class="icon-button bell" data-action="activities" aria-label="查看最近动态">${icon("bell")}</button><button class="avatar" style="border:0" data-action="role" aria-label="切换演示身份">${state.role === "admin" ? "AD" : "LY"}</button></div></header>
    <main class="content fade-in" id="main-content">${(content[view] || overview)()}<footer class="page-footer"><span><i class="dot"></i>本地演示数据 · 未连接 Hermes</span><span class="footer-brand">A little space. A lot of possibilities.</span><button class="text-button" data-action="reset" style="font-size:9px">重置演示 ${icon("swap")}</button></footer></main></div></div>`;
  if (view === "chat") scrollMessages();
}

function intro(eyebrow, title, subtitle, action = "") {
  return `<div class="page-intro"><div><div class="eyebrow">${eyebrow}</div><h1>${title}</h1><p>${subtitle}</p></div>${action}</div>`;
}
function stat(label, value, description, symbol, words = false) {
  return `<div class="stat"><div class="stat-top">${label}${icon(symbol)}</div><div class="stat-value ${words ? "words" : ""}">${value}</div><div class="stat-sub">${description}</div></div>`;
}
function stats(profiles, admin = false) {
  const connected = profiles.reduce(
    (count, p) => count + connectedChannelCount(p),
    0,
  );
  return `<section class="stats" aria-label="空间概览">${stat(admin ? "全部 Profiles" : "我的 Profiles", `${profiles.length}${admin ? "" : `<span>/ ${profileLimit()}</span>`}`, admin ? `来自 ${Object.keys(state.users).length} 位平台用户` : `还有 ${Math.max(0, profileLimit() - profiles.length)} 个可用位置`, "layers")}${stat("正在运行", profiles.filter((p) => p.running).length, '<i class="dot"></i>演示运行状态', "power")}${stat("已连接工具", connected, "随时从熟悉的地方开始", "link")}${stat(admin ? "平台用户" : "记忆模式", admin ? Object.keys(state.users).length : me().mode === "shared" ? "全部共享" : "全部独立", admin ? "Profile 上限由用户组配置" : me().mode === "shared" ? "共同记住，彼此启发" : "各自积累，保持专注", admin ? "users" : "memory", !admin)}</section>`;
}
function overview() {
  const profiles = ownProfiles();
  return (
    intro(
      "A SPACE FOR YOUR EVERYDAY",
      `你好，${esc(me().name)} <span class="greeting">☀</span>`,
      "让每一个 Hermes 各有所长，让每一个想法都有回响。",
      button(
        "创建 Profile",
        "create",
        "plus",
        "primary",
        profiles.length >= profileLimit() || !allowed("profileCreate")
          ? 'disabled title="用户组权限或 Profile 上限限制"'
          : "",
      ),
    ) +
    stats(profiles) +
    policyNotice() +
    `<section><div class="section-heading"><div class="section-title"><h2>我的 Profiles</h2><span class="hint">${profiles.length} / ${profileLimit()}</span></div><button class="text-button" data-action="nav" data-view="profiles">管理全部 ${icon("arrow")}</button></div><div class="profiles-grid">${profiles.map(profileCard).join("")}${profiles.length < profileLimit() ? newProfileCard() : ""}</div></section>
    <div class="lower-grid"><section class="panel memory-teaser"><div class="section-heading"><h2>记忆，由你决定</h2><span class="memory-pill">${icon(me().mode === "shared" ? "share" : "lock")}${me().mode === "shared" ? "全部共享" : "全部独立"}</span></div><p>${me().mode === "shared" ? "同一份记忆，让不同的专长彼此连接。<br>你名下的每个 Profile 都能接着了解你。" : "每个 Profile 都有自己的小小记忆宇宙。<br>也可以让它们共享所知，更完整地了解你。"}</p>${button("管理记忆空间", "nav", "arrow", "small", 'data-view="memory"')}${memoryDiagram()}<div class="memory-footnote">${icon("shield")}共享始终只发生在你名下的 Profiles 之间</div></section>
    <section class="panel"><div class="section-heading"><h2>最近动态</h2><button class="text-button" data-action="activities">查看全部 ${icon("arrow")}</button></div>${activityList(3)}</section></div>`
  );
}
function profileCard(p) {
  return `<article class="profile-card"><div class="profile-head">${profileIcon(p)}${status(p)}</div><h3>${esc(p.name)}</h3><p class="profile-description" title="${esc(p.description)}">${esc(p.description)}</p><div class="profile-detail">${icon("folder")}<code>/workspace/${esc(p.id.slice(0, 15))}</code></div><div class="profile-detail">${icon("memory")}${state.users[p.owner].mode === "shared" ? "共享记忆" : "独立记忆"}<span>·</span>${memoriesFor(p).length} 条记忆</div><div class="profile-tags"><span class="tag">${icon("globe")}Web</span>${visibleChannels(
    p,
  )
    .map(
      (id) =>
        `<span class="tag">${icon("link")}${platforms.find((c) => c.id === id)?.name || esc(id)}</span>`,
    )
    .join(
      "",
    )}</div><div class="profile-footer">${button("开始聊天", "chat", "chat", "small", `data-id="${esc(p.id)}" ${p.running ? "" : 'disabled title="请先启动 Profile"'}`)}<button class="icon-button" data-action="profile-channels" data-id="${esc(p.id)}" aria-label="管理 ${esc(p.name)} 的聊天工具" title="绑定聊天工具">${icon("link")}</button><button class="icon-button" data-action="toggle" data-id="${esc(p.id)}" aria-label="${p.running ? "停止" : "启动"} ${esc(p.name)}" title="${p.running ? "停止" : "启动"}">${icon("power")}</button><button class="icon-button" data-action="edit" data-id="${esc(p.id)}" aria-label="配置 ${esc(p.name)}" title="Profile 设置">${icon("settings")}</button></div></article>`;
}
function newProfileCard() {
  return `<button class="new-profile" data-action="create"><div class="add-orbit">${icon("plus")}</div><strong>留一个位置，给新的可能</strong><span>创建你的下一个 Hermes Profile<br>新的专长，新的工作空间</span><div class="quota" style="font-size:11px;letter-spacing:0">还可创建 ${Math.max(0, profileLimit() - ownProfiles().length)} 个</div></button>`;
}
function memoryDiagram() {
  const shared = me().mode === "shared";
  return `<div class="memory-diagram" aria-hidden="true"><svg viewBox="0 0 230 135"><path d="M55 80Q115 25 175 80" stroke="#bfd1ec" stroke-dasharray="3 5"/><ellipse cx="115" cy="85" rx="95" ry="35" stroke="#ced8e5" transform="rotate(-15 115 85)"/><ellipse cx="115" cy="85" rx="95" ry="35" stroke="#d7dee8" transform="rotate(20 115 85)"/><circle cx="59" cy="83" r="26" fill="#f4f7fb" stroke="#bdd2f1"/><rect x="49" y="73" width="20" height="20" rx="5" fill="#d2deef" stroke="none"/><path d="m54 83 4 4 7-9" stroke="#7faae5"/><circle cx="172" cy="67" r="26" fill="#f6f9fc" stroke="#d4d4df"/><path d="m167 62-5 5 5 5m9-10 5 5-5 5" stroke="#b0a4bf"/>${shared ? '<path d="m86 80 59-9" stroke="#76a3e4" stroke-width="2"/><circle cx="115" cy="75" r="12" fill="#e1e9f5" stroke="#76a3e4"/><path d="M110 75h10m-4-4 4 4-4 4" stroke="#5e8ac8"/>' : '<circle cx="121" cy="37" r="4" fill="#b4c3d7" stroke="none"/>'}<circle cx="192" cy="110" r="3" fill="#c0cbdb" stroke="none"/><circle cx="30" cy="43" r="2" fill="#c9d3e0" stroke="none"/></svg></div>`;
}
function activityList(limit = 30) {
  const items = state.activities
    .filter((a) => state.role === "admin" || a.owner === currentUser)
    .slice(0, limit);
  return `<div class="activity-list">${items.map((a) => `<div class="activity-row"><span class="activity-bullet">${icon(a.symbol)}</span><div class="activity-content"><strong>${esc(a.title)}</strong><small>${esc(visibleActivityDetail(a.detail))}</small></div><span class="activity-time">${esc(a.time)}</span></div>`).join("") || '<div class="empty">新的故事，还在等你开始。</div>'}</div>`;
}
function profilesPage() {
  const filtered = ownProfiles().filter(
    (p) =>
      (profileFilter === "all" ||
        p.running === (profileFilter === "running")) &&
      `${p.name} ${p.description}`
        .toLowerCase()
        .includes(searchQuery.toLowerCase()),
  );
  return (
    intro(
      "YOUR LITTLE TEAM",
      "各有所长，一起向前",
      "为不同的事情，留一个专注的空间。",
      button(
        "创建 Profile",
        "create",
        "plus",
        "primary",
        ownProfiles().length >= profileLimit() || !allowed("profileCreate")
          ? "disabled"
          : "",
      ),
    ) +
    `<div class="toolbar"><div class="filter-tabs">${[
      ["all", "全部"],
      ["running", "运行中"],
      ["stopped", "已停止"],
    ]
      .map(
        ([id, name]) =>
          `<button class="${profileFilter === id ? "active" : ""}" data-action="filter" data-filter="${id}">${name}</button>`,
      )
      .join(
        "",
      )}</div><span class="small-label">${searchQuery ? `搜索「${esc(searchQuery)}」 <button class="text-button" data-action="clear-search">清除</button>` : `已使用 ${ownProfiles().length} / ${profileLimit()} 个位置`}</span></div><div class="profiles-grid">${filtered.map(profileCard).join("")}${ownProfiles().length < profileLimit() && !searchQuery && profileFilter === "all" ? newProfileCard() : ""}</div>${!filtered.length ? '<div class="empty">没有找到符合条件的 Profile。</div>' : ""}`
  );
}
function memoryPage() {
  const p =
    ownProfiles().find((p) => p.id === selectedProfile) || ownProfiles()[0];
  const shared = me().mode === "shared";
  return (
    intro(
      "THINGS WORTH REMEMBERING",
      "把值得记住的，留下来",
      "一个设置，应用于你名下的所有 Profiles。",
    ) +
    `<div class="memory-layout"><section class="panel"><div class="section-heading"><h2>我的记忆模式</h2><span class="hint small-label">当前：${shared ? "全部共享" : "全部独立"}</span></div><div class="mode-options"><button class="mode-option ${!shared ? "selected" : ""}" data-action="memory-mode" data-mode="independent"><i class="radio"></i>${icon("lock")}<strong>全部独立</strong><p>各自记住，各自成长。<br>适合不同的角色和任务。</p></button><button class="mode-option ${shared ? "selected" : ""}" data-action="memory-mode" data-mode="shared"><i class="radio"></i>${icon("share")}<strong>全部共享</strong><p>共同积累，接续灵感。<br>让每个 Profile 都了解你。</p></button></div><div class="notice">${icon("shield")}<span>共享范围只限你名下的 Profiles。工作空间与聊天记录仍分别保留。切换前，你可以预览并确认记忆如何迁移。</span></div><p class="history-note">${shared ? "新创建的 Profile 会自动加入这份共享记忆。" : "新创建的 Profile 会从一份空白的独立记忆开始。"}</p></section><section class="panel"><div class="section-heading"><h2>${shared ? "我们的共同记忆" : "记忆一瞥"}</h2>${!shared ? profileSelect(ownProfiles(), p?.id, "memory-profile") : '<span class="tag">林一的共享空间</span>'}</div>${memoryItems(p ? memoriesFor(p) : [])}</section></div>`
  );
}
function memoryItems(memories) {
  return `<div class="memory-list">${memories.map((m) => `<div class="memory-item"><span class="tag">${esc(m.topic)}</span>${esc(m.value)}<small>来自 ${esc(m.source)} · 演示记忆</small></div>`).join("") || '<div class="empty">这片记忆空间，等待新的故事。</div>'}</div>`;
}
function profileSelect(profiles, selected, action) {
  return `<select class="profile-select" data-change="${action}" aria-label="选择 Profile">${profiles.map((p) => `<option value="${esc(p.id)}" ${p.id === selected ? "selected" : ""}>${state.role === "admin" ? `${esc(state.users[p.owner].name)} · ` : ""}${esc(p.name)}</option>`).join("")}</select>`;
}
function chatPage() {
  const profiles = ownProfiles();
  const p = profiles.find((p) => p.id === selectedProfile) || profiles[0];
  if (!p)
    return intro(
      "A CONVERSATION STARTS HERE",
      "聊聊你的新想法",
      "先为这段对话创建一个 Profile。",
      button("创建 Profile", "create", "plus", "primary"),
    );
  let session =
    p.sessions.find((s) => s.id === selectedSession) || p.sessions[0];
  selectedSession = session.id;
  const busy = pending?.sessionId === session.id;
  return (
    intro(
      "A CONVERSATION STARTS HERE",
      "一点想法，一段对话",
      "与懂你的 Hermes 一起，把事情向前推进。",
    ) +
    `<section class="chat-layout"><aside class="chat-sidebar">${button("新的对话", "new-chat", "plus", "small")}<div class="chat-section">选择 PROFILE</div>${profiles.map((profile) => `<button class="chat-profile ${p.id === profile.id ? "active" : ""}" data-action="select-chat" data-id="${esc(profile.id)}">${profileIcon(profile)}<span><strong>${esc(profile.name)}</strong><small>${profile.running ? "已就绪" : "已停止"}</small></span></button>`).join("")}<div class="chat-section" style="margin-top:25px">最近对话</div>${p.sessions
      .slice(0, 5)
      .map(
        (s) =>
          `<button class="chat-profile ${s.id === session.id ? "active" : ""}" data-action="session" data-id="${esc(s.id)}"><span style="color:#8494ab">${icon("chat")}</span><span><strong>${esc(s.title.slice(0, 14))}</strong><small>${s.messages.length} 条消息</small></span></button>`,
      )
      .join(
        "",
      )}</aside><div class="chat-main"><div class="chat-header"><div><strong>${esc(p.name)}</strong><small>${esc(p.model)} · ${me().mode === "shared" ? "共享记忆" : "独立记忆"}</small></div>${status(p)}</div><div class="messages" id="messages">${session.messages.length ? session.messages.map((message) => `<div class="message ${message.role}"><div class="avatar">${message.role === "user" ? "LY" : "H"}</div><div><div class="message-bubble">${esc(message.text)}</div>${message.role === "assistant" ? '<div class="message-label">演示回复 · 非真实模型生成</div>' : ""}</div></div>`).join("") : `<div class="chat-welcome">${profileIcon(p)}<h2>今天，想一起做点什么？</h2><p>我是你的${esc(p.name)}。<br>从一个问题，或一个还没成形的想法开始。</p><div class="suggestions"><button data-action="suggest" data-text="帮我整理一下今天的工作计划">${icon("check")}<br>整理今天的工作计划</button><button data-action="suggest" data-text="你记得我的哪些偏好？">${icon("memory")}<br>看看你记得哪些偏好</button></div></div>`}${busy ? '<div class="message assistant"><div class="avatar">H</div><div class="message-bubble">正在整理思路<span aria-label="生成中"> …</span></div></div>' : ""}</div><div class="composer-area"><form id="chat-form" class="composer"><textarea name="message" aria-label="发送消息" placeholder="${p.running ? `给${esc(p.name)}发一条消息…` : "先启动这个 Profile，再开始对话"}" maxlength="2000" ${!p.running || busy ? "disabled" : ""}></textarea><div class="composer-bottom"><span>${icon("sparkles")} ${p.running ? "Enter 发送，Shift + Enter 换行" : "Profile 已停止"}</span>${busy ? button("停止", "stop-chat", "stop", "small") : `<button class="button primary small" type="submit" ${p.running ? "" : "disabled"} aria-label="发送消息">发送 ${icon("arrow")}</button>`}</div></form><div class="composer-note">本地模拟对话 · 不会调用模型或发送任何外部请求</div></div></div></section>`
  );
}
function scrollMessages() {
  const element = document.querySelector("#messages");
  if (element) element.scrollTop = element.scrollHeight;
}
function adminPage() {
  const filtered = state.profiles.filter(
    (p) =>
      (adminOwner === "all" || p.owner === adminOwner) &&
      `${p.name} ${esc(state.users[p.owner].name)}`
        .toLowerCase()
        .includes(searchQuery.toLowerCase()),
  );
  return (
    intro(
      "A CLEAR VIEW OF EVERY SPACE",
      "每个空间，都在掌握之中",
      "查看归属与运行状态，为每一位用户照看好他们的 Hermes。",
      button("代用户创建", "create", "plus", "primary"),
    ) +
    stats(state.profiles, true) +
    `<section><div class="section-heading"><div class="section-title"><h2>全部 Profiles</h2><span class="hint">${state.profiles.length}</span></div><span class="small-label">管理员视角</span></div><form id="admin-filter" class="toolbar"><div class="admin-filter"><select class="profile-select" name="owner" aria-label="筛选用户"><option value="all">全部用户</option>${Object.entries(
      state.users,
    )
      .map(
        ([id, user]) =>
          `<option value="${id}" ${adminOwner === id ? "selected" : ""}>${esc(user.name)}</option>`,
      )
      .join(
        "",
      )}</select><input name="query" aria-label="搜索全部 Profiles" placeholder="搜索 Profile 或用户名" value="${esc(searchQuery)}"><button class="button small" type="submit">筛选</button></div></form><div class="table-wrap"><table><thead><tr><th>Profile</th><th>所属用户</th><th>运行状态</th><th>聊天工具</th><th>记忆模式</th><th>操作</th></tr></thead><tbody>${filtered
      .map(
        (p) =>
          `<tr><td><div class="table-profile">${profileIcon(p)}<div><strong>${esc(p.name)}</strong><small>${esc(p.id.slice(0, 16))}</small></div></div></td><td><span class="owner"><span class="avatar">${esc(state.users[p.owner].initials)}</span>${esc(state.users[p.owner].name)}</span></td><td>${status(p)}</td><td>${
            visibleChannels(p).length
              ? visibleChannels(p)
                  .map((id) => platforms.find((c) => c.id === id)?.name)
                  .join(" / ")
              : '<span style="color:#94a2b5">未绑定</span>'
          }</td><td><span class="tag">${state.users[p.owner].mode === "shared" ? "全部共享" : "全部独立"}</span></td><td><div class="table-actions">${button("查看", "inspect", "", "small", `data-id="${esc(p.id)}"`)}<button class="icon-button" data-action="toggle" data-id="${esc(p.id)}" aria-label="${p.running ? "停止" : "启动"} ${esc(p.name)}">${icon("power")}</button><button class="icon-button" data-action="edit" data-id="${esc(p.id)}" aria-label="配置 ${esc(p.name)}">${icon("settings")}</button></div></td></tr>`,
      )
      .join(
        "",
      )}</tbody></table>${!filtered.length ? '<div class="empty">没有找到符合条件的 Profile。</div>' : ""}</div><div class="notice">${icon("shield")}管理员可查看所有聊天与记忆、修改配置及启停删除。开启记忆共享仍需所有者授权。</div></section>`
  );
}

function showDialog(title, subtitle, body) {
  dialog.innerHTML = `<div class="dialog-head"><div><h2 id="dialog-title">${title}</h2><p>${subtitle}</p></div><button class="icon-button" data-action="close" aria-label="关闭">${icon("close")}</button></div><div class="dialog-body">${body}</div>`;
  if (!dialog.open) dialog.showModal();
}
dialog.addEventListener("close", () => {
  if (!dialog.open && dialog.querySelector("#binding-form"))
    dialog.innerHTML = "";
});
function closeDialog() {
  if (!migrationBusy) dialog.close();
}
const dialogFooter = (label, danger = false) =>
  `<div class="dialog-footer">${button("取消", "close")}<button class="button ${danger ? "danger" : "primary"}" type="submit">${label}</button></div>`;
function editDialog(id) {
  const p = id ? getProfile(id) : null;
  if (id && !p) return;
  if (!p && state.role === "user" && ownProfiles().length >= profileLimit())
    return toast(
      `当前用户组最多允许 ${profileLimit()} 个 Profiles，请先释放名额`,
    );
  const ownerField =
    !p && state.role === "admin"
      ? `<label class="form-field">所属用户<select name="owner">${Object.entries(
          state.users,
        )
          .map(
            ([id, user]) =>
              `<option value="${id}">${esc(user.name)} · ${state.profiles.filter((p) => p.owner === id).length} / ${profileLimit(id)}</option>`,
          )
          .join("")}</select></label>`
      : "";
  showDialog(
    p ? "让它更像你的搭档" : "为新的可能，留一个位置",
    p
      ? `配置 ${esc(p.name)} · 设置保存在当前浏览器`
      : "一个独立的 Profile，一片自己的工作空间。",
    `<form id="profile-form" data-id="${p?.id || ""}">${ownerField}<label class="form-field">Profile 名称<input name="name" placeholder="例如：学习伙伴" value="${esc(p?.name || "")}" maxlength="20" required autofocus></label><label class="form-field">一句话介绍<input name="description" placeholder="想和这个 Hermes 一起做些什么？" value="${esc(p?.description || "")}" maxlength="60"></label><label class="form-field">模型偏好<select name="model">${["默认模型", "推理模型", "快速模型"].map((model) => `<option ${p?.model === model ? "selected" : ""}>${model}</option>`).join("")}</select></label><div class="notice">${icon("folder")}工作空间将独立分配；记忆模式遵循所属用户的统一设置。此 Demo 不会创建实际 Hermes 进程。</div>${p ? `<div style="margin-top:20px;display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px">${button("查看工作空间", "workspace", "folder", "small", `data-id="${esc(p.id)}"`)}${button("聊天工具", "profile-channels", "link", "small", `data-id="${esc(p.id)}"`)}${button("删除 Profile", "delete", "trash", "danger small", `data-id="${esc(p.id)}"`)}</div>` : ""}${dialogFooter(p ? "保存配置" : "创建 Profile")}</form>`,
  );
}
function memoryGroups() {
  const groups = new Map();
  ownProfiles()
    .flatMap((p) => p.memories)
    .forEach((memory) => {
      if (!groups.has(memory.topic)) groups.set(memory.topic, []);
      if (!groups.get(memory.topic).some((item) => item.value === memory.value))
        groups.get(memory.topic).push(memory);
    });
  return [...groups.entries()];
}
function memoryDialog(mode) {
  if (state.role !== "user") return;
  if (me().mode === mode) return toast("所有 Profiles 已经使用这个记忆模式");
  if (!ownProfiles().length) return toast("请先创建一个 Profile");
  memoryPreview = memoryGroups();
  const shared = mode === "shared";
  const conflicts = memoryPreview.filter(
    ([, options]) => options.length > 1,
  ).length;
  showDialog(
    shared ? "让它们，开始共同记得" : "给每个 Profile 一份共同的起点",
    "预览这次切换，再决定是否继续。",
    `<form id="memory-form" data-mode="${mode}"><div class="dialog-summary">${shared ? `将 ${ownProfiles().length} 个 Profile 的记忆合并为 <strong>${memoryPreview.length} 条共享记忆</strong>。<br>检测到 ${conflicts} 项内容差异，请选择要保留的版本。` : `将当前 <strong>${me().shared.length} 条共享记忆</strong>复制给每个 Profile。<br>复制完成后，各自的新记忆不再互通。`}</div>${shared ? memoryPreview.map(([topic, options], index) => (options.length > 1 ? `<label class="form-field">${esc(topic)} · 内容差异<select name="conflict-${index}" required><option value="">请选择保留哪个版本</option>${options.map((m, i) => `<option value="${i}">${esc(m.value)}（${esc(m.source)}）</option>`).join("")}</select></label>` : `<div class="memory-item" style="margin-top:9px"><span class="tag">${esc(topic)}</span>${esc(options[0].value)}</div>`)).join("") : ""}<label class="check-label"><input type="checkbox" required><span>${shared ? "我同意名下所有 Profiles 共同读写这份记忆。" : "我确认复制当前共享记忆，并切换为全部独立。"}工作空间和聊天记录不合并。</span></label>${dialogFooter(shared ? "确认合并并共享" : "复制并切换为独立")}</form>`,
  );
}
function inspectDialog(id) {
  const p = getProfile(id);
  if (!p || state.role !== "admin") return;
  notify(`管理员查看了 ${p.name}`, "shield", p.owner, "审计 · 查看聊天与记忆");
  showDialog(
    esc(p.name),
    `所属用户：${esc(state.users[p.owner].name)} · 管理员只读查看`,
    `<div class="dialog-summary">${status(p)} <span class="tag">${state.users[p.owner].mode === "shared" ? "全部共享" : "全部独立"}</span><br>已绑定：${
      visibleChannels(p)
        .map((id) => platforms.find((c) => c.id === id)?.name)
        .join("、") || "暂无"
    }</div><h3 style="font-size:13px;margin-top:23px">记忆内容</h3>${memoryItems(memoriesFor(p))}<h3 style="font-size:13px;margin-top:23px">聊天记录</h3>${
      p.sessions
        .filter((s) => s.messages.length)
        .map(
          (s) =>
            `<div class="history-note">${esc(s.title)}</div>${s.messages.map((m) => `<div class="memory-item" style="margin-top:8px"><strong>${m.role === "user" ? "用户" : "Hermes"}：</strong>${esc(m.text)}</div>`).join("")}`,
        )
        .join("") || '<div class="empty">还没有聊天记录。</div>'
    }<div class="dialog-footer">${button("配置 Profile", "edit", "settings", "", `data-id="${esc(p.id)}"`)}${button("完成", "close", "", "primary")}</div>`,
  );
}

document.addEventListener("click", (event) => {
  const target = event.target.closest("[data-action]");
  if (!target || target.disabled || migrationBusy) return;
  const { action, id, platform, mode } = target.dataset;
  const p = id ? getProfile(id) : null;
  if (handleGovernanceAction(action, target.dataset)) return;
  if (handleChannelAction(action, target.dataset)) return;
  if (!governanceActionAllowed(action, p, mode)) return;
  switch (action) {
    case "nav":
      navigate(target.dataset.view);
      break;
    case "mobile":
      mobileOpen = !mobileOpen;
      render();
      break;
    case "close":
      closeDialog();
      break;
    case "create":
      editDialog();
      break;
    case "edit":
      if (p) editDialog(id);
      break;
    case "toggle":
      if (!p) break;
      p.running = !p.running;
      if (!p.running && pending?.profileId === p.id) cancelReply(false);
      notify(`${p.name}已${p.running ? "启动" : "停止"}`, "power", p.owner);
      render();
      toast(`${p.name}已${p.running ? "启动" : "停止"}（模拟）`);
      break;
    case "chat":
      if (!p || !p.running || p.owner !== currentUser || state.role !== "user")
        break;
      selectedProfile = id;
      selectedSession = "";
      navigate("chat");
      break;
    case "select-chat":
      if (!p || p.owner !== currentUser) break;
      selectedProfile = id;
      selectedSession = "";
      render();
      break;
    case "session":
      if (!getProfile(selectedProfile)?.sessions.some((s) => s.id === id))
        break;
      selectedSession = id;
      render();
      break;
    case "new-chat": {
      const profile = getProfile(selectedProfile);
      if (!profile || state.role !== "user") break;
      const session = { id: uid(), title: "新的对话", messages: [] };
      profile.sessions.unshift(session);
      selectedSession = session.id;
      save();
      render();
      break;
    }
    case "stop-chat":
      cancelReply();
      break;
    case "suggest": {
      const input = document.querySelector("#chat-form textarea");
      if (!input || input.disabled) {
        toast("请先启动 Profile");
        break;
      }
      input.value = target.dataset.text;
      input.focus();
      break;
    }
    case "filter":
      profileFilter = target.dataset.filter;
      render();
      break;
    case "clear-search":
      searchQuery = "";
      render();
      break;
    case "memory-mode":
      memoryDialog(mode);
      break;
    case "bind":
      bindDialog(id, platform);
      break;
    case "unbind":
      if (!p || !platforms.some((c) => c.id === platform)) break;
      p.channels = p.channels.filter((item) => item !== platform);
      notify(`${p.name}已解除聊天工具绑定`, "link", p.owner);
      closeDialog();
      render();
      toast("演示绑定已解除");
      break;
    case "inspect":
      inspectDialog(id);
      break;
    case "activities":
      showDialog("最近动态", "每一个小进展，都值得被看见。", activityList());
      break;
    case "workspace":
      if (!p) break;
      showDialog(
        "自己的工作空间",
        `${esc(p.name)} · 示例目录，只读展示`,
        `<div class="file-preview">/workspace/${esc(p.id)}\n├── projects/\n│   └── README.md\n├── notes/\n└── files/</div><div class="notice">${icon("folder")}这是用于展示的目录结构，不会读取系统文件。真实 workspace 的创建和权限隔离将在后续实现。</div>`,
      );
      break;
    case "delete":
      if (!p) break;
      showDialog(
        "和这个空间告别？",
        `删除 ${esc(p.name)} 后，将释放一个 Profile 名额。`,
        `<form id="delete-form" data-id="${esc(p.id)}"><div class="dialog-summary">将删除这个 Profile 的演示配置、独立记忆与聊天记录。${state.users[p.owner].mode === "shared" ? "<br><strong>用户的共享记忆区会保留。</strong>" : ""}</div><label class="form-field">输入「${esc(p.name)}」确认删除<input name="confirmation" required autocomplete="off" placeholder="输入完整名称"></label>${dialogFooter("确认删除", true)}</form>`,
      );
      break;
    case "role":
      showDialog(
        "换个视角，看看这个空间",
        "仅切换演示界面；这里没有真实登录或权限认证。",
        `<button class="switch-role ${state.role === "user" ? "selected" : ""}" data-action="set-role" data-role="user">${icon("leaf")}<span><strong>林一 · 普通用户</strong><small>管理自己的 Profiles、聊天工具和记忆</small></span></button><button class="switch-role ${state.role === "admin" ? "selected" : ""}" data-action="set-role" data-role="admin">${icon("shield")}<span><strong>管理员</strong><small>总览全部用户，管理运行状态并查看内容</small></span></button>`,
      );
      break;
    case "set-role":
      cancelReply(false);
      state.role = target.dataset.role;
      searchQuery = "";
      save();
      closeDialog();
      navigate(state.role === "admin" ? "admin" : "overview");
      break;
    case "about":
      showDialog(
        "给每个 Hermes，一个自己的空间",
        "HappyNewMah · 交互设计 Demo",
        `<div class="dialog-summary">每位用户的 Profile 上限由所属用户组决定。<br>各自拥有工作空间，也能共享同一份记忆。<br>网页或聊天工具，都可以是对话的起点。</div><div class="notice">${icon("sparkles")}当前使用本地演示数据，模拟聊天与操作。没有连接 Hermes、外部聊天工具或真实用户账户；请勿填写敏感内容。</div><div class="dialog-footer">${button("切换体验视角", "role", "swap", "primary")}</div>`,
      );
      break;
    case "reset":
      showDialog(
        "回到最初的工作台",
        "清除本次演示中的更改，恢复示例 Profiles 和聊天。",
        `<form id="reset-form"><div class="dialog-summary">只重置本浏览器的 Demo 数据，不影响任何真实 Hermes 配置。</div>${dialogFooter("重置演示")}</form>`,
      );
      break;
  }
});

document.addEventListener("change", (event) => {
  if (event.target.dataset.change) {
    const p = getProfile(event.target.value);
    if (!p) return;
    selectedProfile = p.id;
    render();
  }
});
dialog.addEventListener("cancel", (event) => {
  if (migrationBusy) event.preventDefault();
});
dialog.addEventListener("click", (event) => {
  if (event.target === dialog) {
    const box = dialog.getBoundingClientRect();
    if (
      event.clientX < box.left ||
      event.clientX > box.right ||
      event.clientY < box.top ||
      event.clientY > box.bottom
    )
      closeDialog();
  }
});
document.addEventListener("keydown", (event) => {
  if (
    event.target.matches("#chat-form textarea") &&
    event.key === "Enter" &&
    !event.shiftKey &&
    !event.isComposing
  ) {
    event.preventDefault();
    event.target.form.requestSubmit();
  }
});
document.addEventListener("submit", (event) => {
  const form = event.target;
  event.preventDefault();
  if (migrationBusy) return;
  const data = new FormData(form);
  if (handleGovernanceSubmit(form, data)) return;
  if (handleChannelSubmit(form, data)) return;
  if (form.id === "global-search") {
    searchQuery = String(data.get("query")).trim();
    profileFilter = "all";
    navigate(state.role === "admin" ? "admin" : "profiles");
  } else if (form.id === "admin-filter") {
    searchQuery = String(data.get("query")).trim();
    adminOwner = String(data.get("owner"));
    render();
  } else if (form.id === "profile-form") {
    if (!requirePermission(form.dataset.id ? "profileEdit" : "profileCreate"))
      return;
    const name = String(data.get("name")).trim();
    if (!name) return toast("给这个 Profile 起个名字吧");
    const id = form.dataset.id;
    const p = id ? getProfile(id) : null;
    if (id && !p) return;
    const owner =
      p?.owner ||
      (state.role === "admin" ? String(data.get("owner")) : currentUser);
    if (!state.users[owner]) return;
    if (
      !p &&
      state.profiles.filter((profile) => profile.owner === owner).length >=
        profileLimit(owner)
    )
      return toast(
        `该用户组最多允许 ${profileLimit(owner)} 个 Profiles，请先释放名额`,
      );
    if (!p && !state.users[owner].active)
      return toast("该用户已停用，不能创建 Profile");
    if (
      state.profiles.some(
        (profile) =>
          profile.id !== id && profile.owner === owner && profile.name === name,
      )
    )
      return toast("已经有同名 Profile，换一个名字吧");
    const changes = {
      name,
      description:
        String(data.get("description")).trim() || "新的专长，新的可能。",
      model: String(data.get("model")),
    };
    if (p) Object.assign(p, changes);
    else
      state.profiles.push({
        ...changes,
        id: `p-${uid().slice(0, 8)}`,
        owner,
        symbol: "book",
        style: "blue",
        running: allowed("profileRun", owner),
        channels: [],
        memories: [],
        sessions: [{ id: uid(), title: "新的对话", messages: [] }],
      });
    notify(
      `${name}${p ? "的配置已更新" : "已创建"}`,
      p ? "settings" : "plus",
      owner,
    );
    closeDialog();
    render();
    toast(p ? "演示配置已保存" : "新的 Profile 已就绪（模拟）");
  } else if (form.id === "delete-form") {
    if (!requirePermission("profileDelete")) return;
    const p = getProfile(form.dataset.id);
    if (!p) return;
    if (String(data.get("confirmation")) !== p.name)
      return toast("名称不匹配，请输入完整的 Profile 名称");
    if (pending?.profileId === p.id) cancelReply(false);
    state.profiles = state.profiles.filter((profile) => profile.id !== p.id);
    notify(`${p.name}已删除`, "trash", p.owner);
    closeDialog();
    render();
    toast("Profile 已删除，名额已释放");
  } else if (form.id === "memory-form") {
    if (state.role !== "user") return;
    const mode = form.dataset.mode;
    if (mode === "shared" && !requirePermission("memoryShare")) return;
    if (!["shared", "independent"].includes(mode) || me().mode === mode) return;
    const merged = [];
    if (mode === "shared") {
      for (let index = 0; index < memoryPreview.length; index++) {
        const options = memoryPreview[index][1];
        const selection =
          options.length === 1 ? 0 : Number(data.get(`conflict-${index}`));
        if (!options[selection]) return toast("请处理所有记忆内容差异");
        merged.push({ ...options[selection] });
      }
    }
    cancelReply(false);
    migrationBusy = true;
    showDialog(
      "正在整理这份记忆",
      "正在当前浏览器中模拟迁移。",
      '<div class="migration-line"><span>保存快照 → 迁移记忆 → 统一切换</span></div><div class="progress-track"><div class="progress-fill"></div></div>',
    );
    setTimeout(() => {
      const snapshot = {
        mode: me().mode,
        shared: structuredClone(me().shared),
        profiles: ownProfiles().map((p) => ({
          id: p.id,
          memories: structuredClone(p.memories),
        })),
      };
      me().snapshot = snapshot;
      if (mode === "shared") me().shared = merged;
      else
        ownProfiles().forEach((p) => {
          p.memories = structuredClone(me().shared);
        });
      me().mode = mode;
      migrationBusy = false;
      notify(
        `记忆已切换为${mode === "shared" ? "全部共享" : "全部独立"}`,
        "memory",
      );
      closeDialog();
      render();
      toast("全部 Profiles 已同步切换记忆模式");
    }, 1500);
  } else if (form.id === "chat-form") {
    sendMessage(String(data.get("message") || "").trim());
  } else if (form.id === "reset-form") {
    cancelReply(false);
    state = seed();
    initializeGovernance(state);
    usageOwner = currentUser;
    usageWindow = "7d";
    userFilter = "all";
    save();
    selectedProfile = "daily";
    selectedSession = "";
    searchQuery = "";
    profileFilter = "all";
    adminOwner = "all";
    closeDialog();
    navigate("overview");
    toast("已恢复最初的演示数据");
  }
});

function sendMessage(text) {
  if (!text || state.role !== "user") return;
  const p = ownProfiles().find((profile) => profile.id === selectedProfile);
  const session = p?.sessions.find((s) => s.id === selectedSession);
  if (!p?.running || !session) return toast("请先启动 Profile");
  if (pending) return toast("另一段演示回复正在生成，请稍候");
  const meter = makeUsageRecord(p.owner, p.id, {
    input: 800 + text.length * 2,
    output: 256,
    cacheRead: 0,
    cacheWrite: 0,
  });
  const blocked = callBlocked(p.owner, meter);
  if (blocked) return toast(blocked);
  session.messages.push({ role: "user", text });
  if (session.title === "新的对话") session.title = text.slice(0, 16);
  const memory = memoriesFor(p)
    .map((m) => `• ${m.topic}：${m.value}`)
    .join("\n");
  const reply = /记忆|记得|偏好/.test(text)
    ? `在${me().mode === "shared" ? "我们的共享" : "我的独立"}记忆里，我记得这些：\n\n${memory || "这里还没有记忆，一切才刚刚开始。"}\n\n你可以在「记忆空间」体验独立与共享模式的区别。`
    : /代码|开发|项目/.test(text)
      ? "我们可以把这个想法拆成三个小步骤：\n\n1. 明确要解决的问题和使用场景。\n2. 做出最小可用版本，先把核心流程走通。\n3. 用实际体验验证，再逐步补充细节。\n\n这是一个本地模拟回复，用来体验对话流程。"
      : `收到，我们一起把这件事理清楚。\n\n先确定今天最重要的一件事，再把它拆成两到三个可以完成的小步骤。为每一步留出专注的时间，也留一点空间给新的想法。\n\n「${text.slice(0, 80)}」已经记在本次对话中。\n\n这是本地模拟回复，正式版本将由你的 Hermes 回答。`;
  pending = {
    usage: meter,
    profileId: p.id,
    sessionId: session.id,
    timer: setTimeout(() => {
      session.messages.push({ role: "assistant", text: reply });
      settleUsage(meter);
      pending = null;
      save();
      if (view === "chat") render();
    }, 1100),
  };
  save();
  render();
}
function cancelReply(showToast = true) {
  if (!pending) return;
  clearTimeout(pending.timer);
  const p = state.profiles.find((profile) => profile.id === pending.profileId);
  const session = p?.sessions.find(
    (session) => session.id === pending.sessionId,
  );
  session?.messages.push({ role: "assistant", text: "本次演示回复已停止。" });
  if (pending.usage) {
    const record = pending.usage;
    settleUsage(
      makeUsageRecord(
        record.owner,
        record.profileId,
        { ...record, output: 0 },
        {
          id: record.id,
          groupId: record.groupId,
          profileName: record.profileName,
          status: "已中止",
        },
      ),
    );
  }
  pending = null;
  save();
  if (showToast) {
    render();
    toast("已停止生成");
  }
}

save();
render();

// Refresh rolling-window totals without interrupting a form or a chat.
setInterval(() => {
  if (
    view === "usage" &&
    !dialog.open &&
    document.visibilityState === "visible"
  )
    render();
}, 30000);
