"""Read user-requested first-party job alert emails without accessing job sites."""

from datetime import timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import imaplib
import os
import re
import ssl
from urllib.parse import parse_qs, unquote, urlsplit

from .http import RequestError
from .models import Posting, clean_text, stamp, url_key, utcnow, web_url

URLS = re.compile(r"https?://[^\s<>\"']+", re.I)
ONTARIO_QUERY = re.compile(r"\b(?:Ontario|Toronto|Mississauga|Brampton|Markham|Vaughan|"
                           r"Richmond Hill|Waterloo|Kitchener|Cambridge|Ottawa|Hamilton|"
                           r"Burlington|Oakville|London|Remote Canada|Canada remote)\b", re.I)
LOCATION = re.compile(r"\b(?:Remote(?:,| in| from)?\s+Canada|Ontario|Toronto|Mississauga|"
                      r"Brampton|Markham|Vaughan|Richmond Hill|Waterloo|Kitchener|"
                      r"Cambridge|Ottawa|Hamilton|Burlington|Oakville|London)\b", re.I)
GENERIC = re.compile(r"^(?:apply(?: now)?|view(?: job| details)?|see(?: job| all jobs)?|"
                     r"learn more|click here|job alert|open job)$", re.I)


class AlertLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.links = []
        self.active = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href", "")
            self.active = (href, len(self.parts))
        if tag in {"br", "p", "div", "tr", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "a" and self.active:
            href, start = self.active
            label = clean_text("".join(self.parts[start:]))
            self.links.append((href, label, start, len(self.parts)))
            self.active = None
        if tag in {"p", "div", "tr", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def job_link(value):
    """Return a provider and canonical public listing URL, if this is a job link."""
    url = web_url(value)
    for _ in range(3):
        if not url:
            return None
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        nested = next((unquote(query[key][0]) for key in ("url", "target", "redirect", "u", "q")
                       if key in query and web_url(unquote(query[key][0]))), "")
        if not nested:
            break
        url = nested
    parts = urlsplit(url)
    host = (parts.hostname or "").casefold()
    path = parts.path.casefold()
    query = parse_qs(parts.query)
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        match = re.search(r"/jobs/view/(\d+)", path)
        identifier = match[1] if match else next(iter(query.get("currentJobId", [])), "")
        if identifier.isdigit():
            return "LinkedIn", f"https://www.linkedin.com/jobs/view/{identifier}/"
    if host == "indeed.com" or host.endswith(".indeed.com"):
        identifier = next(iter(query.get("jk", [])), "")
        if re.fullmatch(r"[a-zA-Z0-9]+", identifier):
            return "Indeed", f"https://ca.indeed.com/viewjob?jk={identifier}"
    if host in {"glassdoor.com", "glassdoor.ca"} or host.endswith((".glassdoor.com", ".glassdoor.ca")):
        if "/job-listing/" in path or ("/partner/joblisting" in path and query.get("jobListingId")):
            return "Glassdoor", url
    if host == "google.com" or host.endswith(".google.com"):
        if path == "/search" and query.get("htidocid"):
            return "Google Jobs", url
    if host == "wellfound.com" or host.endswith(".wellfound.com"):
        if re.search(r"/(?:jobs|l)/\d+", path):
            return "Wellfound", url
    if host == "jobbank.gc.ca" or host.endswith(".jobbank.gc.ca"):
        if re.search(r"/jobsearch/jobposting/\d+", path):
            return "Job Bank", url
    if host == "workatastartup.com" or host.endswith(".workatastartup.com"):
        if re.search(r"/jobs/\d+", path):
            return "YC Work at a Startup", url
    if host == "ycombinator.com" or host.endswith(".ycombinator.com"):
        if re.search(r"/companies/[^/]+/jobs/", path):
            return "YC Work at a Startup", url
    return None


def parse_alert(raw):
    """Extract only recognizable job links; never infer an employer posting date."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    subject = clean_text(str(message.get("Subject", "")))
    if not re.search(r"\b(?:job|career|opportunit|hiring|role)\w*\b", subject, re.I):
        return []
    try:
        received = parsedate_to_datetime(str(message.get("Date", "")))
        received_at = stamp(received) if received.tzinfo else ""
    except (TypeError, ValueError, OverflowError):
        received_at = ""
    html = ""
    plain = ""
    for part in message.walk():
        try:
            if part.get_content_type() == "text/html":
                html += "\n" + part.get_content()
            elif part.get_content_type() == "text/plain":
                plain += "\n" + part.get_content()
        except (TypeError, ValueError, UnicodeError):
            continue
    parser = AlertLinks()
    parser.feed(html)
    links = []
    for href, label, start, end in parser.links:
        before = start
        while before > 0 and parser.parts[before - 1] != "\n":
            before -= 1
        after = end
        while after < len(parser.parts) and parser.parts[after] != "\n":
            after += 1
        context = clean_text("".join(parser.parts[before:after]))[:500]
        links.append((href, label, context))
    if not links:
        for line in plain.splitlines():
            for match in URLS.finditer(line):
                links.append((match.group().rstrip(".,);"), line[:match.start()].strip(" -:|"), line))
    results = []
    seen = set()
    targeted = bool(ONTARIO_QUERY.search(subject))
    for href, label, context in links:
        recognized = job_link(href)
        if not recognized:
            continue
        provider, url = recognized
        title = clean_text(label)
        if not title or GENERIC.fullmatch(title) or len(title) > 180:
            continue
        company = "Not specified"
        named = re.fullmatch(r"(.+?)\s+at\s+(.+)", title, re.I)
        if named:
            title, company = named[1].strip(), named[2].strip()
        location_match = LOCATION.search(context)
        location = location_match.group() if location_match else ""
        identity = url_key(url)
        if not identity or identity in seen:
            continue
        seen.add(identity)
        results.append(Posting(
            external_id=identity, title=title, company=company, location=location,
            description="", posting_url=url, workplace="Remote" if location.startswith("Remote") else "",
            activity_at=received_at, activity_label="Job alert email date" if received_at else "", direct=False,
            alert_region=targeted and not location, alert_provider=provider,
        ))
    return results


def emailalerts(source, _http):
    host = os.environ["ALERT_IMAP_HOST"]
    user = os.environ["ALERT_IMAP_USER"]
    password = os.environ["ALERT_IMAP_PASSWORD"]
    port = int(os.environ.get("ALERT_IMAP_PORT", "993"))
    folder = os.environ.get("ALERT_IMAP_FOLDER", "INBOX")
    since = (utcnow() - timedelta(days=7)).strftime("%d-%b-%Y")
    try:
        client = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=20)
        try:
            client.login(user, password)
            status, _ = client.select(folder, readonly=True)
            if status != "OK":
                raise RequestError("Job alert mailbox could not be opened")
            status, data = client.uid("search", None, "SINCE", since)
            if status != "OK" or not data:
                raise RequestError("Job alert mailbox search failed")
            jobs = {}
            for uid in data[0].split():
                status, parts = client.uid("fetch", uid, "(RFC822)")
                if status != "OK":
                    raise RequestError("Job alert mailbox fetch failed")
                raw = next((part[1] for part in parts if isinstance(part, tuple) and
                            len(part) > 1 and isinstance(part[1], bytes)), b"")
                if not raw:
                    raise RequestError("Job alert mailbox returned an empty message")
                if len(raw) > 2 * 1024 * 1024:
                    continue
                for job in parse_alert(raw):
                    jobs[job.external_id] = job
            return list(jobs.values())
        finally:
            try:
                client.logout()
            except Exception:
                pass
    except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
        raise RequestError(f"Job alert mailbox error ({type(exc).__name__})") from exc
