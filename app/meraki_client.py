"""A thin, read-only client for the Meraki Dashboard API v1.

Read-only by construction: the only verb this module can send is GET. A
Dashboard API key carries its admin's full rights — usually write access to
every network in the organization — so a tool that only ever reads should not
be one bug away from changing a firewall rule.

Handles what the Dashboard API asks of every client:

- **Rate limits.** Meraki allows about 10 requests a second per organization
  and answers 429 with a Retry-After past that. Requests are spaced to stay
  under the limit, and a 429 waits as long as it's told to before retrying.
- **Pagination.** List endpoints return a page at a time and point at the
  next one in a ``Link`` header; ``get_all`` follows it to the end.
- **Redirects.** api.meraki.com may redirect to an organization's shard.
  ``requests`` drops the Authorization header on a cross-host redirect, so
  redirects are followed here — and only to hosts in the API's own domain, so
  the key is never sent anywhere else.
"""

import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

from version import __version__

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.meraki.com/api/v1"

# The name Cisco's own SDK reads, so a host already set up for it needs
# nothing more. MERAKI_API_KEY is accepted as a shorthand.
API_KEY_VARS = ("MERAKI_DASHBOARD_API_KEY", "MERAKI_API_KEY")

# Meraki's documented ceiling is 10/s per organization; stay under it so a
# scan rarely sees a 429 at all.
DEFAULT_MAX_RPS = 8.0


class MerakiError(Exception):
    """A Dashboard API call that failed, with the HTTP status when there was one."""

    def __init__(self, message: str, status: Optional[int] = None, path: str = ""):
        super().__init__(message)
        self.status = status
        self.path = path

    @property
    def short(self) -> str:
        """One line, for a status bar or a skipped-network note."""
        text = str(self).splitlines()[0] if str(self) else type(self).__name__
        return f"{text} (HTTP {self.status})" if self.status else text


class NoApiKey(MerakiError):
    pass


def get_api_key() -> Optional[str]:
    for name in API_KEY_VARS:
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return None


def _domain(host: str) -> str:
    """The last two labels of a host: api.meraki.com -> meraki.com."""
    return ".".join((host or "").lower().split(".")[-2:])


class _Throttle:
    """Spaces request starts at least ``1/rate`` seconds apart, across threads."""

    def __init__(self, rate: float):
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self.lock = threading.Lock()
        self.next_slot = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next_slot)
            self.next_slot = start + self.interval
        if start > now:
            time.sleep(start - now)


class DashboardClient:
    """GET-only access to the Dashboard API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        max_rps: Optional[float] = None,
        timeout: float = 60.0,
        retries: int = 6,
        session: Optional[requests.Session] = None,
    ):
        self.api_key = api_key or get_api_key()
        if not self.api_key:
            raise NoApiKey(
                "No Meraki API key. Set MERAKI_DASHBOARD_API_KEY in the "
                "environment or in app/.env (Dashboard > My profile > API access)."
            )
        self.base_url = (base_url or os.getenv("MERAKI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.domain = _domain(urlparse(self.base_url).hostname or "")
        rate = max_rps if max_rps is not None else float(os.getenv("MERAKI_MAX_RPS") or DEFAULT_MAX_RPS)
        self.throttle = _Throttle(rate)
        self.timeout = timeout
        self.retries = retries
        self.session = session or requests.Session()
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            # Meraki asks integrations to name themselves; nothing about the
            # operator or their organization goes in here.
            "User-Agent": f"MerakiMapper/{__version__}",
        }

    # ------------------------------------------------------------ public ---

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """One GET, decoded from JSON."""
        response = self._request(self._url(path), params, path)
        return self._json(response, path)

    def get_all(
        self, path: str, params: Optional[Dict[str, Any]] = None, per_page: Optional[int] = None,
    ) -> List[Any]:
        """Every page of a list endpoint, concatenated."""
        query = dict(params or {})
        if per_page:
            query["perPage"] = per_page
        url: Optional[str] = self._url(path)
        items: List[Any] = []
        pages = 0
        while url:
            response = self._request(url, query, path)
            page = self._json(response, path)
            if isinstance(page, list):
                items.extend(page)
            elif isinstance(page, dict) and isinstance(page.get("items"), list):
                # A few newer endpoints wrap the list.
                items.extend(page["items"])
            else:
                return page
            pages += 1
            nxt = response.links.get("next", {}).get("url")
            # The next link already carries the query; sending ours again
            # would repeat startingAfter and loop on page one.
            url, query = (nxt, None) if nxt and self._allowed(nxt) else (None, None)
            if pages > 10000:  # a server bug, not a big org
                raise MerakiError("pagination did not end", path=path)
        return items

    # ----------------------------------------------------------- private ---

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        return parsed.scheme == "https" and _domain(parsed.hostname or "") == self.domain

    def _json(self, response: requests.Response, path: str) -> Any:
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise MerakiError("the API returned something that isn't JSON", response.status_code, path)

    def _request(self, url: str, params: Optional[Dict[str, Any]], path: str) -> requests.Response:
        redirects = 0
        attempt = 0
        while True:
            self.throttle.wait()
            try:
                response = self.session.get(
                    url, params=params, headers=self.headers,
                    timeout=self.timeout, allow_redirects=False,
                )
            except requests.RequestException as e:
                if attempt < self.retries:
                    attempt += 1
                    time.sleep(min(2 ** attempt, 30))
                    continue
                host = urlparse(url).hostname
                raise MerakiError(f"couldn't reach {host}: {e}", path=path)

            status = response.status_code
            if status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location", "")
                if not location or not self._allowed(location):
                    raise MerakiError(
                        f"refusing to follow a redirect off the Meraki API to {urlparse(location).hostname!r}",
                        status, path,
                    )
                redirects += 1
                if redirects > 5:
                    raise MerakiError("too many redirects", status, path)
                url = location
                continue

            if status == 429 or (500 <= status < 600):
                if attempt < self.retries:
                    attempt += 1
                    delay = _retry_after(response) if status == 429 else None
                    delay = delay if delay is not None else min(2 ** attempt, 30)
                    logger.info(f"{path}: HTTP {status}, retrying in {delay:.0f}s")
                    time.sleep(delay)
                    continue

            if status >= 400:
                raise MerakiError(_error_text(response), status, path)
            return response


def _retry_after(response: requests.Response) -> Optional[float]:
    try:
        return max(float(response.headers.get("Retry-After", "")), 0.5)
    except ValueError:
        return None


def _error_text(response: requests.Response) -> str:
    """Meraki's own words for an error: {"errors": ["..."]} when it gives them."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("errors"):
        return "; ".join(str(e) for e in body["errors"])
    if response.status_code == 401:
        return "the API key was rejected (invalid or revoked)"
    if response.status_code == 403:
        return "this API key isn't allowed to read that"
    if response.status_code == 404:
        return "not found, or not visible to this API key"
    return response.reason or f"HTTP {response.status_code}"
