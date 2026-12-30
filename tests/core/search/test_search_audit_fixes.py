"""Regression cases for provider evidence, search budgets and page extraction."""
import gzip
import io
from types import SimpleNamespace

import httpx
import pytest

from app import db, security
from app.search import cache, client, egress, engine, extract, health, pack, pdf_worker
from app.search.providers.bing import parse_bing_html
from app.search.providers.ddg import DdgProvider
from app.search.providers.google import parse_google_html
from app.search.providers.hn import HnProvider
from app.search.providers.mojeek import parse_mojeek_html
from app.search.providers.quotes import quote_ids
from app.search.providers.wikipedia import WikipediaProvider

from ._support import Engines, hit, result, run

URL = "https://docs.example/page"


@pytest.mark.parametrize("currency", ["JPY", "Canadian dollars", "yen", "INR", "CHF"])
def test_unsupported_currency_is_not_an_implicit_usd_quote(currency):
    assert quote_ids(f"bitcoin price in {currency}") is None
    assert quote_ids("bitcoin price") == ("bitcoin", "usd")


def test_live_quote_survives_a_full_set_of_high_coverage_hits(monkeypatch):
    query = "bitcoin price USD"
    news = [hit(f"https://news{i}.example/", query) for i in range(8)]
    Engines(monkeypatch, ddg=news, quotes=[hit(URL, provider="quotes", snippet="bitcoin = 123 USD")])
    [answer] = run(engine.search_bulk([query], user_id=1))
    assert len(answer.hits) == engine.MAX_HITS_MERGED
    assert "LIVE QUOTE" in pack.pack_search([answer])


@pytest.mark.parametrize("query", [".NET 8 runtime", "google maps api"])
def test_query_subject_is_not_a_prefix_to_discard(query):
    assert engine.sanitize_query(query) == query


def test_hourly_refusals_leave_the_minute_budget_available(monkeypatch):
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(security, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(engine, "SEARCH_PER_MIN", 1)
    monkeypatch.setattr(engine, "SEARCH_PER_HOUR", 1)
    Engines(monkeypatch, ddg=[hit(URL)])
    assert run(engine.search_bulk(["first search"], user_id=1))[0].kind == "ok"
    clock.now += 3599
    assert run(engine.search_bulk(["second search"], user_id=1))[0].kind == "rate_limit"
    clock.now += 2
    assert run(engine.search_bulk(["third search"], user_id=1))[0].kind == "ok"


def test_cache_promotion_does_not_extend_database_lifetime(monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    monkeypatch.setattr(engine, "_db_cache", True)
    reads = []

    def lookup(sql, args):
        reads.append(sql)
        return {"body": '{"hits": []}', "expires_at": "1970-01-01T00:00:05Z"}

    monkeypatch.setattr(db, "fetchone", lookup)
    for now, expected_reads in ((0, 1), (4, 1), (6, 2)):
        clock.now = now
        assert run(engine.search_bulk(["python packaging"], user_id=1))[0].cached
        assert len(reads) == expected_reads
    assert "expires_at" in reads[0].split("FROM")[0]


@pytest.mark.parametrize("failure", ["rate", "timeout"])
def test_later_failure_cannot_shorten_a_block(failure):
    with egress.through(1):
        health.record("ddg", "blocked", 10)
        until = health._state("ddg").until
        for _ in range(health.TIMEOUT_STRIKES if failure == "timeout" else 1):
            health.record("ddg", failure, 10)
        assert health._state("ddg").until == until


def _gunzip(*chunks, cap=1000):
    async def wire():
        for chunk in chunks:
            yield chunk

    async def read():
        transport = httpx.MockTransport(lambda _: httpx.Response(
            200, headers={"content-encoding": "gzip"}, content=wire()))
        async with httpx.AsyncClient(transport=client.CappedTransport(cap, transport)) as session:
            return (await session.get(URL)).content

    return run(read())


def test_gzip_members_share_one_output_cap_and_require_a_final_trailer():
    first, last = gzip.compress(b"a" * 80), gzip.compress(b"b" * 80)
    assert _gunzip(first + last, cap=100) == b"a" * 80 + b"b" * 20
    assert _gunzip(first, last) == b"a" * 80 + b"b" * 80
    with pytest.raises(httpx.DecodingError):
        _gunzip(first + last[:-2])


def _fetch(**kwargs):
    page, packed, error = run(engine.fetch_url(URL, user_id=1, allowed=set(), **kwargs))
    assert not error
    return page, packed


@pytest.mark.parametrize("ctype", ["text/plain", "text/plain; charset=utf-8"])
def test_literal_replacement_characters_are_valid_utf8(web, dns, ctype):
    dns.add("docs.example", "93.184.216.10")
    text = "東京 �" * 40
    web.page(URL, text, ctype)
    assert _fetch()[0].text == text


@pytest.mark.parametrize("pdf", [True, False])
def test_download_exactly_at_byte_limit_is_complete(web, dns, monkeypatch, pdf):
    async def worker(raw):
        return "Complete manual"

    monkeypatch.setattr(engine, "_pdf_worker", worker)
    monkeypatch.setattr(engine, "PDF_MAX_BYTES" if pdf else "FETCH_MAX_BYTES", 64)
    dns.add("docs.example", "93.184.216.10")
    web.page(URL, b"x" * 64, "application/pdf" if pdf else "text/plain")
    page, packed = _fetch()
    assert not page.truncated and "(complete)" in packed


@pytest.mark.parametrize("pages", [["First page", "Second page"], ["First page plus extra text"]])
def test_pdf_worker_reports_page_and_character_limits(web, dns, monkeypatch, pages):
    monkeypatch.setattr(pdf_worker, "MAX_PAGES", 1)
    monkeypatch.setattr(pdf_worker, "MAX_CHARS", 15)

    async def worker(raw):
        output = io.BytesIO()
        pdf_worker.write_pages([SimpleNamespace(extract_text=lambda s=s: s) for s in pages], output)
        return output.getvalue().decode()

    monkeypatch.setattr(engine, "_pdf_worker", worker)
    dns.add("docs.example", "93.184.216.10")
    web.page(URL, b"%PDF-1.7", "application/pdf")
    page, packed = _fetch()
    assert page.extract_clipped and not page.download_truncated
    assert "First page" in packed and "extract truncated" in packed and "(complete)" not in packed


def test_last_cached_window_still_reports_the_full_text_cap(web, dns, monkeypatch):
    monkeypatch.setattr(extract, "MAX_FULL_TEXT", extract.FETCH_CHARS + 10)
    dns.add("docs.example", "93.184.216.10")
    web.page(URL, "x" * (extract.MAX_FULL_TEXT + 1), "text/plain")
    first, _ = _fetch()
    last, packed = _fetch(offset=first.next_offset)
    assert last.offset and last.next_offset is None and last.truncated and last.extract_clipped
    assert "extract truncated" in packed and len(web.requests) == 1


def test_standalone_headings_remain_searchable():
    text = "# First\n\n## Second\n\nBody\n\n## Last"
    assert extract.chunk_text(text) == ["# First", "## Second\n\nBody", "## Last"]


def _article(body):
    return extract.extract_page("<article>" + body + "<p>" + "Ordinary article text. " * 12 + "</p></article>").text


def test_language_names_keep_the_hash_but_anchor_marks_are_removed():
    text = _article("<h2>C#</h2><h2>F# #</h2>")
    assert "## C#\n" in text and "## F#\n" in text


def test_item_values_reset_reversed_numbering():
    text = _article("<ol reversed><li>A</li><li value='8'>B</li><li value='bad'>C</li></ol>")
    assert "3. A\n8. B\n7. C" in text


def test_rowspan_zero_stops_at_the_end_of_the_row_group():
    text = _article("<table><tbody><tr><td rowspan='0'>A</td><td>B</td></tr><tr><td>C</td></tr></tbody>"
                    "<tbody><tr><td>D</td><td>E</td></tr></tbody></table>")
    assert "| A | C |\n| D | E |" in text


def test_paired_atom_link_uses_href():
    feed = f"<feed><entry><title>Entry</title><link href='{URL}'></link></entry></feed>"
    assert URL in extract.extract_page(feed, content_type="application/atom+xml").text


def test_lexbor_provider_text_is_not_parsed_as_markup_twice():
    text = "&lt;vector&gt;   &amp;amp;"
    google = (f"<div class='zMzFAb'><a class='fuLhoc' href='{URL}'><span class='CVA68e'>{text}</span></a>"
              f"<span class='FrIlee'><span class='fYyStc'>{text}</span></span></div>")
    mojeek = (f"<ul class='results-standard'><li><h2><a class='ob' href='{URL}'>{text}</a></h2>"
              f"<p class='s'>{text}</p></li></ul>")
    for hits in (parse_google_html(google), parse_mojeek_html(mojeek)):
        assert hits[0].title == hits[0].snippet == "<vector> &amp;"


def _search(provider):
    with egress.through(1):
        return run(provider.search(client.get_client(), "example", recency_days=None, timeout=provider.timeout))


def test_wikipedia_only_shortens_the_display_title(web):
    title = "a" * 200 + " part two"
    web.on("https://en.wikipedia.org/", httpx.Response(200, json={"query": {"search": [{"title": title}]}}))
    [article] = _search(WikipediaProvider()).hits
    assert article.title == title[:200] and article.url.endswith("_part_two")


@pytest.mark.parametrize("provider, url", [(WikipediaProvider(), "https://en.wikipedia.org/"),
                                           (HnProvider(), "https://hn.algolia.com/")])
@pytest.mark.parametrize("payload", [{"error": "busy"}, {}, {"query": {"search": {}}, "hits": {}}])
def test_api_failures_are_not_empty_searches(web, provider, url, payload):
    web.on(url, httpx.Response(200, json=payload))
    assert _search(provider).error == "parse"


def test_ddg_respects_the_original_charset(web):
    html = f'<a class="result__a" href="{URL}">Café</a>'
    web.page("https://html.duckduckgo.com/", html.encode("latin-1"), "text/html; charset=iso-8859-1")
    assert _search(DdgProvider()).hits[0].title == "Café"


def test_bing_keeps_the_target_instead_of_a_longer_citation():
    html = (f'<li class="b_algo"><h2><a href="{URL}">Target</a></h2>'
            '<cite>https://other.example/a/longer/path</cite></li>')
    assert parse_bing_html(html)[0].url == URL


def test_summary_counts_only_retained_evidence(monkeypatch):
    monkeypatch.setattr(pack, "RESULT_CHARS", 650)
    packed = pack.pack_search([result("first", [hit(URL, excerpt="E" * 1000)]),
                               result("second", [hit("https://other.example/", "X" * 1000, provider="bing")])])
    assert "1 distinct URLs. Engines: ddg." in packed and "top result page" not in packed
    assert URL in packed and "## Q2" not in packed and len(packed) <= pack.RESULT_CHARS
