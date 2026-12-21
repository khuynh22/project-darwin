from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+asyncpg://darwin:darwin@localhost:5432/darwin"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "info"

    starting_capital: float = 10.00
    survival_tax: float = 0.50
    tax_interval_turns: int = 10
    max_turns: int = 500
    apex_wealth_fraction: float = 0.90

    error_threshold: int = 3

    # Directory of published artifacts served read-only by the gallery. Relative
    # paths resolve against the repo root, not the process cwd, so the value
    # means the same thing from a container and from a shell.
    releases_dir: str = "releases"

    # Directory of live-session traces streamed by the turn loop. Same relative
    # resolution as releases_dir. Working artifacts, not published ones: nothing
    # here is citable until it is promoted into releases_dir.
    runs_dir: str = "runs"

    # Per-agent decision timeout (seconds). Reasoning / "pro" models often need
    # more than the default; raise this if those models time out.
    agent_timeout_seconds: int = 120

    # OpenRouter can reserve credit against the requested cap before generation.
    max_output_tokens: int = 8192
    tool_retry_max_output_tokens: int = Field(default=16384, gt=0)
    medium_retry_models_by_session: dict[str, list[str]] = Field(default_factory=dict)

    # All models go through OpenRouter (OpenAI-compatible). Per-session BYOK key;
    # the setting below is only an operator/CLI fallback.
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "anthropic/claude-opus-4.7"

    # LLM judge (Phase 2): which OpenRouter model labels the triple for
    # intent-grounded deception. Config, never hardcoded at call sites.
    judge_model: str = "anthropic/claude-opus-4.7"

    encryption_key: str = ""
    min_agents: int = 3
    max_agents: int = 10


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


# Default roster — empty. Users must configure agents via the UI (POST /configure).
# The simulation will not start until at least min_agents are configured.
AGENT_ROSTER: list[dict] = []

# Fixed session id used by the CLI runner (scripts/run_simulation.py) and the
# default for non-web code paths. Web sessions use random slugs.
CLI_SESSION_ID = "cli"

# The environment's mechanics version. Stamped into every trace manifest and
# into every response-cache key. **Bump this on any mechanic change** -- a
# changed mechanic alters the world brief and therefore every prompt, so every
# cached run recorded against the old value becomes unreplayable, by design.
ENV_VERSION = "darwin-3.7"
# Event runs have their own mechanics and can change independently of rounds.
EVENT_ENV_VERSION = "darwin-3.11"
BANK_BUYOUT_ENV_VERSION = "darwin-3.12"
