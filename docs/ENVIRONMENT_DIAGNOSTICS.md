# 环境预检

安装 MyCodex 后先运行：

```powershell
mycodex-doctor
```

输出 JSON 供脚本使用：

```powershell
mycodex-doctor --json
```

Doctor 检查 Python 版本、内置 Provider 所需的 SDK 和环境变量是否存在、固定 loopback 地址上的 Ollama 服务、Docker daemon，以及指定 Sandbox 镜像是否已缓存。它不会验证 API Key 是否有效，也不会请求模型。

该命令不会显示 API Key 值、调用外部 Provider 或拉取 Docker 镜像。Ollama 检查只请求 `127.0.0.1:11434`，并禁用系统代理；Docker 检查只执行 `docker info` 和 `docker image inspect`。默认镜像为 `python:3.12-slim`，可通过 `--image` 指定其他已缓存镜像。

退出码 `0` 表示至少一个 Provider 的本地配置已具备，Docker daemon 可用且镜像已缓存；`1` 表示这些条件尚未同时满足。Anthropic 和 Gemini 的可选 SDK 安装方式见 `CONTRIBUTING.md`；Provider 环境变量名称见 `PROVIDER_SMOKE.md`。
