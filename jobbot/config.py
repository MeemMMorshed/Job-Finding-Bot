from dataclasses import dataclass
from datetime import date, time
from email.headerregistry import Address
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .models import web_url

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "preferences.json"
KINDS = {"greenhouse", "lever", "ashby", "smartrecruiters", "bamboohr", "rss", "jobbank", "jobicy", "hackernews", "newgradgithub", "openjobsdata", "emailalerts", "jobspy", "linkedin", "wellfound", "ycfull"}
WEIGHTS = {"technical", "experience", "graduate", "start", "location", "recency", "posting_evidence"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Source:
    kind: str
    board: str
    company: str = ""
    url: str = ""
    complete: bool = True
    feeds_direct_links: bool = False
    feed_dates_are_original: bool = False
    minimum_poll_minutes: int = 0
    queries: tuple = ()

    @property
    def name(self):
        return f"{self.kind}:{self.board}"


@dataclass(frozen=True)
class Preferences:
    graduation_date: date
    timezone: ZoneInfo
    email_times: tuple
    discovery_minutes: int
    digest_featured_limit: int | None
    retry_discovery_minutes: int
    startup_lookback_hours: int
    lookback_days: int
    availability_hours: int
    catchup_hours: int
    workers: int
    entry_years: int
    stretch_years: int
    description_threshold: int
    duplicate_similarity: float
    include_contracts: bool
    include_unknown_dates_on_first_scan: bool
    role_categories: tuple
    search_keywords: tuple
    locations: tuple
    ranking_weights: dict
    sources: tuple


@dataclass(frozen=True)
class EmailConfig:
    provider: str
    sender: str
    recipient: str
    resend_key: str = ""
    smtp_host: str = ""
    smtp_port: int = 0
    smtp_security: str = ""
    smtp_user: str = ""
    smtp_password: str = ""


def load_env():
    path = Path(os.environ.get("JOBBOT_ENV_FILE", ".env"))
    if not path.is_file():
        return
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key.strip()):
            raise ConfigError(f"Invalid environment assignment on line {number}")
        value = value.strip()
        if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0]:
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def alert_imap_settings():
    """Use an explicit alert inbox, or the configured Gmail sender mailbox."""
    gmail_sender = os.environ.get("SMTP_HOST", "smtp.gmail.com").casefold() == "smtp.gmail.com"
    host = os.environ.get("ALERT_IMAP_HOST", "") or ("imap.gmail.com" if gmail_sender else "")
    if host.casefold() == "imap.gmail.com" and gmail_sender:
        user = os.environ.get("ALERT_IMAP_USER") or os.environ.get("SMTP_USER", "")
        password = os.environ.get("ALERT_IMAP_PASSWORD") or os.environ.get("SMTP_PASSWORD", "")
    else:
        user = os.environ.get("ALERT_IMAP_USER", "")
        password = os.environ.get("ALERT_IMAP_PASSWORD", "")
    return host.strip(), user.strip(), password.strip()


def load_preferences(path=None):
    path = Path(path or os.environ.get("JOBBOT_CONFIG", DEFAULT_CONFIG))
    try:
        defaults = json.loads(DEFAULT_CONFIG.read_text())
        custom = json.loads(path.read_text()) if path != DEFAULT_CONFIG else {}
        if not isinstance(custom, dict) or custom.keys() - defaults.keys():
            raise ValueError("Unknown or invalid preference keys")
        data = defaults | custom
        default_weights = defaults["ranking_weights"]
        weights = default_weights | data["ranking_weights"]
        if set(weights) != WEIGHTS or any(type(value) is not int or value < 0 for value in weights.values()):
            raise ValueError("ranking_weights must use nonnegative integers and known factors")
        data["ranking_weights"] = weights
        data["graduation_date"] = date.fromisoformat(data["graduation_date"])
        data["timezone"] = ZoneInfo(data["timezone"])
        if not isinstance(data["email_times"], list) or not all(
            re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", value) for value in data["email_times"]
        ):
            raise ValueError("email_times must contain HH:MM local times")
        data["email_times"] = tuple(sorted({time.fromisoformat(value) for value in data["email_times"]}))
        if not data["email_times"]:
            raise ValueError("Configure at least one email time")
        for key, low, high in (
            ("discovery_minutes", 1, 1440), ("retry_discovery_minutes", 1, 1440),
            ("startup_lookback_hours", 1, 168), ("lookback_days", 1, 90),
            ("availability_hours", 1, 720), ("catchup_hours", 0, 48), ("workers", 1, 16),
            ("entry_years", 0, 10), ("stretch_years", 0, 15), ("description_threshold", 1, 30),
        ):
            if type(data[key]) is not int or not low <= data[key] <= high:
                raise ValueError(f"{key} must be an integer between {low} and {high}")
        if data["stretch_years"] < data["entry_years"]:
            raise ValueError("stretch_years must be at least entry_years")
        if not 0.5 <= data["duplicate_similarity"] <= 1:
            raise ValueError("duplicate_similarity must be between 0.5 and 1")
        featured = data["digest_featured_limit"]
        if featured is not None and (type(featured) is not int or featured < 0):
            raise ValueError("digest_featured_limit must be a nonnegative integer or null")
        for key in ("include_contracts", "include_unknown_dates_on_first_scan"):
            if type(data[key]) is not bool:
                raise ValueError(f"{key} must be a boolean")
        for key in ("role_categories", "search_keywords", "locations"):
            values = data[key]
            if not isinstance(values, list) or not values or not all(
                isinstance(value, str) and value.strip() for value in values
            ):
                raise ValueError(f"{key} must be a nonempty list of strings")
            data[key] = tuple(dict.fromkeys(value.strip() for value in values))
        alert_enabled = os.environ.get("ALERT_IMAP_ENABLED", "").strip().casefold()
        if alert_enabled not in {"", "0", "false", "no", "1", "true", "yes"}:
            raise ValueError("ALERT_IMAP_ENABLED must be true or false")
        sources = []
        for row in data["sources"]:
            if isinstance(row, dict) and row.get("kind") == "emailalerts" and alert_enabled in {"1", "true", "yes"}:
                row = row | {"enabled": True}
            if not isinstance(row, dict) or type(row.get("enabled", True)) is not bool:
                raise ValueError("Each source must be an object with a boolean enabled flag")
            if not row.get("enabled", True):
                continue
            row = {key: value for key, value in row.items() if key != "enabled"}
            if "queries" in row:
                if not isinstance(row["queries"], list):
                    raise ValueError("Source queries must be a list")
                row["queries"] = tuple(row["queries"])
            source = Source(**({"complete": row["kind"] not in {"rss", "jobbank", "jobicy", "hackernews", "newgradgithub", "openjobsdata", "emailalerts", "jobspy", "linkedin", "wellfound", "ycfull"}} | row))
            if source.kind not in KINDS or not re.fullmatch(r"[A-Za-z0-9_.-]+", source.board):
                raise ValueError("Invalid source kind or board identifier")
            if type(source.minimum_poll_minutes) is not int or not 0 <= source.minimum_poll_minutes <= 1440:
                raise ValueError(f"Invalid minimum_poll_minutes for {source.name}")
            if source.kind == "bamboohr" and not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", source.board):
                raise ValueError(f"{source.name} requires a BambooHR account subdomain")
            if any(type(value) is not bool for value in
                   (source.complete, source.feeds_direct_links, source.feed_dates_are_original)):
                raise ValueError(f"Invalid feed flags for {source.name}")
            if source.kind == "rss" and (not web_url(source.url) or not source.url.startswith("https://")):
                raise ValueError(f"{source.name} requires an HTTPS feed URL")
            if source.kind == "jobicy" and (source.board != "canada" or source.complete):
                raise ValueError("Jobicy requires the partial Canada remote feed")
            if source.kind == "jobbank" and (source.complete or not re.fullmatch(r"[a-z]+(?:-[a-z]+){0,3}", source.board)):
                raise ValueError("Job Bank requires a partial source with a hyphenated search term")
            if source.kind == "hackernews" and (source.board != "yc-jobs" or source.complete):
                raise ValueError("Hacker News requires the partial YC jobs feed")
            if source.kind == "newgradgithub" and (source.board != "canada" or source.complete):
                raise ValueError("New-grad GitHub requires the partial Canada feed")
            if source.kind == "openjobsdata" and (source.board != "new-jobs" or source.complete):
                raise ValueError("Open Jobs Data requires the partial new-jobs feed")
            if source.kind == "emailalerts" and (source.board != "job-alerts" or source.complete):
                raise ValueError("Email alerts require the partial job-alerts inbox source")
            if source.kind == "jobspy" and (source.board.split("-", 1)[0] not in {"indeed", "glassdoor", "google"} or source.complete):
                raise ValueError("JobSpy needs an individual partial marketplace source")
            if source.kind == "linkedin" and (source.complete or not re.fullmatch(r"(?:remote-)?[a-z]+(?:-[a-z]+){0,3}", source.board)):
                raise ValueError("LinkedIn requires a partial source with a hyphenated search term")
            if source.kind == "wellfound" and (source.board != "ontario" or source.complete):
                raise ValueError("Wellfound needs the partial Ontario listing source")
            if source.kind == "ycfull" and (source.board != "full" or source.complete):
                raise ValueError("YC needs the partial full-board source")
            if source.queries and (source.kind != "jobspy" or len(source.queries) > 12 or any(
                not isinstance(query, str) or not query.strip() or len(query) > 100 for query in source.queries
            )):
                raise ValueError(f"Invalid search queries for {source.name}")
            if source.kind == "jobspy" and not source.queries:
                raise ValueError(f"{source.name} needs at least one search query")
            if source.kind not in {"rss", "jobbank", "jobicy", "hackernews", "newgradgithub", "openjobsdata", "emailalerts", "jobspy", "linkedin", "wellfound", "ycfull"} and (not isinstance(source.company, str) or not source.company.strip()):
                raise ValueError(f"{source.name} requires a company name")
            sources.append(source)
        if not sources or len({source.name.casefold() for source in sources}) != len(sources):
            raise ValueError("Configure at least one source with unique kind and board identifiers")
        data["sources"] = tuple(sources)
        if any(source.kind == "emailalerts" for source in sources):
            if not all(alert_imap_settings()):
                raise ValueError("Alert inbox needs ALERT_IMAP_HOST, ALERT_IMAP_USER and ALERT_IMAP_PASSWORD, or Gmail SMTP credentials")
            port = int(os.environ.get("ALERT_IMAP_PORT", "993"))
            if not 1 <= port <= 65535:
                raise ValueError("ALERT_IMAP_PORT must be between 1 and 65535")
        return Preferences(**data)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise ConfigError(f"Invalid preferences in {path}: {exc}") from exc


def load_email():
    def required(key):
        if not (value := os.environ.get(key, "").strip()):
            raise ConfigError(f"{key} is required")
        return value

    def address(key):
        value = required(key)
        try:
            parsed = Address(addr_spec=value)
            if not parsed.username or "." not in parsed.domain or not value.isascii():
                raise ValueError
        except ValueError as exc:
            raise ConfigError(f"{key} must be a single ASCII email address") from exc
        return value

    provider = os.environ.get("JOBBOT_EMAIL_PROVIDER", "resend").casefold()
    sender = address("JOBBOT_EMAIL_FROM")
    recipient = address("JOBBOT_EMAIL_TO")
    if provider == "resend":
        return EmailConfig(provider, sender, recipient, resend_key=required("RESEND_API_KEY"))
    if provider == "smtp":
        security = os.environ.get("SMTP_SECURITY", "ssl").casefold()
        if security not in {"ssl", "starttls"}:
            raise ConfigError("SMTP_SECURITY must be ssl or starttls")
        try:
            port = int(os.environ.get("SMTP_PORT", "465" if security == "ssl" else "587"))
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError as exc:
            raise ConfigError("SMTP_PORT must be a valid TCP port") from exc
        host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
        if not host or any(char.isspace() for char in host):
            raise ConfigError("SMTP_HOST must be a hostname")
        return EmailConfig(provider, sender, recipient, smtp_host=host, smtp_port=port,
                           smtp_security=security, smtp_user=required("SMTP_USER"),
                           smtp_password=required("SMTP_PASSWORD"))
    raise ConfigError("JOBBOT_EMAIL_PROVIDER must be resend or smtp")
