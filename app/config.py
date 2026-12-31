from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    # config.env holds settings, .env holds secrets (see config.env.example and
    # .env.example). Process environment wins over both; .env wins over config.env.
    model_config = SettingsConfigDict(env_file=(str(ROOT / "config.env"), str(ROOT / ".env")), extra="ignore")

    # --- Secrets (.env only) ---
    app_secret: str
    # mysql://user:pass@127.0.0.1:3306/fuse — the only database.
    database_url: str = ""
    llama_api_key: str = ""
    # Optional catalog/install credentials. SKILLS_SH_TOKEN must be a
    # non-expiring skills.sh credential — a Vercel OIDC JWT expires ~12h
    # and is not a valid .env secret. GITHUB_TOKEN raises the process-wide
    # GitHub install cap from 20 to 200 HTTP calls/hour.
    skills_sh_token: str = ""
    github_token: str = ""
    # Web Push keys. Empty = data/vapid.json (generated on first use). Copy the
    # existing values when moving them here: new keys break every subscription.
    vapid_private_key: str = ""
    vapid_public_key: str = ""
    # Google Antigravity Desktop OAuth client secret paired with antigravity_client_id.
    antigravity_client_secret: str = ""

    # --- Deployment ---
    database_pool_size: int = 48
    # The server ends itself (exit 1, after printing every thread's stack) when
    # its event loop has not run for this many seconds, so systemd or Docker
    # restarts a frozen process instead of showing it as running. 0 turns it off.
    # Above the database's 120 s read timeout (app/mysql_compat.py): a query
    # still made on the loop that waits out a stalled MariaDB is slow, not frozen.
    loop_stall_exit_s: int = 150
    skills_directory: str = str(ROOT / "data" / "skills")
    public_base_url: str = ""
    trusted_hosts: str = ""
    llama_base_url: str = ""
    # Serve /static URLs that carry ?v= as immutable for a year. ?v= is a content
    # hash, so a changed file is a new URL; dev's config sets this false so it
    # revalidates every asset.
    static_immutable: bool = True
    # Refresh pooled OAuth credentials (rotating refresh tokens). Only the
    # instance that owns the credentials may: dev runs on a clone of
    # production's rows, and spending a shared refresh token there kills the
    # production copy. Dev's config sets this false.
    oauth_refresh_enabled: bool = True

    # --- Feature flags ---
    allow_register: bool = False
    allow_private_hosts: bool = False
    # Dictation in the chat composer (app/speech.py). Off by default: an
    # instance without a speech-to-text server shows no mic and allows none.
    speech_enabled: bool = False
    # Voice calls beside a chat (app/call_session.py). Need both speech servers
    # set up on /admin/sources, each on a private address.
    call_enabled: bool = False
    # Site switch for artifacts (app/artifacts.py). Off removes the artifact
    # tools from every chat; existing pages and links stay served.
    artifacts_enabled: bool = True
    # Site switch for memory (app/memory.py). Off removes it from every chat,
    # whatever each account chose; saved memories stay stored.
    memory_enabled: bool = True
    # Site switch for run_code (app/code_mode.py). Off removes the tool from
    # every coding agent; it is also off when mini-racer cannot load.
    code_mode: bool = True
    # Models (a regex searched in the model id) whose coding agents get
    # run_code as their only file and shell tool, and the agents that applies
    # to (main, general-purpose, explore, plan): app/code_mode.py code_only.
    # Every model and agent by default; empty keeps the direct tools.
    code_only_models: str = ".*"
    code_only_agents: str = "main,general-purpose,explore,plan"
    # Append raw Devin stream frames to data/devin-stream-debug.log.
    fuse_devin_debug: bool = False
    # Users add their own inference servers on Sources (app/endpoints.py).
    # Off hides the feature and stops every user endpoint; stored ones stay.
    user_endpoints_enabled: bool = False
    # Z.ai Start Plan (app/zai_start.py): a check every 6 hours for free-token
    # promos, the claim walkthrough (/zai/start) and Start Plan routing for GLM.
    zai_start_enabled: bool = True
    # An admin approves each endpoint, and each change to it, before anyone
    # but its owner may use it. Off: an endpoint whose checks pass is approved.
    user_endpoints_require_approval: bool = True
    # Owners may share an approved endpoint with every user, not only people they pick.
    user_endpoints_allow_share_all: bool = True

    # --- Limits and tunables ---
    max_body_bytes: int = 2_097_152
    # Above chat_schema.ATTACH_TOTAL_MAX, with room for the text around it.
    chat_body_bytes: int = 25_165_824
    auth_rate_per_minute: int = 10
    # A sign-in lasts at most this long however actively it is used.
    session_max_age_days: int = 30
    # Admin invite links stop working this long after they were made.
    invite_ttl_days: int = 14
    api_rate_per_minute: int = 90
    # Concurrent /v1/chat/completions per user (open streams count until they end).
    api_max_in_flight: int = 16
    # Live chat turns (root runs) on the server, and live runs subagents
    # included (app/chat_children.py); past either a new one gets a 429.
    chat_live_root_runs: int = 64
    chat_live_runs: int = 256
    # User endpoints one account may add, and people one endpoint may be shared with.
    user_endpoints_max_per_user: int = 3
    user_endpoints_max_invites: int = 50
    # Web searches and page reads leave only through the connectors a user
    # picks (Settings › Web search); a user who picked none has no web tools.
    web_search_queries_per_turn: int = 32
    # Top result pages read at search time for query-relevant excerpts
    # (search/excerpts.py); 0 turns search-time reads off.
    web_search_excerpt_pages: int = 5
    web_read_successes_per_turn: int = 12
    web_read_attempts_per_turn: int = 18
    web_evidence_chars: int = 24_000
    # Explicit /title regenerations (in-memory sliding windows).
    chat_title_per_thread_per_hour: int = 10
    chat_title_per_user_per_hour: int = 60
    # Optional helper model; normal account access/billing still applies.
    chat_metadata_model: str = ""
    chat_metadata_timeout: int = 30  # Per attempt; capped at 30s for bounded leases.
    # Instance-wide cleanup ceilings on top of each user's own settings (0 = off).
    # Archive chats/projects inactive this many days; delete what has been archived this long.
    retention_force_archive_days: int = 0
    retention_force_delete_days: int = 0
    # Mandatory for everyone, whatever they chose (0 = off): delete any chat
    # nothing happened in for this many days, pinned ones included.
    chat_max_idle_days: int = 30
    # Drop an artifact's pages once nobody opened (in Fuse or by its share
    # link) or changed it for this many days; a small stub says so.
    artifact_max_idle_days: int = 7
    # Media retention (0 = off). Delete a chat's images and binary files
    # once nothing happened in it for this many days, pinned ones included.
    # An archived chat loses them whatever this says.
    chat_media_idle_days: int = 3
    # Drop the stored provider transcript of a finished subagent run, and of a
    # finished root run a newer turn has replaced, this many days after it
    # ended. The chat and its model history are kept.
    chat_agent_transcript_days: int = 1
    chat_run_transcript_days: int = 1
    # Tool-call telemetry (app/tool_stats.py): counting on/off, and how long
    # hourly rows are kept before they roll into daily ones, and daily rows.
    tool_telemetry_enabled: bool = True
    tool_stats_hourly_days: int = 30
    tool_stats_daily_days: int = 365

    # Dashboard context meter + compaction. Ratios are of the model window.
    # Strategy is a name in app.context_compact.STRATEGIES so a later summarizer can
    # replace the default without changing call sites.
    context_default_window: int = 128_000  # budget for unknown models, not an advertised limit
    context_warn_ratio: float = 0.80
    context_auto_ratio: float = 0.90
    context_auto_compact: bool = True
    context_keep_tail: int = 6
    context_prune_protect: int = 40_000
    context_prune_minimum: int = 20_000
    context_output_reserve: int = 16_384
    context_strategy: str = "summarize"
    # Optional cheaper model id for compaction summaries (e.g. glm-5.3-flash).
    # Empty = summarize with the chat's own model. On failure the chat model
    # is retried once before falling back to the truncate strategy.
    context_summarizer_model: str = ""

    # --- Provider client identities and endpoints (protocol defaults) ---
    grok_client_id: str = "b1a00492-073a-47ea-816f-4c329264a828"
    # Bootstrap/fallback version; disable auto-refresh to pin this value.
    grok_client_version: str = "1.0.46"
    grok_client_version_auto_refresh: bool = True
    grok_proxy: str = "https://cli-chat-proxy.grok.com/v1"
    grok_token_url: str = "https://auth.x.ai/oauth2/token"
    grok_device_url: str = "https://auth.x.ai/oauth2/device/code"
    grok_scope: str = (
        "openid profile email offline_access grok-cli:access api:access "
        "conversations:read conversations:write workspaces:read workspaces:write"
    )

    openai_auth_client_id: str = "app_EMoamEEZ73f0CkXaXp7hrann"
    openai_auth_base: str = "https://auth.openai.com"
    openai_auth_originator: str = "opencode"
    openai_auth_user_agent: str = "opencode/1.18.25"
    openai_chatgpt_base: str = "https://chatgpt.com/backend-api/codex"
    # Codex hides a model from `/models` until client_version reaches the
    # model's minimal_client_version; a high value lists every new slug.
    openai_codex_client_version: str = "99.0.0"
    # SOCKS/HTTP proxy for ChatGPT OAuth only (device code, token, refresh).
    # Empty = direct. Use socks5h:// so DNS is resolved by the proxy. Keep it in
    # .env if the URL carries credentials.
    openai_auth_proxy: str = ""

    zai_coding_base: str = "https://api.z.ai/api/coding/paas/v4"
    zai_quota_url: str = "https://api.z.ai/api/monitor/usage/quota/limit"
    zai_cn_coding_base: str = "https://open.bigmodel.cn/api/coding/paas/v4"
    zai_cn_quota_url: str = "https://open.bigmodel.cn/api/monitor/usage/quota/limit"

    # Kimi Code membership (not platform.kimi.ai PAYG). Device-code OAuth
    # plus console API keys share the same coding endpoint.
    kimi_client_id: str = "17e5f671-d194-4dfb-9706-5516cb48c098"
    kimi_oauth_host: str = "https://auth.kimi.ai"
    kimi_coding_base: str = "https://api.kimi.ai/coding/v1"
    kimi_cn_oauth_host: str = "https://auth.kimi.com"
    kimi_cn_coding_base: str = "https://api.kimi.com/coding/v1"
    kimi_platform: str = "fuse"
    kimi_client_version: str = "1.0"
    kimi_user_agent: str = "fuse/1.0"

    # Devin CLI inference (Connect-RPC). Not api.devin.ai sessions.
    # Chat identifies as Devin CLI / Local. GetCliModelConfigs only returns
    # the full Claude/GPT/Gemini catalog when the client is Windsurf.
    devin_api_server: str = "https://server.codeium.com"
    devin_webapp_url: str = "https://app.devin.ai"
    devin_cli_token_url: str = "https://api.devin.ai/auth/cli/token"
    devin_ide_name: str = "devin"
    devin_ide_version: str = "3000.12.17"
    devin_extension_name: str = "cli"
    devin_extension_version: str = "3000.12.17"
    devin_catalog_ide_name: str = "windsurf"
    devin_catalog_ide_version: str = "3.2.23"
    devin_catalog_extension_name: str = "windsurf"
    devin_catalog_extension_version: str = "1.48.2"

    # Xiaomi MiMo Token Plan. Browser login matches MiMo Code (X25519 authorize
    # on the platform). Chat is OpenAI-compat on the regional token-plan host.
    # A console key (tp- / ttp-) is the same credential without the browser step.
    mimo_platform_url: str = "https://platform.xiaomimimo.com"

    # Claude Code subscription OAuth. Same client and manual redirect the CLI
    # uses when the browser cannot reach localhost. Chat is the Messages API.
    claude_client_id: str = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
    claude_authorize_url: str = "https://claude.ai/oauth/authorize"
    claude_console_authorize_url: str = "https://platform.claude.com/oauth/authorize"
    claude_token_url: str = "https://platform.claude.com/v1/oauth/token"
    claude_manual_redirect_url: str = "https://platform.claude.com/oauth/code/callback"
    claude_api_base: str = "https://api.anthropic.com"

    # Cursor subscription. Sign-in is `cursor-agent login` (deep-link PKCE,
    # polled); chat is the agent backend's RunSSE + BidiAppend. The client
    # version follows the build cursor.com/install pins (checked weekly); the
    # setting is the fallback, and the one sent when auto refresh is off.
    cursor_api_base: str = "https://api2.cursor.sh"
    cursor_login_url: str = "https://cursor.com/loginDeepControl"
    cursor_client_id: str = "KbZUR41cY7W6zRSdpSUJ7I7mLYBKOCmB"
    cursor_client_version: str = "cli-2026.11.05-86047df"
    cursor_client_version_auto_refresh: bool = True

    # NanoGPT. Sign-in (OAuth PKCE key handoff, device login) is on the
    # website host; chat, catalog and quota use the direct API host, which
    # allows larger bodies and longer runs. invitation_code is an optional
    # NanoGPT referral code shown on the consent screen to new accounts.
    nanogpt_web_base: str = "https://nano-gpt.com"
    nanogpt_api_base: str = "https://api.nano-gpt.com/api"
    nanogpt_client_name: str = "Fuse"
    nanogpt_invitation_code: str = ""

    # Google Antigravity / Cloud Code Assist OAuth pool. Browser PKCE paste
    # mirrors `agy acp --login`. The paired client secret lives in .env
    # (ANTIGRAVITY_CLIENT_SECRET). Cloud Code Assist serves this OAuth client
    # only to the official CLI, so requests carry the CLI's User-Agent; the
    # version follows the CLI's release manifest, checked weekly, and the
    # setting is the fallback, and the one sent when auto refresh is off.
    antigravity_client_id: str = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
    antigravity_authorize_url: str = "https://accounts.google.com/o/oauth2/auth"
    antigravity_token_url: str = "https://oauth2.googleapis.com/token"
    antigravity_revoke_url: str = "https://oauth2.googleapis.com/revoke"
    antigravity_userinfo_url: str = "https://www.googleapis.com/oauth2/v2/userinfo"
    antigravity_redirect_uri: str = "https://antigravity.google/oauth-callback"
    antigravity_api_base: str = "https://daily-cloudcode-pa.googleapis.com"
    antigravity_cli_version: str = "1.5.21"
    antigravity_cli_version_auto_refresh: bool = True
    # Fallback build id (cl= in the User-Agent) for a release without a known one;
    # antigravity_version.BUILDS maps each known version to its own.
    antigravity_cli_build: str = "1033148117"

    @field_validator("app_secret")
    @classmethod
    def _require_secret(cls, v: str) -> str:
        v = (v or "").strip()
        if not v or v == "change-me" or len(v) < 32:
            raise ValueError("APP_SECRET must be a random string of at least 32 characters")
        return v


settings = Settings()
