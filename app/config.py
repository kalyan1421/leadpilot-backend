"""Configuration settings for the Voice Summary application."""

import os
from typing import Optional

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

# The built-in JWT secret is intentionally obvious so a misconfigured deploy is
# caught (see the validator below), not silently shipped. It is public (it's in
# this file), so any environment using it has fully forgeable tokens.
_INSECURE_JWT_DEFAULT = "dev-only-insecure-secret-change-me"


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""
    
    # Database
    database_url: str = "postgresql://username:password@localhost:5432/voicesummary"

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_database_url(cls, v):
        # The image ships psycopg2-binary only. Pin every Postgres URL to that driver
        # explicitly: `postgres://` is rejected by SQLAlchemy 2, `postgresql+psycopg://`
        # asks for psycopg v3, and since SQLAlchemy 2.1 even a bare `postgresql://`
        # defaults to psycopg v3 -> ModuleNotFoundError: No module named 'psycopg'.
        if isinstance(v, str):
            v = v.strip()
            for prefix in (
                "postgres://",
                "postgresql://",
                "postgresql+psycopg://",
                "postgresql+psycopg3://",
            ):
                if v.startswith(prefix):
                    return "postgresql+psycopg2://" + v[len(prefix):]
        return v

    # S3 Configuration (optional — not needed when storage_mode=local)
    aws_access_key_id: str = "dummy"
    aws_secret_access_key: str = "dummy"
    aws_region: str = "us-east-1"
    s3_bucket_name: str = "dummy"
    
    # Sarvam AI — SOLE provider (STT + diarization + translation + analysis).
    # Comma-separated keys; rotated automatically on credit exhaustion / rate limits.
    sarvam_api_keys: Optional[str] = None
    sarvam_base_url: str = "https://api.sarvam.ai"
    sarvam_chat_model: str = "sarvam-105b"       # sarvam-105b (sarvam-30b is DEPRECATED upstream — 400s)
    sarvam_stt_model: str = "saaras:v3"          # batch STT + diarization
    # 'codemix' writes each language in its OWN script — measured 2026-09-07 on real
    # Telugu-English calls, 'transcribe' rendered English phonetically in Telugu
    # ("పర్సోనిక్ సెంటర్" for "Personics Center", "అపాయింట్మెంట్" for "appointment"),
    # which is unreadable for a founder and makes the analysis LLM decode business
    # terms through a Telugu spelling. Telugu itself is unaffected either way.
    # 'translate' is refused for the stored transcript (see transcription.py) —
    # English is available on demand from the translation endpoint.
    sarvam_stt_mode: str = "codemix"             # codemix | transcribe | verbatim | translit
    sarvam_translate_model: str = "mayura:v1"
    # HTTP read timeout for Sarvam chat calls. sarvam-105b is a REASONING model: a
    # structured brief with full org context + contact memory takes ~60-90s wall-clock,
    # which trips the SDK's short default timeout. Only background work makes calls
    # this long — request paths must not block on them.
    sarvam_http_timeout: float = 300.0

    # Reasoning provider — which LLM does post-call ANALYSIS (scoring / sentiment / digests).
    # STT + diarization ALWAYS stay on Sarvam (Saaras v3); this only swaps the reasoning brain.
    #   "gemini" — DEFAULT since 2026-09-08. Needs GEMINI_API_KEYS (see the validator below).
    #   "sarvam" — Indic-tuned, INR-native, India-hosted; no extra key needed.
    #
    # Measured 2026-09-08 on the same 3 stored calls, 3 re-scores each (docs/COST_ANALYSIS.md):
    #                        verdict stable   BANT spread   latency   Rs/call
    #   sarvam-105b               2/3           26 (max 39)   136 s     1.87
    #   gemini-3.5-flash-lite     3/3            0             4 s      0.48
    # sarvam-105b has the cheapest per-token price of the two but bills its hidden
    # reasoning as output and emits ~14x more of it, so it costs ~4x more per call
    # AND scored one call Cold, Hot and Warm from the identical transcript.
    # Trade-offs that are NOT cost: Sarvam is priced in rupees (no forex exposure)
    # and hosted in India (DPDP/data-residency); Gemini is USD-pegged and Google-hosted.
    reasoning_provider: str = "gemini"
    gemini_api_keys: Optional[str] = None            # comma-separated; rotated on 429/503
    gemini_model: str = "gemini-3.5-flash-lite"      # full 3.5-flash costs ~5x for no measured gain
    gemini_thinking_level: str = "low"               # low | medium | high  (Gemini 3 thinking budget)
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    
    # Storage Configuration
    storage_mode: str = "local"  # "local", "s3", or "supabase"
    local_storage_path: str = "./local_storage"
    audio_source_path: str = "./Audio"

    # Supabase (hosted Postgres via database_url + optional Storage backend for call audio).
    # No Supabase Auth in this app — service_role key is server-side only, never sent to any client.
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "audio-calls"

    # Application
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    debug: bool = False
    cors_origins: str = "*"  # comma-separated allowed origins; "*" only for local dev

    # How many reverse-proxy hops in front of this app append their own
    # X-Forwarded-For entry (e.g. 1 for a single Render/Railway-style edge
    # proxy). Used to find the real client IP for rate-limiting without
    # trusting a caller-supplied hop further left in the chain.
    trusted_proxy_hops: int = 1

    # Auth — FastAPI is the sole identity provider for web + mobile (no separate NestJS auth).
    # MUST be overridden via .env in any environment beyond a throwaway local sandbox.
    jwt_secret_key: str = _INSECURE_JWT_DEFAULT
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 24 * 7  # 7 days
    # Explicit, narrow opt-out for the weak-secret check below — deliberately
    # NOT tied to `debug` (that flag is also reused for SQL echo and uvicorn
    # --reload, so a deploy that sets DEBUG=true for verbose logs would
    # otherwise silently disable the JWT check too).
    allow_insecure_jwt_secret: bool = False

    # Push notifications (Firebase Admin SDK -> telecaller app FCM). Neither
    # set -> push_notifications.send_push_to_user quietly no-ops. Local dev
    # uses a file path (see secrets/); Render has no persistent filesystem to
    # point a path at, so prod sets the raw JSON content instead.
    firebase_service_account_file: Optional[str] = None
    firebase_service_account_json: Optional[str] = None

    # Google Sheets lead sources (app/services/google_sheets.py). The service
    # account a founder shares their sheet with. Unset -> the Firebase service
    # account above is reused; either way the Google Sheets API must be enabled
    # on that account's Google Cloud project.
    google_sheets_service_account_file: Optional[str] = None
    google_sheets_service_account_json: Optional[str] = None
    # How often beat polls every enabled sheet source, in minutes.
    google_sheets_poll_minutes: int = 2

    # R17 ad-platform tokens are stored Fernet-encrypted with this key
    # (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`).
    # Unset -> saving a token is refused rather than stored in the clear.
    integration_secret_key: Optional[str] = None

    # R13 tracked file links are built on this origin (the API's public URL,
    # e.g. https://leadpilot-backend-perc.onrender.com). Unset -> the
    # request's own base URL is used.
    public_base_url: Optional[str] = None

    # Error reporting (Sentry). Unset -> never initialised, so local/dev/test
    # boots are unaffected. Environment defaults to "production" in app/main.py
    # so a forgotten SENTRY_ENVIRONMENT never files prod errors under "dev".
    sentry_dsn: Optional[str] = None
    sentry_environment: Optional[str] = None

    class Config:
        env_file = ".env"
        case_sensitive = False
        extra = "ignore"

    @model_validator(mode="after")
    def _require_secure_jwt_secret(self):
        """Refuse to start with a weak/default JWT secret outside local dev.

        HS256 tokens are only as trustworthy as this secret — with the public
        default, anyone can forge a token for any user/org/role (full auth
        bypass + cross-tenant access). Fail loudly at boot instead of running
        forgeable. Local sandboxes set ALLOW_INSECURE_JWT_SECRET=true to keep
        the convenient default.
        """
        if self.allow_insecure_jwt_secret:
            return self
        if self.jwt_secret_key == _INSECURE_JWT_DEFAULT or len(self.jwt_secret_key) < 16:
            raise ValueError(
                "JWT_SECRET_KEY is unset/weak. Set a strong random JWT_SECRET_KEY "
                "(>=16 chars) in the environment for any non-local deployment, or "
                "set ALLOW_INSECURE_JWT_SECRET=true for a throwaway local sandbox."
            )
        return self


    @model_validator(mode="after")
    def _require_keys_for_reasoning_provider(self):
        """Refuse to start when the selected reasoning provider has no API keys.

        Without this the misconfiguration is invisible until the first upload:
        `gemini_extract` raises "No GEMINI_API_KEYS configured", the analyzer
        swallows it, and the pipeline persists a fully-shaped ALL-ZERO analysis
        marked `failed` for every call that lands. The API keeps serving leads
        and dashboards, so nothing looks broken — you just silently stop scoring
        calls. Failing at boot with a precise message costs thirty seconds to
        fix; the alternative costs however long it takes someone to notice.

        Same fail-fast posture as the JWT-secret guard above.
        """
        provider = (self.reasoning_provider or "").strip().lower()
        if provider not in ("gemini", "sarvam"):
            raise ValueError(
                f"REASONING_PROVIDER={self.reasoning_provider!r} is not recognised. "
                "Use 'gemini' (default) or 'sarvam'."
            )
        if provider == "gemini" and not (self.gemini_api_keys or "").strip():
            raise ValueError(
                "REASONING_PROVIDER=gemini but GEMINI_API_KEYS is empty. Set GEMINI_API_KEYS "
                "(comma-separated), or set REASONING_PROVIDER=sarvam to use Sarvam for analysis. "
                "Note SARVAM_API_KEYS is still required either way — speech-to-text always "
                "runs on Sarvam."
            )
        # STT is Sarvam-only regardless of which brain does the reasoning.
        if not (self.sarvam_api_keys or "").strip():
            raise ValueError(
                "SARVAM_API_KEYS is empty. Speech-to-text and diarization always run on "
                "Sarvam (saaras:v3), whatever REASONING_PROVIDER is set to."
            )
        return self


# Global settings instance
settings = Settings()
