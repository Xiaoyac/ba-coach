"""Application settings, loaded from environment / .env."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Provider = Literal["claude", "deepseek", "doubao"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- App ----------------------------------------------------------
    app_name: str = "psychology-ai-api"
    debug: bool = False
    # Disable for code-only releases that must not create tables or backfill data.
    startup_db_maintenance: bool = True
    database_schema_version: Literal["legacy", "v2"] = "legacy"
    # Controlled PA-card experiment; independent of intervention and routing modes.
    pa_card_tools_enabled: bool = False
    # Explicit rollout after migrate_goal_cards_1003.py; adds a user-editable
    # M2 workspace without enabling the separate M4 tool experiment.
    goal_card_ui_enabled: bool = False
    pa_card_tool_timeout_seconds: float = Field(default=90, ge=1, le=300)
    pa_card_tool_max_rounds: int = Field(default=5, ge=1, le=8)
    # Native background tool arguments may include a complete sourced plan;
    # leave room for channels with mandatory low-effort reasoning as well.
    pa_card_background_max_tokens: int = Field(default=4096, ge=256, le=16384)
    # Model for the background card save only; replies and routing keep theirs.
    # On 15 stored requests (2026-12-22) Flash filled goal_proposal correctly
    # 7 of 10 times, K3.1 Pro 0 of 9. Empty means the router model.
    pa_card_background_model: str | None = "deepseek-v4-1-flash-261214"
    # Explicit rollout switch. Catalog performs two grounded router-model
    # decisions and is only constructed when explicitly selected.
    knowledge_retrieval_mode: Literal["p0", "enhanced", "catalog"] = "p0"
    knowledge_hybrid_storage: str = ".rag-local/hybrid"
    knowledge_hybrid_preload: bool = False
    knowledge_embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    knowledge_embedding_backend: Literal["local", "openai", "dashscope"] = "local"
    knowledge_embedding_url: str | None = None
    knowledge_embedding_api_key: str | None = Field(default=None, repr=False)
    knowledge_embedding_dimensions: int = Field(default=1024, ge=1, le=8192)
    knowledge_embedding_batch_size: int = Field(default=10, ge=1, le=100)
    knowledge_embedding_timeout_seconds: float = Field(default=15, ge=1, le=60)
    knowledge_hybrid_dense_weight: float = Field(default=0.9, ge=0, le=1)
    # Per knowledge category, BEFORE fusion. No early cosine/coverage pruning.
    knowledge_hybrid_dense_candidates: int = Field(default=50, ge=1, le=200)
    knowledge_hybrid_sparse_candidates: int = Field(default=50, ge=1, le=200)
    # AstrBot's default fusion pool; independently configurable for evaluation.
    knowledge_hybrid_candidates: int = Field(default=20, ge=1, le=100)
    knowledge_hybrid_final_results: int = Field(default=5, ge=1, le=20)
    knowledge_hybrid_timeout_seconds: float = Field(default=20, ge=0.1, le=60)
    # Optional reranker, disabled by default. llm supports explicit listwise models.
    knowledge_rerank_model: str | None = None
    knowledge_rerank_url: str | None = None
    knowledge_rerank_api_key: str | None = Field(default=None, repr=False)
    knowledge_rerank_backend: Literal["compatible", "dashscope", "k3", "llm"] = "compatible"
    # Listwise reranking: preserve top sparse candidates per category alongside
    # fusion candidates so the lightweight embedding cannot erase them.
    knowledge_hybrid_sparse_reserve: int = Field(default=0, ge=0, le=50)
    # Historical setting names retained for deployed listwise budget compatibility.
    knowledge_k3_rerank_max_tokens: int = Field(default=4096, ge=1024, le=8192)
    knowledge_k3_rerank_max_chars: int = Field(default=140000, ge=10000, le=300000)
    knowledge_rerank_timeout_seconds: float = Field(default=15, ge=1, le=60)
    # Optional POST-rerank relevance gate. Calibrate on development examples;
    # None matches AstrBot's default (return ranked results, no score cutoff).
    knowledge_rerank_min_score: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    # Quality experiments must not silently accept a missing/failed reranker.
    knowledge_hybrid_require_rerank: bool = False
    # BM25F has its own score scale. Never silently reuse P0 thresholds.
    knowledge_enhanced_min_score: float = Field(default=0.1, ge=0, allow_inf_nan=False)
    knowledge_enhanced_min_coverage: float = Field(default=0.25, ge=0, le=1)
    knowledge_enhanced_relative_score: float = Field(default=0.55, ge=0, le=1)
    # Lexical retrieval gates. Restart workers after changing these settings.
    knowledge_min_score: float = Field(default=0.1, ge=0, allow_inf_nan=False)
    knowledge_min_coverage: float = Field(default=0.12, ge=0, le=1)
    knowledge_relative_score: float = Field(default=0.2, ge=0, le=1)
    knowledge_max_per_source: int = Field(default=2, ge=1)
    # Exact retrieval only; never caches mediation or personalized replies.
    knowledge_result_cache_enabled: bool = True
    knowledge_result_cache_ttl_seconds: float = Field(default=900, ge=1, le=3600, allow_inf_nan=False)
    knowledge_result_cache_empty_ttl_seconds: float = Field(default=45, ge=1, le=300, allow_inf_nan=False)
    knowledge_result_cache_max_entries: int = Field(default=256, ge=1, le=10000)
    knowledge_result_cache_max_bytes: int = Field(default=8388608, ge=1024, le=134217728)
    knowledge_intent_gate_enabled: bool = True
    knowledge_mediator_enabled: bool = True
    # Admin hybrid retrieval uses a separate, non-thinking selector on the
    # existing compatible endpoint. Kimi K3 maps disabled to low effort.
    knowledge_hybrid_mediator_model: str = "deepseek-v4-1-flash-261214"
    # Record post-generation findings without buffering or replacing replies.
    answer_validator_enabled: bool = True
    # The mediator is a bounded selector, not a second conversational model.
    # Eight seconds is an upper bound for the user-visible critical path;
    # failures remain fail-closed and never release raw retrieved chunks.
    knowledge_mediator_timeout_seconds: float = Field(default=8, ge=1, le=60)
    knowledge_mediator_include_reasoning: bool = False
    knowledge_mediator_max_tokens: int = Field(default=512, ge=128, le=512)
    knowledge_mediator_reasoning_effort: Literal["low", "medium", "high"] | None = "low"
    api_prefix: str = "/api"

    # Opt-in rollout. New tables are created only by the explicit migration.
    pa_push_enabled: bool = False
    pa_chat_reminders_enabled: bool = False
    pa_push_vapid_public_key: str | None = None
    pa_push_vapid_private_key_path: str | None = None
    pa_push_vapid_subject: str | None = None

    # Comma-separated in .env, e.g. "http://localhost:3000,https://app.example.com".
    # NoDecode stops pydantic-settings from trying to JSON-parse it first, which
    # would blow up before the validator below ever runs.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"]
    )

    # Matched *in addition to* cors_origins — an exact list can't cover ngrok,
    # since its free tier hands out a fresh random subdomain per tunnel, so
    # there's no fixed URL to put in cors_origins ahead of time. Covers all
    # three of ngrok's current domain suffixes. Set to an empty string in .env
    # to turn this off entirely.
    cors_origin_regex: str | None = (
        r"^https://[a-z0-9-]+\.(ngrok-free\.app|ngrok\.io|ngrok\.app)$"
    )

    # ---- Provider selection -------------------------------------------
    default_provider: Provider = "claude"
    # Only exact short acknowledgements use the same main model without native
    # thinking. Context, risk screening, retrieval rules and validators remain.
    chat_fast_ack_enabled: bool = True
    # Separate short opening from the main reply's reasoning budget/channel.
    # DeepSeek Flash explicitly disables thinking; never inherit the main effort.
    # Off since 2026-10-22: replies are the main reply only. ack_deep keeps its
    # main-reply policy; turning this back on restores the 承接 opening.
    reply_lead_enabled: bool = False
    reply_lead_provider: Provider | None = None
    reply_lead_base_url: str | None = None
    reply_lead_api_key: str | None = Field(default=None, repr=False)
    reply_lead_model: str | None = "deepseek-v4-1-flash-261214"
    reply_lead_timeout_seconds: float = Field(default=12.0, ge=1, le=20)
    reply_lead_max_tokens: int = Field(default=2048, ge=128, le=8192)
    # Server push pace; the frontend paces what is shown (admins down to 0ms).
    reply_lead_character_seconds: float = Field(default=0.02, ge=0.01, le=0.5)
    # Low effort is opt-in: the live probe can exhaust its output budget without
    # producing routing JSON. Keep production behaviour until separately qualified.
    module_router_reasoning_effort: Literal["disabled", "low", "medium", "high", "provider_default"] = "provider_default"

    # ---- Module router -------------------------------------------------
    # A post-hoc router normally runs after the visible reply.  A subsequent
    # chat request should give it a brief chance to publish the next module,
    # but must not inherit an upstream provider's (potentially minute-long)
    # timeout. A newer durable reply safely replaces a stale router;
    # state-changing endpoints keep their strict wait semantics.
    routing_wait_timeout_seconds: float = Field(default=2.0, ge=0.1, le=30)
    # Hard client-side budgets for calls to the upstream model APIs.  The SDK
    # timeout is a per-request/read timeout, while providers also enforce the
    # same value around the complete response (including a stream) so a slow
    # model cannot keep a chat turn open indefinitely.  Retries default to zero
    # because a retry after a long timeout multiplies the user-visible tail.
    provider_request_timeout_seconds: float = Field(default=60.0, ge=5, le=300)
    router_request_timeout_seconds: float = Field(default=12.0, ge=2, le=120)
    # Background reasoning/extraction already has a ~24s observed P95. Do not
    # cut these at the small foreground classifier budget and break progress.
    background_model_timeout_seconds: float = Field(default=30.0, ge=2, le=120)
    provider_max_retries: int = Field(default=0, ge=0, le=2)
    # Token cap for the router agent's call (app.router_agent) — a compact
    # JSON object, so this stays small. Shared with CLAUDE_ROUTER_MODEL /
    # DEEPSEEK_ROUTER_MODEL below, which is also the model that call uses.
    router_max_tokens: int = 256
    # Provider used for post-hoc module routing and risk classification.  Keep
    # this explicit so production can move routing to the currently funded
    # provider without changing the user's visible model preference.
    router_provider_name: Literal["claude", "deepseek", "doubao"] = "deepseek"
    # Thinking-enabled module routing needs enough room for reasoning plus the
    # final JSON decision. Other router users keep the tighter budget above.
    router_reasoning_max_tokens: int = 1024
    # SummarizerNode (app/graph/nodes.py) also runs on the cheap router model
    # but writes a standing Memos entry rather than a one-shot routing
    # decision, so it gets a larger cap than a routing call needs.
    summarizer_max_tokens: int = 512
    # Clinical extraction needs far more room than the summariser: module 1
    # alone asks for 11 fields, several of them free text plus a nested
    # `abc_event` object. At 512 the reply was truncated mid-string on a
    # perfectly ordinary transcript, which parses as nothing at all — the
    # whole record silently came back empty. Sized for the largest module with
    # headroom; extraction is a background call, so the cost of the ceiling is
    # only paid on the tokens actually generated.
    extraction_max_tokens: int = 1800

    # Screen every turn for self-harm signals *before* answering, and divert
    # to the crisis response when one fires (see graph/nodes.risk_gate_node).
    # Costs one extra router-model call per turn — that is the price of the
    # check being able to change what the person is told rather than just
    # recording it afterwards. Turn off to get the latency back; the module
    # prompts keep their own risk-handling instructions either way.
    risk_gate_enabled: bool = True
    risk_gate_model: Literal["deepseek-v4-1-flash-261214"] = "deepseek-v4-1-flash-261214"

    # ---- Claude --------------------------------------------------------
    anthropic_api_key: str | None = None
    claude_model: str = "claude-opus-5"
    # low | medium | high | xhigh | max — controls how much the model thinks.
    # "medium" is a good latency/quality balance for conversational use.
    claude_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    claude_max_tokens: int = 8000
    # Routing model — must be fast and non-thinking. Haiku 4.5 rejects the
    # `effort` parameter, which is why classify() sends neither effort nor
    # thinking config.
    claude_router_model: str = "claude-haiku-4-5"

    # ---- Qwen3.8-Flash via the existing OpenAI-compatible provider --------
    # The compatibility provider and environment variable names remain
    # ``deepseek_*`` so the production API address/key contract is unchanged.
    # The configured wire model is qwen3.8-flash.
    deepseek_api_key: str | None = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "qwen3.8-flash"
    # Reuse the unchanged system prefix; all prompt text/order remains intact.
    # Applies only to qualified Qwen models on the official DashScope endpoint.
    qwen_prompt_cache_enabled: bool = True
    deepseek_max_tokens: int = 4000
    qwen_thinking_budget: int = Field(default=1024, ge=128, le=8000)
    deepseek_reasoning_effort: Literal["low", "medium", "high", "provider_default"] = "provider_default"
    # Sampling temperature for the *conversational* call. Keep the existing
    # coaching setting explicit across model changes; the router separately
    # uses 0 for its structured decisions.
    deepseek_temperature: float = 0.3
    deepseek_router_model: str = "qwen3.8-flash"

    # ---- Doubao / Volcengine Ark --------------------------------------
    # Ark exposes an OpenAI-compatible chat-completions endpoint.  The model
    # id is deployment-specific, so there is deliberately no pretend default:
    # both this and the key must be configured before the UI enables Doubao.
    doubao_api_key: str | None = None
    doubao_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    doubao_model: str | None = None
    doubao_max_tokens: int = 4000
    doubao_temperature: float = 0.3
    # Keep native thinking enabled, but ask Seed 2.1 to spend less time on
    # ordinary coaching turns.  Sent through Ark's OpenAI-compatible
    # ``extra_body`` so older OpenAI SDK type definitions cannot discard it.
    doubao_reasoning_effort: Literal["disabled", "low", "medium", "high"] = "low"
    doubao_router_model: str | None = None

    # ---- Session store -------------------------------------------------
    # Number of *messages* (user + assistant) kept per session before the
    # oldest ones are dropped. Keep enough for a full M1 conversation: a
    # 40-message window (about ten exchanges) could discard the user's
    # opening trigger while they were still discussing it. A compact early
    # context anchor is also persisted by the graph for conversations longer
    # than this window.
    max_history_messages: int = 80
    # K3 experimental context layout. Set false to restore the prior prompt
    # layout and 80-message window; existing checkpoints then remain unused.
    main_prefix_cache_enabled: bool = True
    main_history_token_budget: int = Field(default=24000, ge=4000, le=64000)
    main_history_retain_tokens: int = Field(default=8000, ge=1000, le=32000)
    # Compression is a separate workload; never inherit a member/admin's
    # per-turn thinking override or change the shared Router client settings.
    main_history_compression_provider: Literal["claude", "deepseek", "doubao"] | None = None
    main_history_compression_model: str | None = None
    main_history_compression_effort: Literal["low", "high", "max", "provider_default"] = "low"
    main_history_compression_max_tokens: int = Field(default=4096, ge=1024, le=16384)
    main_history_compression_timeout_seconds: float = Field(default=60, ge=1, le=180)
    # Separate from the reply's history budget: avoid repeatedly summarizing
    # the same old history merely because the retained reply window is small.
    main_history_compression_input_tokens: int = Field(default=48000, ge=4000, le=128000)
    session_ttl_seconds: int = 60 * 60 * 6  # 6 hours
    redis_url: str | None = None  # if set, use Redis instead of in-memory

    # ---- Accounts ------------------------------------------------------
    # How long a login lasts before the token stops resolving. Distinct from
    # `session_ttl_seconds` above, which is the *conversation* store's TTL —
    # they answer different questions ("is this person still signed in?" vs
    # "is this chat still warm?") and a shared value would couple them.
    # 30 days: this is a coaching tool people return to over weeks, and a
    # weekly forced re-login is friction with no matching threat.
    auth_session_ttl_seconds: int = 60 * 60 * 24 * 30

    # ---- Account email / password recovery ---------------------------
    # Links open on a deliberately separate public hostname. The same Next.js
    # build serves it, but keeping recovery links on a named subdomain makes
    # their purpose clear and lets the host be isolated later without changing
    # the emails or API contract.
    account_link_base_url: str = "https://reset.bacoach.xyz"
    email_verification_ttl_seconds: int = 60 * 60 * 24
    password_reset_ttl_seconds: int = 60 * 60
    email_token_cooldown_seconds: int = 60

    # Generic SMTP works with Aliyun DirectMail, Tencent enterprise mail,
    # Resend SMTP, or any ordinary provider. Empty host/from disables delivery
    # safely; the public forgot-password endpoint still returns its neutral
    # response so it never becomes an account-enumeration oracle.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str | None = None
    smtp_from_name: str = "BA行为激活教练"
    smtp_starttls: bool = True
    smtp_use_ssl: bool = False

    # Operator key for POST /api/auth/admin/reset — resets any account's
    # password without knowing the old one.
    #
    # Unset (the default) disables that endpoint entirely: it answers 404, the
    # same as a URL that was never routed. That ordering matters — a fresh
    # deploy has no administrative back door at all until someone deliberately
    # puts a key here, rather than shipping one and hoping it gets changed.
    #
    # It lives in .env and never in source: a key in a source file is in every
    # copy of the repository, every backup and every screen-share, and cannot
    # be rotated without a code change. Minimum length is enforced at use time
    # (see routes/auth.py) because this value is reachable from the public
    # internet, so a short or guessable one is a key to every account's
    # clinical record.
    admin_reset_key: str | None = None

    # ---- Database ------------------------------------------------------
    # Assessment records live here. SQLite keeps local dev dependency-free;
    # point this at postgresql+asyncpg://… for anything real.
    database_url: str = "sqlite+aiosqlite:///./psychology.db"
    # Emit SQL to the log. Noisy — debugging only.
    database_echo: bool = False

    # Optional, deployment-owned model prices. Prices change and differ by
    # endpoint, so source code must not hard-code them. Example:
    # {"deepseek-reasoner":{"input":0.55,"output":2.19,"reasoning":2.19}}
    # Values are USD per million tokens; unmatched models keep cost NULL.
    llm_price_per_million_json: str = "{}"

    # ---- Memos (long-term memory) --------------------------------------
    # A self-hosted service, so there is no default URL — must be set.
    memos_api_key: str | None = None
    memos_base_url: str | None = None

    @field_validator("knowledge_hybrid_mediator_model", "reply_lead_model", "risk_gate_model",
                     "knowledge_rerank_model", "deepseek_model", "deepseek_router_model",
                     "pa_card_background_model", mode="before")
    @classmethod
    def _dated_flash(cls, v: object) -> object:
        # Deployed env files may name the undated or 1017 Flash; request 1214.
        from .generation_policy import flash_model
        return flash_model(v) if isinstance(v, str) else v

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
