# 按改动范围开发与验证

2026-11-08 用户确认启用。最新生效方式为：Python 后端修改后重启，前端通过 `npm run dev` 和 HMR 直接在 `https://hnm.151051.xyz` 生效，无需生产构建发布。运行配置见 [前端 HMR](frontend-hmr.md)。

## 运行入口

宿主源码 `/opt/HappyNewMah/project` 挂载到管理容器 `/workspace/HappyNewMah`。
Python 测试使用管理容器中的 `.venv`；宿主的 `.venv` 解释器链接属于容器，不能直接执行。
需要数据库的测试通过既有受保护的 `HM_ENV_FILE` 加载凭据，不输出文件内容。

```sh
docker exec -u lion -e HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env \
  -w /workspace/HappyNewMah happynewmah-manager \
  npm run test:related -- tests/test_codex_chat.py -q
```

| 命令 | 范围 |
| --- | --- |
| `npm run test:related -- tests/test_x.py -q` | 显式指定文件；可用 `::test_name`；没有文件时拒绝执行，避免误跑全量 |
| `npm run test:api -- -q` | 全部非浏览器 Python 测试，包括单元、API、数据库和原生协议等测试 |
| `npm run test:ui -- tests/test_codex_chat_ui.py -q` | 指定文件内的浏览器测试；不指定文件时运行全部浏览器测试 |
| `npm run test:all -- -q` | 全部 Python 测试，保持失败、跳过及慢测试报告 |
| `npm run test:backend` | 兼容旧全量入口，不作为日常小改动的默认命令 |
| `npm run check:backend` | 后端 Python 编译检查 |
| `npm run check:frontend` | 前端 TypeScript 检查，无生产构建 |
| `npm run check:scripts` | 原有 JavaScript 脚本语法检查 |
| `npm run build` | 一次 TypeScript 检查和一次 Vite 构建 |
| `npm run check:release` | 脚本语法、后端编译、TypeScript 与 Vite；包含前端构建，无需再执行 `build` |

`scripts/validate.py` 输出每个阶段的退出码和耗时，首个失败即停止；测试默认报告最慢的 10 项。
退出码沿用实际检查结果；缺少数据库造成的跳过仍然是跳过，不作为业务验证成功。
新增真实 Playwright 测试使用 `pytest.mark.browser`，混合文件只标记实际浏览器函数。
未标记 browser 不代表纯单元测试。原始 `pytest` 不默认排除任何测试。

旧 `scripts/verify-react-ui.py` 面向已退役的 Profile 页面，保留用于历史追溯；当前 `test:ui` 已改用 pytest 中的浏览器测试。
历史 Profile 测试仍保留在显式全量集合中；是否修订或归档须另按实际功能范围判断。

## 验证与发布选择

- 文案或样式：受影响页面桌面/手机及相关状态，确认 HMR 后页面变化；不运行生产构建和无关后端全量。
- 单模块业务：显式选择相关测试及直接依赖，包含权限和错误分支；按需增加相关浏览器测试。
- 公共鉴权、数据库或共享协议：扩大回归范围；依赖范围不明确或大范围重构执行全量。
- 前端修改：按需使用 `check:frontend` 和相关测试，保存即通过 HMR 生效；`build` / `check:release` 仅在明确需要生产产物时使用。
- 仅后端修改：相关测试、编译检查后执行 `docker exec happynewmah-manager managerctl restart`，不重建前端。
- 用户运行镜像、数据库、挂载和宿主协议修改：完成相应的数据保留与业务验证；普通界面调整不执行这些升级流程。按用户 2026-11-16 要求，备份由用户定期磁盘快照负责，Agent 不自动创建备份或保留历史部署恢复点，也不以备份检查阻塞开发。

独立检查可并发，多个前端构建或发布不能同时写入同一产物。
通过的检查仅在相关代码、依赖、环境变化，或仍有未解决疑点时重跑。
发布后保留服务健康、未登录鉴权、相关业务流程验证；工具和文档修改通过现有挂载生效，不要求重启业务进程。

## 耗时记录

每次开发记录定位、实现、验证、部署的实际墙钟耗时，简短说明最长阶段。
验证命令的耗时只覆盖命令本身；不能代表完整功能交付时间。未测量的阶段明确写未测量。
当前不修改数据库 schema 隔离、密码安全参数或引入并行测试依赖；收集慢测试结果后再决定进一步优化。

## 本次实际验证

2026-11-08，在现有管理容器中验证：

- 全量收集 1034 项，非浏览器 1021 项，浏览器 13 项；三个入口收集成功。12 个浏览器函数因参数化展开为 13 项，AST 核对所有实际导入 Playwright 的测试函数均有 browser 标记。这些数量是收集结果，不表示全量执行通过。
- `test:related` 执行图像请求桥接模块：14 项通过，pytest 0.33 秒，含启动的命令总耗时 1.20 秒。
- `test:related` 执行模型提供方状态、权限与版本冲突集成用例：1 项通过，使用随机隔离 PostgreSQL schema，pytest 0.70 秒，含启动总耗时 1.66 秒；schema 清理完成。
- 未指定相关文件返回 2；不存在的测试节点返回 pytest 的 4，验证失败正确传递，没有被报告为成功。
- 在临时源码目录执行 `check:release`：JavaScript 语法 0.98 秒、Python 编译 0.13 秒、TypeScript 0.62 秒、Vite 0.84 秒，总耗时 2.58 秒。构建有现存的主包超过 500 kB 提示，未覆盖生产 `frontend/dist`。
- 容器中生产服务 `/api/health` 返回 200，未登录 `/api/session` 返回 401。

本次只调整开发验证入口、测试分类与协作约定，文件通过已核实的源码挂载生效，无业务进程或用户运行容器升级，无数据库迁移。
未执行全量测试或实际浏览器流程，也未测量完整功能开发耗时，因此不宣称整体提速比例。
本轮定位、实现、部署阶段未分别计时；后续开发按上述约定记录。
