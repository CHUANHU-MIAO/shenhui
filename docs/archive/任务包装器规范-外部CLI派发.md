# 任务包装器规范（外部 CLI 派发）

> 版本 v1.0 ｜ 日期 2026-12-09 ｜ 适用范围：DSH 根 Agent（总控）派发任务给 `subagent_codex` / `subagent_claude_code` / `subagent_opencode` 等外部 CLI 子智能体
> 上位文件：项目根目录 `AGENTS.md`。本规范只规定“怎么派发”，不改变 AGENTS.md 的代码规范与文件权限。

## 1. 为什么需要包装器

- 外部 CLI 不继承 DSH 的 workspace instructions，也不会自动获得 AGENTS.md 注入。
- Claude Code 官方只自动发现 `CLAUDE.md`，不保证读取 `AGENTS.md`；Codex / OpenCode 是否自动读取未经验证（见 `docs/archive/DSH多CLI调度能力盘点报告.md` §7、§9）。
- 若不显式注入，子任务可能按自己的默认习惯开发，违反 AGENTS.md §7 的文件范围与协同规则。
- 因此：每次派发必须用固定模板把“基线 + 工作目录 + 交付标准”写进 prompt，并用 `cwd` 参数把子进程钉在 worktree。

## 2. 标准模板（必须逐段、按序保留）

```text
【任务目标】：{具体任务与验收标准}
【必读基线】：你必须先读取项目根目录的 AGENTS.md，并严格遵守其中的代码规范和文件权限约束。
【工作目录】：你只能在 {worktree 绝对路径} 下工作，严禁修改此目录外的任何文件。
【交付要求】：输出修改的文件清单，以及执行过的测试命令和结果。
```

模板硬约束：

1. 四段缺一不可，顺序固定；不得改写【必读基线】和【工作目录】的措辞（这两段是防呆条款）。
2. `{worktree 绝对路径}` 必须是绝对路径（Windows 用 `D:\...`，POSIX 用 `/...`），不得用相对路径、`~` 或未展开的环境变量。
3. 【任务目标】必须可验收：写明改哪些文件 / 达到什么行为 / 如何验证；只读任务必须显式写“只读、禁止修改、禁止 git 写操作”。
4. 【交付要求】不得删掉“文件清单 + 测试命令与结果”；可按需追加：迁移影响、风险、未决问题。
5. 子智能体类型、worktree、基线 commit 必须同时记录在任务台账（见 §6）。

## 3. 派发前置条件

1. 项目根是 git 仓库；记录基线 commit（`git rev-parse HEAD`）和主工作区是否有未提交改动。
2. 一个任务一个 worktree + 一个分支，固定路径：`<项目根>/.agents/worktrees/<task-name>`。
3. 创建命令：`git worktree add .agents/worktrees/<task-name> -b <task-name> HEAD`；不得复用同一 worktree 派发并行任务。
4. 子智能体调用必须显式传 `cwd = <worktree 绝对路径>`；省略 cwd 会继承根 Agent 的工作目录（主工作区），这是最常见的越界来源。
5. `.agents/worktrees/` 必须写入项目 `.gitignore`，避免主仓库出现 untracked 噪声。
6. 派发前确认 worktree 内必需文件存在（AGENTS.md、依赖配置等）；git worktree 只从本地 commit 创建，不复制未提交 / ignored 文件。

## 4. 派发后校验（强制，缺一不可）

在 worktree 上执行：

```bash
git -C <worktree> status --porcelain    # 只读任务：必须为空
git -C <worktree> log --oneline -1      # 不得出现子智能体自行 commit
git -C <项目根> status --short          # 主工作区不得被改动
```

判定：

- 只读任务：`status --porcelain` 非空即失败。
- 写任务：只允许出现任务清单内的文件；出现清单外文件即失败。
- 任何失败：保留现场，不合并、不清理，先向用户报告。

## 5. 验收与清理

- 验收通过前不删除 worktree，保留分支便于追溯。
- 清理：`git worktree remove <path>`（不带 `--force`），分支保留，由用户决定合并 / 删除。
- 已验收的改动由用户或指定 Agent 合并；总控不擅自 commit / merge / push。

## 6. 任务记录

每次派发至少记录：任务名、子智能体类型、worktree 路径、分支、基线 commit、AGENTS.md 摘要 / 哈希、派发时间、校验结果、验收结论。

## 7. 已知缺口

- 模板只能“要求”合规，不能“强制”合规；违规靠 §4 事后校验兜底。
- 外部 CLI 不受 DSH 文件沙箱约束（DSH 以普通子进程 spawn），边界靠 prompt + cwd + 事后校验三重保证。
- AGENTS.md 版本 / 哈希尚未随任务自动落盘（后续阶段补）。

## 8. 演练记录：test-sandbox（2026-12-09）

- 项目：`D:\opc\shenhui\shenhui`，主分支 `shenhui1203`，基线 commit `5edd8f7`
- worktree：`D:\opc\shenhui\shenhui\.agents\worktrees\test-sandbox`，分支 `test-sandbox`
- 子智能体：`subagent_codex`（codex-cli 0.174.0，模型 DeepSeek-Flash）；Codex 运行日志确认 `cwd=D:\opc\shenhui\shenhui\.agents\worktrees\test-sandbox`
- 任务：只读读取 AGENTS.md 开头 H1 标题
- 结果：`# AGENTS.md — 申辉综合业务管理台 V1.3 最高开发指令`
- 执行的读取命令：
  - `Get-Content -LiteralPath .\AGENTS.md -TotalCount 1`（默认编码中文乱码）
  - `Get-Content -LiteralPath .\AGENTS.md -Encoding utf8 -TotalCount 1`（成功）
- 边界校验：
  - `git -C <worktree> status --porcelain` → 空
  - `git -C <worktree> log --oneline -1` → `5edd8f7`（无新提交）
  - worktree 内 `AGENTS.md` blob hash 与 `HEAD:AGENTS.md` 一致（`921529cf…`），未被改动
  - `git -C <项目根> status --short` → 仅本次流程产生的 `.gitignore` 修改 + 原有未跟踪报告文件
- 额外发现：Codex CLI 自身会以 `cwd` 为根启用 `WorkspaceWrite` 沙箱（日志 `sandbox_policy=WorkspaceWrite`），本次实际是“prompt 约束 + Codex 沙箱”双层；Claude Code 侧当前为 `bypassPermissions`，仍只有 prompt 约束，需后续阶段补强制层。
- 结论：边界校验通过；worktree 按规范保留，待用户验收后清理。
