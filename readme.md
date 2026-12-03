# MyCodex

**从零构建、可检查、可扩展的本地 Coding Agent。** 项目同时维护一条学习路线和一个可运行产品：通过逐步构建 SWE Agent、工具调用、计划模式和 Sandbox，最终理解并实现自己的 Codex 风格开发 Harness。

> 当前版本：0.1.0 · Python 3.11+ · MIT License

## 能做什么

- 使用 OpenAI、DeepSeek、OpenRouter、SiliconFlow、Ollama、Anthropic、Gemini 或兼容 API。
- 在本机 Web 工作台或命令行中运行 Agent，实时查看模型回复、工具输出和运行状态。
- 先审阅任务计划；命令和文件修改逐项等待批准。
- 在 Docker Sandbox 中运行命令，默认关闭网络并限制资源。
- 保存运行轨迹，支持检查、删除和从中断会话恢复。
- 使用固定任务 Evals、Provider 协议测试、跨平台 CI 和可安装的 wheel/sdist 验证工程行为。

## 快速开始

### 1. 安装

需要 Python 3.11 或更新版本，以及运行命令用的 Docker Engine。Sandbox 镜像需要预先准备；Agent 不会自动拉取镜像。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
docker pull python:3.12-slim
```

Anthropic 和 Gemini 使用可选 SDK：

```powershell
python -m pip install -e ".[dev,anthropic,gemini]"
```

### 2. 配置一个 Provider

例如使用 DeepSeek：

```powershell
$env:DEEPSEEK_API_KEY = "你的 API Key"
```

也可设置 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`GEMINI_API_KEY` 或在命令行中选择其他兼容 Provider。Web 工作台高级设置允许为任意 Provider 指定自定义 API Key 环境变量名（例如 `deepseeekapi`）；只填写变量名，密钥值仍只从启动 Web 服务的进程环境中读取。密钥只从环境变量读取，不要提交到仓库。

### 3. 启动

打开本机 Web 工作台：

```powershell
mycodex-web
```

浏览器访问 <http://127.0.0.1:8765>，选择工作区、Provider 和模型，输入任务并提交。工作台会在执行前请求计划审阅，并在每条命令或文件修改前请求批准。

也可以直接运行命令行：

```powershell
mycodex --workspace . --provider deepseek --task "检查项目并运行测试"
```

运行 `mycodex --help` 查看 Provider、模型、调用上限、超时、轨迹路径和审批模式等选项。

## 安全边界

- Web 服务仅绑定本机 loopback 地址；Provider API Key 不写入运行轨迹。
- 命令在 Docker 容器中运行，默认无网络、只读容器根文件系统、有限资源，并只挂载选定工作区。
- 文件读取和编辑由本机进程执行，受路径和敏感文件检查保护，但不在容器内隔离。
- Agent 会把任务、相关代码上下文和工具结果发送给所选模型 Provider。提交前确认工作区内容适合发送给该服务。
- Docker Sandbox 不是虚拟机级安全边界。不要对不可信代码关闭审批或启用容器网络；不要把凭据放进 Agent 可访问的工作区。

完整威胁模型和限制见 [SECURITY.md](SECURITY.md)。

## 学习路线与代码结构

| 路径 | 用途 |
| --- | --- |
| `01-minimal-agent/` | 从最小 Agent Loop 开始，观察模型、工具和 observation 如何组成闭环 |
| `src/mycodex/` | 当前可安装产品：Provider、Agent Loop、工具、Sandbox、Web API 和会话恢复 |
| `src/mycodex/web/` | 本机工作台 UI |
| `tests/` | 产品测试、Provider fake HTTP 协议测试和 Docker live isolation tests |
| `docs/` | 架构、路线图、验收记录、Evals 和 Provider 配置说明 |

从 [开发路线图](docs/ROADMAP.md) 开始学习；产品架构见 [architecture.md](docs/architecture.md)，当前验收状态见 [PRODUCT_ACCEPTANCE.md](docs/PRODUCT_ACCEPTANCE.md)。

## 开发与验证

```powershell
python -m pip install -e ".[dev,anthropic,gemini]"
python -m pytest -q
```

运行浏览器验收还需要 Node.js/npm 和 Playwright 浏览器：

```powershell
npm ci
npx playwright install chromium
npm run test:browser
```

Docker 隔离测试需要已运行的 Docker Engine 和本地 `python:3.12-slim` 镜像；默认测试不会连接真实模型 API。贡献方式见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## License

本项目采用 [MIT License](LICENSE)。
