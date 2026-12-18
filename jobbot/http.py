from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import socket
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser


class RequestError(RuntimeError):
    def __init__(self, message, *, status=None, retry_after=0, ambiguous=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.ambiguous = ambiguous


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_seconds(value):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            return max(0, int((when - datetime.now(UTC)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return 0


class Http:
    user_agent = "OntarioTechJobs/1.0"
    max_bytes = 32 * 1024 * 1024

    def __init__(self, timeout=15, spacing=.35):
        self.timeout = timeout
        self.spacing = spacing
        self.lock = threading.Lock()
        self.robots_lock = threading.Lock()
        self.hosts = {}
        self.host_spacings = {}
        self.robots_cache = {}
        self.opener = build_opener(NoRedirect)

    def _turn(self, host):
        while True:
            with self.lock:
                now = time.monotonic()
                delay = self.hosts.get(host, 0) - now
                if delay <= 0:
                    self.hosts[host] = now + max(self.spacing, self.host_spacings.get(host, 0))
                    return
            if delay > 15:
                raise RequestError("Host requested a cooldown", status=429, retry_after=int(delay) + 1)
            time.sleep(delay)

    def request(self, url, *, method="GET", body=None, headers=None, attempts=3):
        host = urlsplit(url).hostname
        for attempt in range(attempts):
            self._turn(host)
            request = Request(url, data=body, method=method, headers={
                "User-Agent": self.user_agent, **(headers or {}),
            })
            try:
                start = time.monotonic()
                with self.opener.open(request, timeout=self.timeout) as response:
                    data = bytearray()
                    while chunk := response.read1(64 * 1024):
                        data.extend(chunk)
                        if time.monotonic() - start > self.timeout * 2:
                            raise TimeoutError
                        if len(data) > self.max_bytes:
                            raise RequestError("HTTP response exceeds size limit", ambiguous=method == "POST")
                return bytes(data)
            except HTTPError as exc:
                status = exc.code
                retry_after = retry_seconds(exc.headers.get("Retry-After"))
                if status == 429 and (host == "linkedin.com" or host.endswith(".linkedin.com")):
                    retry_after = max(retry_after, 3600)
                exc.close()
                if retry_after:
                    with self.lock:
                        self.hosts[host] = max(self.hosts.get(host, 0), time.monotonic() + retry_after)
                failure = RequestError(f"HTTP {status} from {host}", status=status, retry_after=retry_after,
                                       ambiguous=method == "POST" and (status >= 500 or status in {408, 409}))
            except (URLError, TimeoutError, socket.timeout, OSError, HTTPException) as exc:
                reason = getattr(exc, "reason", exc)
                failure = RequestError(f"Network error from {host} ({type(reason).__name__})",
                                       ambiguous=method == "POST")
            if (attempt + 1 >= attempts or failure.retry_after > 5 or
                    failure.status not in {None, 408, 425, 429, 500, 502, 503, 504}):
                raise failure
            time.sleep(max(2 ** attempt, failure.retry_after))
        raise AssertionError("HTTP request attempts must be positive")

    def json(self, url, **kwargs):
        raw = self.request(url, **kwargs)
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise RequestError("Invalid JSON response", ambiguous=kwargs.get("method") == "POST") from exc

    def check_robots(self, url):
        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        with self.robots_lock:
            if root not in self.robots_cache:
                robots = RobotFileParser()
                try:
                    raw = self.request(root + "/robots.txt")
                except RequestError as exc:
                    if exc.status != 404:
                        raise
                    raw = b""
                robots.parse(raw.decode("utf-8", errors="replace").splitlines())
                self.robots_cache[root] = robots
            robots = self.robots_cache[root]
        if not robots.can_fetch(self.user_agent, url):
            raise RequestError("Feed path is disallowed by robots.txt")
        delay = robots.crawl_delay(self.user_agent) or robots.crawl_delay("*") or 0
        rate = robots.request_rate(self.user_agent) or robots.request_rate("*")
        if rate and rate.requests:
            delay = max(delay, rate.seconds / rate.requests)
        if delay > self.spacing:
            with self.lock:
                host = parts.hostname
                self.host_spacings[host] = max(self.host_spacings.get(host, 0), delay)
                self.hosts[host] = max(self.hosts.get(host, 0), time.monotonic() + delay)
