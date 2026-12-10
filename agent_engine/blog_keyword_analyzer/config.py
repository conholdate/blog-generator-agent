from dotenv import load_dotenv
from pathlib import Path
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()  # loads .env from project root by default

# Sentinel default for PROFESSIONALIZE_API_KEY. Deliberately not a real-shaped
# credential: the OpenAI SDK client constructor requires a non-empty string at
# import time (empty string raises), so this must stay non-empty, but it must
# also never be mistakable for a live key. Real configuration must come from
# CUSTOM_LLM_API_KEY / PROFESSIONALIZE_API_KEY in the environment or .env.
UNCONFIGURED_API_KEY = "not-configured"


class Settings(BaseSettings):
    """
        Settings are loaded in this order (typical):
        1) Environment variables (CI/CD / repo secrets / container env)
        2) .env file (local dev)
        3) Defaults (non-secret safe defaults only)
        """

    # Tell pydantic-settings where to look for .env
    # Adjust Path(...) if your config.py is not in repo root.
    model_config = SettingsConfigDict(
        env_file=Path(".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )
    PROFESSIONALIZE_BASE_URL: str = Field(
        default="https://llm.professionalize.com/v1",
        validation_alias=AliasChoices("PROFESSIONALIZE_BASE_URL", "CUSTOM_LLM_BASE_URL"),
    )
    # No secret ships as a source default. If neither PROFESSIONALIZE_API_KEY nor
    # CUSTOM_LLM_API_KEY is set in the environment/.env, this stays at the
    # UNCONFIGURED_API_KEY sentinel and the CLI fails closed with a clear error
    # (see runner.main()) instead of silently using a committed credential.
    # Also supports PROFESSIONALIZE_API_KEY_1 for blog-generator-agents compatibility.
    PROFESSIONALIZE_API_KEY: str = Field(
        default=UNCONFIGURED_API_KEY,
        validation_alias=AliasChoices("PROFESSIONALIZE_API_KEY", "PROFESSIONALIZE_API_KEY_1", "CUSTOM_LLM_API_KEY"),
    )

    # Standard OpenAI key (used when no custom base URL is set)
    OPENAI_API_KEY: str | None = None

    # --- Model defaults ---
    PROFESSIONALIZE_LLM_MODEL: str = Field(
        default="gpt-oss",
        validation_alias=AliasChoices("PROFESSIONALIZE_LLM_MODEL", "DEFAULT_LLM_MODEL"),
    )

    # --- LLM client limits (applied to every OpenAI/AsyncOpenAI client) ---
    # Without these the SDK defaults to a 600 s timeout per request, so one
    # stuck gateway call can stall a queued run for 10+ minutes.
    LLM_TIMEOUT_S: float = Field(
        default=180.0,
        validation_alias=AliasChoices("LLM_TIMEOUT_S", "KRA_LLM_TIMEOUT_S"),
    )
    LLM_MAX_RETRIES: int = Field(
        default=2,
        validation_alias=AliasChoices("LLM_MAX_RETRIES", "KRA_LLM_MAX_RETRIES"),
    )

    # --- Topic-generation LLM output ---
    # JSON mode sends response_format={"type": "json_object"}.
    #   auto: use it, but switch it off for the rest of the process if the
    #         gateway rejects it (HTTP 400) or its output still fails to parse
    #         while a plain retry succeeds.
    #   on:   always use it (a 400 is raised).
    #   off:  never use it (previous behaviour).
    LLM_JSON_MODE: str = Field(
        default="auto",
        validation_alias=AliasChoices("LLM_JSON_MODE", "KRA_LLM_JSON_MODE"),
    )
    # gpt-oss is a reasoning model: reasoning tokens count against max_tokens,
    # so keep headroom. Seed-topic runs return exactly one topic.
    LLM_TOPIC_MAX_TOKENS: int = Field(
        default=8192,
        validation_alias=AliasChoices("LLM_TOPIC_MAX_TOKENS", "KRA_LLM_TOPIC_MAX_TOKENS"),
    )
    LLM_SEED_TOPIC_MAX_TOKENS: int = Field(
        default=4096,
        validation_alias=AliasChoices("LLM_SEED_TOPIC_MAX_TOKENS", "KRA_LLM_SEED_TOPIC_MAX_TOKENS"),
    )

    # --- SerpAPI integration ---
    # Empty by default; serp_import.py already treats a falsy SERPAPI_KEY as
    # "not configured" and degrades gracefully (returns no SERP keywords).
    SERPAPI_KEY: str = ""
    SERPAPI_ENGINE: str = "google"  # we’ll use standard Google search

    # --- KRA scoring / data dirs (unchanged) ---
    W_VOLUME: float = 0.35
    W_KD: float = 0.25
    W_CPC: float = 0.15
    W_BRAND: float = 0.15
    W_INTENT: float = 0.10
    TOP_CLUSTERS: int = 15
    MAX_ROWS: int = 50000    
    KRA_DATA_DIR: str = "./content"
    KRA_OUTPUT_DIR: str = "./content"
    BLOG_CONTENT_ROOT: str = ""
    KRA_METRICS_DB_PATH: str = "./src/data/kra_metrics_db.json"
    # Persisted, cross-run topic-title history (brand/product/platform ->
    # previously generated/rejected titles). Lets a later, separate run avoid
    # regenerating a title an earlier run already produced, even before that
    # title's post is published (content-index dedup only knows about already
    # published posts).
    # "{brand}" is replaced with the brand's content folder (e.g. Aspose.Cloud),
    # so each brand has its own file next to content/<Brand>/output. Per-brand
    # files mean concurrent CI runs for different brands never edit, and
    # rebase-conflict on, the same file. CI workflows commit these files.
    KRA_RUN_HISTORY_PATH: str = "./content/{brand}/kra_run_history.json"
    DEBUG: bool = False
    GOOGLE_SERVICE_ACCOUNT_FILE: str = ""

    # --- Metrics labels. Webhook URLs/tokens are loaded from configs/metrics.json. ---
    METRICS_AGENT_NAME: str = "Keyword Analyzer"
    METRICS_AGENT_OWNER: str = "Muzammil Khan"
    METRICS_KEYWORD_CLUSTERING_JOB: str = "Keyword Clustering"
    METRICS_TOPIC_GENERATION_JOB: str = "Topics Generation"

settings = Settings()


def llm_client_kwargs() -> dict:
    """
    Shared constructor kwargs for every OpenAI/AsyncOpenAI client in the
    agent, so base URL, key, timeout and retry policy are set in one place.
    """
    return {
        "base_url": settings.PROFESSIONALIZE_BASE_URL,
        "api_key": settings.PROFESSIONALIZE_API_KEY,
        "timeout": max(1.0, float(settings.LLM_TIMEOUT_S)),
        "max_retries": max(0, int(settings.LLM_MAX_RETRIES)),
    }
