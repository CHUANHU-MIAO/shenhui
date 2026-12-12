# DSH 多 CLI 调度能力盘点报告

> 项目：申辉综合业务管理台 V1.3  
> 阶段：第一阶段（只读盘点）  
> 盘点日期：2026-12-08  
> 需求与验收基线：《申辉综合业务管理台需求与实现方案-V1.3.pdf》  
> 开发规范：`AGENTS.md`（生效日期 2026-12-04）  
> 被盘点对象：DeepSeek Harness（DSH）0.2.2-rc.5，Desktop profile  
> 结论性质：只描述“当前事实上具备什么”，不把计划功能写成已实现

---

## 0. 结论摘要

1. **DSH 已能直接派发 Codex CLI 与 Claude Code CLI 的一次性任务**，可指定工作目录、并行启动、在结束时把最终文本回传父会话。两者均在本机实测成功（返回 `SMOKE_OK`）。
2. **DSH 对 Codex / Claude 的接入是“单次委派（one-shot）”**：子任务使用临时会话（Codex `ephemeral`、Claude `persistSession: false`），任务结束即释放；不能追问、不能恢复、不能暂停后续跑（只能等它结束或销毁会话）。
3. **DSH 没有 OpenCode 接入**：安装包内没有 OpenCode 的 subagent provider；本机也没有可用的 ACP 客户端 provider。直接在 DSH 的 shell 工具里调用 `opencode run` 会因沙箱下的子进程创建限制而 `EPERM`。
4. **DSH 的强项在“进程与生命周期管理”**：统一 provider 注册、cwd、取消、退出清理、后台 job 的 ID/状态/日志/终止、worktree 创建与归档保留、逐工具调用的自动审查（Auto review）。
5. **DSH 的缺口在“任务治理”**：没有任务状态机、文件所有权锁、任务级超时/重试、结构化任务报告、跨 CLI 统一任务 ID、AGENTS.md 强制注入与合规校验。当前只能支撑“并行派发 + 人工汇总”，不足以支撑“多 CLI 受控流水线”。
6. **最高风险是边界问题，不是功能问题**：外部 CLI 子智能体不经过 DSH 的文件沙箱；当前 profile 又把 Claude Code 配成 `bypassPermissions`。这意味着“DSH 沙箱”与“AGENTS.md 第 7 章文件范围”对 Claude 子任务没有实际约束力。
7. **建议在第二阶段先解决“规范注入 + 文件边界 + 任务报告”三件事**，再谈状态机、队列、重试和评审流水线；否则调度越自动化，越容易批量产生不合规改动。

---

## 1. 盘点范围、方法与证据基线

### 1.1 环境基线

| 项 | 实测值 | 证据 |
|---|---|---|
| DSH 版本 | `@deepseek-ai/dsh` 0.2.2-rc.5 | `D:\dp\resources\app.asar\dsh\node_modules\@deepseek-ai\dsh\package.json` |
| Profile | `desktop`（`DSH_PROFILE=desktop`） | 运行时环境变量 |
| 运行时 | Electron 内置 Node `v24.21.0`，`DSH_NODE_EXECUTABLE=D:\dp\DeepSeek Harness.exe` | 子进程报错输出 / 环境变量 |
| Codex CLI | `codex-cli 0.174.0` | `codex --version` |
| Claude Code CLI | `2.1.337` | `claude --version` |
| OpenCode CLI | `v2.4.4` | `opencode --version`（需重定向 XDG 目录，见 §3.3） |
| 项目 | `D:\opc\shenhui\shenhui`，分支 `shenhui1203`，HEAD `5edd8f7` | `git branch --show-current` / `git log -1` |
| 规范文件 | `AGENTS.md` 存在（11,080 字节）；无 `CLAUDE.md`、无 `opencode.json` | 项目根目录列表 |

### 1.2 证据类型

| 等级 | 含义 | 本报告用法 |
|---|---|---|
| E1 | 安装包源码、profile 配置、项目文件 | 证明“实现上有没有、怎么接线” |
| E2 | CLI `--help` / `--version` 实际输出 | 证明“CLI 原生支持哪些开关” |
| E3 | 实跑命令与真实输出 | 证明“本机当前能不能跑通” |
| E4 | 安装包内随附文档 / README | 证明“官方声明的语义与限制” |

> 所有结论优先用 E1/E2/E3；E4 只用于解释语义。凡只有 E4、没有本机实跑的，标为“待验证”。

### 1.3 状态定义

| 状态 | 含义 |
|---|---|
| **已具备** | 本机有实现、有配置，且实测可用；无需开发 |
| **部分具备** | 机制存在，但只覆盖部分场景，或缺少关键保证（如只记录最终文本、只支持本地子代理） |
| **未具备** | 安装包/配置/工具中找不到对应能力 |
| **待验证** | 有线索或官方声明，但本阶段没有足够证据下结论 |

---

## 2. 能力总览（先看这一张表）

### 2.1 三种 CLI 的“原生能力 vs 经 DSH 调度”

| 能力 | Codex 原生 | 经 DSH（`subagent_codex`） | Claude 原生 | 经 DSH（`subagent_claude_code`） | OpenCode 原生 | 经 DSH |
|---|---|---|---|---|---|---|
| 非交互执行 | 已具备 | **已具备** | 已具备 | **已具备** | 已具备 | 未具备 |
| 指定工作目录 | 已具备 | 已具备 | 部分具备 | 已具备 | 待验证 | 未具备 |
| 接收任务指令 | 已具备 | 已具备 | 已具备 | 已具备 | 已具备 | 未具备 |
| 获取完整输出 | 已具备 | **部分具备（仅最终文本）** | 已具备 | **部分具备（仅 result）** | 部分具备 | 未具备 |
| 获取退出码 | 已具备 | 部分具备（仅失败诊断） | 已具备 | 部分具备（仅失败诊断） | 待验证 | 未具备 |
| 超时控制 | 未具备 | **未具备** | 未具备 | **未具备** | 未具备 | 未具备 |
| 中断 | 已具备 | 部分具备（销毁即取消） | 已具备 | 部分具备（销毁即取消） | 待验证 | 未具备 |
| 会话恢复 | 已具备 | **未使用（ephemeral）** | 已具备 | **未使用（persistSession=false）** | 已具备 | 未具备 |
| 权限审批/工具限制 | 已具备 | 部分具备（固定模式） | 已具备 | 部分具备（固定模式，当前 bypass） | 部分具备 | 未具备 |

### 2.2 DSH 调度层能力

| 能力 | 状态 | 一句话结论 |
|---|---|---|
| 单任务派发 | 已具备 | `subagent` / `subagent_codex` / `subagent_claude_code` |
| 多任务并行 | 已具备 | 同一条消息内多个调用；workflow `parallel()` |
| 串行依赖 | 部分具备 | workflow `pipeline()` / `await`；Team `blockedBy`；无通用 DAG 引擎 |
| 任务队列 | 部分具备 | 本地 inbox FIFO；job 每 owner 最多 10 个；无持久任务队列 |
| 失败重试 | 未具备 | 无任务级 retry；只有 LLM 请求级 retry |
| 暂停/恢复 | 部分具备 | 无“暂停”；中断可用；本地子代理可恢复，外部 CLI 不可 |
| 执行状态跟踪 | 部分具备 | job 5 态；`list_agents` 只有 running/inactive；无任务状态机 |
| 结果汇总 | 部分具备 | 完成通知 + workflow 返回值；无报告 schema/汇总文件 |
| 不同 CLI 统一管理 | 部分具备 | 统一 provider seam；仅 2/3 CLI；无统一任务模型 |
| 独立 Worktree | 部分具备 | 可创建并切换；不能按子代理自动创建；无锁 |
| 文件冲突检测 | 未具备 | 无所有权/锁；Team `writeScopes` 仅警告 |
| 日志与会话 | 部分具备 | 会话 JSONL 完整；外部 CLI 内部 transcript 不落盘 |
| 人工审批节点 | 部分具备 | Auto review 逐工具调用；无任务阶段门禁 |
| 独立代码评审 | 未具备 | 无内置 reviewer；可人工用 workflow/subagent 拼 |

---

## 3. 三种 CLI 的实际接入方式与逐项证据

### 3.1 Codex CLI

#### 3.1.1 DSH 是怎么接的

- Provider 包：`@deepseek-ai/dsh-subagent-codex`，注册名 `codex`，工具名 `subagent_codex`。
- 不调用 PATH 上的 `codex`，而是启动**随包安装的** `@openai/codex`：`[process.execPath, CODEX_PACKAGE_BIN, 'app-server', '--stdio']`。
- 实测随包版本是 **0.153.4**，而本机 `codex` CLI 是 **0.174.0**（版本漂移，见 §8）。
- 子进程 cwd = 请求的 `cwd`，同时写入 `thread/start` 的 `cwd`。
- 线程 `ephemeral: true`，任务结束即销毁，不保留会话文件。
- 权限模式三选一：`never`（默认）、`approve-for-me`、`dangerously-bypass-approvals-and-sandbox`。

证据：E1（`dsh-subagent-codex/src/index.ts`、`run.ts`、`wire.ts`）、E2、E3、E4。

#### 3.1.2 逐项能力

| 能力 | 状态 | 证据与说明 |
|---|---|---|
| 非交互执行 | 已具备 | 原生 `codex exec`；DSH 启动 `codex app-server --stdio` 并走 `initialize` → `thread/start` → `turn/start`。E1/E2/E3 |
| 指定工作目录 | 已具备 | 原生 `-C/--cd`；DSH 把 `cwd` 传给 spawn 与 `thread/start`。E1 `run.ts:140-143,238`；E3 冒烟 cwd 为临时目录 |
| 接收任务指令 | 已具备 | 原生 prompt 参数或 stdin；DSH 把文本 block 作为 `turn/start.input`。E1 `wire.ts:322-325` |
| 完整输出 | 已具备（原生）/ 部分具备（经 DSH） | 原生 `--json` 输出 JSONL、`-o` 写最后消息；DSH 只收集 `agentMessage` 的 final/partial/unphased 文本，**不落盘工具事件、推理、命令明细**。E1 `wire.ts:395-400`、`run.ts:356` |
| 退出码 | 已具备（原生）/ 部分具备（经 DSH） | 子进程退出码/信号被 `SubprocessOutcome` 捕获，但只在失败诊断里拼进错误文本；成功时模型只拿到结果文本。E1 `run.ts:96-102` |
| 超时控制 | 未具备 | `codex exec` 无超时参数；DSH provider 没有任务超时，`disposeGraceMs` 只是终止宽限（默认 3000ms）。E1 `index.ts:48-58`、`run.ts:36` |
| 中断 | 部分具备 | 可发 `turn/interrupt` 并终止进程；但 DSH 当前没有把 `interrupt_agent` 暴露给模型（见 §4）。E1 `wire.ts:381-387`、`run.ts:306-313` |
| 会话恢复 | 已具备（原生）/ 未使用（DSH） | 原生 `codex exec resume <id>`、`--last`；DSH 用 ephemeral thread，**没有保存 thread id 供恢复**。E2/E1 `wire.ts:290-301` |
| 权限审批/工具限制 | 已具备（原生）/ 部分具备（经 DSH） | 原生 `-s/--sandbox`、`-a/--ask-for-approval`、`--add-dir`；DSH 固定 provider 级模式，`never` 下 `approvalPolicy=never` 且不设 sandbox（由 Codex 自身配置决定），审批请求自动 `decline/cancel`，没有按任务的 allow/deny 列表。E1 `wire.ts:32-43,574-633` |

#### 3.1.3 本机实测

- 通过 DSH 派发：`subagent_codex`，cwd 为临时目录，任务为“只回复 SMOKE_OK，不要改文件/执行命令”。
- 结果：完成通知 `stopReason: "completed"`，最终文本 `SMOKE_OK`；会话日志记录 `subagent/catalog`（childId `2dec6492-…`）与 `subagent-settled` 通知。
- 结论：**DSH→Codex 的通路本机可用**，但只回到最终文本。

#### 3.1.4 直接 shell 调用 Codex 的限制（重要）

在 DSH 的 `pwsh` 工具里直接跑 `codex exec`，实测：

```text
Error: failed to initialize in-process app-server client: 拒绝访问。 (os error 5)
```

把 `CODEX_HOME` 重定向到临时目录后可以启动，并在 JSONL 里拿到 `thread.started` / `thread_id`，但随后因网络传输超时进入重连循环（已终止）。

含义：

- DSH 的 shell 沙箱下，Codex 默认 `~/.codex` 的写入被拒（报错同时伴随 arg0 临时目录、PATH alias 的 `拒绝访问`），这是启动失败的合理解释，但本阶段未逐项隔离验证。
- 若未来要用“shell 调 CLI”的方式接入，必须显式重定向 `CODEX_HOME`，并解决网络/代理；这比走 host 侧 provider 脆弱得多。

---

### 3.2 Claude Code CLI

#### 3.2.1 DSH 是怎么接的

- Provider 包：`@deepseek-ai/dsh-subagent-claude-code`，注册名 `claude-code`，工具名 `subagent_claude_code`。
- 使用官方 `@anthropic-ai/claude-agent-sdk`（随包 **0.3.263**），SDK 再拉起它自带的 Claude Code 可执行文件（manifest 版本 **2.1.263**）；本机全局 `claude` 是 **2.1.337**（版本漂移，见 §8）。
- SDK options 里固定：`cwd`、可选 `model`、`persistSession: false`、`permissionMode`、`disallowedTools`、`canUseTool`、`onElicitation`、`onUserDialog`、自定义 spawn。
- 默认 `permissionMode = dontAsk`；本 profile 覆盖为 **`bypassPermissions`**（见 §7）。

证据：E1（`dsh-subagent-claude-code/src/index.ts`、`run.ts`）、E2、E3、E4。

#### 3.2.2 逐项能力

| 能力 | 状态 | 证据与说明 |
|---|---|---|
| 非交互执行 | 已具备 | 原生 `claude -p`；DSH 走 SDK `query()`，实测返回 `SMOKE_OK`。E2/E3 |
| 指定工作目录 | 部分具备（原生）/ 已具备（经 DSH） | 原生没有 `--cd`，靠进程 cwd + `--add-dir`；DSH 把 `cwd` 传给 SDK options。E1 `run.ts:327`；E3 冒烟 cwd 生效 |
| 接收任务指令 | 已具备 | 原生 prompt 参数 / `--input-format stream-json`；DSH 把文本拼成一个 SDK prompt。E1 `run.ts:184-199` |
| 完整输出 | 已具备（原生）/ 部分具备（经 DSH） | 原生 `--output-format json/stream-json`；DSH 消费整个 SDK 流，但只取严格 success 的 `message.result`，**不保存工具调用、thinking、usage、session_id**。E1 `run.ts:206-261` |
| 退出码 | 已具备（原生）/ 部分具备（经 DSH） | 子进程 exit code/signal 只出现在失败诊断；成功时返回 result 文本。E1 `run.ts:81-96,539-560` |
| 超时控制 | 未具备 | `claude` 无超时参数；DSH 无任务超时。E2/E1 |
| 中断 | 已具备（原生）/ 部分具备（经 DSH） | SDK `AbortController` + `query.close()` + 终止进程；但没有 `interrupt_agent` 工具。E1 `run.ts:394-401,577-585` |
| 会话恢复 | 已具备（原生）/ 未使用（DSH） | 原生 `-r/--resume`、`-c/--continue`、`--session-id`、`--fork-session`；DSH 固定 `persistSession: false`，**不保存 session id**。E2/E1 `run.ts:330` |
| 权限审批/工具限制 | 已具备（原生）/ 部分具备（经 DSH） | 原生 `--permission-mode`（含 dontAsk/manual/acceptEdits/plan/bypassPermissions/auto）、`--permission-prompts none`、`--allowedTools`、`--disallowedTools`、`--tools`、`--restricted`；DSH 只固定一个 provider 级模式，且仅 `disallowedTools: AskUserQuestion`（plan 模式再加 `ExitPlanMode`）。E1 `run.ts:331-336`、profile `cordis.patch.yml:172-175` |

#### 3.2.3 本机实测

- 通过 DSH 派发：`subagent_claude_code`，cwd 临时目录，只回复 `SMOKE_OK`。
- 结果：完成通知 `stopReason: "completed"`，最终文本 `SMOKE_OK`；会话日志记录 childId `7c3f7fdf-…`。
- 结论：**DSH→Claude 的通路本机可用**，但同样只回最终文本。

#### 3.2.4 “项目规范是否被继承”的关键发现

- 项目根目录**没有 `CLAUDE.md`**。
- DSH 的 Claude provider **没有设置 `systemPrompt` / `appendSystemPrompt`**，只传任务文本与 cwd。
- `claude --help` 官方只提到 `CLAUDE.md` 自动发现，**未提到 `AGENTS.md`**。

因此在当前配置下，**DSH 没有向 Claude 子智能体显式注入 AGENTS.md，项目也没有 CLAUDE.md 桥接**；它至少拿到的只有任务 prompt + 自己的全局/项目 Claude 配置。Claude Code 本身是否会把 cwd 下的 `AGENTS.md` 当作记忆文件额外读取，本阶段**没有做行为验证**（列入 §11 V2）。这是第二阶段必须优先解决的问题（详见 §9、§10）。

---

### 3.3 OpenCode CLI

#### 3.3.1 原生能力

| 能力 | 状态 | 证据与说明 |
|---|---|---|
| 非交互执行 | 已具备 | `opencode run`；`opencode --version` 实测 `v2.4.4`。E2/E3 |
| 指定工作目录 | 待验证 | 顶层 usage 有 `[<directory>]` 位置参数；`opencode run` 的 usage 只列 `[<message...>]`。未在非沙箱环境实跑确认“目录参数在 run 下如何生效”。E2 |
| 接收任务指令 | 已具备 | `opencode run [flags] [<message...>]`，支持 `--file`。E2 |
| 完整输出 | 部分具备（原生）/ 未验证（经 DSH） | `--format json` 可选；未能在 DSH 沙箱内实跑（见下）。E2 |
| 退出码 | 待验证（原生）/ 未具备（经 DSH） | 原生进程退出码；本机在沙箱内只观测到 EPERM 退出 1。E3 |
| 超时控制 | 未具备 | `--help` 无超时参数。E2 |
| 中断 | 待验证 | `--help` 没有专门的中断命令；本阶段未在非沙箱环境实跑验证信号行为。E2 |
| 会话恢复 | 已具备 | `--session <id>`、`--continue`、`--fork`。E2 |
| 权限审批/工具限制 | 部分具备 | `--auto`（自动批准未显式拒绝的权限）；具体权限规则如何配置，本阶段未核对 OpenCode 配置 schema；CLI 没有 `allowedTools/deniedTools` 这类开关。E2 |

#### 3.3.2 DSH 接入现状：未具备

- 安装包的 `node_modules/@deepseek-ai` 下**没有 OpenCode 的 subagent provider**。
- 安装包里有 `dsh-acp`（DSH 作为 ACP **服务器**）和 `dsh-acp-app`，但**没有 `dsh-subagent-acp`**（ACP 客户端 provider）；随附文档也写明“仓库客户端使用 `dsh-subagent-acp`”，而该包不在本安装中。
- 因此 DSH 目前既不能把 OpenCode 当 provider 派发，也不能通过 ACP 消费 OpenCode。
- `opencode acp` 确实存在（`opencode acp --help` 可用），是一条**未来可评估**的接入路径，但需要额外的 ACP 客户端 provider（开发或安装），不属于“已具备”。

#### 3.3.3 在 DSH shell 沙箱内直接调用：不可用

实测：

```text
opencode run --format json "Reply with exactly SMOKE_OPENCODE."
Error: EPERM: operation not permitted, uv_spawn 'D:\npm-global\node_modules\@opencode\cli\bin\opencode.exe'
```

加 `--standalone` 仍然 EPERM。原因与 DSH Windows 沙箱对“子进程管道/命名管道”的限制一致：OpenCode CLI 会再拉起自己的可执行文件作为后台 server，而沙箱不允许该子进程创建。

结论：

- **不能在 DSH 的 `pwsh` 工具里可靠地 shell 调 OpenCode**（至少在当前 workspace-write 沙箱下）。
- 正确方向是 host 侧 provider（像 Codex/Claude 那样），或显式提权后运行；后者会失去隔离与统一日志，不建议作为长期方案。

---

## 4. 多 Agent 调度能力

### 4.1 逐项结论

| 能力 | 状态 | 证据与说明 |
|---|---|---|
| 单任务派发 | 已具备 | `subagent`（本地 spawn）、`subagent_codex`、`subagent_claude_code`；E3 两个外部 CLI 均成功 |
| 多任务并行 | 已具备 | 同一条 assistant 消息里并行调用两个工具，两个都返回；`workflow` 的 `parallel()` 也可并发。E3/E1 |
| 任务串行依赖 | 部分具备 | `workflow` 脚本可用 `await` / `pipeline()`；Team 任务有 `blockedBy`；**没有通用 DAG 调度器**，依赖要靠脚本/模型自己表达。E4 `workflow.zh.md`、E1 `types.ts` |
| 任务队列 | 部分具备 | 本地子代理 inbox 是 FIFO；job 每 owner `maxConcurrentJobsPerOwner=10`，超限拒绝而非排队；**没有持久任务队列**。E4 `jobs.zh.md:386`、E1 |
| 失败重试 | 未具备 | 没有任务级 retry API；`workflow` 只能脚本里手写；只有 LLM 请求级 `llm/retry`。E1/E4 |
| 暂停与恢复 | 部分具备 | 没有“暂停”；`job_kill` / dispose 可中断；本地子代理可 `send_message` 恢复，外部 CLI 明确“不接受后续消息”。E4 `subagent.zh.md:198`、`tool-subagent README:62` |
| 执行状态跟踪 | 部分具备 | job 有 `running/stopping/completed/killed/failed`；`list_agents` 只有 `running/inactive`，且**外部 CLI 子代理不出现在 `list_agents`**（实测只显示 `lead`）。E3/E4 |
| 任务结果汇总 | 部分具备 | 完成通知带最终文本、`stopReason`、`senderSessionId`；workflow 返回 JSON；**没有统一的报告 schema 或汇总文件**。E3/E4 |
| 不同 CLI 统一管理 | 部分具备 | 统一 `ctx.subagents` provider seam 与 `SubagentRun` 生命周期；但 Codex/Claude 各自一个工具、各自配置，OpenCode 缺席，且没有统一任务模型。E1/E4 |

### 4.2 任务状态建议与 DSH 现状对照

| 建议状态 | DSH 当前对应 | 差距 |
|---|---|---|
| pending | 无 | job 不做排队；Team 任务有 `pending`，但 Team 默认关闭且不能归属外部 CLI |
| assigned | 无 | Team 任务有 owner，但只支持“可继续执行的本地后代” |
| running | job `running`；`list_agents` `running` | 外部 CLI 任务不在 `list_agents` |
| review | 无 | forge 面板有 PR/检查，但没有“任务进入 review”的状态 |
| blocked | 无 | Team `blockedBy` 是依赖，不是阻塞状态 |
| failed | job `failed`；子代理 `stopReason: error` | 没有持久任务记录承载 |
| partial | 无 | workflow 非 completed 直接报错，不产出 partial 状态 |
| passed / rejected | 审批 `allowed-once` / 拒绝 | 这是“工具调用审批”，不是任务验收 |
| merged | 无 | 合并要靠 `gh`/人工，DSH 无任务合并状态 |

结论：**建议的 10 个状态没有一个现成的统一承载**；只能从 job/Team/审批三个不同子系统拼，且拼不出 `review/passed/rejected/merged`。这是一项明确的“需开发”。

### 4.3 Workflow 的实际定位

- `workflow` 是 DSH 里最接近“调度器”的东西：脚本里 `phase()`、`parallel()`、`pipeline()`、`agent(prompt, {schema})`、`run_in_background`。
- 支持把一次运行注册成 job：`{ kind: 'background', jobId, runId }`，可用 `job_kill` 取消，结果通过 job result 返回一次。
- 但它是**一次性脚本执行**：没有持久任务表、没有断点续跑、没有任务级重试、没有人工审批门禁；脚本本身不能创建 worktree（没有 fs/git API）。

结论：**workflow 适合“一次性 fan-out + 汇总”，不适合当长驻任务编排服务**。

---

## 5. 工作区隔离能力（Git Worktree）

### 5.1 逐项结论

| 能力 | 状态 | 证据与说明 |
|---|---|---|
| 为不同 Agent 创建独立工作区 | 部分具备 | `create_worktree` 一次创建一个 worktree，并**切换调用 Session 的 cwd**；不能“指定给某个子 Agent 创建”。可行做法是根 Agent 先建，再把 `path` 作为子 Agent 的 `cwd` 传入。E4 `tool-worktree README:37,86` |
| 指定分支 | 部分具备 | 每次创建**新分支**，`from` 指定本地提交/分支；不能检出已存在分支。E4 `worktree README:35` |
| 检查工作区状态 | 部分具备 | 没有 DSH 工具；只能 `git worktree list`/`git status`，或看 Forge 面板。E4 |
| 识别文件修改范围 | 部分具备 | Forge 面板/git diff 可看；会话日志没有逐文件清单（实测 `workspace/changes` 只带 `{"turn":N}`）。E3/E4 |
| 防止多个 Agent 同时修改同一文件 | **未具备** | 没有文件所有权/锁；Team 的 `writeScopes` 只产生警告、绝不阻止；DSH 系统提示也明确写“Bash/格式化/脚本可覆盖并发编辑，没有冲突检测”。E4 `agent-team README:77`、E1 系统提示 |
| 任务结束后保留未验收工作区 | 已具备 | 离开 worktree 保留文件与分支；归档清理满足“仍被引用/创建者只读/retainOnArchive”时保留。E4 `worktree README:39` |
| 安全清理已验收工作区 | 部分具备 | 归档时用不带 `force` 的 `git worktree remove`，脏工作区/子模块/锁/分离 HEAD 都会保留；**没有手动 remove/merge 工具**，分支永不删除。E4 `worktree README:39,86` |

### 5.2 关键限制

1. **默认路径**是 `<当前检出根>/.agents/worktrees/<name>`；只从本地提交创建，不复制未提交/未跟踪/被忽略文件，不拉取远端、不初始化子模块、不装依赖。
2. **创建即切换**调用 Session 的 cwd；要为 N 个 Agent 建 N 个 worktree，根 Agent 必须反复“创建→切回”，没有批量/绑定 API。
3. **没有锁**：两个 Agent 完全可以被指向同一个 worktree，或同时写主工作区；DSH 不会拒绝。
4. **归档清理**是“尽力安全”：`git status` 不报告的 ignored / skip-worktree / assume-unchanged 改动会被 Git 一并丢掉；仍在写的进程会让删除失败并保留。
5. **Forge 面板**能看变更请求/GitHub PR，但“模型目前还没有读取已绑定变更请求的工具”（官方限制原文）。

结论：**Worktree 是当前唯一可用的物理隔离手段，但它只解决“目录隔离”，不解决“文件所有权/并发冲突/验收后合并”**。

---

## 6. 日志与会话能力

### 6.1 逐项结论

| 能力 | 状态 | 证据与说明 |
|---|---|---|
| 每个任务唯一 ID | 部分具备 | job：`<kind>-<16hex>`（实测 `pwsh-230fc2bb24e74de6`）；子代理：catalog 里有 `childId`（UUID），但工具只返回 `name`；workflow：`runId`。**没有跨 CLI 的统一任务 ID**。E3/E1 |
| 记录 CLI/模型/启动参数 | 部分具备 | 会话 `request/header` 记录 DSH 自己的 provider/model；`tool/call` 记录 `cwd/prompt/name/description`；job `label` 记录完整 shell 命令。**外部 CLI 的 argv、实际模型、CLI 版本不记录**。E3 |
| 开始/结束/耗时/退出码 | 部分具备 | job 有 `startedAt/finishedAt/status/detail: "exit code: 0"`；子代理只有 `childCreatedAt`，完成通知只有 `stopReason`，**没有耗时/退出码**。E3 |
| 保存完整执行日志 | 部分具备 | 会话日志是 zstd 多帧 JSONL，持久化 tool call/result、job、审批、catalog；但**外部 CLI 内部 transcript 不落盘**（Codex `ephemeral`、Claude `persistSession:false`），stderr 只转发到宿主 stderr。E1/E3 |
| 保存会话标识 | 部分具备 | DSH 会话 `session-<uuid>`、子代理 `childId` 有；**外部 CLI 自己的 session/thread id 不保存**（Codex 的 `thread.started.thread_id` 只在 CLI stdout 出现，DSH 不采集）。E3/E1 |
| 恢复中断任务 | 部分具备 | DSH 会话可 `dsh tui --resume <session>`；本地子代理可恢复；**外部 CLI 子任务不可恢复**（一次性），job 被 kill 后也不能续跑。E2/E4 |
| 任务与 Git 提交/Worktree 对应 | 部分具备 | `plugin:worktree/created` 事件 + worktree 投影；没有“任务→commit”的映射；Forge 的 PR 绑定靠 `gh`，模型无读取工具。E4/E3 |

### 6.2 实测会话日志样例（已脱敏）

当前会话日志路径：

```text
C:\Users\Admini\.dsh\sessions\--D-opc-shenhui-shenhui--\session-<uuid>\session.v4.jsonl.zstd
```

解压后可见：

```json
{"type":"job/registered","data":{"jobId":"pwsh-230fc2bb24e74de6","owner":"session-...","kind":"pwsh","label":"git -C ... log --oneline","startedAt":1796695596685,"toolCall":{"callId":"call_...","rootCallId":"call_..."}}}
{"type":"job/settled","data":{"jobId":"pwsh-230fc2bb24e74de6","status":"completed","detail":"exit code: 0","startedAt":1796695596685,"finishedAt":1796695597503,"producerReported":true}}
{"type":"subagent/catalog","data":{"version":3,"childId":"2dec6492-0e63-4842-a74c-5d1be9ac7d1d","childCreatedAt":1796744357865,"mode":"external","label":"Codex 冒烟测试","name":"smoke-codex"}}
{"type":"user/message","data":{"source":{"kind":"subagent-settled","form":"notice","summary":"Background subagent smoke-codex finished. It cannot receive follow-up messages.","stopReason":"completed","senderSessionId":"2dec6492-..."},"content":[... "SMOKE_OK"]}}
```

这组证据说明：

- **job 侧**：ID、owner、命令、起止时间、退出码、状态都齐，适合做审计。
- **子代理侧**：只有“创建目录项 + 结束通知”，没有 provider 名、CLI 版本、模型、耗时、退出码、完整输出；`mode: external` 是唯一标识“这是外部 CLI”。
- **审批侧**：另有 `approval/asked` / `approval/decided` 记录（含工具名、理由、`allowed-once`），说明审批链有持久记录。

### 6.3 关键判断

- 如果验收要求“每个任务能追溯：谁跑的、哪个 CLI、什么模型、跑了多久、退出码多少、改了哪些文件、测试到底跑没跑”，**当前 DSH 的日志只能满足一半**：DSH 自己的 job 满足，外部 CLI 子任务不满足。
- 会话日志是“父会话视角”，不是“子任务视角”；子任务没有独立可查询的执行记录。

---

## 7. 审批、安全与权限（对调度方案影响最大的一节）

### 7.1 DSH 的沙箱边界

- `workspace-write` 只约束**文件系统效果**，且只作用于经过 `ctx.sandbox` 的消费者（bash/pwsh、文件工具）。
- **外部 CLI 子智能体不走这层沙箱**：Codex/Claude provider 直接 `ctx.subprocess.spawn()`，没有 `ctx.sandbox` 包装。
- 结论：**DSH 的 workspace-write 不能限制 Codex/Claude 子进程写哪里**；它们的边界由各自的原生 sandbox/permission 决定。

### 7.2 当前 profile 的实际权限配置

- Claude：`subagent-claude-code` 的 `permissionMode` 被覆盖为 **`bypassPermissions`**（profile `cordis.patch.yml:172-175`），SDK 侧还会 `allowDangerouslySkipPermissions: true`。
- Codex：默认 `permissionMode: never` → `approvalPolicy: "never"`，不设 sandbox，由 `~/.codex/config.toml` 决定；本机配置未显式写 `sandbox_mode`，走 Codex 默认。
- 结果：**Claude 子任务当前拥有“跳过权限检查”的全盘能力；Codex 子任务至少是“不请求人工审批”的无人值守模式**。

这与 AGENTS.md 第 7 章“每个 Agent 只修改被分配的文件范围”“涉及数据库/权限/迁移必须先给方案”的精神存在明显张力。按最高原则第 5 条，**这属于需要报告并等待确认的冲突风险，不能在调度层默认延续**。

### 7.3 Auto review（逐工具调用审批）

- profile 启用了 `@deepseek-ai/dsh-experimental-auto-review`（`package.json` bundles）。
- 它在**每个工具 body 执行前**用当前 agent 的模型审查，按风险分级：low 直接放行；medium 需要当前用户或直接父级明确授权；high 始终拒绝；不确定则拒绝。
- 被拒绝的调用会走 `ask` 审批；记录为 `approval/asked` + `approval/decided`，实测 `outcome: "allowed-once"`。
- **关键限制**：官方明确写“进程外 child 在父委派调用获准后保留原生权限系统”。也就是说，DSH 只审查“要不要启动这个 Codex/Claude 子任务”，**不审查子任务内部具体改哪个文件、跑哪条 SQL**。

### 7.4 Git 权限

- DSH 没有内置的 commit/push/merge 权限开关；这些动作由 shell 工具执行，受沙箱与 Auto review 约束。
- 当前 profile 没有“禁止 commit”的配置；AGENTS.md 也没有“禁止 commit”的原文。按本次要求：**不把“禁止 commit”写成 AGENTS.md 已有规定**；若后续要限制，应标为“DSH 额外安全策略”并单独确认。
- DSH 不会自动扫描“数据库文件、附件、密钥、真实客户数据”并阻止提交；这项目前只能靠提示词、Auto review 和人工评审。

---

## 8. 关键缺口与风险清单

| 编号 | 缺口/风险 | 严重度 | 现状证据 | 影响 |
|---|---|---|---|---|
| R1 | AGENTS.md 未注入外部 CLI 子任务 | 高 | Claude provider 无 systemPrompt、项目无 CLAUDE.md；Codex/Claude/OpenCode 是否自动读 AGENTS.md 均未验证 | 子任务可能按自己的默认习惯开发，违反项目规范 |
| R2 | 无文件所有权/修改锁 | 高 | 无锁服务；Team `writeScopes` 仅警告；系统提示承认无冲突检测 | 多 Agent 并行必然出现同文件覆盖，直接违反 AGENTS.md §7.1/§7.2 |
| R3 | 外部 CLI 绕过 DSH 沙箱与 Auto review | 高 | provider 直接 `ctx.subprocess.spawn`；Auto review 只管父调用 | 子任务可全盘写（Claude 当前 bypass），DSH 无法兜底 |
| R4 | 外部任务无结构化执行记录 | 高 | catalog 只有 childId/时间；完成通知只有 stopReason；无耗时/退出码/模型/CLI 版本 | 无法按 AGENTS.md §8 完成定义验收，无法审计 |
| R5 | OpenCode 无接入路径 | 高 | 安装包无 provider；无 `dsh-subagent-acp`；shell 调用 EPERM | 三种 CLI 统一调度目前只能覆盖 2 种 |
| R6 | 无任务级超时 | 高 | provider 无 timeout；`disposeGraceMs` 只是终止宽限 | 外部 CLI 卡死会长期占用会话/进程 |
| R7 | 无任务级重试/断点续跑 | 中 | 无 retry API；外部 CLI 一次性；job kill 后不可续 | 长任务失败只能整段重来，成本高 |
| R8 | 无统一任务 ID/状态机 | 中 | job/childId/runId 三套 ID；建议的 10 状态无承载 | 无法做队列、看板、验收门禁 |
| R9 | 版本漂移 | 中 | DSH 随包 Codex 0.153.4 vs 本机 0.174.0；Claude 2.1.263 vs 2.1.337 | 同一任务在不同入口行为可能不一致，难复现 |
| R10 | 无结构化报告 schema | 中 | Codex/Claude provider `NO_START_CAPABILITIES`，不支持 `outputSchema` | 第六阶段的 11 项报告只能靠提示词，不能强校验 |
| R11 | 结果汇总/独立评审未内置 | 中 | 无 reviewer；Forge 面板只展示，不产出评审结论 | 需要额外 workflow/人工流程，易漏审 |
| R12 | 直接 shell 调 CLI 受沙箱限制 | 中 | Codex `~/.codex` 写入被拒；OpenCode EPERM | “用 shell 包一层”的方案不可靠，必须走 provider |

---

## 9. 与 AGENTS.md 的逐条对照（只列有风险的）

| AGENTS.md 条款 | DSH 现状 | 判断 |
|---|---|---|
| §0.5 每项任务开始前读 AGENTS.md、V1.3 章节和相关代码 | 根 Agent 有 workspace instructions；外部 CLI 子任务没有注入 | **未具备**（第二阶段首要） |
| §7.1 每个 Agent 只修改被分配的文件范围 | 沙箱只给 workspace 根，不给“文件白名单”；无锁 | **未具备** |
| §7.2 不得同时修改 AGENTS.md/公共配置/同一 migration/同一模型文件 | 无所有权/锁；Team 仅警告 | **未具备** |
| §7.3 数据库模型、权限、迁移、通知、AI 工具先给方案再落盘 | Auto review 可拦单次高风险写，但没有“任务级方案审批”节点 | **部分具备**（只能兜底单次调用） |
| §7.6 发现 V1.3 未定义/冲突先停止、记录待确认 | 靠提示词；无自动检测/阻断 | **未具备**（需流程约束） |
| §7.7 不得提交数据库文件、附件、密钥、真实客户数据 | 无提交扫描；靠 Auto review/人工 | **未具备**（技术兜底） |
| §8 完成定义（权限测试、迁移一致、旧调用兼容、单测回归、审计、文档回滚） | 无任务完成校验器；报告靠模型自述 | **未具备**（需报告 schema + 验收器） |

> 这些不是“DSH 的 bug”，而是“DSH 通用能力”与“本项目强规范”之间的落差。第二阶段要做的，是把项目规范变成 DSH 可执行的门禁，而不是再写一份规范。

---

## 10. 对第二阶段的输入（不实施，只给方向）

1. **规范注入层**：在每次派发前，把“AGENTS.md 摘要 + V1.3 对应条款 + 相关代码/测试路径 + 报告模板”拼成任务包，作为 prompt 的一部分；同时记录 AGENTS.md 的版本/哈希，保证可追溯。
2. **文件边界层**：任务包必须声明 `writeScopes`（文件/目录白名单）；派发前检查冲突并加锁；外部 CLI 结束后用 `git diff --name-only` 对照白名单，超范围即判失败。
3. **Worktree 绑定层**：一个任务一个 worktree + 一个分支；`cwd` 显式传入；禁止多个任务共用同一 worktree；验收前不清理。
4. **报告与验收层**：固定 11 项报告模板；能机器校验的（文件清单、测试命令/退出码、migration revision）必须机器校验；不能校验的（风险、待确认）保留人工确认。
5. **OpenCode 接入层**：优先评估 `opencode acp` + 补一个 ACP 客户端 provider；其次评估 `opencode serve` API；不要把 shell 调用当长期方案。
6. **审批层**：保留 Auto review 作为兜底，但增加“任务阶段门禁”（方案审批、合并审批），并明确它只覆盖 DSH 调用，不覆盖外部 CLI 内部动作。

> 以上均为“需要开发/需要配置”，不是当前已具备。

---

## 11. 待验证清单（阶段二开工前必须补的实验）

| 编号 | 待验证项 | 方法 |
|---|---|---|
| V1 | Codex 在项目 cwd 下是否自动读取 AGENTS.md | 用受控任务问“本项目技术栈/禁止事项”，对照 AGENTS.md；再在空 cwd 做对照 |
| V2 | Claude 是否完全不读 AGENTS.md | 同上；并检查是否可通过 `--append-system-prompt`/`CLAUDE.md` 桥接 |
| V3 | OpenCode 原生 `run` 的 cwd 语义、JSON 输出、退出码 | 在非沙箱临时环境实跑；记录 `--format json` 字段 |
| V4 | DSH 外部子代理是否真的不受 workspace-write 限制 | 在 worktree 外写一个临时文件，观察是否成功（隔离环境） |
| V5 | `create_worktree` 为多 Agent 复用的可行操作序列 | 在临时 git 仓库演练“建 N 个 → 分别派发 → 切回” |
| V6 | job 超时/终止后进程树是否彻底回收 | 用长任务 + `job_kill`，检查残留进程 |
| V7 | Auto review 对 `subagent_codex/claude` 的覆盖边界 | 构造中风险任务，观察是否只审“启动调用” |
| V8 | 会话恢复后子代理 catalog/结果是否仍可读 | `dsh tui --resume` 后查询 |

---

## 附录 A：证据索引

| 编号 | 位置 | 用途 |
|---|---|---|
| E1 | `D:\dp\resources\app.asar\dsh\node_modules\@deepseek-ai\dsh-subagent-codex\src\{index,run,wire}.ts` | Codex provider 实现 |
| E1 | `...\dsh-subagent-claude-code\src\{index,run,process}.ts` | Claude provider 实现 |
| E1 | `...\dsh-tool-subagent\src\index.ts` | 统一委派工具的 cwd/prompt/返回 |
| E1 | `C:\Users\Admini\.dsh\profiles\desktop\cordis.patch.yml` | Claude `bypassPermissions`、模型选择开关 |
| E1 | `C:\Users\Admini\.dsh\profiles\desktop\package.json` | profile bundles（forge、auto-review、codex、claude） |
| E1 | `...\dsh-agent-team\src\types.ts` | Team 任务状态 `pending/in_progress/completed/deleted` |
| E4 | `...\dsh\docs\subsystems\subagent.zh.md` | activation、外部一次性、无后续消息 |
| E4 | `...\dsh\docs\subsystems\jobs.zh.md` | job ID/状态/输出环/并发上限 |
| E4 | `...\dsh\docs\subsystems\workflow.zh.md` | workflow 生命周期 |
| E4 | `...\dsh-experimental-worktree\README.zh.md`、`...\dsh-experimental-tool-worktree\README.zh.md` | worktree 创建/保留/清理限制 |
| E4 | `...\dsh-experimental-auto-review\README.zh.md` | 逐调用审查、外部 child 权限边界 |
| E4 | `...\dsh-experimental-forge-bundle\README.zh.md` | 变更请求面板、worktree Session |
| E2 | `codex --help` / `codex exec --help` / `claude --help` / `opencode --help` / `opencode run --help` / `opencode acp --help` | CLI 原生开关 |
| E3 | 两个 `subagent_*` 冒烟测试 | DSH→CLI 通路实测 |
| E3 | 会话 JSONL（zstd 多帧） | job/catalog/settled/approval 记录 |
| E3 | `job_kill` 长任务 | 中断与 `killed` 状态 |
| E3 | `opencode run` EPERM | 沙箱下不可用 |

---

## 附录 B：实测命令与结果（摘录）

```text
codex --version                 -> codex-cli 0.174.0
claude --version                -> 2.1.337 (Claude Code)
opencode --version              -> opencode v2.4.4（需 XDG_DATA_HOME 重定向）
```

```text
subagent_codex(cwd=临时目录, prompt="只回复 SMOKE_OK...")
  -> 完成通知 stopReason=completed, 文本=SMOKE_OK
subagent_claude_code(cwd=临时目录, prompt="只回复 SMOKE_OK...")
  -> 完成通知 stopReason=completed, 文本=SMOKE_OK
```

```text
opencode run --format json "..."
  -> Error: EPERM: operation not permitted, uv_spawn ...opencode.exe（exit 1）
```

```text
Start-Sleep -Seconds 90（后台 job）
job_kill -> [status: killed, killed before exit; inventory interrupt test]
```

> 冒烟测试的 cwd 均为系统临时目录；项目工作区 `git status` 在盘点前后均为空。

---

## 附录 C：本次边界声明

- 未修改 DSH 源代码。
- 未修改项目源代码、`AGENTS.md`、项目配置或数据库。
- 未创建/切换 worktree，未执行 commit/push/merge。
- 唯一新增文件是本报告：`docs/archive/DSH多CLI调度能力盘点报告.md`。
- 盘点期间启动的外部 CLI 子任务均为只读指令；产生的临时文件仅在 `%TEMP%`。

**本阶段到此暂停，等待用户确认后再进入第二阶段。**
