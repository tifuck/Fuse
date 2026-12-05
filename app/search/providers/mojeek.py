from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx
from selectolax.lexbor import LexborHTMLParser

from .. import egress
from ..client import read_limited
from ..extract import html_too_complex
from ..ssrf import host_of, public_http_url
from .base import ProviderResponse, SearchHit, empty_reason, read_json, safe_get, strip_html

logger = logging.getLogger(__name__)

TIMEOUT_MOJEEK = httpx.Timeout(4.0, connect=1.5)
MAX_HITS = 8
_BASE = "https://www.mojeek.com"
_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
_HEADERS = {"User-Agent": _UA, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"}

# Mojeek walls every search behind an ALTCHA proof of work: find the counter
# whose PBKDF2 key starts with the challenge's prefix, and the verify answer
# sets a `chllg` cookie good for a month. Live challenges solved within a few
# hundred counters (cost 8000, ~2 ms each); the caps bound the CPU a hostile
# challenge (from a user's own connector) can cost.
MAX_COUNTER = 2_000
MAX_COST = 20_000
_HASHES = {"SHA-1": "sha1", "SHA-256": "sha256", "SHA-512": "sha512"}
# shortcut: a fixed lifetime instead of the cookie's Max-Age; a wall page
# drops the token early anyway.
TOKEN_TTL = 86_400.0
# Keyed by egress.key(): the token belongs to the IP that solved it.
_tokens: dict[str, tuple[str, float]] = {}


def _mojeek_host_ok(url: str) -> bool:
    return host_of(url) in ("mojeek.com", "www.mojeek.com")


def reset_tokens() -> None:
    _tokens.clear()


def solve_altcha(parameters: dict) -> tuple[int, str] | None:
    """(counter, derived key hex) for an ALTCHA PBKDF2 challenge, None when
    the challenge is malformed, too costly or unsolved within MAX_COUNTER."""
    try:
        algorithm = str(parameters["algorithm"])
        nonce = bytes.fromhex(parameters["nonce"])
        salt = bytes.fromhex(parameters["salt"])
        prefix = bytes.fromhex(parameters["keyPrefix"])
        cost = int(parameters["cost"])
        length = int(parameters["keyLength"])
    except (KeyError, TypeError, ValueError):
        return None
    kind, _, digest = algorithm.partition("/")
    hash_name = _HASHES.get(digest)
    if kind != "PBKDF2" or not hash_name or not 0 < cost <= MAX_COST or not 0 < length <= 64 or not prefix:
        return None
    for counter in range(MAX_COUNTER):
        key = hashlib.pbkdf2_hmac(hash_name, nonce + counter.to_bytes(4, "big"), salt, cost, length)
        if key.startswith(prefix):
            return counter, key.hex()
    return None


async def _solve_token(client: httpx.AsyncClient, timeout: httpx.Timeout) -> str:
    resp = await safe_get(
        client, _BASE + "/captcha/challenge", host_ok=_mojeek_host_ok,
        headers={**_HEADERS, "Accept": "application/json"}, timeout=timeout,
    )
    if resp.status_code != 200:
        raise ValueError(f"challenge status {resp.status_code}")
    challenge = await read_json(resp)
    if not isinstance(challenge, dict) or not isinstance(challenge.get("parameters"), dict):
        raise ValueError("challenge without parameters")
    started = time.monotonic()
    solved = await asyncio.to_thread(solve_altcha, challenge["parameters"])
    if solved is None:
        raise ValueError("challenge not solved")
    counter, key = solved
    answer = {
        "challenge": challenge,
        "solution": {"counter": counter, "derivedKey": key, "time": int((time.monotonic() - started) * 1000)},
    }
    verify = await client.post(
        _BASE + "/captcha/verify",
        files={"altcha": (None, base64.b64encode(json.dumps(answer).encode()).decode("ascii"))},
        headers=_HEADERS,
        timeout=timeout,
        follow_redirects=False,
    )
    token = verify.cookies.get("chllg") if verify.status_code == 200 else None
    if not token:
        raise ValueError(f"verify status {verify.status_code} without a token")
    return token


async def _token(client: httpx.AsyncClient, timeout: httpx.Timeout, *, fresh: bool = False) -> str:
    key = egress.key()
    cached = _tokens.get(key)
    if cached and not fresh and cached[1] > time.monotonic():
        return cached[0]
    # Shielded: a search cancelled at its deadline still keeps the solved
    # token for the next one.
    token = await asyncio.shield(_solve_token(client, timeout))
    _tokens[key] = (token, time.monotonic() + TOKEN_TTL)
    return token


def _is_wall(body: str) -> bool:
    text = (body or "")[:20_000].lower()
    return "<title>captcha</title>" in text or 'class="captcha-wrap"' in text


def parse_mojeek_html(raw: str) -> list[SearchHit]:
    raw = raw or ""
    if html_too_complex(raw):
        return []
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for item in LexborHTMLParser(raw).css("ul.results-standard > li"):
        link = item.css_first("a.ob")
        title_node = item.css_first("h2 > a")
        if link is None or title_node is None:
            continue
        url = public_http_url(link.attributes.get("href") or "")
        title = strip_html(title_node.text(deep=True))
        if not url or not title or url in seen or _mojeek_host_ok(url):
            continue
        seen.add(url)
        snippet_node = item.css_first("p.s")
        snippet = strip_html(snippet_node.text(deep=True)) if snippet_node is not None else ""
        hits.append(SearchHit(title=title[:200], url=url, snippet=snippet[:280], provider="mojeek", rank=len(hits)))
        if len(hits) >= MAX_HITS:
            break
    return hits


class MojeekProvider:
    name = "mojeek"
    timeout = TIMEOUT_MOJEEK

    async def search(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        recency_days: int | None,
        timeout: httpx.Timeout,
    ) -> ProviderResponse:
        params = {"q": query}
        if recency_days is not None:
            since = datetime.now(timezone.utc) - timedelta(days=recency_days)
            params["since"] = since.strftime("%Y%m%d")
        try:
            for attempt in range(2):
                try:
                    token = await _token(client, timeout, fresh=bool(attempt))
                except ValueError as exc:
                    logger.warning("fuse.search provider=mojeek error=blocked challenge=%s", exc)
                    return ProviderResponse(hits=[], status=0, error="blocked", last_timeout=timeout)
                resp = await safe_get(
                    client,
                    _BASE + "/search",
                    host_ok=_mojeek_host_ok,
                    params=params,
                    headers={**_HEADERS, "Cookie": f"chllg={token}"},
                    timeout=timeout,
                )
                status = resp.status_code
                body = await read_limited(resp) if status in (200, 403) else ""
                # A wall despite the token: it expired or was revoked.
                if not _is_wall(body):
                    break
                _tokens.pop(egress.key(), None)
            if _is_wall(body) or status == 403:
                logger.warning("fuse.search provider=mojeek status=%s error=blocked", status)
                return ProviderResponse(hits=[], status=status, error="blocked", last_timeout=timeout)
            if status == 429:
                logger.warning("fuse.search provider=mojeek status=429 error=rate")
                return ProviderResponse(hits=[], status=status, error="rate", last_timeout=timeout)
            if status != 200:
                logger.error("fuse.search provider=mojeek status=%s", status)
                return ProviderResponse(hits=[], status=status, error="http", last_timeout=timeout)
        except httpx.TimeoutException:
            logger.error("fuse.search provider=mojeek error=timeout")
            return ProviderResponse(hits=[], status=0, error="timeout", last_timeout=timeout)
        except (httpx.HTTPError, ValueError) as exc:
            logger.error("fuse.search provider=mojeek error=%s", type(exc).__name__)
            return ProviderResponse(hits=[], status=0, error="http", last_timeout=timeout)
        hits = await asyncio.to_thread(parse_mojeek_html, body)
        error = None if hits else empty_reason(body, "results-standard")
        if error:
            logger.warning("fuse.search provider=mojeek status=200 error=%s body_len=%s", error, len(body or ""))
        return ProviderResponse(hits=hits, status=200, error=error, last_timeout=timeout)
