"""Configuration for providers that expose the OpenAI Chat Completions API."""

from dataclasses import dataclass
import os

from openai import OpenAI


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    api_key_env: str
    default_model: str = ""


PROVIDERS = {
    "openai": ProviderConfig(
        name="openai",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
    ),
    "deepseek": ProviderConfig(
        name="deepseek",
        base_url="https://api.deepseek.com",
        api_key_env="DEEPSEEK_API_KEY",
        default_model="deepseek-v4-flash",
    ),
    "openrouter": ProviderConfig(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
    ),
    "siliconflow": ProviderConfig(
        name="siliconflow",
        base_url="https://api.siliconflow.cn/v1",
        api_key_env="SILICONFLOW_API_KEY",
    ),
    "ollama": ProviderConfig(
        name="ollama",
        base_url="http://localhost:11434/v1",
        api_key_env="OLLAMA_API_KEY",
        default_model="qwen3",
    ),
}


def create_client(
    provider_name: str,
    base_url: str | None = None,
    api_key_env: str | None = None,
) -> tuple[OpenAI, ProviderConfig]:
    provider = PROVIDERS.get(provider_name)
    if provider is None:
        if not base_url:
            raise ValueError(
                f"Unknown provider '{provider_name}'. Provide --base-url for a custom provider."
            )
        provider = ProviderConfig(
            name=provider_name,
            base_url=base_url,
            api_key_env=api_key_env or "OPENAI_API_KEY",
        )

    resolved_url = base_url or provider.base_url
    resolved_key_env = api_key_env or provider.api_key_env
    api_key = os.getenv(resolved_key_env)
    if not api_key and provider_name != "ollama":
        raise ValueError(f"Set {resolved_key_env} before starting the agent.")

    client = OpenAI(
        api_key=api_key or "ollama",
        base_url=resolved_url,
    )
    resolved_provider = ProviderConfig(
        name=provider.name,
        base_url=resolved_url,
        api_key_env=resolved_key_env,
        default_model=provider.default_model,
    )
    return client, resolved_provider
