# 验证真实模型 Provider

`mycodex-provider-smoke` 会向指定 Provider 发出一次真实 API 请求，并确认它返回预期的 `finish_task` Function Call。它不会执行工具、访问项目工作区或保存轨迹。

## 配置凭据

先把 API Key 放入环境变量。不要把密钥写进命令参数、仓库文件或截图。

PowerShell 示例：

```powershell
$env:DEEPSEEK_API_KEY = "你的密钥"
mycodex-provider-smoke --provider deepseek
```

OpenAI、Anthropic、Gemini 分别读取 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY` 和 `GEMINI_API_KEY`。Anthropic 和 Gemini 首次使用前安装可选 SDK：

```powershell
python -m pip install -e ".[anthropic,gemini]"
```

## 覆盖模型或 API 地址

```powershell
mycodex-provider-smoke --provider openai --model "你的模型名"
mycodex-provider-smoke --provider custom --base-url "https://api.example.com/v1" --model "模型名" --api-key-env MY_PROVIDER_API_KEY
```

API 请求超时读取 `MYCODEX_API_TIMEOUT_SECONDS`，默认 120 秒。每次 smoke 会消耗一次模型请求，可能产生费用。成功输出包含 provider、模型、adapter 和用量；输出不会包含 API Key 或模型原始回复。

成功结果中 `tools_executed` 必须为 `false`。失败退出码为 1（创建客户端或 API 请求失败）、2（模型没有返回预期的工具调用或缺少模型名）。

## 内置默认模型

以下模型 ID 在 2026-12-03 对照 Provider 官方目录核验。默认值只是启动时的便捷选择；账号权限、地区和服务状态仍由 Provider 决定。

| Provider | 默认模型 ID | 官方来源 |
| --- | --- | --- |
| OpenAI | `gpt-6.2-sol` | [OpenAI API pricing](https://platform.openai.com/pricing) |
| DeepSeek | `deepseek-flash` | [DeepSeek model list](https://api-docs.deepseek.com/api/list-models/) |
| Gemini | `gemini-3.8-flash` | [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing) |

Anthropic、OpenRouter 和 SiliconFlow 没有预设模型 ID，使用者应按自己的账号和模型目录填写。Ollama 预填 `qwen3`，也可替换为本机已安装的模型名。
