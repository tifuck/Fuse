from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
from urllib.parse import urljoin

import httpx

from ..client import TIMEOUT_DDG, PROVIDER_BODY_MAX
from ..ssrf import decode_ddg_url, host_of, public_http_url
from .base import NextMatch, ProviderResponse, SearchHit, empty_reason, strip_html

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
_SEARCH_HOSTS = {
    "html.duckduckgo.com",
    "lite.duckduckgo.com",
    "duckduckgo.com",
    "www.duckduckgo.com",
}
# Linear on hostile pages (see base.strip_html): one <a ...> tag at a time,
# attributes looked up inside it, closing tags found by NextMatch.
_A_TAG = re.compile(r"<a\b[^<>]*>", re.I)
_A_CLOSE = re.compile(r"</a>", re.I)
_RESULT_A = re.compile(r'class="[^"]*result__a[^"]*"', re.I)
_HREF = re.compile(r'href="([^"]+)"', re.I)
_LITE_REL = re.compile(r"rel=[\"']nofollow[\"']", re.I)
_LITE_HREF = re.compile(r"href=[\"']([^\"']+)[\"']", re.I)
_DDG_SNIP = re.compile(r'class="[^"]*result__snippet[^"]*"', re.I)
_DDG_SNIP_END = re.compile(r"</(?:a|span|td|div)", re.I)
_LITE_SNIP = re.compile(r"class=['\"]result-snippet['\"]", re.I)
_LITE_SNIP_END = re.compile(r"</td>", re.I)
_GT = re.compile(">")

_strip = strip_html


def _search_host_ok(url: str) -> bool:
    host = host_of(url)
    return host in _SEARCH_HOSTS or host.endswith(".duckduckgo.com")


def _snippets(raw: str, opener: re.Pattern, closer: re.Pattern) -> list[tuple[int, str]]:
    """(start, text) per opener ... >text closer, in order and never nested."""
    gt, close = NextMatch(raw, _GT), NextMatch(raw, closer)
    found: list[tuple[int, str]] = []
    end = 0
    for match in opener.finditer(raw):
        if match.start() < end:
            continue
        tag_end = gt(match.end())
        stop = close(tag_end.end()) if tag_end else None
        if not stop:
            break
        found.append((match.start(), _strip(raw[tag_end.end():stop.start()])))
        end = stop.end()
    return found


def _links(raw: str, href_of) -> list[tuple[int, str, str]]:
    """(start, href, title html) per <a> tag href_of accepts, never one
    inside the previous link's text."""
    close = NextMatch(raw, _A_CLOSE)
    found: list[tuple[int, str, str]] = []
    end = 0
    for tag in _A_TAG.finditer(raw):
        if tag.start() < end:
            continue
        href = href_of(tag.group(0))
        if not href:
            continue
        stop = close(tag.end())
        if not stop:
            break
        found.append((tag.start(), href, raw[tag.end():stop.start()]))
        end = stop.end()
    return found


def _result_href(tag: str) -> str:
    href = _HREF.search(tag) if _RESULT_A.search(tag) else None
    return href.group(1) if href else ""


def _lite_href(tag: str) -> str:
    href = _LITE_HREF.search(tag) if _LITE_REL.search(tag) else None
    return href.group(1) if href else ""


def _with_next_start(found: list[tuple[int, str, str]], raw: str):
    for n, link in enumerate(found):
        yield link, found[n + 1][0] if n + 1 < len(found) else len(raw)


def parse_ddg_html(raw: str) -> list[SearchHit]:
    raw = raw or ""
    if "anomaly" in raw.lower() and "unfortunate" in raw.lower():
        return []
    snips = _snippets(raw, _DDG_SNIP, _DDG_SNIP_END)
    if not snips:
        snips = _snippets(raw, _LITE_SNIP, _LITE_SNIP_END)
    results: list[SearchHit] = []
    seen: set[str] = set()

    def _snippet_after(pos: int, end: int) -> str:
        # Only before the next result's link: a result without a snippet
        # must not take its neighbour's.
        for start, text in snips:
            if pos <= start < end:
                return text
        return ""

    for (start, href, title), end in _with_next_start(_links(raw, _result_href), raw):
        title = _strip(title)
        url = decode_ddg_url(href)
        if not url or url in seen or not title:
            continue
        seen.add(url)
        snippet = _snippet_after(start, end)
        results.append(SearchHit(title=title[:200], url=url, snippet=snippet[:280], provider="ddg", rank=len(results)))
        if len(results) >= 8:
            break
    if not results:
        for (start, href, title), end in _with_next_start(_links(raw, _lite_href), raw):
            title = _strip(title)
            url = decode_ddg_url(href) or public_http_url(html_lib.unescape(href))
            if not url or url in seen or not title:
                continue
            seen.add(url)
            snippet = _snippet_after(start, end)
            results.append(
                SearchHit(title=title[:200], url=url, snippet=snippet[:280], provider="ddg", rank=len(results))
            )
            if len(results) >= 8:
                break
    return results


async def _request(client: httpx.AsyncClient, method: str, url: str, timeout: httpx.Timeout, **kwargs) -> httpx.Response:
    current = url
    for _ in range(4):
        if not _search_host_ok(current):
            raise ValueError("blocked")
        resp = await client.request(method, current, follow_redirects=False, timeout=timeout, **kwargs)
        if resp.status_code in (301, 302, 303, 307, 308) or (
            resp.status_code == 202 and resp.headers.get("location")
        ):
            loc = resp.headers.get("location") or ""
            current = urljoin(current, loc)
            kwargs.pop("data", None)
            method = "GET"
            continue
        text = getattr(resp, "text", None)
        if isinstance(text, str):
            raw = text.encode("utf-8", "replace")[:PROVIDER_BODY_MAX]
        else:
            raw = bytes(getattr(resp, "content", b"") or b"")[:PROVIDER_BODY_MAX]
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=raw,
            request=getattr(resp, "request", None),
        )
    raise ValueError("redirect")


class DdgProvider:
    name = "ddg"
    timeout = TIMEOUT_DDG

    async def search(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        recency_days: int | None,
        timeout: httpx.Timeout,
    ) -> ProviderResponse:
        last_timeout = timeout
        df = ""
        if recency_days is not None and recency_days <= 1:
            df = "d"
        elif recency_days is not None and recency_days <= 7:
            df = "w"
        elif recency_days is not None and recency_days <= 31:
            df = "m"
        elif recency_days is not None:
            df = "y"
        form = {"q": query, "kl": "us-en", "b": ""}
        if df:
            form["df"] = df
        # DuckDuckGo answers a form post that asks for a compressed body, or
        # lacks the Referer/Origin its own form sends, with its 202 "anomaly"
        # page (2026-12-05, from server and home IPs alike).
        headers = {
            "User-Agent": _UA,
            "Accept": "text/html",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        attempts = [
            (url, {"data": form, "headers": {**headers, "Referer": origin + "/", "Origin": origin}})
            for url, origin in (
                ("https://html.duckduckgo.com/html/", "https://html.duckduckgo.com"),
                ("https://lite.duckduckgo.com/lite/", "https://lite.duckduckgo.com"),
            )
        ]
        last_status = 0
        last_error = "http"
        for url, kw in attempts:
            try:
                resp = await _request(client, "POST", url, timeout, **kw)
            except httpx.TimeoutException:
                last_status, last_error = 0, "timeout"
                logger.error("fuse.search provider=ddg error=timeout url=%s", url)
                continue
            except Exception as exc:
                last_status, last_error = 0, "http"
                logger.error("fuse.search provider=ddg error=%s url=%s", type(exc).__name__, url)
                continue
            last_status = resp.status_code
            if resp.status_code == 429:
                last_error = "rate"
                logger.warning("fuse.search provider=ddg status=429 url=%s", url)
                break
            if resp.status_code == 403:
                last_error = "blocked"
                logger.warning("fuse.search provider=ddg status=403 url=%s", url)
                continue
            if resp.status_code not in (200, 202):
                last_error = f"http_{resp.status_code}"
                logger.error("fuse.search provider=ddg status=%s url=%s", resp.status_code, url)
                continue
            found = await asyncio.to_thread(parse_ddg_html, resp.text)
            if found:
                return ProviderResponse(hits=found, status=200, error=None, last_timeout=last_timeout)
            last_error = empty_reason(resp.text, "result__a") if resp.status_code == 200 else "blocked"
            if last_error == "empty" and "anomaly" in (resp.text or "").lower():
                last_error = "blocked"
            if last_error == "empty":
                break
            # One endpoint's challenge is not the other's: try the next before giving up.
            logger.warning(
                "fuse.search provider=ddg status=%s url=%s error=%s body_len=%s",
                resp.status_code, url, last_error, len(resp.text or ""),
            )
        return ProviderResponse(hits=[], status=last_status, error=last_error, last_timeout=last_timeout)
