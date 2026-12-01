"use strict";

const channelDocRoot =
  "https://hermes-agent.nousresearch.com/docs/user-guide/messaging/";
const domesticPlatforms = [
  {
    id: "feishu",
    name: "飞书",
    caption: "机器人长连接，接续工作中的每个想法",
    color: "#eaf0ff",
    ink: "#7192cb",
    icon: "send",
    doc: "feishu",
    method: "WebSocket 长连接",
    fields: [
      ["appId", "App ID", "cli_demo_app"],
      ["secret", "App Secret", "demo-secret", true],
    ],
    features: ["私聊 / 群聊", "图片与文件"],
    note: "国内版飞书；创建应用后需启用机器人、配置事件权限并发布。也支持扫码创建与 Webhook，本原型先展示手动长连接配置。",
  },
  {
    id: "dingtalk",
    name: "钉钉",
    caption: "Stream 模式，连接日常工作协作",
    color: "#e8f0fc",
    ink: "#749cc8",
    icon: "send",
    doc: "dingtalk",
    method: "Stream 长连接",
    fields: [
      ["clientId", "Client ID / AppKey", "demo-app-key"],
      ["secret", "Client Secret / AppSecret", "demo-secret", true],
    ],
    features: ["私聊 / 群聊", "Stream 模式"],
    note: "在钉钉开发者后台启用机器人并选择 Stream 模式，无需公网回调地址。官方也提供扫码配置路径。",
  },
  {
    id: "wecom",
    name: "企业微信 · 机器人",
    caption: "AI Bot 长连接，融入企业沟通",
    color: "#e9f4ed",
    ink: "#679c80",
    icon: "chat",
    doc: "wecom",
    method: "AI Bot WebSocket",
    fields: [
      ["botId", "Bot ID", "demo-bot-id"],
      ["secret", "Bot Secret", "demo-secret", true],
    ],
    features: ["机器人", "无需公网回调"],
    note: "使用企业微信 AI Bot 的 Bot ID 与 Secret，不是普通群机器人的单向 Webhook。官方还支持扫码创建机器人。",
  },
  {
    id: "wecom_callback",
    name: "企业微信 · 自建应用",
    caption: "通过加密回调，连接企业自建应用",
    color: "#e9f4ed",
    ink: "#679c80",
    icon: "shield",
    doc: "wecom-callback",
    method: "HTTPS 加密回调",
    fields: [
      ["corpId", "Corp ID", "ww_demo_corp"],
      ["agentId", "Agent ID", "1000002"],
      ["secret", "Corp Secret", "demo-secret", true],
      ["token", "回调 Token", "demo-token", true],
      ["aesKey", "EncodingAESKey（43 位）", "D".repeat(43), true],
    ],
    features: ["自建应用", "需要公网 HTTPS"],
    note: "需配置公网 HTTPS 回调地址并完成验证。此接入与机器人模式不同，官方目前注明入站消息以文本为主。",
  },
  {
    id: "weixin",
    name: "微信",
    caption: "扫码连接 iLink Bot，随时开始私聊",
    color: "#e9f6ed",
    ink: "#69a681",
    icon: "chat",
    doc: "weixin",
    method: "iLink 扫码授权",
    fields: [],
    features: ["扫码登录", "以私聊为主"],
    note: "授权连接的是 iLink Bot 身份；普通微信群消息通常无法送达，不能保证普通群聊可用。Demo 只演示授权步骤，不生成真实登录二维码。",
  },
  {
    id: "qqbot",
    name: "QQ",
    caption: "通过官方机器人 API 连接 QQ",
    color: "#e8f2fc",
    ink: "#6697c2",
    icon: "chat",
    doc: "qqbot",
    method: "官方 Bot API v2",
    fields: [
      ["appId", "App ID", "demo-qq-app"],
      ["secret", "App Secret", "demo-secret", true],
    ],
    features: ["私聊 / 群 @", "官方机器人"],
    note: "需要 QQ 开放平台机器人应用及对应消息权限。测试可使用沙箱；正式接入需按平台要求发布。",
  },
  {
    id: "yuanbao",
    name: "元宝",
    caption: "连接有机器人权限的元宝工作空间",
    color: "#edf0fc",
    ink: "#7d86be",
    icon: "sparkles",
    doc: "yuanbao",
    method: "WebSocket 机器人",
    fields: [
      ["appId", "APP_ID", "demo-yuanbao-app"],
      ["secret", "APP_SECRET", "demo-secret", true],
    ],
    features: ["私聊 / 群聊", "需机器人权限"],
    note: "需要具备机器人创建权限并取得 APP_ID 与 APP_SECRET；具体账号资格与服务端点须在实际环境验证。",
  },
];

function visibleChannels(p) {
  return (p.channels || []).filter((id) =>
    domesticPlatforms.some((c) => c.id === id),
  );
}
function bindingConfig(p, id) {
  return (
    p.channelSettings?.[id] || {
      enabled: true,
      verified: true,
      allowlist: "demo-owner",
      credentialsConfigured: true,
    }
  );
}
function bindingStatus(p, id) {
  if (!p.channels.includes(id)) return "未绑定";
  const cfg = bindingConfig(p, id);
  if (!cfg.enabled) return "已停用";
  if (!p.running) return "服务已停止";
  return cfg.verified ? "模拟已连接" : "待测试连接";
}
function connectedChannelCount(p) {
  return visibleChannels(p).filter(
    (id) => bindingStatus(p, id) === "模拟已连接",
  ).length;
}
function channelLabel(source) {
  return [
    "Telegram",
    "Discord",
    "Slack",
    "WhatsApp",
    "Signal",
    "Lark",
  ].includes(source)
    ? "其他渠道"
    : source;
}

function channelsPage() {
  const profiles = visibleProfiles(),
    p = profiles.find((p) => p.id === selectedProfile) || profiles[0];
  return (
    intro(
      "CONNECT YOUR PROFILE",
      "让 Hermes，来到你常用的聊天工具",
      "为每个 Profile 单独配置绑定、访问范围与连接状态。",
      p ? profileSelect(profiles, p.id, "channel-profile") : "",
    ) +
    (p
      ? `
    <div class="channel-context"><div class="table-profile">${profileIcon(p)}<div><strong>${esc(p.name)}</strong><small>${state.role === "admin" ? `${esc(state.users[p.owner].name)} · ` : ""}${visibleChannels(p).length} 个国内工具已绑定</small></div></div>${status(p)}<span class="small-label">配置属于当前 Profile</span></div>
    <div class="channel-grid">${domesticPlatforms
      .map((c) => {
        const bound = p.channels.includes(c.id),
          stateLabel = bindingStatus(p, c.id),
          connected = stateLabel === "模拟已连接";
        return `<article class="channel-card"><div class="channel-card-heading"><div class="channel-logo" style="background:${c.color};color:${c.ink}">${icon(c.icon)}</div><span class="tag">${esc(c.method)}</span></div><h3>${c.name}</h3><p>${c.caption}</p><div class="channel-capabilities">${c.features.map((feature) => `<span class="tag">${feature}</span>`).join("")}</div><div class="channel-meta"><span>${bound ? "演示配置已保存" : "尚未配置"}</span><span class="status ${connected ? "" : "off"}"><i class="dot ${connected ? "" : "gray"}"></i>${stateLabel}</span></div>${button(bound ? "管理绑定" : "开始绑定向导", "bind", bound ? "settings" : "plus", bound ? "" : "soft", `data-platform="${c.id}" data-id="${esc(p.id)}"`)}<a class="channel-doc" href="${channelDocRoot + c.doc}" target="_blank" rel="noopener noreferrer">查看官方接入说明 ${icon("arrow")}</a></article>`;
      })
      .join(
        "",
      )}</div><div class="notice">${icon("shield")}当前仅显示国内聊天工具。此 Demo 可操作配置、授权演示、连接测试和解绑，尚未写入 Hermes 或连接外部平台。</div>`
      : '<div class="panel empty">先创建一个 Profile，再为它连接聊天工具。</div>')
  );
}
function channelFields(c, p, bound) {
  if (c.id === "weixin")
    return `<div class="authorization-demo"><div class="authorization-symbol">${icon("shield")}</div><strong>微信扫码授权</strong><p>正式版本将展示授权二维码，并等待手机确认。<br>当前为流程预览，请勾选下方选项模拟授权。</p><label class="check-label"><input type="checkbox" name="qrAuthorized" ${bound ? "checked" : ""} required>模拟已在手机上确认授权</label></div>`;
  return `<div class="binding-fields">${c.fields.map(([key, label, value, secret]) => `<label class="form-field">${label}<input name="channel-${key}" type="${secret ? "password" : "text"}" value="${secret ? "" : esc(bindingConfig(p, c.id).fields?.[key] || "")}" placeholder="${bound && secret ? "已配置 · 留空保持演示状态" : `演示：${value}`}" ${!bound ? "required" : ""} maxlength="${key === "aesKey" ? 43 : 160}" ${key === "aesKey" ? 'minlength="43"' : ""} autocomplete="off" spellcheck="false"></label>`).join("")}</div>`;
}
// Platform-specific preparation follows the linked Hermes setup documentation.
const channelGuides = {
  feishu: {
    title: "准备飞书机器人应用",
    steps: [
      "在飞书开放平台创建企业自建应用，启用机器人能力。",
      "申请消息收发权限，订阅消息接收事件，选择长连接模式。",
      "发布应用版本并完成审批，在凭证页找到 App ID 和 App Secret。",
    ],
    credential: "打开应用的「凭证与基础信息」，复制 App ID 和 App Secret。",
    access: "填写飞书用户的 Open ID（通常以 ou_ 开头），不是昵称。",
    ready: "机器人已启用，权限、事件和应用版本已配置",
    console: "https://open.feishu.cn/",
    scan: true,
  },
  dingtalk: {
    title: "准备钉钉机器人",
    steps: [
      "在钉钉开发者后台创建应用，添加机器人能力。",
      "将消息接收模式设为 Stream，按平台要求发布机器人。",
      "在应用凭证页取得 Client ID / AppKey 和对应 Secret。",
    ],
    credential:
      "在应用凭证中复制 Client ID（AppKey）及 Client Secret（AppSecret）。",
    access: "填写钉钉发送者的用户 ID；不要填写群名称或显示昵称。",
    ready: "机器人和 Stream 模式已准备好",
    console: "https://open-dev.dingtalk.com/",
    scan: true,
  },
  wecom: {
    title: "准备企业微信 AI 机器人",
    steps: [
      "使用有管理权限的企业微信账号创建 AI Bot。",
      "选择长连接接入，取得机器人的 Bot ID 和 Secret。",
      "确认目标成员可使用机器人；普通群机器人的 Webhook 地址不能用于此处。",
    ],
    credential: "在 AI Bot 的凭证页复制 Bot ID 和 Secret。",
    access: "填写企业微信成员 User ID，不是成员姓名。",
    ready: "已取得 AI Bot 的长连接凭证",
    console: "https://work.weixin.qq.com/",
    scan: true,
  },
  wecom_callback: {
    title: "准备企业微信自建应用",
    steps: [
      "在企业微信管理后台创建自建应用，设置成员可见范围。",
      "记录企业 Corp ID、应用 Agent ID 和应用 Secret。",
      "在接收消息设置中准备 Token 和 EncodingAESKey；正式接入需由管理员提供公网 HTTPS 回调并完成验证。",
    ],
    credential:
      "Corp ID 来自企业信息；Agent ID 和 Secret 来自应用详情。回调 Token 与 43 位 AES Key 来自接收消息设置。",
    access:
      "填写可使用应用的企业成员 User ID，并确认应用可见范围包含这些成员。",
    ready: "已了解自建应用和公网回调的准备要求",
    console: "https://work.weixin.qq.com/",
  },
  weixin: {
    title: "准备微信扫码授权",
    steps: [
      "准备可扫码并确认登录的微信手机端。",
      "正式接入时，由 Hermes 请求授权二维码，手机扫码并确认。",
      "连接的是 iLink Bot 身份，以私聊为主；普通微信群消息通常无法送达。",
    ],
    credential:
      "正式版本会等待扫码、手机确认，并由服务端保存授权信息。当前只演示授权状态。",
    access:
      "填写发送给 iLink Bot 的消息所对应的用户 ID；登录二维码不是邀请其他用户的入口。",
    ready: "已了解微信授权方式和普通群聊限制",
  },
  qqbot: {
    title: "准备 QQ 官方机器人",
    steps: [
      "在 QQ 开放平台注册机器人应用。",
      "按用途开启私聊、群 @ 或频道消息权限。",
      "获取 App ID 和 App Secret；先配置沙箱测试成员，正式使用需完成发布。",
    ],
    credential:
      "从机器人应用详情复制 App ID 与 App Secret，并选择此次接入环境。",
    access:
      "填写机器人收到的发送者 ID；平台场景可能使用 OpenID，不要直接使用昵称或假定普通 QQ 号有效。",
    ready: "已准备机器人凭证与测试成员",
    console: "https://q.qq.com/",
  },
  yuanbao: {
    title: "准备元宝机器人权限",
    steps: [
      "确认账号或工作空间具有创建机器人的权限。",
      "按所在环境的机器人管理入口创建机器人。",
      "向平台管理员确认 APP_ID、APP_SECRET 与可用接入环境。",
    ],
    credential:
      "填写机器人管理入口提供的 APP_ID 和 APP_SECRET；权限及服务端点需在实际部署时确认。",
    access: "填写平台提供的发送者用户 ID，具体格式由所在接入环境确认。",
    ready: "已确认机器人权限与凭证来源",
  },
};

function bindDialog(id, platformId) {
  const p = getProfile(id);
  if (!p) return;
  if (p.channels.includes(platformId)) manageBindingDialog(id, platformId);
  else channelWizard(id, platformId);
}

function channelWizard(id, platformId) {
  const p = getProfile(id),
    c = domesticPlatforms.find((c) => c.id === platformId);
  if (!p || !c || !requirePermission("channels")) return;
  const g = channelGuides[c.id],
    bound = p.channels.includes(c.id),
    cfg = bindingConfig(p, c.id);
  const attrs = `data-id="${esc(p.id)}" data-platform="${c.id}"`;
  showDialog(
    `${c.name} · 绑定向导`,
    `${esc(p.name)} · 仅配置当前 Profile`,
    `
    <form id="binding-form" ${attrs} data-wizard="true" data-step="0" novalidate>
      <ol class="wizard-steps" aria-label="绑定进度">${["准备", "凭据授权", "访问范围", "检查保存"].map((label, i) => `<li data-indicator="${i}"><span>${i + 1}</span>${label}</li>`).join("")}</ol>
      <p class="wizard-demo-note">Demo 流程预览 · 请使用演示配置，不建立真实连接</p>
      <section data-wizard-step="0"><h3 tabindex="-1">${g.title}</h3><p class="binding-help">接入方式：${esc(c.method)}</p><ol class="wizard-instructions">${g.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>
        ${g.console ? `<a class="wizard-console" href="${g.console}" target="_blank" rel="noopener noreferrer">打开平台管理入口 ↗</a>` : ""}
        ${g.scan ? '<p class="binding-help">Hermes 命令行还支持扫码创建。当前 Web Demo 演示手动凭证路径，扫码接入将在后端授权服务中实现。</p>' : ""}
        <label class="check-label"><input type="checkbox" name="prepared" required>${g.ready}（演示确认）</label>
      </section>
      <section data-wizard-step="1" hidden><h3 tabindex="-1">${c.id === "weixin" ? "确认扫码授权" : "填写连接凭据"}</h3><p class="binding-help">${g.credential}</p>
        ${c.fields.length ? button("填入演示配置", "channel-fill", "sparkles", "small", attrs) : ""}${channelFields(c, p, bound)}
        ${c.id === "qqbot" ? `<label class="form-field">机器人环境<select name="environment"><option value="sandbox" ${cfg.environment !== "production" ? "selected" : ""}>沙箱测试</option><option value="production" ${cfg.environment === "production" ? "selected" : ""}>正式环境</option></select></label>` : ""}
        ${c.id === "wecom_callback" ? '<p class="binding-help">当前 Demo 没有公网回调地址，保存字段不代表已通过企业微信回调验证。</p>' : ""}
      </section>
      <section data-wizard-step="2" hidden><h3 tabindex="-1">允许谁使用这个机器人？</h3><p class="binding-help">${g.access}</p>
        <label class="form-field">允许使用的用户 ID<input name="allowlist" value="${bound ? esc(cfg.allowlist || "demo-owner") : ""}" placeholder="demo-owner，多位用户以逗号分隔" required maxlength="500"><small>仅这些外部身份可使用；不会获得 Web 管理权限。Demo 可填 demo-owner。</small></label>
        <label class="check-label"><input type="checkbox" name="bindingEnabled" ${cfg.enabled ? "checked" : ""}>保存后启用此聊天工具</label><p class="binding-help">此工具的模型调用归入 Profile 所属用户的用量，并受用户额度限制。</p>
      </section>
      <section data-wizard-step="3" hidden><h3 tabindex="-1">核对绑定信息</h3><div class="wizard-review"></div><p class="binding-help">保存后可单独启动服务并测试连接。配置已保存、服务运行和连接成功是不同状态。</p></section>
      <p class="wizard-error" role="alert" hidden></p>
      <div class="dialog-footer wizard-footer">${button("取消", "close")}${button("上一步", "wizard-back", "", "", attrs)}<button class="button primary" type="submit">下一步</button></div>
      <a class="channel-doc" href="${channelDocRoot + c.doc}" target="_blank" rel="noopener noreferrer">查看官方分步说明 ↗</a>
    </form>`,
  );
  setChannelWizardStep(document.querySelector("#binding-form"), 0);
}
function setChannelWizardStep(form, step, focus = true) {
  form.dataset.step = step;
  form
    .querySelectorAll("[data-wizard-step]")
    .forEach((el) => (el.hidden = Number(el.dataset.wizardStep) !== step));
  form.querySelectorAll("[data-indicator]").forEach((el) => {
    el.classList.toggle("active", Number(el.dataset.indicator) === step);
    el.classList.toggle("done", Number(el.dataset.indicator) < step);
    if (Number(el.dataset.indicator) === step)
      el.setAttribute("aria-current", "step");
    else el.removeAttribute("aria-current");
  });
  form.querySelector('[data-action="wizard-back"]').hidden = step === 0;
  form.querySelector('[type="submit"]').textContent =
    step === 3 ? "确认并保存" : "下一步";
  form.querySelector(".wizard-error").hidden = true;
  if (step === 3) {
    const p = getProfile(form.dataset.id),
      c = domesticPlatforms.find((c) => c.id === form.dataset.platform);
    const entries = [
      ["Profile", p.name],
      ["聊天工具", c.name],
      ["接入方式", c.method],
      ["凭据", "已填写或保留 · 敏感内容不展示"],
      ["允许用户", form.elements.allowlist.value],
      ["渠道状态", form.elements.bindingEnabled.checked ? "启用" : "停用"],
      ["服务状态", p.running ? "运行中" : "已停止 · 保存后可启动"],
    ];
    if (c.id === "qqbot")
      entries.push([
        "机器人环境",
        form.elements.environment.value === "production"
          ? "正式环境"
          : "沙箱测试",
      ]);
    form.querySelector(".wizard-review").innerHTML = entries
      .map(
        ([label, value]) =>
          `<div><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`,
      )
      .join("");
  }
  if (focus) form.querySelector(`[data-wizard-step="${step}"] h3`).focus();
}
function validateChannelWizardStep(form, step) {
  const panel = form.querySelector(`[data-wizard-step="${step}"]`);
  const invalid = [...panel.querySelectorAll("input,select")].find(
    (el) =>
      !el.checkValidity() ||
      (el.required && el.type !== "checkbox" && !el.value.trim()) ||
      (el.name === "allowlist" &&
        !el.value.split(/[,，]/).some((s) => s.trim())),
  );
  if (!invalid) return true;
  setChannelWizardStep(form, step, false);
  const error = form.querySelector(".wizard-error");
  error.textContent =
    step === 0
      ? "请先确认准备要求，再继续。"
      : step === 1
        ? "请完成授权或填写必要凭据；AES Key 需为 43 位。"
        : "请填写至少一个允许使用的用户 ID。";
  error.hidden = false;
  invalid.focus();
  return false;
}
function channelWizardComplete(id, platformId) {
  const p = getProfile(id),
    c = domesticPlatforms.find((c) => c.id === platformId);
  if (!p || !c) return;
  const cfg = bindingConfig(p, c.id),
    attrs = `data-id="${esc(id)}" data-platform="${c.id}"`;
  showDialog(
    "绑定配置已保存",
    `${esc(p.name)} · ${c.name}`,
    `<div class="wizard-complete"><div class="authorization-symbol">${icon("check")}</div><h3>${bindingStatus(p, c.id)}</h3><p>演示配置已保存到当前 Profile。${cfg.verified && p.running && cfg.enabled ? "模拟检查已完成，尚未连接外部平台。" : "接下来检查服务和连接状态。"}</p></div>
    <div class="binding-status-row"><span>配置<strong>已保存</strong></span><span>服务<strong>${p.running ? "运行中" : "已停止"}</strong></span><span>连接<strong>${bindingStatus(p, c.id)}</strong></span></div>
    <p class="binding-help">${!cfg.enabled ? "此渠道已停用，可进入管理绑定后启用。" : !p.running ? "当前 Profile 已停止。可现在启动，也可稍后在 Profile 页面启动。" : "点击下方按钮完成模拟测试。正式接入后，还需从聊天工具发送一条消息验证收发。"}</p>
    <div class="binding-tools">${!p.running && cfg.enabled ? button("启动 Profile（模拟）", "wizard-start", "power", "small", attrs) : ""}${cfg.enabled ? button("测试连接（模拟）", "wizard-test", "link", "small", attrs) : ""}${button("管理绑定", "wizard-manage", "settings", "small", attrs)}</div>
    <div class="dialog-footer">${button("完成", "close", "", "primary")}</div>`,
  );
}

function manageBindingDialog(id, platformId) {
  const p = getProfile(id),
    c = domesticPlatforms.find((c) => c.id === platformId);
  if (!p || !c) return;
  const bound = p.channels.includes(c.id),
    cfg = bindingConfig(p, c.id);
  showDialog(
    `${bound ? "管理" : "绑定"}${c.name}`,
    `${esc(p.name)} · ${esc(c.method)}`,
    `<form id="binding-form" data-id="${esc(p.id)}" data-platform="${c.id}"><div class="binding-status-row"><span>配置 <strong>${bound ? "已保存" : "未保存"}</strong></span><span>服务 <strong>${p.running ? "运行中" : "已停止"}</strong></span><span>连接 <strong>${bindingStatus(p, c.id)}</strong></span></div><p class="binding-help">${esc(c.note)}</p>${c.fields.length ? button("填入演示配置", "channel-fill", "sparkles", "small", `data-id="${esc(p.id)}" data-platform="${c.id}"`) : ""}${channelFields(c, p, bound)}${c.id === "wecom_callback" ? '<div class="notice">' + icon("globe") + "正式部署后，平台将为该 Profile 分配独立回调入口；当前没有可用于验证的公网回调地址。</div>" : ""}${c.id === "qqbot" ? `<label class="form-field">机器人环境<select name="environment"><option value="sandbox" ${cfg.environment !== "production" ? "selected" : ""}>沙箱测试</option><option value="production" ${cfg.environment === "production" ? "selected" : ""}>正式环境</option></select></label>` : ""}<label class="form-field">允许使用的用户 ID（逗号分隔）<input name="allowlist" value="${bound ? esc(cfg.allowlist || "demo-owner") : ""}" placeholder="demo-owner" required maxlength="500"><small>仅允许名单中的外部身份使用，不自动授予平台管理权限。</small></label><label class="check-label"><input type="checkbox" name="bindingEnabled" ${cfg.enabled ? "checked" : ""}>启用此聊天工具</label><div class="notice">${icon("lock")}仅演示配置流程，请勿填真实密钥。Secret、Token 和授权凭据不写入浏览器存储。保存配置后需单独测试连接。</div><div class="binding-tools">${button("重新运行向导", "wizard-open", "", "small", `data-id="${esc(p.id)}" data-platform="${c.id}"`)}${bound ? `${button("测试连接（模拟）", "channel-test", "link", "small", `data-id="${esc(p.id)}" data-platform="${c.id}"`)}${button(cfg.enabled ? "停用" : "启用", "channel-toggle", "power", "small", `data-id="${esc(p.id)}" data-platform="${c.id}"`)}${button("解除绑定", "channel-unbind-confirm", "trash", "danger small", `data-id="${esc(p.id)}" data-platform="${c.id}"`)}` : ""}</div><div class="dialog-footer">${button("取消", "close")}<button class="button primary" type="submit">${bound ? "保存配置" : "保存并绑定"}</button></div><a class="channel-doc" href="${channelDocRoot + c.doc}" target="_blank" rel="noopener noreferrer">官方接入文档 ${icon("arrow")}</a></form>`,
  );
}
function handleChannelAction(action, data) {
  if (
    ![
      "wizard-open",
      "wizard-back",
      "wizard-start",
      "wizard-test",
      "wizard-manage",
      "profile-channels",
      "channel-fill",
      "channel-test",
      "channel-toggle",
      "channel-unbind-confirm",
    ].includes(action)
  )
    return false;
  const p = getProfile(data.id),
    c = domesticPlatforms.find((c) => c.id === data.platform);
  if (!p) return true;
  if (action === "profile-channels") {
    selectedProfile = p.id;
    closeDialog();
    navigate("channels");
    return true;
  }
  if (!c || !requirePermission("channels")) return true;
  if (action === "wizard-open") {
    channelWizard(p.id, c.id);
    return true;
  }
  if (action === "wizard-manage") {
    manageBindingDialog(p.id, c.id);
    return true;
  }
  if (action === "wizard-back") {
    const form = document.querySelector("#binding-form[data-wizard]");
    if (form && form.dataset.id === p.id && form.dataset.platform === c.id)
      setChannelWizardStep(form, Math.max(0, Number(form.dataset.step) - 1));
    return true;
  }
  if (action === "wizard-start") {
    if (!p.channels.includes(c.id) || !governanceActionAllowed("toggle", p))
      return true;
    p.running = true;
    notify(`${p.name}已启动`, "power", p.owner, "向导内模拟启动");
    render();
    channelWizardComplete(p.id, c.id);
    return true;
  }
  if (action === "wizard-test") {
    handleChannelAction("channel-test", data);
    channelWizardComplete(p.id, c.id);
    return true;
  }
  if (action === "channel-fill") {
    const form = document.querySelector("#binding-form");
    if (!form || form.dataset.id !== p.id || form.dataset.platform !== c.id)
      return true;
    for (const [key, , sample] of c.fields)
      form.elements.namedItem(`channel-${key}`).value = sample;
    form.elements.namedItem("allowlist").value = "demo-owner";
    toast("已填入虚构配置，不包含真实凭据");
    return true;
  }
  if (!p.channels.includes(c.id)) return true;
  p.channelSettings ??= {};
  p.channelSettings[c.id] ??= { ...bindingConfig(p, c.id) };
  const cfg = p.channelSettings[c.id];
  if (action === "channel-test") {
    if (!cfg.enabled) {
      toast("请先启用此聊天工具");
      return true;
    }
    if (!p.running) {
      toast("请先启动当前 Profile");
      return true;
    }
    cfg.verified = true;
    notify(
      `${p.name}的${c.name}连接测试完成`,
      "link",
      p.owner,
      "模拟测试 · 未访问外部平台",
    );
    render();
    bindDialog(p.id, c.id);
    toast("模拟测试成功，真实连接尚未接入");
  }
  if (action === "channel-toggle") {
    cfg.enabled = !cfg.enabled;
    cfg.verified = false;
    notify(
      `${p.name}的${c.name}已${cfg.enabled ? "启用" : "停用"}`,
      "power",
      p.owner,
    );
    render();
    bindDialog(p.id, c.id);
  }
  if (action === "channel-unbind-confirm")
    showDialog(
      `解除${c.name}绑定？`,
      esc(p.name),
      `<form id="channel-unbind-form" data-id="${esc(p.id)}" data-platform="${c.id}"><div class="dialog-summary">移除当前 Profile 的这项演示绑定。其他 Profile 和聊天记录保持保留。</div>${dialogFooter("确认解除", true)}</form>`,
    );
  return true;
}
function handleChannelSubmit(form, data) {
  if (!["binding-form", "channel-unbind-form"].includes(form.id)) return false;
  const p = getProfile(form.dataset.id),
    c = domesticPlatforms.find((c) => c.id === form.dataset.platform);
  if (!p || !c || !requirePermission("channels")) return true;
  if (form.id === "channel-unbind-form") {
    p.channels = p.channels.filter((id) => id !== c.id);
    if (p.channelSettings) delete p.channelSettings[c.id];
    notify(`${p.name}已解除${c.name}绑定`, "link", p.owner);
    closeDialog();
    render();
    toast("绑定已解除");
    return true;
  }
  if (form.dataset.wizard) {
    const step = Number(form.dataset.step);
    if (!validateChannelWizardStep(form, step)) return true;
    if (step < 3) {
      setChannelWizardStep(form, step + 1);
      return true;
    }
    for (let i = 0; i < 3; i++)
      if (!validateChannelWizardStep(form, i)) return true;
  }
  const bound = p.channels.includes(c.id),
    allowlist = String(data.get("allowlist") || "").trim();
  if (!allowlist) {
    toast("请填写允许使用的外部用户 ID");
    return true;
  }
  if (c.id === "weixin" && !data.has("qrAuthorized")) {
    toast("请先完成模拟授权");
    return true;
  }
  const fields = {};
  for (const [key, , , secret] of c.fields) {
    const value = String(data.get(`channel-${key}`) || "").trim();
    if (!bound && !value) {
      toast("请填写必要字段或使用演示配置");
      return true;
    }
    if (key === "aesKey" && value && value.length !== 43) {
      toast("EncodingAESKey 应为 43 位");
      return true;
    }
    if (!secret) fields[key] = value;
  }
  p.channelSettings ??= {};
  p.channelSettings[c.id] = {
    fields,
    allowlist,
    enabled: data.has("bindingEnabled"),
    verified: false,
    credentialsConfigured: true,
    environment:
      data.get("environment") === "production" ? "production" : "sandbox",
  };
  if (!bound) p.channels.push(c.id);
  notify(
    `${p.name}的${c.name}配置已保存`,
    "link",
    p.owner,
    "演示配置 · 尚未测试连接",
  );
  closeDialog();
  render();
  if (form.dataset.wizard) channelWizardComplete(p.id, c.id);
  toast("配置已保存，可单独测试连接（模拟）");
  return true;
}
