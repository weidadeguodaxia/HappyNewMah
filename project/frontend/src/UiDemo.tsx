import { useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Code2,
  Copy,
  Cpu,
  Folder,
  FolderPlus,
  History,
  LayoutGrid,
  Menu,
  MessageSquare,
  MoreHorizontal,
  Plus,
  Search,
  Server,
  Settings2,
  ShieldCheck,
  SlidersHorizontal,
  SquarePen,
  Users,
  X,
} from "lucide-react";
import "./ui-demo.css";

type View = "chat" | "runtime" | "models";
type Chat = {
  title: string;
  project: string;
  messages: { role: "user" | "assistant"; text: string }[];
};
const initialChats: Chat[] = [
  { title: "梳理项目的页面结构", project: "产品工作台", messages: [] },
  { title: "优化登录表单的交互", project: "产品工作台", messages: [] },
  { title: "整理这周的开发计划", project: "", messages: [] },
];
const suggestions = [
  {
    icon: Code2,
    title: "读懂一个项目",
    text: "梳理代码结构，找到下一步",
    prompt: "帮我梳理这个项目的代码结构和主要页面。",
  },
  {
    icon: LayoutGrid,
    title: "打磨一个页面",
    text: "从布局、层级到交互细节",
    prompt: "帮我检查页面布局、信息层级和表单交互。",
  },
  {
    icon: SquarePen,
    title: "拆解一个想法",
    text: "把需求变成可执行的计划",
    prompt: "把我的产品想法拆解成一份开发计划。",
  },
];

export default function UiDemo() {
  const [view, setView] = useState<View>("chat");
  const [chats, setChats] = useState(initialChats);
  const [selected, setSelected] = useState(-1);
  const [project, setProject] = useState("");
  const [projects, setProjects] = useState(["产品工作台", "个人笔记"]);
  const [draft, setDraft] = useState("");
  const [search, setSearch] = useState("");
  const [drawer, setDrawer] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  const [model, setModel] = useState("当前模型");
  const [notice, setNotice] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const end = useRef<HTMLDivElement>(null);
  const active = chats[selected];
  useEffect(() => {
    document.title = "HappyNewMah · UI 设计预览";
  }, []);
  useEffect(() => {
    if (notice) {
      const t = setTimeout(() => setNotice(""), 3500);
      return () => clearTimeout(t);
    }
  }, [notice]);
  useEffect(() => {
    end.current?.scrollIntoView({ block: "nearest" });
  }, [active?.messages.length]);
  useEffect(() => {
    if (input.current) {
      input.current.style.height = "auto";
      input.current.style.height = `${Math.min(input.current.scrollHeight, 150)}px`;
    }
  }, [draft]);
  const navigate = (next: View) => {
    setView(next);
    setDrawer(false);
  };
  const newChat = (name = "") => {
    setSelected(-1);
    setProject(name);
    setDraft("");
    navigate("chat");
  };
  const send = () => {
    if (!draft.trim()) return;
    const message = draft.trim();
    const messages: Chat["messages"] = [
      ...(active?.messages || []),
      { role: "user", text: message },
      {
        role: "assistant",
        text: "这是一条本地演示回复，用来预览对话排版。\n\n我会先梳理页面结构，再检查信息层级、组件间距和手机布局。确认视觉方向后，再把这套样式应用到正式页面。\n\n本次输入没有发送给模型，也没有修改项目文件。",
      },
    ];
    if (selected < 0) {
      setChats([{ title: message.slice(0, 20), project, messages }, ...chats]);
      setSelected(0);
    } else
      setChats(chats.map((c, i) => (i === selected ? { ...c, messages } : c)));
    setDraft("");
  };
  return (
    <div className="ui-demo">
      <div className="ud-preview">
        <span>
          <span className="ud-preview-dot" />
          界面设计预览 <span className="ud-version">01</span>
        </span>
        <span className="ud-preview-note">所有内容为演示 · 不连接真实服务</span>
        <a href="/">
          返回正式平台 <ArrowUpRight size={13} />
        </a>
      </div>
      {drawer && (
        <button
          className="ud-scrim"
          aria-label="关闭导航"
          onClick={() => setDrawer(false)}
        />
      )}
      <div className={`ud-shell ${drawer ? "ud-drawer-open" : ""}`}>
        <aside className="ud-nav" aria-label="主导航">
          <a className="ud-brand" href="/?ui-demo=1">
            <span className="ud-mark">
              <Code2 size={23} />
            </span>
            <span>
              HappyNewMah<small>AI WORKSPACE</small>
            </span>
          </a>
          <button
            className="ud-workspace"
            onClick={() => setNotice("当前为个人工作空间的设计预览")}
          >
            <span className="ud-avatar">H</span>
            <span>
              个人工作空间<small>你的专属 Codex 环境</small>
            </span>
            <ChevronDown size={14} />
          </button>
          <div className="ud-nav-label">工作空间</div>
          <nav>
            {(
              [
                { id: "chat", icon: MessageSquare, name: "Codex 聊天" },
                { id: "runtime", icon: Server, name: "运行环境" },
                { id: "models", icon: SlidersHorizontal, name: "大模型管理" },
              ] as const
            ).map(({ id, icon: Icon, name }) => (
              <button
                key={id}
                className={view === id ? "is-active" : ""}
                onClick={() => navigate(id)}
                aria-current={view === id ? "page" : undefined}
              >
                <Icon size={18} />
                {name}
                {view === id && <span className="ud-nav-point" />}
              </button>
            ))}
          </nav>
          <div className="ud-nav-label ud-manage-label">平台管理</div>
          <nav>
            <button
              onClick={() => setNotice("用户与权限页面待视觉方向确认后设计")}
            >
              <Users size={18} />
              用户与权限
            </button>
            <button
              onClick={() => setNotice("操作审计页面待视觉方向确认后设计")}
            >
              <ShieldCheck size={18} />
              操作审计
            </button>
          </nav>
          <div className="ud-nav-bottom">
            <div className="ud-environment">
              <span className="ud-status-dot" />
              <span>
                运行环境<small>演示状态 · 可用</small>
              </span>
              <Server size={16} />
            </div>
            <button
              className="ud-account"
              onClick={() => {
                navigate("models");
                setNotice("预览账户设置的表单样式");
              }}
            >
              <span className="ud-user-avatar">访</span>
              <span>
                预览账户<small>个人空间</small>
              </span>
              <Settings2 size={17} />
            </button>
          </div>
        </aside>
        <section
          className={`ud-history ${view !== "chat" ? "ud-history-hidden" : ""}`}
          aria-label="项目和会话"
        >
          <div className="ud-history-top">
            <strong>会话</strong>
            <span>
              <History size={16} />
              <button
                className="ud-icon"
                aria-label="新建会话"
                onClick={() => newChat()}
              >
                <SquarePen size={17} />
              </button>
            </span>
          </div>
          <button className="ud-new-chat" onClick={() => newChat()}>
            <Plus size={17} />
            新建会话<span>↵</span>
          </button>
          <label className="ud-search">
            <Search size={15} />
            <input
              aria-label="搜索会话"
              placeholder="搜索会话"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </label>
          <div className="ud-list-heading">
            项目
            <button
              className="ud-icon"
              aria-label="新建项目"
              onClick={() => dialog.current?.showModal()}
            >
              <FolderPlus size={16} />
            </button>
          </div>
          <div className="ud-projects">
            {projects.map((name) => (
              <button
                key={name}
                className={project === name ? "ud-project-selected" : ""}
                onClick={() => newChat(name)}
              >
                <Folder size={16} />
                <span>{name}</span>
                <ChevronRight size={14} />
              </button>
            ))}
          </div>
          <div className="ud-list-heading">
            最近会话<span>{chats.length}</span>
          </div>
          <div className="ud-chat-list">
            {chats
              .map((c, i) => ({ c, i }))
              .filter(({ c }) => c.title.includes(search))
              .map(({ c, i }) => (
                <button
                  key={i}
                  className={selected === i ? "is-selected" : ""}
                  onClick={() => {
                    setSelected(i);
                    setProject(c.project);
                    navigate("chat");
                  }}
                >
                  <MessageSquare size={15} />
                  <span>
                    {c.title}
                    <small>{c.project || "普通会话"}</small>
                  </span>
                </button>
              ))}
            {search && !chats.some((c) => c.title.includes(search)) && (
              <p className="ud-no-results">没有找到相关会话</p>
            )}
          </div>
          <div className="ud-history-foot">
            <Folder size={16} />
            <span>
              项目文件，持续保留<small>同一项目的会话共用文件</small>
            </span>
          </div>
        </section>
        <main className="ud-main" id="ud-main">
          <header className="ud-header">
            <div>
              <button
                className="ud-icon ud-mobile-menu"
                aria-label="打开导航与会话"
                onClick={() => setDrawer(true)}
              >
                <Menu size={20} />
              </button>
              <span className="ud-breadcrumb">
                工作空间
                <ChevronRight size={13} />
              </span>
              <strong>
                {view === "chat"
                  ? project || "Codex 聊天"
                  : view === "runtime"
                    ? "运行环境"
                    : "大模型管理"}
              </strong>
              {project && view === "chat" && (
                <span className="ud-label">项目</span>
              )}
            </div>
            <button
              className="ud-icon"
              aria-label="预览说明"
              onClick={() =>
                setNotice(
                  "可试用：项目创建、会话搜索、消息排版、模型切换和表单状态",
                )
              }
            >
              <MoreHorizontal size={21} />
            </button>
          </header>
          {view === "chat" ? (
            <>
              <div
                className={`ud-chat-body ${active?.messages.length ? "ud-has-messages" : ""}`}
              >
                {active?.messages.length ? (
                  <div className="ud-messages">
                    <div className="ud-conversation-title">
                      {active.title}
                      <span>演示会话</span>
                    </div>
                    {active.messages.map((m, i) => (
                      <div
                        className={`ud-message ud-message-${m.role}`}
                        key={i}
                      >
                        {m.role === "assistant" && (
                          <span className="ud-answer-mark">
                            <Code2 size={18} />
                          </span>
                        )}
                        <div>
                          {m.role === "assistant" && (
                            <strong>
                              Codex <span>演示回复</span>
                            </strong>
                          )}
                          <p>{m.text}</p>
                          {m.role === "assistant" && (
                            <button
                              className="ud-icon"
                              aria-label="复制回复"
                              onClick={async () => {
                                try {
                                  await navigator.clipboard.writeText(m.text);
                                  setNotice("回复已复制");
                                } catch {
                                  setNotice(
                                    "当前浏览器不支持直接复制，请选择文本复制",
                                  );
                                }
                              }}
                            >
                              <Copy size={14} />
                            </button>
                          )}
                        </div>
                      </div>
                    ))}
                    <div ref={end} />
                  </div>
                ) : (
                  <div className="ud-welcome">
                    <div className="ud-welcome-symbol">
                      <Code2 size={32} strokeWidth={1.5} />
                    </div>
                    <div className="ud-welcome-kicker">你的 Codex 工作空间</div>
                    <h1>
                      {project
                        ? `从「${project}」开始。`
                        : "今天，想一起完成什么？"}
                    </h1>
                    <p>
                      写代码、理思路、打磨细节。
                      <br className="ud-mobile-break" />
                      从一个问题开始，接着把它做好。
                    </p>
                    <div className="ud-suggestions">
                      {suggestions.map(
                        ({ icon: Icon, title, text, prompt }) => (
                          <button
                            key={title}
                            onClick={() => {
                              setDraft(prompt);
                              input.current?.focus();
                            }}
                          >
                            <span className="ud-suggestion-top">
                              <Icon size={20} strokeWidth={1.6} />
                              <ArrowUpRight size={15} />
                            </span>
                            <strong>{title}</strong>
                            <span>{text}</span>
                          </button>
                        ),
                      )}
                    </div>
                  </div>
                )}
              </div>
              <div className="ud-composer-area">
                <form
                  className="ud-composer"
                  onSubmit={(e) => {
                    e.preventDefault();
                    send();
                  }}
                >
                  <label className="ud-sr-only" htmlFor="ud-prompt">
                    发送给 Codex 的消息
                  </label>
                  <textarea
                    ref={input}
                    id="ud-prompt"
                    placeholder={
                      project
                        ? `在 ${project} 中继续你的想法…`
                        : "描述你的任务，或提出一个问题…"
                    }
                    value={draft}
                    rows={2}
                    onChange={(e) => setDraft(e.target.value)}
                    onKeyDown={(e) => {
                      if (
                        e.key === "Enter" &&
                        !e.shiftKey &&
                        !e.nativeEvent.isComposing
                      ) {
                        e.preventDefault();
                        send();
                      }
                    }}
                  />
                  <div className="ud-composer-tools">
                    <span className="ud-composer-context">
                      <Folder size={14} />
                      {project || "普通会话"}
                    </span>
                    <div className="ud-send-tools">
                      <div className="ud-model-wrap">
                        <button
                          type="button"
                          className="ud-model"
                          onClick={() => setModelOpen(!modelOpen)}
                          aria-expanded={modelOpen}
                        >
                          <span className="ud-model-dot" />
                          {model}
                          <ChevronDown size={13} />
                        </button>
                        {modelOpen && (
                          <>
                            <button
                              className="ud-popover-dismiss"
                              type="button"
                              aria-label="关闭模型选项"
                              onClick={() => setModelOpen(false)}
                            />
                            <div className="ud-model-menu">
                              <small>仅切换预览标签</small>
                              {["当前模型", "演示模型 A", "演示模型 B"].map(
                                (m) => (
                                  <button
                                    type="button"
                                    key={m}
                                    onClick={() => {
                                      setModel(m);
                                      setModelOpen(false);
                                    }}
                                  >
                                    {m}
                                    {model === m && <Check size={14} />}
                                  </button>
                                ),
                              )}
                            </div>
                          </>
                        )}
                      </div>
                      <button
                        className="ud-send"
                        type="submit"
                        aria-label="发送演示消息"
                        disabled={!draft.trim()}
                      >
                        <ArrowUp size={19} />
                      </button>
                    </div>
                  </div>
                </form>
                <p className="ud-composer-note">
                  仅演示交互，不会调用模型
                  <span>Enter 发送 · Shift + Enter 换行</span>
                </p>
              </div>
            </>
          ) : (
            <div className="ud-settings-page">
              <div className="ud-page-heading">
                <span className="ud-section-eyebrow">
                  {view === "runtime" ? "CODEX RUNTIME" : "MODEL SETTINGS"}
                </span>
                <h1>
                  {view === "runtime"
                    ? "专注工作，环境就绪。"
                    : "为你的工作，选一个模型。"}
                </h1>
                <p>
                  {view === "runtime"
                    ? "查看独立运行环境与模型配置。以下状态仅用于界面演示。"
                    : "统一管理厂商与模型。此处表单只演示样式，不会保存凭据。"}
                </p>
              </div>
              {view === "runtime" ? (
                <>
                  <div className="ud-runtime-card">
                    <span className="ud-runtime-icon">
                      <Server size={27} />
                    </span>
                    <div>
                      <h2>Codex 运行环境</h2>
                      <p>个人独立容器 · 工作文件持续保留</p>
                    </div>
                    <span className="ud-status-pill">
                      <span className="ud-status-dot" />
                      演示：运行中
                    </span>
                  </div>
                  <div className="ud-facts">
                    <div>
                      <Cpu size={18} />
                      <span>
                        CPU 配额
                        <strong>
                          2 <small>核</small>
                        </strong>
                      </span>
                    </div>
                    <div>
                      <Server size={18} />
                      <span>
                        内存配额
                        <strong>
                          2 <small>GiB</small>
                        </strong>
                      </span>
                    </div>
                    <div>
                      <Folder size={18} />
                      <span>
                        工作文件
                        <strong className="ud-fact-text">持久化存储</strong>
                      </span>
                    </div>
                  </div>
                  <section className="ud-settings-panel">
                    <h2>当前应用模型</h2>
                    <p>在大模型管理中维护模型，再应用到运行环境。</p>
                    <div className="ud-model-row">
                      <span className="ud-model-badge">
                        <Code2 size={20} />
                      </span>
                      <div>
                        <strong>{model}</strong>
                        <small>模型配置与状态为演示内容</small>
                      </div>
                      <button
                        className="ud-secondary"
                        onClick={() => navigate("models")}
                      >
                        管理模型
                        <ArrowUpRight size={15} />
                      </button>
                    </div>
                  </section>
                  <div className="ud-settings-actions">
                    <button
                      className="ud-secondary"
                      onClick={() =>
                        setNotice("演示：已预览重启操作，真实环境未受影响")
                      }
                    >
                      重启环境
                    </button>
                    <span>演示操作不会影响真实容器</span>
                  </div>
                </>
              ) : (
                <form
                  className="ud-settings-panel"
                  onSubmit={(e) => {
                    e.preventDefault();
                    setNotice("表单验证通过，仅演示，未保存任何配置");
                  }}
                >
                  <div className="ud-panel-title">
                    <h2>添加模型厂商</h2>
                    <span className="ud-label">表单预览</span>
                  </div>
                  <div className="ud-form-grid">
                    <label>
                      厂商名称
                      <input
                        required
                        placeholder="例如：我的模型服务"
                        maxLength={60}
                        autoComplete="off"
                      />
                    </label>
                    <label>
                      接口类型
                      <select defaultValue="responses">
                        <option value="responses">OpenAI Responses</option>
                      </select>
                    </label>
                    <label className="ud-field-full">
                      接口地址
                      <input
                        required
                        type="url"
                        placeholder="https://api.example.com/v1"
                        autoComplete="off"
                      />
                      <small>填写服务商提供的 API 地址</small>
                    </label>
                    <label className="ud-field-full">
                      API 密钥
                      <input
                        type="password"
                        placeholder="演示页请勿填写真实密钥"
                        autoComplete="off"
                      />
                      <small>此 Demo 不请求、不存储密钥</small>
                    </label>
                    <label>
                      模型名称
                      <input
                        required
                        placeholder="填写模型标识"
                        autoComplete="off"
                      />
                    </label>
                    <label>
                      配置状态
                      <select defaultValue="enabled">
                        <option value="enabled">启用</option>
                        <option value="disabled">停用</option>
                      </select>
                    </label>
                  </div>
                  <div className="ud-form-footer">
                    <button className="ud-primary" type="submit">
                      预览保存
                    </button>
                    <button className="ud-secondary" type="reset">
                      重置表单
                    </button>
                  </div>
                </form>
              )}
            </div>
          )}
        </main>
      </div>
      <dialog
        ref={dialog}
        className="ud-dialog"
        onClick={(e) => {
          if (e.target === dialog.current) dialog.current.close();
        }}
      >
        <form
          onSubmit={(e) => {
            e.preventDefault();
            const name = String(
              new FormData(e.currentTarget).get("project") || "",
            ).trim();
            if (!name) return;
            if (projects.includes(name)) {
              setNotice("已存在同名演示项目");
              return;
            }
            setProjects([...projects, name]);
            newChat(name);
            dialog.current?.close();
            e.currentTarget.reset();
          }}
        >
          <div className="ud-dialog-heading">
            <span className="ud-dialog-icon">
              <FolderPlus size={23} />
            </span>
            <button
              type="button"
              className="ud-icon"
              aria-label="关闭新建项目"
              onClick={() => dialog.current?.close()}
            >
              <X size={20} />
            </button>
          </div>
          <h2>给想法建一个项目</h2>
          <p>把相关会话放在一起，共用项目文件。</p>
          <label>
            项目名称
            <input
              name="project"
              placeholder="例如：我的个人网站"
              required
              maxLength={40}
              pattern=".*\S.*"
              autoFocus
              autoComplete="off"
            />
          </label>
          <small>仅创建本地演示项目，刷新后清除。</small>
          <div className="ud-form-footer">
            <button
              type="button"
              className="ud-secondary"
              onClick={() => dialog.current?.close()}
            >
              取消
            </button>
            <button className="ud-primary" type="submit">
              创建项目
            </button>
          </div>
        </form>
      </dialog>
      {notice && (
        <div className="ud-toast" role="status">
          <Check size={17} />
          {notice}
        </div>
      )}
    </div>
  );
}
