# MyCodex 架构

本文描述当前 `src/mycodex/` 产品代码的真实执行链路。编号目录是循序学习用的阶段快照；产品能力以 `src/mycodex/` 为准。新增功能应沿现有依赖方向实现，避免把 Provider、UI 状态和操作系统副作用耦合进 Agent Loop。

## 系统边界

MyCodex 是运行在开发者本机上的 Coding Agent。模型负责理解任务和提出工具调用；本地程序负责校验输入、执行权限策略、完成副作用、记录轨迹并验证终态。模型输出始终是不可信输入。

```mermaid
flowchart LR
    Browser[本机浏览器工作台] -->|HTTP / SSE| Web[FastAPI 应用]
    CLI[命令行入口] --> Agent[Agent Loop]
    Web --> Runs[Run 状态与审批门]
    Runs --> Agent
    Agent --> Providers[Provider 适配层]
    Providers --> Model[OpenAI-compatible / 原生 Provider]
    Agent --> Registry[工具定义、校验与分发]
    Registry --> Files[工作区文件工具]
    Registry --> Docker[Docker Sandbox 命令执行]
    Agent --> Instructions[AGENTS.md 加载器]
    CLI --> WorkspaceLease[工作区跨进程互斥锁]
    Web --> WorkspaceLease
    Agent --> Trajectory[检查点与运行轨迹]
    Runs --> EventLog[有界事件缓存]
    Agent --> EventLog
    EventLog -->|SSE 回放| Browser
    Trajectory --> Browser
```

## 目录与职责

| 模块 | 职责 | 不负责 |
| --- | --- | --- |
| `agent.py` | 调用模型、推进工具调用循环、执行计划状态转换、处理取消、汇总用量并保存检查点 | 直接调用具体 Provider SDK、实现文件操作或拼接 Docker 命令 |
| `providers.py` | Provider 配置、SDK client 创建、请求超时与重试策略、各 API 协议和统一消息格式转换 | 执行返回的工具调用 |
| `tools.py` | 工具 schema、参数验证、路径受限的文件操作、工具分发和 `run_command` 接口 | 直接请求模型或绕过审批策略 |
| `project_instructions.py` | 发现、排序、限量读取祖先及嵌套 `AGENTS.md`，处理文件目标的适用规则 | 执行工具或批准操作 |
| `sandbox.py` | 构建受限 Docker 命令、流式读取有限输出、响应超时和取消并清理容器 | 判断模型是否应该获准执行命令 |
| `app.py` | loopback Web API、任务生命周期、审批等待、SSE 事件、会话恢复、轨迹索引、Provider 环境预检和静态资源服务 | 保存 API Key 或直接把模型文本当 HTML 渲染 |
| `workspace_lock.py` | 使用操作系统文件锁，协调同一工作区上的 CLI、Web worker 和其他 Web 进程 | 代替 Sandbox 或阻止用户自行修改工作区 |
| `web/` | 单页工作台、任务配置、事件时间线、审批交互、变更和会话查看 | 持有 Provider 密钥或执行工作区命令 |
| `diagnostics.py` | 检查本地 Python、Provider 配置、Ollama、Docker 和缓存镜像 | 发送模型请求或自动拉取镜像 |
| `eval_runner.py` | 在隔离工作区运行固定任务并独立验证结果 | 把模型自报“完成”作为成功证据 |

依赖方向保持为：

```text
CLI / Web
  -> Agent Loop
      -> Provider Adapter
      -> Tool Dispatcher -> File Tools / Docker Sandbox
      -> Project Instructions
      -> Trajectory / Event Callbacks
```

工具层不能反向调用模型。Provider SDK 对象只在 Provider 适配层和依赖注入边界出现。Web 层将审批回调注入 Agent；Agent 本身不依赖浏览器或 FastAPI。

## 一次 Web 任务的时序

```mermaid
sequenceDiagram
    actor User as 用户
    participant UI as 浏览器工作台
    participant API as FastAPI
    participant Agent as Agent Worker
    participant Provider as Provider Adapter
    participant Gate as 审批门
    participant Tool as 工具 / Sandbox
    participant Store as 轨迹与事件

    User->>UI: 提交任务、工作区与 Provider 配置
    UI->>API: POST /api/runs
    API->>API: 校验工作区、Provider、容量与请求参数
    API->>API: 非阻塞获取工作区跨进程锁
    API->>Store: 创建运行记录和初始检查点
    API-->>UI: run_id
    API->>Agent: 在线程池启动任务
    UI->>API: GET /api/runs/{id}/events
    loop 每次模型响应
        Agent->>Provider: 请求下一条 assistant 消息
        Provider-->>Agent: 文本或结构化 tool_calls
        Agent->>Store: 保存消息检查点并发布事件
        opt 计划或副作用操作需要用户决定
            Agent->>Gate: 发出审批请求并等待
            Gate-->>UI: approval.requested 事件
            User->>UI: 批准或拒绝
            UI->>API: POST /api/runs/{id}/approvals/{tool_call_id}
            API-->>Gate: 唤醒等待中的 Agent
        end
        Agent->>Tool: 校验后分发工具调用
        Tool-->>Agent: 结构化 observation
        Agent->>Store: 关联 tool_call_id 并保存检查点
    end
    Agent->>Store: 写入终态轨迹
    Agent-->>UI: run.finished 事件
```

CLI 使用同一个 Agent Loop 和 Provider / 工具实现；区别是事件输出和轨迹路径由 CLI 控制，默认逐项提示审批。Web 工作台通过 SSE 的事件 ID 支持断线后的回放；内存事件缓存有界，完整运行记录保存在本地。轨迹检查点和工作区文件修改都先同步临时文件内容，再原子替换或创建；POSIX 系统还会尽力同步父目录项，降低进程崩溃或断电后丢失最近恢复点或已确认文件修改的风险。

每次模型请求前会生成一个最多 128 KiB 的上下文视图：保留系统规则、原始任务和最近 6 轮 assistant 交互；超出窗口的早期交互压成有损摘要，单条大型工具结果和工具参数在模型视图中限制到 8 KiB；若参数过大，则将完整的 assistant 调用及其 tool 结果作为一轮压缩为摘要，避免破坏 tool call/result 配对。摘要会提示模型重新检查工作区。压缩只影响发送给 Provider 的副本，完整消息仍写入轨迹；`context.compacted` 事件报告压缩量，恢复会从完整轨迹重新生成上下文视图。若不可压缩的系统规则和最近交互仍超限，Agent 会在发出 Provider 请求前以 `context_limit` 终止并解释原因。

工作台加载 Provider 列表时只检查对应环境变量是否非空、SDK 模块是否可导入，不发送模型请求，也不读取或返回密钥值。界面将“环境变量已设置”标为未验证状态；修改进程环境变量后需要重启 Web 服务。

## 工具与审批

当前工具包括 `submit_plan`、`update_plan`、`list_files`、`read_file`、`search_files`、`write_file`、`replace_in_file`、`apply_patch`、`run_command` 和 `finish_task`。`read_file` 支持行号窗口和续读位置，避免大文件只能从头读取。`apply_patch` 对同一文件执行最多 32 个精确文本编辑：先基于原文件验证每处文本唯一且互不重叠，再一次原子替换；文件和补丁均有大小上限。

- 默认 Web 和 CLI 工作流要求模型先提交计划，用户批准后才允许执行有副作用的操作。
- `run_command`、文件写入和文件替换（包括 `apply_patch`）按调用逐次等待批准。拒绝、取消、断连和审批超时都不能当成批准。
- 文件查看、搜索和编辑由本机 Agent 进程直接访问所选工作区，不在 Docker 容器中运行；路径与敏感文件检查是应用层限制，不是操作系统隔离。
- 审批卡预览新建文件内容及文件替换的删除/新增文本；非法参数以原始文本安全回退显示。审批操作超过 SSE 单事件上限时保留审批事件和 call ID，并从本机审批详情接口加载完整操作；详情加载前批准按钮保持禁用。
- CLI 的显式 `auto` 模式可跳过审批；它只适合用户信任的任务和工作区。
- `AGENTS.md` 规则在相关工具操作前载入。若发现新规则，当前操作和同一模型响应中的后续操作会延后，Agent 必须带着新上下文重新请求。
- 文件工具校验相对路径、解析后的工作区边界、敏感目标、唯一替换匹配和大小限制。除敏感文件名（含 `.netrc`、Vault token 和 service-account key）外，会拒绝访问 `secrets/`、`credentials/`、`.ssh/`、`.aws/`、`.azure/`、`.docker/`、`.pulumi/`、`.vault/`、`.gnupg/` 和 `.kube/` 目录树，并拒绝读取、搜索或编辑多硬链接文件；新建文件使用原子创建且不会覆盖已有文件。
- `list_files` 显示普通隐藏项目配置（例如 `.gitignore`、`.github/`），同时过滤敏感凭据路径及常见缓存/依赖目录；不能把目录列表过滤当作读取授权，后续文件操作仍独立校验路径。
- 计划状态只能按序前进；所有已批准步骤完成前，`finish_task` 不能正常结束任务。

## Sandbox 与信任边界

命令通过 Docker CLI 在一次性容器中运行。当前默认设置包括：关闭网络、只读容器根文件系统、256 MiB 临时 `/tmp`、内存/CPU/PID 限制、移除 Linux capabilities、禁止提权、仅挂载所选工作区，并限制命令与捕获输出大小。live Docker test 检查运行中容器的实际挂载元数据，确认唯一的宿主 bind mount 是所选工作区，目标为 `/workspace`；POSIX host 上容器进程使用发起进程的 UID:GID，避免以容器默认 root 创建宿主文件，并检查容器身份和新文件 ownership。Windows Docker Desktop 的 Linux 容器使用镜像默认用户；Docker Desktop 的 Linux VM 与 Windows bind-mount 权限边界见 [Docker Desktop Windows permission requirements](https://docs.docker.com/desktop/setup/install/windows-permission-requirements/)。Windows Docker Desktop 4.101.0 / Engine 29.10.1 已运行 `tests/test_docker_isolation.py` live 验收，12 项通过，POSIX UID/GID 专属用例按预期跳过。超时或取消会停止并清理容器。Sandbox 不会自动拉取镜像；镜像准备由显式 Web API 操作完成。

工作区挂载为可写目录，因此容器中的命令可以读取或改动该项目内的任意内容，包括 `.git` 和项目内的凭据文件。上面的敏感目录规则只约束直接文件工具，不约束用户批准后运行的命令；命令输出会进入 Agent 对话并发送给所选模型服务。Docker daemon、宿主内核、Python/Web 进程和 Provider 凭据环境均属于可信计算基。Docker Sandbox 是纵深防御，不是对抗宿主管理员或 Docker daemon 的安全虚拟机；不要把不可信仓库或不可信 Agent 任务当作安全执行环境。默认逐项审批有助于控制副作用，但不能替代代码审查。

Web 服务只监听 `127.0.0.1`。它没有多用户认证系统，不应通过反向代理或端口转发暴露到局域网/公网。浏览器只保存非敏感偏好；Provider API Key 从服务进程环境变量读取，密钥值不写入请求轨迹。用户选择的 API Base URL 需通过凭据参数校验，避免把 URL 中的秘密落盘。

## 会话与持久化

- CLI 轨迹由 `--trajectory` 指定，支持从未完成检查点恢复；API 调用计数在恢复后延续。
- Web 轨迹保存在 `~/.mycodex/runs/`。每次模型消息和工具结果都会推进检查点；恢复创建关联的子运行，避免重复恢复旧父检查点。
- 应用管理的 `~/.mycodex/` 和默认 `runs/` 目录在 POSIX 上设置为 `0700`，轨迹文件为 `0600`；显式指定的 CLI 轨迹路径不改变用户提供的父目录权限。Windows 使用当前用户目录继承的 ACL。
- 工作台可删除已停止的本地会话；删除会同时移除该会话的父/子恢复链。只要链上仍有活动运行，API 会拒绝删除。
- Web 每段运行允许配置模型请求上限（1–100，默认 20）和单条命令超时（1–3600 秒，默认 120）；这些值保存在轨迹配置中，恢复时沿用，并在该段额外请求上限中重新计数。
- CLI 和 Web 在写轨迹、创建 Provider client 或启动 Agent 前，以规范化的工作区路径计算稳定锁文件名，并通过操作系统非阻塞文件锁争用同一个 lease。锁在 Agent 完成、失败、取消或 worker 启动失败时释放；Web 还保留进程内运行态检查，用于快速返回 HTTP 409。跨进程测试覆盖子进程争锁、释放后重入、CLI 早期拒绝和 Web 登记时竞态。
- 工作区锁只协调使用 MyCodex 锁协议的本地进程，不限制用户或其他程序直接编辑项目；锁文件保留在 `~/.mycodex/workspace-locks/`，文件锁随进程描述符释放，遗留文件本身不代表工作区仍被占用。
- 轨迹保存 Provider、模型、工作区、消息、调用统计、用量和终态，不保存 API Key 值。
- 等待审批期间断开或进程退出后，恢复逻辑会标记中断操作状态并要求模型重新检查工作区，不会直接重放尚未确认结果的命令。
- SSE 事件缓存有数量和字节数上限；客户端带事件 ID 重连时可回放仍在缓存中的事件，若已被淘汰会收到 gap 提示。持久化轨迹是审计和恢复依据，不应把内存事件缓存当作永久日志。

## 验证策略

```powershell
python -m pip install -e ".[dev]"
python -m pytest -q
npm ci
npm run test:browser
```

浏览器验收默认使用 Chromium。安装对应的 Playwright 浏览器后，可通过 `MYCODEX_BROWSER_ENGINE=firefox` 或 `MYCODEX_BROWSER_ENGINE=webkit` 选择引擎；GitHub Actions 在 macOS 上运行 WebKit 主流程，覆盖 Safari 引擎差异。

单元和 Agent Loop 测试使用 fake Provider，不消耗模型额度。WSL2 Docker live tests 验证容器隔离、默认断网、资源/时间限制和取消清理；浏览器 E2E 使用本地 Fake Provider 验证主 UI 流程。`mycodex-provider-smoke` 是显式真实 API 验证入口，会产生一次模型请求；默认测试不会调用它。Linux、Windows、macOS 远端 GitHub Actions 结果需在工作流发布后核对。

## 暂未实现的产品能力

当前产品没有 sub-agent、长期项目记忆或真正的宿主级安全隔离。Web 轨迹是本地文件，不提供加密、多用户同步或云端协作。真实 Provider 服务端兼容性、远端 CI 结果和 Windows Docker Desktop 实测仍需发布前完成。
