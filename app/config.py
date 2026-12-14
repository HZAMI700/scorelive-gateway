from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    data_provider: Literal["espn", "scraper", "hybrid"] = Field(
        default="espn",
        description="Primary upstream data provider: 'espn' (pure JSON, low RAM), 'scraper', or 'hybrid'.",
    )
    espn_cache_ttl_seconds: float = Field(
        default=20.0,
        ge=5.0,
        le=600.0,
        description="TTL cache duration for ESPN scoreboard responses.",
    )
    espn_static_cache_ttl_seconds: float = Field(
        default=300.0,
        ge=30.0,
        le=3600.0,
        description="TTL cache duration for standings, rosters, teams, and player profiles.",
    )
    espn_live_poll_seconds: float = Field(
        default=15.0,
        ge=5.0,
        le=120.0,
        description="Interval for ESPN live scoreboard diff polling when WebSocket/SSE clients are active.",
    )

    sofascore_scraper_url: str = Field(
        default="",
        description="Optional upstream SofaScore Scraper base URL.",
    )
    sofascore_scraper_token: str = Field(
        default="",
        description="Optional Bearer token for upstream scraper (never exposed to clients).",
    )
    webhook_secret: str = Field(
        default="",
        description="HMAC-SHA256 secret matching ssc watch webhook sink.",
    )
    webhook_allow_unsigned: bool = Field(
        default=False,
        description="Allow unsigned webhooks only for local development.",
    )
    webhook_tolerance_seconds: int = Field(
        default=300,
        ge=10,
        le=3600,
    )
    poll_fallback_seconds: float = Field(
        default=30.0,
        ge=5.0,
        le=300.0,
    )
    request_timeout_seconds: float = Field(
        default=12.0,
        ge=2.0,
        le=60.0,
    )
    cors_origins: str = Field(default="*")
    port: int = Field(default=8080)

    @property
    def scraper_base_url(self) -> str:
        return self.sofascore_scraper_url.strip().rstrip("/")

    @property
    def parsed_cors_origins(self) -> list[str]:
        raw = self.cors_origins.strip()
        if not raw or raw == "*":
            return ["*"]
        return [item.strip() for item in raw.split(",") if item.strip()]
