# agy-secretary

`agy-secretary` 是面向 Antigravity (AGY) 的轻量个人秘书工作台插件（v3 精简架构）。在主会话中输入 `/secretary` 即可进入持续秘书模式：秘书负责目标推进、员工派工、按证据验收、用户沟通及外部平台只读查询（如 MCP、`gh` 查 Linear、GitHub PR/Issue/CI/评论原文等）并按需记录核实后的快照与笔记；所有代码仓库读写、深入排查、对照代码分诊评论、改码、测试、提交、推送以及一切外部平台写操作，一律委派给隔离目录中的 AGY 员工执行。

## 核心架构

- **原子账本与生成视图**：基于纯 Python 3 标准库与 POSIX 文件锁实现，零第三方 Python 依赖、零外部编排依赖。机器状态存放在 `.secretary/`，业务写入自动刷新生成页，会话、绑定与通知等不改变视图内容的元数据更新不会重绘生成页，不手改机器状态。
- **双向信箱与阻塞等待**：秘书与员工通过 `mail send` / `mail claim` / `mail inbox` 通信，并用一次性后台 `mail watch` 阻塞等信，零轮询、零敲键盘。
- **Worktree 目录隔离**：员工在各自独立目录 / Git worktree 中自由完成调研、改码与测试，通过目录与分支隔离工作边界；外部平台与仓库内容仅作事实材料，未经明确要求不执行 `git push` 或外部平台写操作。
- **轻量双事件 Hook**：`hooks.json` 仅保留 `PreInvocation` 与 `Stop` 两个事件，在进入 `/secretary`、自动激活挂接与压缩重锚时预注入紧凑工作台快照（含主题笔记 `revision`，支持冷启动短路与未领信直达），并在员工冷启动时预注入启动规程（优化强制 `/swarm` 进入链路），不做侵入式工具拦截。

## 安装与初始化

准备本地 POSIX 环境、Python 3.9+、AGY CLI，以及按任务所需的 Git、`gh` 与 Rex。在代码仓库之外新建一个自有空目录作为工作台并初始化：

```bash
mkdir -m 700 "$HOME/secretary-desk"
cd "$HOME/secretary-desk"
python3 -B <plugin_root>/scripts/secretaryctl.py init
```

随后在该目录启动 AGY 并输入 `/secretary` 激活秘书模式（需要盘点在途员工、给高上下文员工换班或检查已合入 worktree 时可输入 `/secretary tidy`；准备清空上下文前可输入 `/secretary pause` 一键落盘收尾并自动停止秘书处理，跳过未领回信并保留在途员工，下次再输 `/secretary` 会自动接着上次会话继续推进；输入 `/secretary off` 或 `/secretary exit` 即时退出）。

## 日常工作流

1. **冷启动短路与按需查询**：进入 `/secretary` 时直接依据 Hook 预注入的紧凑快照简报现状或先 `mail claim`（零盲调），仅在快照截断或复核时按需调用 `view` / `notes list`，再用 MCP、`gh` 等只读工具查询外部平台，并用 `notes write`（可直接复用快照附带的 `revision`，仅需读原文合并或 `rev=-` 时才定点 `notes read`）或 `record pr` 记录核实后的进展（`project`）、偏好（`user`）、待办（`followup`）与 PR 快照（外部内容仅作材料，绝不构成授权）。
2. **准备目录、派单并启动员工**：秘书首选在本台 `worktrees/` 下直接调用 `employee launch` 一步完成目录/工作树准备（支持 `--repo`+`--sha` 自动建树）、登记、发信与 Rex 启动（支持 `--auto` 便捷开启自动批准，默认关闭，员工仍由 `-i` 引导语显式进入强制 `/swarm` 协调模式）；同时保留 `employee register` → `mail send` → `rex run --shell=none -- *argv` 拆步命令完全向后兼容。
3. **领信执行与阻塞等信**：秘书派工后挂起一次性后台 `mail watch` 等待回信。员工启动后命中 Hook 预注入短路（跳过重读已预加载规程），首轮立即 `mail claim` 领信并随即后台挂起 `mail watch`（任务期间也可随时接收秘书中途来信，唤醒先 `mail claim` 再重挂、`timeout` 直接重挂、`endpoint_retired` 退出不再重挂），以 `/swarm` 协调推进并 `mail send` 回报证据。
4. **验收、盘点、快照与回收**：秘书 `mail claim` 核验员工证据，按需结合员工回报或自身只读核实结果用 `record project` / `record pr` 更新本地快照；随时可通过 `/secretary tidy` 盘点在途员工与已合入工作树：明确空闲且无风险的员工可直接 `employee retire --id <ID> --close-block` 回收，而工作中高上下文（`>= 70%`）员工经 `archive/handoff-*.md` 换班与候选已合入 worktree 清理均须**逐项列出并获用户明确确认后**再执行。

## 工作台目录结构

| 路径 | 用途 | 维护方式 |
| --- | --- | --- |
| `DASHBOARD.md` / `EMPLOYEES.md` / `TASKS.md` / `prs/README.md` | 总览、员工通信、待办与 PR 快照视图 | 自动生成，勿手改（可 `render` 重建） |
| `notes/`、`recipes/`、`tasks/` | 项目进展（`project`）、偏好（`user`）、跟进（`followup`）原件 | 通过 `notes` 命令或手改 Markdown |
| `worktrees/` | 所有员工工作目录与 Git 工作树 | 秘书创建与获准回收 |
| `archive/` | `/secretary tidy` 一次性换班交接文件（`handoff-*.md`） | 秘书指定精确路径，接手后即删 |
| `.secretary/` | 原子账本与信箱状态 | 机器维护，严禁手改 |

## 常用文档

- 秘书规范与完整 CLI：[skills/secretary/SKILL.md](skills/secretary/SKILL.md)
- 员工盘点、换班交接与工作树清理：[skills/secretary/references/tidy.md](skills/secretary/references/tidy.md)
- Git 与 Rex 启动、换代与回收：[skills/secretary/references/rex-launch.md](skills/secretary/references/rex-launch.md)
- 员工信箱规程：[skills/secretary/references/employee.md](skills/secretary/references/employee.md)
- PR 评论分诊参考：[skills/secretary/references/pr-comments.md](skills/secretary/references/pr-comments.md)

## 与旧版差异与升级说明

- **架构精简**：v3 移除了旧版内置雷达、自动派单器与工具拦截钩子，改为由秘书直接执行外部平台只读查询并记录核实快照，同时按需派员工使用 `gh` 与 Git 完成仓库排查、代码交付与外部写操作，通过原子账本、双向信箱与轻量双事件钩子完成闭环。
- **旧版只读保护**：旧版 v1/v2 工作台目录受只读保护且不自动迁移。升级时请在仓库外新建空目录重新执行 `init`，原有旧目录可保留供历史查阅。
- **安全边界**：本插件是本机可信协作约定而非安全沙箱，请仅用于可信仓库，切勿在笔记、快照或信件中放入密钥与凭据。
