from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from html import unescape
from html.parser import HTMLParser
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

TORONTO = ZoneInfo("America/Toronto")
MATCHES = ("Strong Match", "Potential Match", "Stretch Match")


def utcnow():
    return datetime.now(UTC)


def stamp(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def instant(value):
    return datetime.fromisoformat(value) if value else None


class TextParser(HTMLParser):
    blocks = {"p", "br", "li", "div", "ul", "ol", "section", "h1", "h2", "h3", "h4"}
    hidden = {"style", "script", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = None

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden and self.skip is None:
            self.skip = tag
        if not self.skip and tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self.skip:
            self.skip = None
        if not self.skip and tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def clean_text(value):
    if not isinstance(value, str):
        return ""
    parser = TextParser()
    if re.search(r"<\/?[a-zA-Z][^>]*>", value):
        parser.feed(value)
        parser.close()
        value = "".join(parser.parts)
    lines = (" ".join(line.split()) for line in unescape(value).splitlines())
    return "\n".join(line for line in lines if line)


def normalized(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", value))


def web_url(value):
    if not isinstance(value, str) or any(ord(char) < 32 for char in value):
        return ""
    try:
        parts = urlsplit(value.strip())
        if parts.scheme in {"https", "http"} and parts.hostname and parts.username is None and "\\" not in value:
            return value.strip()
    except ValueError:
        pass
    return ""


def url_key(value):
    value = web_url(value)
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname.removeprefix("www.")
        port = parts.port
    except ValueError:
        return ""
    if port and (parts.scheme, port) not in {("https", 443), ("http", 80)}:
        host = f"{host}:{port}"
    tracking = {"source", "src", "posteddate", "ref", "referrer", "fbclid", "gclid", "gh_src",
                "lever-source", "lever-origin", "ashby_source", "tracking", "mc_cid", "mc_eid"}
    query = sorted((key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True)
                   if not key.casefold().startswith("utm_") and key.casefold() not in tracking)
    path = parts.path.rstrip("/")
    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        host = "job-boards.greenhouse.io"
    if host in {"jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com"}:
        path = path.removesuffix("/apply")
    if not query and path.rsplit("/", 1)[-1].casefold() in {
        "", "jobs", "job", "careers", "career", "apply", "current-openings", "opportunities",
    }:
        return ""
    return urlunsplit(("", host, path, urlencode(query), ""))


@dataclass
class Posting:
    external_id: str
    title: str
    company: str
    location: str
    description: str
    posting_url: str
    apply_url: str = ""
    workplace: str = ""
    employment: str = ""
    original_at: str = ""
    original_precision: str = ""
    activity_at: str = ""
    activity_label: str = ""
    updated_at: str = ""
    closes_at: str = ""
    salary: str = ""
    requisition: str = ""
    direct: bool = True
    closed: bool = False
    alert_region: bool = False
    alert_provider: str = ""

    def data(self):
        return asdict(self)


@dataclass
class Match:
    category: str
    score: int
    explanation: str
    experience: str = ""
    skills: tuple = ()
    graduation: str = ""
    start: str = ""


def timestamp(value, *, end_of_day=False):
    """Normalize provider dates. Reject date-times whose timezone is unspecified."""
    if isinstance(value, str) and value:
        try:
            if len(value) == 10:
                local_date = date.fromisoformat(value)
                if end_of_day:
                    return stamp(datetime.combine(local_date, datetime.max.time(), TORONTO))
                return local_date.isoformat()
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return stamp(parsed)
        except ValueError:
            pass
    return ""


def observation_time(value, *, end_of_day=False):
    if not value:
        return None
    if len(value) == 10:
        clock = datetime.max.time() if end_of_day else datetime.min.time()
        return datetime.combine(date.fromisoformat(value), clock, TORONTO).astimezone(UTC)
    return instant(value)
