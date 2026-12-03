# MyCodex 产品验收标准

本文定义产品从“可运行原型”走到“可公开发布”的验收边界。某项只有同时具备实现、自动化验证和必要的运行证据时，才标记为完成。

## 发布前必须通过

| 领域 | 验收条件 | 证据 |
| --- | --- | --- |
| 安装 | 在干净虚拟环境安装 wheel；CLI 和 Web 入口均可启动 | wheel 安装记录、入口 smoke test |
| 环境预检 | 用户可在不调用模型、不拉镜像、不显示凭据的前提下判断本地运行条件 | JSON/human 输出、零副作用与密钥脱敏测试 |
| 模型接入 | OpenAI-compatible adapter 和原生 provider adapter 都能完成 Tool Calling；真实 SDK 请求/响应协议受自动测试覆盖；缺少密钥时快速报错 | adapter mock 测试 + Provider SDK fake-HTTP wire tests + 可选真实 API smoke test |
| Agent Loop | 工具调用、工具结果关联、完成、失败、取消、调用上限行为确定 | 无真实 API 的自动化测试 |
| 工作区工具 | 文件创建、读取、搜索、精确修改、多个文本编辑原子落盘、命令执行均限定在用户选定项目，并对输入和输出设资源限制 | 路径逃逸、敏感文件、覆盖保护、原子性和超限测试 |
| 审批 | 命令执行和文件修改前等待用户决定；拒绝、取消和断连都不会静默放行 | API/UI 测试和人工操作记录 |
| Sandbox | 默认无网络、资源有限制、只能挂载工作区；验证容器不能读取宿主敏感路径 | 在支持的 Docker 环境执行隔离验收用例 |
| 会话 | 运行轨迹可复盘；未完成任务可恢复；完成任务不能错误恢复 | checkpoint/resume 自动化测试 |
| 项目指令 | 新任务读取祖先和嵌套 `AGENTS.md`；计划、命令、文件编辑先加载适用规则，新指令进入上下文后延后首次操作 | 范围、优先级、越界、工具调用延后和恢复测试 |
| UI | 新建任务、观察事件、审批、取消、查看变更和恢复会话的主流程可用 | 浏览器端到端验收记录 |
| Evals | 固定任务可重复运行；报告独立验证结果、成功率、工具/API 调用与 Token 用量 | 不调用模型的 runner 测试 + 可选真实模型运行报告 |
| 发布材料 | README、许可证、贡献说明、支持平台、已知限制和安全模型清楚 | 发布前文档审阅 |

## 当前状态（2026-12-03）

- **CI 凭据最小化**：GitHub Actions 工作流全局 `GITHUB_TOKEN` 仅有 `contents: read` 权限；13 个 checkout 步骤均关闭 `persist-credentials`，测试和构建 job 不需要在 Git 配置中保留令牌。actionlint、YAML 结构校验和 `tests/test_workflow_security.py` 均通过。公开仓库的远端 workflow 已实际运行并完整通过；详细状态见下方远端 CI 门槛。
- **OpenAI SDK 最低版本**：项目安装元数据要求 `openai>=1.66.1`，与 CI 精确安装的 1.66.1 最低兼容性 job 一致；自动化测试防止两处声明漂移，临时 wheel 的 `METADATA` 实际包含相同下限。
- **Eval 基线隔离**：基线测试在独立临时副本运行，避免 `__pycache__` 等副作用进入 Agent 工作区；回归测试验证基线与修复/复验使用不同工作区。Docker live isolation 在最新 CI 中 13 项通过。
- **已验证**：源码 editable 安装；wheel 构建并在干净 Python 虚拟环境安装；`mycodex`、`mycodex-web`、`mycodex-provider-smoke`、`mycodex-eval`、`mycodex-doctor` CLI 帮助和真实 loopback Web 子进程启动；本地 `mycodex-doctor` 人类可读/JSON 输出及无 API 调用、无镜像拉取、密钥值不进入结果的测试；缺少 DeepSeek API Key 时 CLI 明确报错且不写半成品轨迹；CLI 在工具结果后持久化轨迹，并可从调用上限留下的会话恢复且连续 API 调用计数；Windows Python 3.11.18 + OpenAI SDK 最低版本 1.66.1 的临时虚拟环境中，Provider adapter/Responses adapter/会话恢复测试 26 项通过、0 项跳过、18 项 subtests 通过；静态 UI 包资源；OpenAI Responses、OpenAI-compatible、Anthropic Messages、Gemini Interactions adapter 的 Fake Model Agent Loop；OpenAI/Gemini stateless history 保留并重放原生响应项，工具输出按 call ID 关联；OpenAI 原生响应项通过 HTTP 检查点恢复并继续完成任务；HTTP 审批批准/拒绝、等待审批期间取消、重复审批拒绝及文件编辑前拦截；审批超时会发出 `approval.expired` 事件且不会执行操作；新建文件在 HTTP 审批前不会写入，批准后创建成功；创建文件只允许新路径，使用原子创建且不覆盖现有文件，并校验路径、敏感文件和大小限制；HTTP 取消慢模型请求后迅速结束 Agent，迟到模型结果不会触发工具；用户取消会关闭已经建立的本地 Provider SDK 流，竞态回归确认连接建立期间取消后会在流对象返回时关闭；Web 服务停机时取消活动 Agent、唤醒挂起审批、等待 sandbox 清理并保存 `cancelled` 检查点；超过停机期限的 worker 会记录 run ID 错误日志；Agent 内部异常写为终态 `internal_error` 并在事件与轨迹中脱敏；最终 `run.finished` 事件在终态轨迹落盘后发出，轨迹读写在本地 Web 进程中串行化；loopback HTTP smoke test 禁用系统代理，避免本地请求误发到代理；唯一匹配、路径逃逸、敏感文件拦截、原子文本替换和多处文本编辑的原子替换；搜索工具按解析后的目标路径阻止符号链接越界及指向敏感文件；API 错误轨迹脱敏；Provider 请求超时默认值、范围和覆盖配置；新增 `mycodex-provider-smoke` 单次真实 Tool Calling 验证入口（返回工具调用不会被执行），参数解析、错误脱敏和响应校验单测通过；Docker 命令构造、默认隔离 flags、超时和取消清理单元测试；命令文本 UTF-8 字节数超过 64 KiB 时在工具分发和 sandbox 两层拒绝，且不启动容器；每个工具结果后写入恢复检查点，中断的多工具批次会以带 `recovery_interrupted` 标记的占位工具结果补全 call ID 协议，并在恢复界面明确提示实际执行状态未知；恢复轨迹的工具调用总数从历史 assistant 消息重算；带事件 ID 的 SSE 回放、断档提示和待审批恢复；本地 Web 仅接受 loopback Host，浏览器 Origin 必须与请求协议、主机名和端口精确同源，测试覆盖跨站、跨本地端口拒绝及同源放行；health API 对用户所选 Sandbox 镜像的安全校验和状态检查；工作台显示镜像缓存状态和运行错误终态；运行状态面板显示本地化中文文案并通过 `data-status` 保留机器可读状态；时间线在用户查看较早事件时暂停自动滚动并提供跳转最新事件按钮，自动跟随时遵循系统减少动态效果设置（内联脚本通过 Node 语法检查）；OpenAI、DeepSeek 和 Gemini 默认模型 ID 已与官方目录核对（核验链接见 `docs/PROVIDER_SMOKE.md`）；本机 Web 首页、health API 和 provider 选择器；run API 与 CLI 都拒绝纯空白任务；run API 还拒绝空白工作区、不可解析路径和格式错误的 API Key 环境变量名，且在输入校验失败前不创建 Provider client 或轨迹；OpenAI Responses、OpenAI-compatible Chat Completions、Anthropic Messages、Gemini Interactions SDK fake HTTP/SSE wire-contract 测试 9 项通过，其中 Gemini 503 单请求回归，以及 OpenAI/DeepSeek/Anthropic/Gemini client 的 timeout/retry 配置测试通过；Plan Mode 模型拒绝后禁止命令/文件修改，并要求重新提交计划；POSIX 轨迹文件权限为 `0600`，owner-only 权限回归通过；新任务加载祖先 `AGENTS.md` 并持久化；计划/命令递归加载嵌套规则，文件编辑按目标路径加载；新规则到达模型上下文前延后本次及同批工具操作；验证作用域、优先级、目录遍历和大小边界；Windows Host Python 3.14 最新完整测试 262 项通过、20 项跳过、22 项 subtests 通过（PytestRemovedIn10Warning）；Windows Host Python 3.11.18（OpenAI 1.66.1）、3.12.10 和 3.13.18 当前全量测试均为 262 项通过、20 项跳过、22 项 subtests 通过；本次 WSL2 Ubuntu / Python 3.12.3 / Docker Engine 29.6.1 全套测试 282 项通过、0 项跳过、22 项 subtests 通过，13 项真实 Docker 用例覆盖实际挂载检查（唯一宿主 bind mount 为工作区）、安全参数、超时与取消容器清理，以及四项 Evals 基线验证；跨进程锁另有 Windows 子进程争锁测试，确认并发进程占锁和 owner 释放后重新获取行为。
- **Plan Mode**：Web 与默认 CLI 审批模式要求模型先提交有界结构化计划；计划卡片展示目标和步骤，批准后 Agent 才允许命令或文件变更，拒绝会回传模型修订。通过 `update_plan` 报告有序步骤的待开始、进行中和已完成状态；拒绝跳步、回退、并行进行或修改已批准步骤，未完成计划不能正常结束。操作仍需逐项审批；恢复运行重新要求审阅计划。自动审批 CLI 模式显式绕过计划审阅。HTTP 测试验证计划顺序与状态跃迁，Chromium E2E 覆盖计划批准和进度实时显示。
- **CLI 中断恢复**：终端 Ctrl-C 会将最后一个原子检查点保存为 `cancelled`，记录“恢复前先检查工作区”的提示并以状态码 130 退出；Docker 命令执行中收到中断时会先强制删除容器、终止本地 Docker CLI，再把取消结果交回 Agent。单测分别覆盖 CLI 检查点和容器清理；不保证正在途中的 Provider 请求可被服务端撤回。
- **UI 安全边界说明**：工作台明确标出文件查看/编辑由本机进程执行、文件工具校验不等于 OS 隔离，并说明获批命令可访问工作区敏感文件；Chromium E2E 校验这些信息在页面可见，并覆盖审批、执行与恢复主流程。
- **任务输入优先级**：请求上限、命令超时、Sandbox 镜像与网络选项默认收纳在原生可访问的高级设置折叠区；桌面首屏任务输入保持可见，自定义 Provider 会自动展开专属配置。Playwright E2E 检查折叠状态、首屏任务框和自定义 Provider 展开行为。
- **响应式布局**：Playwright 在 1440、1024、900、390、320px 宽度下检查页面横向溢出；高级设置展开状态也逐一检查，桌面首屏任务输入检查固定在 1280×720 视口。
- **键盘操作与运行状态**：Chromium E2E 从高级设置摘要用 Tab/Shift+Tab 到达任务输入，确认键盘焦点有可见样式，且可用 Space 展开/收起原生设置折叠区；当独立进程占用工作区时，HTTP 409 错误也会更新实时状态区域为“启动失败”。
- **发行包 UI 完整性**：CI 在干净环境安装 wheel，并从 sdist 重建 wheel 后，分别核验 `advancedSettings`、宿主文件操作信任边界提示、静态 JS 和 Evals 数据都来自已安装发行包；两种安装路径均启动已安装的 `mycodex-web` 并请求首页、CSP、JS、Provider 列表与 health API，同时确认 API Key 值不进入 Provider 响应。本地 WSL wheel/sdist smoke 通过。
- **干净安装与依赖审计**：2026-12-03 在 Windows Host 从当前工作树重新构建 wheel，并安装到新建 Python 3.14 虚拟环境；五个 CLI `--help` 均通过。安装包含镜像拉取 SSE API、静态 UI 资源和 `project_instructions` 模块，且保存 `AGENTS.md` 内容的能力由完整测试覆盖；安装包还包含 `submit_plan`、`update_plan`、Evals 任务数据和实时进度 UI。Windows Python 3.12 临时虚拟环境中的 pip-audit 2.10.1 按 `pyproject.toml` 审计运行依赖，未发现已知漏洞；同一环境中的 Bandit 1.9.4 对 `src/mycodex` 执行 medium/high 严重度扫描，未发现问题；npm audit 扫描锁文件依赖也未发现漏洞。审计工具未加入产品依赖。
- **分发元数据**：`pyproject.toml` 引用 `readme.md`，提供已核实的 Homepage/Repository 链接，并声明 MIT License；Windows Python 3.14.4 当前 wheel 的 metadata 含 `License-Expression: MIT` 与 `License-File: LICENSE`，当前 sdist 也包含 README 与 LICENSE；从该 sdist 重建 wheel 后安装版 Web smoke 通过。
- **已安装 wheel 的 Web 运行时**：在 WSL2 中从当前源码构建 wheel/sdist 并安装 wheel 后，从仓库外目录启动已安装的 `mycodex-web` 子进程；loopback 首页返回 CSP、打包 JS 返回成功、`/api/providers` 返回 OpenAI/DeepSeek/Anthropic/Gemini 配置，`/api/health` 确认 Docker Engine 29.6.1 与缓存镜像可用。HTTP smoke 明确绕过系统代理；进程结束后清理。
- **覆盖率巡检**：2026-12-03 使用临时安装的 Coverage.py 7.18.0、branch measurement 跑 WSL 全量 suite，综合覆盖率为 82%；Agent 83%、Web API 83%、Providers 83%、Sandbox 80%、Tools 80%。这是寻找遗漏路径的快照，尚未设置覆盖率门槛。
- **源码发行包**：2026-12-03 在 WSL Python 3.12.3 中从包含最新 Provider 流式代码的工作树构建 wheel 与 sdist；干净虚拟环境安装 wheel、从 sdist 重建 wheel 并重新安装后，五个 CLI `--help` 和两种产物的已安装 Web smoke 均通过（首页、CSP、JS、Provider 列表、health API）。CI clean packaging job 已加入同一链路。
- **Windows 当前源码发行包复验**：2026-12-03 在 Windows Python 3.14.4 中从当前工作树新建 wheel 与 sdist，在临时虚拟环境分别安装 wheel、从 sdist 重建并重新安装 wheel；五个 CLI `--help` 以及两次已安装 Web smoke（首页、CSP、JS、Provider 列表、health API）均通过。构建产物保存在 Git 忽略的 `.wheel-verify/release-audit/`。
- **测试依赖可复现性**：`.[dev]` 声明 pytest 与 HTTPX，Provider wire 测试可在没有 API 凭据的情况下运行；WSL provider-wire 验收安装 `.[dev,anthropic,gemini]`，覆盖全部可选 SDK。当前全量测试计数以上方最新 Windows 与 WSL 验收结果为准。
- **浏览器端到端**：`npm run test:browser` 使用 Playwright 驱动本机 Chromium 和 Fake Provider，自动验证先审阅并批准计划、卡片实时显示计划进度、Sandbox 镜像拉取日志实时显示、批准前操作不会执行、批准后完成、命令运行期间分块显示实时输出、批准前预览 write_file 新建内容、replace_in_file 替换前后文本和 apply_patch 多处改动；600 KB 新文件通过审批详情 API 加载完整预览，审批详情 API 返回 503 时批准按钮保持禁用、拒绝操作后文件未创建；非法补丁安全回退显示并可拒绝、查看 Git 差异、从中断会话恢复并从父会话导航到恢复后的子运行、运行中点击新建任务会说明后台任务仍继续，取消确认可保留当前控制面板；取消后命令副作用未发生、最终状态为 `cancelled`，并检查浏览器无页面异常；恶意 HTML 形态的模型摘要和完成总结只作为文本显示，不创建活动 DOM 节点。另检查 1440/1024/900/390/320px 视口均无横向溢出，平板宽度下任务表单保持主焦点；将 `/api/providers` 响应延迟后修改模型配置，确认提交载荷保留最新输入；首次 Sandbox 健康检查返回 503 时，界面准确显示 Sandbox 状态未知且禁用镜像准备按钮。2026-12-03 在 Windows Host 使用 Node.js 26.14.0、npm 11.21.3 和 Chromium 159 实际运行，验收通过；也使用 CI major Node 22 的 Node.js 22.23.5 直接运行同一 E2E 脚本并通过。Fake Provider 不连接真实模型，浏览器验收也不覆盖 Docker/真实 Provider。
- **UI 内容安全与打包**：首页响应发送 CSP（禁止内联脚本、插件和外部连接），同时设置 nosniff、禁止嵌入、无 Referer 与受限 Permissions Policy；单页脚本拆为 `/static/app.js` 并作为 wheel 资源打包。API smoke test 和 Playwright E2E 检查 CSP、静态资源响应，并验证带事件处理器的恶意 HTML 只作为文本显示。
- **工作区数据流提示**：安全边界卡片明确说明 Sandbox 命令可读取或修改工作区文件、命令输出会发送给所选模型服务，并提醒用户不要把 `.env`、SSH 私钥或云凭据放入工作区；Playwright E2E 检查提示文本。
- **敏感目录防护**：直接文件工具拒绝列出、读取、搜索或修改 `secrets/`、`credentials/`、`.ssh/`、`.aws/`、`.azure/`、`.docker/`、`.pulumi/`、`.vault/`、`.gnupg/`、`.kube/` 中的内容，并过滤 `.netrc`、Vault token 与 service-account key；测试覆盖合成 canary 不被读取或搜索返回，并验证敏感目录符号链接和工作区外文件硬链接不能绕过过滤。此规则不限制已批准的 Shell 命令，工作区命令仍可访问工作区内全部文件。
- **Web 运行预算**：工作台可设置每段运行的模型请求上限（1–100）和单条命令超时（1–3600 秒），默认值分别为 20 和 120 秒；设置保存在本地偏好和运行轨迹，恢复会沿用原配置。后端边界测试与浏览器表单/提交回归通过。
- **长上下文控制**：每次模型请求最多 128 KiB，保留系统规则、任务和最近 6 轮交互；更早消息压成最多 24 KiB 的有损摘要，大型工具结果和工具参数在请求副本中限制到 8 KiB；参数过大时，将完整的 assistant 工具调用及其配对结果作为一轮总结。若固定规则和最近交互仍超限，则在 API 请求前以 `context_limit` 终止。完整轨迹保持原样用于复盘和恢复，UI/CLI 显示压缩事件。单测验证 tool call/result 配对、系统规则和原始任务保留、轨迹不变、压缩后的 Agent Loop 和超限时零 API 请求。
- **大操作审批与上下文预算**：超限审批事件保留 `approval.requested` 和 `tool_call_id`，完整操作通过本机 API 延迟读取；浏览器覆盖 600 KB 新文件的加载、完整预览、批准和写入，也覆盖详情读取失败时禁用批准并安全拒绝。模型上下文压缩会在请求副本中同时移除超大 assistant tool call 和对应 tool result，并保留摘要与完整轨迹；OpenAI 原生 items 中重复的大参数会随调用轮次一起省略。
- **大文件检查**：`read_file` 支持受限 `start_line` / `max_lines` 窗口并返回 `next_start_line`，可连续读取大文件而不反复传回开头；参数类型、范围和额外字段均有回归测试。
- **文件修改持久性**：轨迹保存、新文件创建和现有文件替换都会先同步临时文件；POSIX 上原子创建/替换后还会尽力同步父目录。回归覆盖替换内容同步和目录同步调用。
- **项目隐藏配置可发现性**：`list_files` 会列出 `.gitignore`、`.github/` 等普通隐藏项目配置，同时仍过滤 `.env`、凭据目录和常见缓存目录；`tests/test_file_edit_tool.py` 定向回归 20 项通过、3 项跳过。当前源码重新构建 wheel 并安装到隔离环境后，重复验证隐藏配置可见、`.env` 不可见，且 Evals CLI 可用。
- **会话目录隐私**：应用管理的 `~/.mycodex/` 与 `runs/` 在 POSIX 上强制设为 `0700`，轨迹文件保持 `0600`；回归同时验证收紧已有 `0755` 目录和在 umask 为 `000` 时新建私有目录。CLI 用户显式指定的自定义轨迹父目录不会被修改；Windows 沿用用户配置目录的继承 ACL。
- **Provider 配置预检**：工作台在提交任务前显示内置 Provider 对应的环境变量是否存在及可选 SDK 是否安装；不读取或返回 Key 值、不验证 Key 有效性、不请求模型。Fake API 测试覆盖状态字段和密钥值不泄漏，浏览器 E2E 覆盖自定义 Provider 配置提示，并延迟配置响应验证初始化期间用户输入不会被旧偏好覆盖、提交任务使用正确模型。
- **会话删除与隐私**：历史列表提供删除入口，删除会话及其恢复链上的所有本地轨迹；若链上有活动 Agent，服务端返回冲突且保留所有记录。API 单测和浏览器确认/删除流程覆盖该行为。
- **Evals runner**：内置四项固定回归任务；runner 在调用模型前检查 Docker 可用、夹具确实按预期失败，结束后独立运行验证并检查测试文件未被修改。跨平台路径校验拒绝绝对路径、目录穿越、反斜杠路径和 Windows drive 路径。runner 的 fake-model 单测不产生 API 请求；四项真实 Docker 基线检查纳入 Docker live test job。wheel 干净安装后 `mycodex-eval --help` 和 `--list` 可运行；没有发起真实模型评测请求，因此尚无模型成功率或 Token 报告。
- **Evals 报告复现信息**：报告记录 schema 版本、打包源码 SHA-256 指纹、Python/平台信息、MyCodex 和主要 Provider/Web SDK 发行包版本、Docker Engine 版本、case IDs、每 case 请求上限、命令超时和 Sandbox 镜像；单测检查这些字段存在且不包含对话或 API Key。
- **Evals 任务质量**：nested-settings-merge 覆盖嵌套配置合并；新增 markdown-toc-fences 覆盖 ATX 标题层级、反引号/波浪号代码围栏的精确开闭规则、标点 slug 归一和重复锚点。两个案例均保护测试文件；原始夹具会失败，参考修复可通过不可变测试；四个基线均纳入 Docker live tests。没有真实模型运行结果，因此不把参考实现通过当作 Agent 成功率证据。
- **CI 待远端验证**：已添加 push/PR/手动触发的 Linux、Windows、macOS 与 Python 3.11–3.14 GitHub Actions 矩阵、拉取 `python:3.12-slim` 后运行 13 项 Docker live tests 的 Docker job、固定 OpenAI Python SDK 1.66.1 的 Responses adapter/会话恢复兼容 job、安装 OpenAI/Anthropic/Gemini SDK 并运行 HTTP 协议、Gemini 请求策略和多 Provider 配置测试的 Provider job、Ubuntu Chromium/Firefox 与 macOS WebKit 浏览器验收 jobs、Linux/Windows/macOS 三平台分别构建 wheel/sdist、从 sdist 重建 wheel、检查五个 CLI 入口并启动已安装 Web smoke 的干净安装 job、本地 WSL 以 `[dev,anthropic,gemini]` 安装可选 SDK 后 provider-wire 专项测试 38 项通过、18 项 subtests 通过；根据 `pyproject.toml` 审计运行时依赖的漏洞扫描，以及固定 Bandit 1.9.4 并阻断 medium/high 静态安全发现的 job、Go 1.25.0/actionlint 1.7.12 工作流 lint job；本地以官方发布校验和验证 Windows actionlint 1.7.12 二进制并成功 lint 当前 workflow。2026-12-03 已将 checkout、setup-python、setup-node、setup-go 固定到各自经官方 GitHub API 核验的完整 40 字符发布提交 SHA，并保留版本注释；Dependabot 周更 GitHub Actions。需推送到 GitHub 后检查各 runner 和专项 job 的实际结果。
- **依赖更新**：Dependabot 每周检查 Python、npm 和 GitHub Actions 依赖；配置文件已解析验证，远端首次运行待推送后确认。
- **Sandbox 挂载源隔离**：实测发现含逗号的工作区路径可把宿主 `/etc` 注入 `--mount` 并让容器读取 `/etc/passwd`；现已使用 CSV 字段编码修复，live Docker 回归确认该路径只能访问工作区。该回归包含在 13 项真实 Docker 用例中。
- **宿主文件隔离 live probe**：在 WSL2 Docker Engine 29.6.1 上直接重跑 `tests/test_docker_isolation.py`，13 项全部通过；2026-12-03 又在 Windows Docker Desktop 4.101.0 / Docker Engine 29.10.1 上运行同一文件，12 项通过、1 项跳过（该项要求 POSIX 宿主 UID/GID）。实际容器尝试读取工作区旁、只存在于宿主的 canary 文件但读不到；同时实际执行带逗号的恶意工作区路径，确认不会把宿主 `/etc` 挂入容器。运行中的容器检查确认唯一宿主 bind mount 是指定工作区。Windows 原生 Sandbox 实测已通过。
- **宿主可执行文件与 Docker CID 文件**：Docker 和 Git 从过滤后的绝对 PATH 目录解析为完整路径，不搜索当前目录或相对 PATH 项；Agent 命令执行和工作区差异查看还会排除选定工作区。测试验证工作区同名程序不会被选中，缺少 Docker CLI 时 sandbox 会 fail closed。每个容器的 `--cidfile` 放入 owner-only 临时目录并在结束后清理，路径权限与清理有回归测试。
- **新增安全回归**：工作区差异查看会忽略仓库配置中的 fsmonitor/untracked-cache 命令，禁用 external diff 与 textconv，并跳过继承的系统和全局 Git 配置；Git 输出采用有上限的流式读取，超限时结束进程，各操作有超时；未跟踪文件预览每个最多读取 50 KB；Agent 核心不再把工具观察值写入服务标准输出，只有 CLI 显式向 stderr 展示；跨平台单元测试通过，POSIX 恶意 fsmonitor 实测用例会在 Linux CI 运行，本机 Windows 环境跳过该实测。
- **Provider 用量**：OpenAI Responses/Chat Completions、Anthropic Messages、Gemini Interactions 的用量映射到统一轨迹字段；缓存 token 明细按 Provider 保留，恢复会话后重新汇总，CLI 与 Web 工作台显示输入/输出 token 数。无 usage 的兼容 API 不会伪造计数，工作台标记为“未提供”。
- **模型文本增量显示**：OpenAI Responses、OpenAI-compatible Chat Completions、Anthropic Messages 和 Gemini Interactions 在模型生成时逐段发送文本到 Web 事件流；前端安全地追加文本，收到最终 assistant 消息后再定稿卡片。Chromium、Firefox、WebKit E2E 验证模型尚在生成时页面已显示部分回复；模型流中断时保留文本并标记未完成，用户取消后丢弃迟到文本和工具调用。四家官方 SDK 的 fake HTTP/SSE 流测试覆盖文本、工具参数与用量归一及 SDK 流的 `close()` 句柄；Agent 单测覆盖取消时关闭活动 SDK 流，以及取消先于流创建时在流返回后立即关闭。
- **真实 Provider 验证入口**：`mycodex-provider-smoke --provider <name>` 每次向指定模型发起一次真实请求，严格要求返回唯一的 `finish_task` 调用、精确预期的 `summary` 参数且没有额外字段，并保证不执行工具或写入轨迹。9 项 mock 测试通过，覆盖错误总结与额外参数拒绝；真实 OpenAI/Anthropic/Gemini 请求仍待凭据持有者手动运行。
- **Provider HTTP 协议测试**：`tests/test_provider_wire.py` 通过 OpenAI Responses、OpenAI-compatible Chat Completions、Anthropic、Gemini 官方 SDK 发送到进程内 fake HTTP transport，检查真实 SDK 序列化的请求路径/工具定义/状态字段，并使用模拟 tool-call 响应验证 SDK 反序列化和 Agent 消息归一化。Gemini 503 失败用例确认单次尝试只发出一个请求，client 工厂测试确认生产配置为 `attempts=1`。测试不需要 API Key，也不访问外网；GitHub Actions 新增安装全部可选 SDK 的 wire-contract job，远端结果待推送后确认。此项验证 SDK 接口兼容性，不代表真实服务端接受了模型、工具定义或实际返回 Tool Call。
- **工作台偏好**：工作区、Provider、模型、API base URL、API Key 环境变量名和 Sandbox 镜像保存在浏览器 localStorage；任务文本、API Key、含凭据的 URL 不保存；网络权限每次任务重新选择。
- **项目指令**：新任务按祖先到工作区的顺序加载 `AGENTS.md` 并写入首次检查点；提交计划和运行命令前递归加载工作区内规则，文件编辑按目标路径加载规则。新规则加入上下文时本次工具调用及同批后续调用均不执行，模型须在下一轮重新请求。扫描有 20,000 目录、256 个文件、64 KiB 内容上限，拒绝越界文件链接且不跟随目录链接。Windows 与 WSL2 全套测试、浏览器主流程均通过；自动化覆盖作用域、优先级、边界和延后行为，详见 `docs/PROJECT_INSTRUCTIONS.md`。
- **浏览器端到端实测**：CI major Node 22 的 Node.js 22.23.5 / npm 10.9.9 与本机 Windows Node.js 26.14.0 / npm 11.21.3 均通过 `npm run test:browser`；本机 `npm ci` 审计 3 个依赖包，未发现已知漏洞。Chromium、Firefox 159.0 和 Playwright WebKit 27.2 均通过同一套 320px 窄屏、键盘导航、工作区冲突、镜像拉取、模型文本增量显示、计划审阅、命令流、安全渲染、审批、文件编辑、Git diff、会话恢复、取消、历史删除及无页面错误验收。浏览器测试按 `<details>` 当前状态决定是否展开，覆盖不同引擎的持久化初始化。GitHub Actions 配置 Ubuntu Firefox 与 macOS WebKit jobs，远端引擎验收待 workflow 发布后确认。
- **Windows 发行包验收**：`windows-latest` wheel/sdist 安装 job 分别安装 wheel 和从 sdist 重建的 wheel，检查五个 CLI 入口并启动已安装 Web 服务。2026-12-03 本机从当前工作树构建 wheel/sdist，在干净 Python 3.14 环境分别安装 wheel 和 sdist 重建的 wheel；两种安装均通过五个 CLI `--help`、首页、CSP、静态 JS、Provider 脱敏和 health API smoke。smoke 通过虚拟环境 Python 启动模块、用有界管道捕获服务输出，并独立执行 console entry point `--help`，避免 Windows 启动器遗留进程锁住临时日志文件。
- **macOS 发行包验收 CI**：新增 `macos-latest` wheel/sdist 干净安装 job，启动五个 CLI 帮助入口，并对 wheel 和 sdist 重建 wheel 各运行已安装 Web smoke；本机没有 macOS runner，需推送后核对远端实际结果。
- **Linux 发行包验收**：在 WSL2 干净 Python 3.12 虚拟环境分别安装同一当前源码 wheel、从当前源码 sdist 重建 wheel 并安装；两种安装均通过已安装 Web 服务的首页、CSP、静态 JS、Provider 脱敏和 health API smoke。
- **工具调用前的模型说明与跨版本回归**：当一条 assistant 响应同时含有解释文本和工具调用时，Agent 先保存检查点，再按顺序发出 `assistant.message` 与 `tool.started`；Chromium E2E 确认解释文字出现在计划工具活动之前。2026-12-03 在 Windows Python 3.11、3.12、3.13、3.14 临时环境分别安装项目及全部 Provider SDK 后，全量测试各为 262 passed、20 skipped、22 subtests passed；测试 Agent Loop 使用隔离临时工作区，支持不同解释器并行运行而不争用工作区锁。WSL2 Python 3.12 + Docker + 完整 Provider SDK 全量测试为 282 passed、0 skipped、22 subtests passed。Windows Host 没有 Docker CLI，因此跳过 Windows Docker live tests。
- **文件工具读取上限**：读取、搜索、文本替换和多点补丁统一使用最多 1 MB 的有界读取；即使文件在 `stat()` 检查后增长，读取也不会越过上限。新增过时 `stat()` 回归，覆盖读取、搜索、替换和补丁编辑；Windows 全量与 WSL2 Docker 全量测试均通过。
- **Sandbox 用户身份**：POSIX Docker live test 验证容器 `id -u/id -g` 与宿主一致，创建的工作区文件 UID/GID 仍归宿主用户。Windows Docker Desktop Linux 容器采用镜像默认用户；其 Linux VM 与 Windows bind-mount 权限边界有 [Docker 官方说明](https://docs.docker.com/desktop/setup/install/windows-permission-requirements/)，原生 Windows Docker 实际运行行为仍未验收。
- **Windows Docker 命令构造**：在原生 Windows 和 WSL 的全量测试中均验证 Windows drive-letter 工作区路径及包含 CSV 分隔符时保持完整，并通过模拟 Windows 分支确认命令不传 POSIX `--user UID:GID`。本机没有 Docker CLI；这些测试验证参数构造，不证明 Windows Docker Desktop 的 bind mount、权限或容器生命周期行为。
- **Docker 现场验收**：2026-12-03 在 WSL Ubuntu / Python 3.12.3 / Docker Engine 29.6.1 中，最新完整测试为 282 passed、0 skipped、22 subtests passed；其中 13 项真实 Docker 测试覆盖容器用户身份与工作区文件归属、工作区隔离、默认断网、只读根文件系统、capability drop、no-new-privileges、内存/CPU/PID 配置、超时与取消后的容器清理、fake-model Agent 经真实 Docker 修复并独立验证的 Evals 闭环，以及四项 Evals 夹具的预期失败基线。现场 daemon 不支持 swap limit（`docker info` 明确报告 `No swap limit support`），因此 live 检查记录此宿主限制；daemon 支持时要求 MemorySwap 与 Memory 一致。当前原生 Windows 环境没有 Docker CLI；Windows 原生 Docker 启动体验尚未验证。
- **Sandbox 镜像准备**：Web API 以 SSE 流式传送 Docker pull 输出，最多传送 256 KiB；同一服务实例同时只允许一个镜像拉取，避免并发 Docker CLI 和重复下载；前端实时展示下载日志、完成状态与失败原因。超时后结束 Docker CLI，自动化覆盖成功、失败、超时、断连清理与输出上限。WSL2 实际 Docker health API 确认 Docker 29.6.1 和缓存的 `python:3.12-slim` 可用；实际 pull 请求已到达 Docker CLI，但 registry 的 TCP 443 请求超时，因此拉取成功路径仍待外网可达时验证。工作台已识别缓存镜像并停用冗余 pull。
- **Sandbox 生命周期验收**：真实 Docker 超时和用户取消用例均确认命令在容器中启动、Agent 按时返回且容器已删除；WSL2 live tests 通过。CI Docker runner 的远端结果仍待 workflow 发布后核验。
- **Sandbox 命令输出上限**：Docker 输出按 8 KiB 分块读取，主线程与事件回调均只接收最多 256 KiB，后续内容由 Agent 返回值明确标记为截断；不完整或非法 UTF-8 按替代字符解码。新增回归验证超限内容不会进入流事件或结果字符串，以及非法字节不会中断 Sandbox 收尾。
- **会话恢复与重复请求**：同一进程中重复恢复请求会重连到已有的活动子运行；父轨迹持久化 `resumed_by`，子轨迹记录 `parent_run_id`，即使服务在两者轨迹写入后重启，也能识别已恢复的父会话并阻止从旧检查点再次执行。恢复前存在待审批工具调用时，旧操作以 `recovery_interrupted` 占位结果回传模型，必须重新检查工作区；测试确认恢复过程中不会自动重放命令。浏览器可从父记录打开对应子运行。
- **Web 运行态资源上限**：最多同时运行 4 个 Agent；内存中最多保留 25 个运行状态（正在运行的会保留，达到上限时按需淘汰最旧的已完成状态）；单事件最多 512 KiB、每个运行的事件缓存最多 2 MiB 且最多 500 条。超大事件会在 UI 中显示收起提示，完整轨迹仍写入磁盘；已完成运行的内存结果只保留摘要，不保留整段消息历史。超出活动任务容量时 API 返回 429，UI 展示原因。
- **同一工作区并发保护**：CLI 和 Web 通过 `~/.mycodex/workspace-locks/` 中同一规范路径对应的 OS 文件锁互斥；Web 提交前快速检查并在 run 登记时再次原子取锁，CLI 在 Provider 初始化和轨迹写入之前取锁。重复占用返回 HTTP 409 或清晰 CLI 错误；Agent 完成、失败、取消及 worker 启动失败都会释放 lease。测试覆盖 Windows 与 POSIX 锁、真实子进程抢锁/释放后重入、Web 预检、登记竞态及 CLI 拒绝且不覆盖轨迹。锁仅协调 MyCodex 进程，不阻止用户或其他程序直接改文件。
- **Provider URL 凭据保护**：Provider URL 在 SDK 初始化前校验；userinfo、fragment 和 `api_key` / `x-api-key` / token / secret 等查询参数会被拒绝，错误不回显凭据，Web API 不创建轨迹。正常 API 版本查询参数仍可使用。
- **浏览器偏好凭据清理**：Base URL 偏好允许非敏感 API 版本参数，但不写入含凭据的 userinfo/query/fragment；启动时会清除旧版本 localStorage 中不安全的 URL；打开旧轨迹时不把不安全 Base URL 填回表单。Chromium E2E 验证新增输入过滤与旧偏好清理。
- **真实 Provider smoke**：2026-12-03 使用用户本机 `deepseeekapi` 环境变量向 DeepSeek `deepseek-flash` 发出一次真实请求，成功返回预期 `finish_task`；`tools_executed=false`，未执行模型给出的工具，报告用量为 1,646 输入 / 58 输出 token。密钥值未写入输出、轨迹或仓库。真实 OpenAI、Anthropic、Gemini Provider API 仍未验收。
- **Windows Sandbox 与远端 CI**：Windows Docker Desktop Sandbox 已完成 live 验收。最新远端 workflow run #470959 最终 success，Linux/Windows/macOS CI、Docker live tests、Chromium/Firefox/WebKit E2E 和干净安装全部通过。
- **请求边界**：Provider 请求受 `MYCODEX_API_TIMEOUT_SECONDS` 控制（默认 120 秒）；OpenAI、Anthropic、Gemini SDK 自动重试均关闭，因此 Agent API 调用计数与实际发出请求数一致。Gemini 使用 `HttpRetryOptions(attempts=1)`，含 503 的 fake-HTTP 回归确认只发起一次请求。用户取消会立即结束 Agent 处理，并关闭已打开的本地 Provider SDK 流；若取消发生在流建立期间，流句柄返回后立即关闭，迟到结果不会触发工具调用。关闭本地连接不能保证服务端停止生成或停止计费。
- **发布门槛状态**：

  | 门槛 | 当前证据 | 完成验收所需证据 |
  | --- | --- | --- |
  | 许可证 | MIT License 已加入仓库并映射到 wheel metadata 与 sdist | 通过 |
  | README | 产品能力、安装、Provider 配置、安全边界、学习路径和贡献入口已写明并随公开仓库发布 | 通过 |
  | Provider 接入 | OpenAI-compatible、Anthropic、Gemini adapter 的 SDK fake-HTTP wire tests 均通过；DeepSeek `deepseek-flash` 另有一次真实 smoke 成功，返回 `finish_task` 且未执行工具 | 必需协议测试通过；对 OpenAI、Anthropic、Gemini 的真实 API smoke 属于可选补充验证 |
  | 远端 CI | [workflow run #470959](https://github.com/ianhequn/general-agent/actions/runs/47095924365) 最终 success；Linux/Windows/macOS Python 矩阵、Docker isolation、Chromium/Firefox/WebKit、wheel/sdist 安装、SDK 协议、安全扫描和 workflow lint 全部通过 | 通过 |
  | Windows Docker | Windows Docker Desktop 4.101.0 / Engine 29.10.1；`tests/test_docker_isolation.py` 12 passed、1 个 POSIX UID/GID 专属测试跳过 | 通过 |

  仓库产品改动已提交到公开仓库 `main`；本地分支与远端 `main` 已同步。CI 结论以 GitHub Actions 的最终 workflow 状态为准。

本轮在 Windows Python 3.14 临时虚拟环境补做了 CI 同款安全扫描：`pip-audit` 依据 `pyproject.toml` 检查运行时依赖，结果为 `No known vulnerabilities found`；Bandit 1.9.4 扫描 `src/mycodex`，medium/high 级别无发现。扫描器只装在临时环境，没有加入项目运行时依赖。

本轮重新构建 wheel 并安装到仓库目录之外的临时目标目录；从安装后的 wheel 导入 `WorkspaceLease`，确认能持锁、让子进程观察到冲突，并在释放后正常结束。

## 每次开发的本地检查

```powershell
python -m pip install -e ".[dev]"
python -m pytest -q
python -m mycodex --help
```

本地运行自动浏览器验收（首次需安装 Node.js/npm 与 Chromium）：

```powershell
npm ci
npx playwright install chromium
npm run test:browser
```

如本机已有 Chrome，可用 `MYCODEX_CHROMIUM_EXECUTABLE` 指定其可执行文件，跳过 Chromium 下载。脚本自行创建临时工作区、Fake Provider 和浏览器，并在退出时清理临时文件。

手工检查其他浏览器流程时，可启动只绑定 loopback 的 Fake Provider：

```powershell
python tests/manual_ui_server.py --port 8899 --runs-dir "$env:TEMP\mycodex-e2e-runs"
playwright-cli open http://127.0.0.1:8899 --headed
```

该 Fake Provider 仅用于 UI 流程演练，不连接真实模型服务，也不应作为生产入口。

容器验收必须在 Docker Engine 可用的机器上进行，且要实际执行恶意路径/网络访问样例。仅检查生成的 Docker 参数不代表 sandbox 已经通过安全验收。

