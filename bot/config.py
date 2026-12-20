"""App configuration, .env validation, root checks, and logging setup."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Mapping
from urllib.parse import unquote, urlsplit

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - fallback for minimal test environments
    load_dotenv = None

VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


class ConfigError(ValueError):
    """Raised when configuration validation fails."""


def ensure_not_root() -> None:
    """Reject execution as root (UID 0)."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        raise ConfigError("Run the bot as a regular user.")


def _parse_bool(raw: str | None, default: bool, name: str) -> bool:
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean (true or false).")


def _parse_int(
    raw: str | None,
    default: int | None,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if raw is None or raw.strip() == "":
        if default is None:
            raise ConfigError(f"{name} is required.")
        return default
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer.") from exc
    if min_value is not None and val < min_value:
        raise ConfigError(f"{name} must be at least {min_value}.")
    if max_value is not None and val > max_value:
        raise ConfigError(f"{name} must be at most {max_value}.")
    return val


def _parse_float(
    raw: str | None,
    default: float,
    name: str,
    *,
    min_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number.") from exc
    if strictly_positive and val <= 0:
        raise ConfigError(f"{name} must be greater than 0.")
    if min_value is not None and val < min_value:
        raise ConfigError(f"{name} must be at least {min_value}.")
    return val


def parse_telegram_proxy(raw: str | None, name: str = "TELEGRAM_PROXY") -> dict | None:
    """Parse a SOCKS5 or HTTP proxy URL into a Telethon proxy dictionary."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise ConfigError(f"{name} is not a valid proxy URL.") from exc
    scheme = parts.scheme.lower()
    proxy_type = {"socks5": "socks5", "socks5h": "socks5", "http": "http", "https": "http"}.get(scheme)
    if proxy_type is None:
        raise ConfigError(f"{name} must use socks5, socks5h, http, or https.")
    host = parts.hostname
    if not host or port is None:
        raise ConfigError(f"{name} must include a host and a port, for example socks5://127.0.0.1:1080.")
    if not 1 <= port <= 65535:
        raise ConfigError(f"{name} port must be between 1 and 65535.")
    proxy: dict[str, object] = {"proxy_type": proxy_type, "addr": host, "port": port, "rdns": True}
    if parts.username is not None:
        proxy["username"] = unquote(parts.username)
    if parts.password is not None:
        proxy["password"] = unquote(parts.password)
    return proxy


def _parse_env_file_fallback(env_path: Path) -> None:
    """Parse a basic .env file when python-dotenv is unavailable."""
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Config:
    """Validated userbot configuration."""

    api_id: int
    api_hash: str
    owner_id: int | None
    cmd_prefix: str
    download_dir: Path
    data_dir: Path
    max_concurrent: int
    max_user_concurrent: int
    upload_limit_mb: int
    auto_delete: bool
    min_free_gb: float
    http_port: int
    public_base_url: str
    link_ttl_hours: float
    log_level: str
    aria2_rpc_port: int
    aria2_rpc_secret: str
    history_keep_days: int
    ytdlp_cookies_file: Path | None = None
    magnet_menu_bot_token: str = ""
    menu_media: str = ""
    auto_delete_links: bool = True
    backup_passphrase: str = ""
    telegram_proxy: str = ""

    @property
    def telegram_proxy_config(self) -> dict | None:
        """Telethon proxy settings from TELEGRAM_PROXY, or None when unset."""
        return parse_telegram_proxy(self.telegram_proxy)

    @property
    def managed_youtube_cookies_file(self) -> Path:
        """Location of the cookie file saved by the .cookie command."""
        return self.data_dir / "youtube-cookies.txt"

    @property
    def active_ytdlp_cookies_file(self) -> Path | None:
        """Use the cookie file saved by .cookie or fall back to the path in .env."""
        managed_file = self.managed_youtube_cookies_file
        return managed_file if managed_file.is_file() else self.ytdlp_cookies_file

    @property
    def temp_dir(self) -> Path:
        """Temporary directory on internal storage."""
        return self.data_dir / "tmp"

    @property
    def session_path(self) -> Path:
        """Base path for the Telethon session file in DATA_DIR."""
        return self.data_dir / "userbot"

    @property
    def db_path(self) -> Path:
        """Path to the SQLite database for tasks, link tokens, and command grants."""
        return self.data_dir / "state.db"

    @classmethod
    def load(
        cls,
        env_path: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> "Config":
        """Load configuration from an optional .env file and environment variables."""
        if env_path is not None:
            path = Path(env_path)
            if load_dotenv is not None:
                load_dotenv(dotenv_path=path, override=False)
            else:
                _parse_env_file_fallback(path)
        elif environ is None:
            default_env = Path(".env")
            if load_dotenv is not None:
                load_dotenv(dotenv_path=default_env, override=False)
            else:
                _parse_env_file_fallback(default_env)

        env = os.environ if environ is None else environ

        api_id = _parse_int(env.get("API_ID"), None, "API_ID", min_value=1)
        api_hash = (env.get("API_HASH") or "").strip()
        if not api_hash:
            raise ConfigError("API_HASH is required.")

        owner_raw = (env.get("OWNER_ID") or "").strip()
        owner_id = _parse_int(owner_raw, None, "OWNER_ID", min_value=1) if owner_raw else None

        cmd_prefix = env.get("CMD_PREFIX")
        if cmd_prefix is None or cmd_prefix.strip() == "":
            cmd_prefix = "."
        else:
            cmd_prefix = cmd_prefix.strip()

        download_raw = (env.get("DOWNLOAD_DIR") or "").strip() or "~/storage/external-1/dl"
        data_raw = (env.get("DATA_DIR") or "").strip() or "~/.userbot"

        download_dir = Path(download_raw).expanduser()
        data_dir = Path(data_raw).expanduser()
        cookies_raw = (env.get("YTDLP_COOKIES_FILE") or "").strip()
        ytdlp_cookies_file = Path(cookies_raw).expanduser() if cookies_raw else None

        max_concurrent = _parse_int(env.get("MAX_CONCURRENT"), 2, "MAX_CONCURRENT", min_value=1)
        max_user_concurrent = _parse_int(
            env.get("MAX_USER_CONCURRENT"), 1, "MAX_USER_CONCURRENT", min_value=1
        )
        upload_limit_mb = _parse_int(
            env.get("UPLOAD_LIMIT_MB"), 2000, "UPLOAD_LIMIT_MB", min_value=1
        )
        auto_delete = _parse_bool(env.get("AUTO_DELETE"), True, "AUTO_DELETE")
        min_free_gb = _parse_float(env.get("MIN_FREE_GB"), 2.0, "MIN_FREE_GB", min_value=0.0)
        http_port = _parse_int(
            env.get("HTTP_PORT"), 8080, "HTTP_PORT", min_value=1, max_value=65535
        )
        public_base_url = (env.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
        link_ttl_hours = _parse_float(
            env.get("LINK_TTL_HOURS"), 24.0, "LINK_TTL_HOURS", strictly_positive=True
        )

        log_level = ((env.get("LOG_LEVEL") or "").strip() or "INFO").upper()
        if log_level not in VALID_LOG_LEVELS:
            raise ConfigError(
                f"Invalid LOG_LEVEL {log_level}. Choose one of {sorted(VALID_LOG_LEVELS)}."
            )

        aria2_rpc_port = _parse_int(
            env.get("ARIA2_RPC_PORT"), 6800, "ARIA2_RPC_PORT", min_value=1, max_value=65535
        )
        aria2_rpc_secret = (env.get("ARIA2_RPC_SECRET") or "").strip()
        history_keep_days = _parse_int(
            env.get("HISTORY_KEEP_DAYS"), 30, "HISTORY_KEEP_DAYS", min_value=0
        )
        telegram_proxy = (env.get("TELEGRAM_PROXY") or "").strip()
        parse_telegram_proxy(telegram_proxy)

        return cls(
            api_id=api_id,
            api_hash=api_hash,
            owner_id=owner_id,
            cmd_prefix=cmd_prefix,
            download_dir=download_dir,
            data_dir=data_dir,
            max_concurrent=max_concurrent,
            max_user_concurrent=max_user_concurrent,
            upload_limit_mb=upload_limit_mb,
            auto_delete=auto_delete,
            min_free_gb=min_free_gb,
            http_port=http_port,
            public_base_url=public_base_url,
            link_ttl_hours=link_ttl_hours,
            log_level=log_level,
            aria2_rpc_port=aria2_rpc_port,
            aria2_rpc_secret=aria2_rpc_secret,
            history_keep_days=history_keep_days,
            ytdlp_cookies_file=ytdlp_cookies_file,
            magnet_menu_bot_token=(env.get("MAGNET_MENU_BOT_TOKEN") or "").strip(),
            menu_media=(env.get("MENU_MEDIA") or "").strip(),
            auto_delete_links=_parse_bool(env.get("AUTO_DELETE_LINKS"), True, "AUTO_DELETE_LINKS"),
            backup_passphrase=(env.get("BACKUP_PASSPHRASE") or "").strip(),
            telegram_proxy=telegram_proxy,
        )


def resolve_aria2_secret(config: Config) -> str:
    """Use the configured aria2 secret or generate one and store it in DATA_DIR/aria2.secret."""
    if config.aria2_rpc_secret:
        return config.aria2_rpc_secret
    config.data_dir.mkdir(parents=True, exist_ok=True)
    secret_file = config.data_dir / "aria2.secret"
    if secret_file.is_file():
        existing = secret_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    generated = secrets.token_hex(24)
    secret_file.write_text(generated, encoding="utf-8")
    try:
        os.chmod(secret_file, 0o600)
    except OSError:
        pass
    return generated


class _SecretRedactingFilter(logging.Filter):
    """Redact credentials and secrets from log output."""

    def __init__(self, secrets_to_redact: list[str]) -> None:
        super().__init__()
        self._secrets = [s for s in secrets_to_redact if s and len(s) >= 6]

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        msg = record.getMessage()
        redacted = msg
        for secret in self._secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED]")
        if redacted != msg:
            record.msg = redacted
            record.args = ()
        return True


def setup_logging(
    data_dir: Path,
    level: str = "INFO",
    secrets_to_redact: list[str] | None = None,
) -> logging.Logger:
    """Set up console logging and a 5 MB rotating log in DATA_DIR with three backups."""
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "userbot.log"

    root_logger = logging.getLogger("userbot")
    root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    root_logger.handlers.clear()
    root_logger.propagate = False

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = _SecretRedactingFilter(secrets_to_redact or [])

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redactor)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)

    root_logger.addHandler(file_handler)
    root_logger.addHandler(stream_handler)

    # Reduce logging noise from third-party libraries.
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    return root_logger
