"""Application settings, loaded from environment variables (see .env.example)."""

import socket
from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Runtime ---
    app_env: str = "development"
    instance_id: str = socket.gethostname()
    log_level: str = "INFO"
    # Routine access-log lines (fast, successful requests) written to the
    # database per second per process; the rest are counted, not stored.
    # Warnings, errors, 4xx/5xx and slow requests are always stored, and
    # stdout (docker logs) always has every line. 0 = no limit.
    log_db_routine_per_second: int = 200

    # --- Infrastructure ---
    database_url: str = "postgresql+asyncpg://hctm:hctm@postgres:5432/hctm"
    app_db_user: str = "hctm_app"
    app_db_password: str = "hctm_app_dev_only"
    # Only the migrate container receives this (docker-compose.yml blanks it
    # elsewhere); when blank it is not checked.
    postgres_password: str = ""
    db_pool_size: int = 20
    db_max_overflow: int = 10
    # How long a request waits for a free pooled connection before it is
    # shed with 503 SERVICE_BUSY + Retry-After (overload, not a bug).
    db_pool_timeout_seconds: float = 10.0
    # Tests run every test in its own event loop; a pooled connection cannot
    # cross loops, so tests switch pooling off.
    db_null_pool: bool = False
    redis_url: str = "redis://redis:6379/0"

    # --- Auth ---
    jwt_secret: str = "change-me"
    access_token_ttl_seconds: int = 3600
    # Redis cache of session/user validity in front of the DB check (DQ-5.1).
    auth_cache_enabled: bool = True
    auth_cache_ttl_seconds: int = 60
    # argon2id cost. Memory is per concurrent hash, so keep it modest inside a
    # 512 MB container (OWASP minimum: 19 MiB, t=2, p=1).
    password_hash_memory_kib: int = 19_456
    password_hash_time_cost: int = 2

    # --- Ticketing rules ---
    seat_hold_seconds: int = 600
    service_fee_rate: str = "0.05"
    max_tickets_per_order: int = 4
    max_tickets_per_user_per_event: int = 4
    idempotency_ttl_hours: int = 24

    # --- Seat import ---
    import_max_bytes: int = 20 * 1024 * 1024
    import_max_rows: int = 100_000
    max_import_storage_per_user_bytes: int = 50 * 1024 * 1024
    max_images_per_event: int = 20
    max_image_storage_per_user_bytes: int = 50 * 1024 * 1024
    max_seats_per_event: int = 100_000
    seat_map_max_seats: int = 20_000

    # --- Payment mock ---
    payment_mock_url: str = "http://payment-mock:9000"
    payment_public_base_url: str = "http://localhost:8080"
    payment_callback_url: str = "http://proxy/api/v1/payments/callback"
    payment_callback_secret: str = "change-me-too"
    # Reconciliation (DESIGN.md Q2.2): ask the provider about payments whose
    # callback has not arrived after this long; unknown to the provider after
    # payment_unknown_fail_seconds -> the attempt is marked failed.
    payment_reconcile_after_seconds: int = 10
    payment_reconcile_interval_seconds: float = 5.0
    payment_unknown_fail_seconds: int = 300

    # --- Background worker ---
    worker_poll_interval_ms: int = 200
    job_heartbeat_timeout_seconds: int = 30

    # --- Realtime push ---
    ws_send_queue_size: int = 256
    ws_heartbeat_seconds: int = 5
    # How often the worker moves committed seat changes from the outbox to
    # Redis; bounds the commit-to-push latency.
    relay_interval_ms: int = 50

    # --- Monitoring: batched writes & alerts ---
    batch_flush_interval_ms: int = 500
    batch_max_size: int = 1000
    batch_queue_max: int = 50_000
    alert_eval_interval_seconds: int = 2
    alert_cooldown_seconds: int = 60
    alert_5xx_rate_threshold: float = 0.05
    alert_overload_rate_threshold: float = 0.05
    alert_p99_ms_threshold: float = 1000.0
    alert_payment_fail_rate_threshold: float = 0.3
    alert_clock_skew_seconds: float = 5.0
    alert_payment_stuck_seconds: int = 60
    alert_resolve_after_seconds: int = 10

    # --- Reports ---
    report_timezone: str = "Asia/Taipei"

    # --- Seed accounts (created automatically on startup) ---
    seed_admin_email: str = "admin@hctm.local"
    seed_admin_password: str = "Admin#2026"
    seed_user_email: str = "user@hctm.local"
    seed_user_password: str = "User#2026"
    seed_viewer_email: str = "viewer@hctm.local"
    seed_viewer_password: str = "Viewer#2026"
    # Three demo events on an empty database (never in production); see app/seed.py.
    seed_demo_events: bool = True

    @model_validator(mode="after")
    def require_production_secrets(self):
        if self.app_env.lower() == "production":
            required = {
                "JWT_SECRET": self.jwt_secret,
                "PAYMENT_CALLBACK_SECRET": self.payment_callback_secret,
                "SEED_ADMIN_PASSWORD": self.seed_admin_password,
                "APP_DB_PASSWORD": self.app_db_password,
            }
            if self.postgres_password:
                required["POSTGRES_PASSWORD"] = self.postgres_password
            defaults = {"change-me", "change-me-too", "Admin#2026", "hctm", "hctm_app_dev_only"}
            invalid = [
                name for name, value in required.items() if value in defaults or len(value) < 24
            ]
            if len(set(required.values())) != len(required):
                invalid.extend(
                    name
                    for name, value in required.items()
                    if list(required.values()).count(value) > 1
                )
            if invalid:
                raise ValueError(
                    "Production requires distinct secrets of at least 24 characters: "
                    + ", ".join(dict.fromkeys(invalid))
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
