# 从 SWE Agent 到自己的 Codex

## 路线目标

本路线不是复刻某个商业产品的内部实现，而是从公开、可解释的工程组件出发，
构建一个能够理解任务、检查仓库、修改代码、运行验证并汇报结果的 Coding Agent。

学习线负责回答“它为什么这样工作”，产品线最终回答“它能否稳定地被别人使用”。

## 阶段路线

| 章节 | 核心问题 | 最小交付 | 完成标准 |
| --- | --- | --- | --- |
| 01 最小 Agent | 模型如何通过 observation 连续行动？ | 单 Agent Loop、命令执行、轨迹记录 | 能完成一个最小修复任务并正常退出 |
| 02 Tool Calling | 如何摆脱脆弱的文本正则协议？ | 工具 Schema、参数校验、工具结果回传 | 能处理成功、失败、超时和非法调用 |
| 03 Agent Core | 如何让循环可配置、可测试、可复用？ | 配置对象、模型客户端、Agent 状态与结果 | 不调用真实 API 也能测试完整循环 |
| 04 代码工具 | 如何可靠地读取、搜索和修改仓库？ | 文件读取、搜索、补丁编辑、测试工具 | 修改范围可追踪，工具返回结构统一 |
| 05 Plan Mode | 如何先规划再执行，并知道任务做到哪一步？ | 计划、步骤状态、完成条件 | 能展示计划并按状态推进或停止 |
| 06 Sandbox | 如何限制命令、路径、时间和资源？ | 隔离执行环境、权限策略、危险操作拦截 | 恶意示例不能逃离允许的工作区 |
| 07 Sub-agent | 什么任务值得委派，结果如何汇总？ | 子任务协议、上下文裁剪、结果合并 | 并行或委派不会破坏主任务状态 |
| 08 Memory | 哪些信息应该跨轮次或跨会话保留？ | 短期摘要、项目记忆、恢复机制 | 能恢复任务且不会把无关历史无限累积 |
| 09 Evals | 如何证明升级真的更好？ | 固定任务集、成功率、成本和步数统计 | 每次关键改动都有可比较的评测结果 |
| 10 产品化 | 如何让普通开发者安装并使用？ | `mycodex` CLI/TUI、配置、日志、发布包 | 新用户能按文档安装并完成真实仓库任务 |

## 两条代码线

### 教程阶段

编号目录是可运行的学习快照，例如 `01-minimal-agent/`、
`02-tool-calling-agent/`。每个目录只突出一个新的核心概念，避免读者一开始就面对完整产品的复杂度。

一个阶段完成后原则上冻结。后续只修复安全问题、运行错误或明显误导读者的文档，
不把未来章节的架构整体反向移植。

### 最终产品

当第 03 阶段的 Agent Core 接口稳定后，建立 `src/mycodex/`。后续已经验证的能力进入产品线，
并补充配置、兼容性、错误处理、日志和用户体验。教程目录展示演化过程，产品目录维护最新实现。

## 当前产品状态与后续路线

下表描述的是 `src/mycodex/` 最终产品线的现状，不代表编号教程已经逐章讲解了所有功能。

| 能力 | 当前状态 | 验收依据 |
| --- | --- | --- |
| 原生 Tool Calling 与可注入 Provider | 已实现；包含 OpenAI、OpenAI-compatible、Anthropic、Gemini 适配层 | Agent Loop 与 HTTP wire-contract 测试 |
| 仓库文件工具、计划与逐项审批 | 已实现；模型可检查、搜索和修改工作区，计划和文件操作受审批控制 | API/工具测试与 Chromium 浏览器 E2E |
| Docker 命令隔离 | 已实现并通过 WSL2 与 Windows Docker Desktop live tests；默认无网络 | `tests/test_docker_isolation.py`：WSL2 13 passed；Windows Docker Desktop 12 passed、1 个 POSIX UID/GID 专属测试跳过 |
| Web 工作台、SSE、取消与会话恢复 | 已实现 | 浏览器 E2E、HTTP/SSE 和恢复测试 |
| Windows 桌面应用 | Electron 窗口、原生工作区选择、打包 Python sidecar 与 NSIS 安装包已构建；macOS/Linux 构建配置已准备 | Windows 窗口与 sidecar live smoke；其他平台待各自宿主机打包验收 |
| 产品宣传网站 | 响应式产品介绍页已实现；桌面与移动视口已实测 | 静态部署入口待定 |
| 固定任务 Evals 与发布包 | 已实现；真实模型成功率尚未测量 | Fake-model 与 Docker baseline tests、wheel 干净安装 |
| 开源发布材料 | README、MIT License、贡献说明和安全模型已发布；GitHub 已核对为公开仓库并识别 MIT License | 已通过 |
| 远端跨平台 CI | [workflow run #470978](https://github.com/ianhequn/general-agent/actions/runs/47097866323) 最终 success；Linux/Windows/macOS Python 矩阵、Docker isolation、Chromium/Firefox/WebKit、wheel/sdist 安装、SDK wire tests、安全扫描与 workflow lint 全部通过 | 通过 |

DeepSeek `deepseek-flash` 的真实 API smoke 已通过：返回预期 `finish_task`、未执行工具，用量 1,646 输入 / 58 输出 token。OpenAI、Anthropic、Gemini 的官方 SDK fake-HTTP wire-contract 测试均通过；连接这些真实服务的 smoke 属于可选补充验证，每次都会发出 API 请求。

之后按证据推进：修复真实 Provider smoke 暴露的问题，再根据 Evals 基线决定是否值得加入 Sub-agent。不要只为“Codex 级”标签堆功能；每个新增能力都要有明确用户收益、权限边界和可重复验证。

详细的当前验收状态、环境矩阵和未验证项维护在 [`PRODUCT_ACCEPTANCE.md`](PRODUCT_ACCEPTANCE.md)。

### 已落地的产品能力

- **原生 Tool Calling**：使用工具 Schema、参数校验和结构化结果；工具调用与结果按 ID 配对，测试用 fake Provider。
- **Plan Mode**：执行前展示结构化计划；计划批准和实际工具审批是不同关卡。
- **可重复 Evals**：任务夹具在临时工作区执行，sandbox 内默认断网，完成后由独立检查器验证。
- **产品化外壳**：CLI、本机 Web 工作台、多 Provider、事件流、操作审批、轨迹与会话恢复、安装包和 CI 工作流。

## 最终产品定义

最终产品暂用包名 `mycodex`，目标用户是希望在本地仓库中使用可解释 Coding Agent 的开发者。
第一版产品至少应做到：

- 接受自然语言任务和工作区路径。
- 检查、搜索、修改代码并运行测试。
- 在执行前展示关键计划，在危险操作前进行权限控制。
- 保存可脱敏、可复盘的任务轨迹。
- 能从中断处恢复，并能报告成功、失败或阻塞原因。
- 提供明确安装命令、配置说明和跨平台支持范围。

不以“工具数量多”作为完成标准。稳定完成真实任务、行为可解释、权限边界清楚，才是产品价值。

当前产品的模块职责、运行时序、持久化方式和 Sandbox 信任边界见 [`architecture.md`](architecture.md)。


