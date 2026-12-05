from __future__ import annotations

import asyncio
import logging
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from selectolax.lexbor import LexborHTMLParser

from ..client import read_limited
from ..extract import html_too_complex
from ..ssrf import host_of, public_http_url
from .base import ProviderResponse, SearchHit, empty_reason, safe_get, strip_html

logger = logging.getLogger(__name__)

TIMEOUT_GOOGLE = httpx.Timeout(3.5, connect=1.5)
MAX_HITS = 8
# Google serves its plain basic-HTML page (no JavaScript wall) to this old
# feature phone; the adtest parameters keep that page and must stay in order.
_UA = "SAMSUNG-GT-S5230"
_EXTRA = (("adtest", "on"), ("adtest-useragent", _UA), ("adtest", "preview"))
_RECENCY = ((1, "d"), (7, "w"), (31, "m"))
_WALL_MARKERS = ("enablejs", "/sorry/", "consent.google")


def _google_host_ok(url: str) -> bool:
    host = host_of(url)
    return host == "google.com" or host.endswith(".google.com")


def _target(href: str) -> str:
    """The result's own URL: Google links it through /url?q=<target>."""
    parts = urlsplit(href or "")
    if parts.path == "/url" and (not parts.netloc or _google_host_ok(href)):
        href = (parse_qs(parts.query).get("q") or [""])[0]
    url = public_http_url(href)
    if url and _google_host_ok(url) and urlsplit(url).path.startswith(("/search", "/url")):
        return ""
    return url


def _snippet(card) -> str:
    # The description is the first text span of a FrIlee line; YVIcad spans
    # are its date and separator.
    for span in card.css("span.FrIlee > span.fYyStc"):
        if "YVIcad" not in (span.attributes.get("class") or "").split():
            return strip_html(span.text(deep=True))
    return ""


def parse_google_html(raw: str) -> list[SearchHit]:
    raw = raw or ""
    if html_too_complex(raw):
        return []
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for card in LexborHTMLParser(raw).css("div.zMzFAb"):
        link = card.css_first("a.fuLhoc")
        if link is None:
            continue
        url = _target(link.attributes.get("href") or "")
        title_node = card.css_first("span.CVA68e")
        title = strip_html(title_node.text(deep=True)) if title_node is not None else ""
        if not url or not title or url in seen:
            continue
        seen.add(url)
        hits.append(SearchHit(
            title=title[:200], url=url, snippet=_snippet(card)[:280], provider="google", rank=len(hits)))
        if len(hits) >= MAX_HITS:
            break
    return hits


def _no_hits_reason(body: str) -> str:
    text = (body or "").lower()
    if any(marker in text for marker in _WALL_MARKERS):
        return "blocked"
    return empty_reason(body, "zMzFAb")


class GoogleProvider:
    name = "google"
    timeout = TIMEOUT_GOOGLE

    async def search(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        recency_days: int | None,
        timeout: httpx.Timeout,
    ) -> ProviderResponse:
        params = [("q", query), ("hl", "en"), ("ie", "utf8"), ("oe", "utf8")]
        if recency_days is not None:
            span = next((code for days, code in _RECENCY if recency_days <= days), "y")
            params.append(("tbs", f"qdr:{span}"))
        # httpx groups repeated keys of a params list, so the order Google
        # wants is kept by encoding the query string here.
        url = "https://www.google.com/search?" + urlencode([*params, *_EXTRA])
        try:
            resp = await safe_get(
                client,
                url,
                host_ok=_google_host_ok,
                headers={"User-Agent": _UA, "Accept": "text/html"},
                timeout=timeout,
            )
            status = resp.status_code
            if "/sorry/" in resp.request.url.path or status == 403:
                logger.warning("fuse.search provider=google status=%s error=blocked", status)
                return ProviderResponse(hits=[], status=status, error="blocked", last_timeout=timeout)
            if status == 429:
                logger.warning("fuse.search provider=google status=429 error=rate")
                return ProviderResponse(hits=[], status=status, error="rate", last_timeout=timeout)
            if status != 200:
                logger.error("fuse.search provider=google status=%s", status)
                return ProviderResponse(hits=[], status=status, error="http", last_timeout=timeout)
            body = await read_limited(resp)
        except httpx.TimeoutException:
            logger.error("fuse.search provider=google error=timeout")
            return ProviderResponse(hits=[], status=0, error="timeout", last_timeout=timeout)
        except (httpx.HTTPError, ValueError) as exc:
            logger.error("fuse.search provider=google error=%s", type(exc).__name__)
            return ProviderResponse(hits=[], status=0, error="http", last_timeout=timeout)
        hits = await asyncio.to_thread(parse_google_html, body)
        error = None if hits else _no_hits_reason(body)
        if error:
            logger.warning("fuse.search provider=google status=200 error=%s body_len=%s", error, len(body or ""))
        return ProviderResponse(hits=hits, status=200, error=error, last_timeout=timeout)
