"""Read the deployment configuration and validate fields before use."""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_STRIP_CLASSES = (
    "wp-block-newspack-blocks-homepage-articles",
    "wp-block-latest-posts",
    "wp-block-rss",
    "jp-relatedposts",
    "sharedaddy",
    "wp-block-jetpack-related-posts",
)


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Outlet:
    name: str
    site_url: str
    agent_url: str
    description: str
    coverage: str
    example_question: str
    usage_terms: str


@dataclass(frozen=True)
class Access:
    mode: str
    rate_overall_hour: int
    rate_per_caller_hour: int


@dataclass(frozen=True)
class Corrections:
    correction_labels: list[str]
    editor_note_labels: list[str]


@dataclass(frozen=True)
class WordPress:
    api_base: str
    post_types: list[str]
    incremental_minutes: int
    full_rebuild_hours: int
    request_delay_seconds: float
    strip_classes: list[str] = field(default_factory=lambda: list(DEFAULT_STRIP_CLASSES))


@dataclass(frozen=True)
class Model:
    name: str
    reasoning: str
    search_hints: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Copies:
    fingerprint: bool


@dataclass(frozen=True)
class Server:
    data_dir: Path
    port: int
    log_format: str


@dataclass(frozen=True)
class Config:
    outlet: Outlet
    access: Access
    corrections: Corrections
    wordpress: WordPress
    model: Model
    copies: Copies
    server: Server


def config_path(cli_path: Path | None = None) -> Path:
    return cli_path or Path(os.environ.get("PAYWALL_AGENT_CONFIG") or "paywall-agent.toml")


def site_domain(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def base_url(value: str, *, allow_http: bool = False) -> str:
    """The service address must use HTTPS outside loopback."""
    if any(c.isspace() for c in value) or "\\" in value:
        raise ValueError("expected a URL without whitespace or backslashes")
    url = urlsplit(value)
    if not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError("expected a URL with a host and no credentials, query or fragment")
    if url.scheme != "https" and not (
        url.scheme == "http" and (allow_http or url.hostname in {"localhost", "127.0.0.1", "::1"})
    ):
        raise ValueError("HTTPS is required outside localhost")
    if url.port == 0:
        raise ValueError("port must be greater than zero")
    return value.rstrip("/")


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(s, str) and s.strip() for s in value)


def _number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _read_section(raw: dict, name: str, cls, **checks) -> dict:
    table = raw.get(name)
    if not isinstance(table, dict):
        raise ConfigError(f"[{name}] must be a table")
    values = {}
    for item in fields(cls):
        key = item.name
        if key not in table:
            if item.default_factory is not MISSING:
                continue
            raise ConfigError(f"{name}.{key} is required")
        value = table[key]
        check = checks.get(key, lambda v: isinstance(v, str) and bool(v.strip()))
        if not check(value):
            raise ConfigError(f"{name}.{key} has an invalid value")
        values[key] = value
    return values


def _url_field(values: dict, section: str, key: str, *, allow_http: bool = False) -> None:
    try:
        values[key] = base_url(values[key], allow_http=allow_http)
    except ValueError as exc:
        raise ConfigError(f"{section}.{key}: {exc}") from exc


def load(path: Path) -> Config:
    try:
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"config {path}: {exc}") from exc

    outlet = _read_section(raw, "outlet", Outlet)
    _url_field(outlet, "outlet", "site_url", allow_http=True)
    _url_field(outlet, "outlet", "agent_url")
    access = _read_section(
        raw, "access", Access, mode=lambda v: v in ("open", "subscribers"),
        rate_overall_hour=lambda v: type(v) is int and v > 0,
        rate_per_caller_hour=lambda v: type(v) is int and v > 0,
    )
    corrections = _read_section(
        raw, "corrections", Corrections, correction_labels=_strings, editor_note_labels=_strings,
    )
    wordpress = _read_section(
        raw, "wordpress", WordPress,
        post_types=lambda v: _strings(v) and bool(v) and all(
            s.isascii() and s.replace("-", "").replace("_", "").isalnum() for s in v
        ) and len(set(v)) == len(v),
        incremental_minutes=lambda v: type(v) is int and v >= 0,
        full_rebuild_hours=lambda v: type(v) is int and v >= 0,
        request_delay_seconds=_number,
        strip_classes=lambda v: _strings(v) and all(not any(c.isspace() for c in s) for s in v),
    )
    _url_field(wordpress, "wordpress", "api_base", allow_http=True)
    model = _read_section(raw, "model", Model, reasoning=lambda v: isinstance(v, str) and v == v.strip(), search_hints=_strings)
    copies = _read_section(raw, "copies", Copies, fingerprint=lambda v: isinstance(v, bool))
    server = _read_section(
        raw, "server", Server,
        port=lambda v: type(v) is int and 1 <= v <= 65535,
        log_format=lambda v: v in ("text", "json"),
    )
    server["data_dir"] = path.resolve().parent / Path(server["data_dir"]).expanduser()
    return Config(Outlet(**outlet), Access(**access), Corrections(**corrections),
                  WordPress(**wordpress), Model(**model), Copies(**copies), Server(**server))
