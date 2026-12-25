"""Static files: content versions and preload lists (app/static_assets.py) and
how /static serves an already compressed file (app.main.VersionedStaticFiles).
"""
import gzip
import threading

import brotli
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Mount
from starlette.testclient import TestClient

from app import static_assets
from tests.core.helpers import wait_until


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """Writes files into an empty static/ that the module reads instead of the
    real one, with nothing cached and every read re-stat'ed."""
    monkeypatch.setattr(static_assets, "ROOT", tmp_path)
    monkeypatch.setattr(static_assets, "_ROOT_REAL", tmp_path.resolve())
    monkeypatch.setattr(static_assets, "STAT_TTL", 0)
    monkeypatch.setattr(static_assets, "_frozen", False)
    monkeypatch.setattr(static_assets, "_warming", False)
    for cache in ("_files", "_versions", "_bodies", "_encoded", "_preload_lists"):
        monkeypatch.setattr(static_assets, cache, {})

    def write(rel, text):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    return write


def test_an_import_call_is_versioned_but_not_preloaded(tree):
    tree("entry.js", 'import "./eager.js";\nconst theme = () => import("./lazy/index.js");\n')
    tree("eager.js", "export const a = 1;\n")
    tree("lazy/index.js", 'import "./part.js";\nexport const b = 1;\n')
    tree("lazy/part.js", "export const c = 1;\n")

    # Neither the import() target nor what only it reaches is fetched up front.
    assert static_assets.preloads("entry.js") == [static_assets.asset_url("eager.js")]
    # The page names the lazy graph itself when it will need it.
    assert static_assets.preloads("lazy/index.js") == [static_assets.asset_url("lazy/part.js")]

    lazy = static_assets.version("lazy/index.js")
    assert f'import("./lazy/index.js?v={lazy}")' in static_assets.rewritten("entry.js")[1].decode()

    # A changed lazy module still re-versions everything that can load it.
    before = static_assets.version("entry.js")
    tree("lazy/part.js", "export const c = 22;\n")
    assert static_assets.version("lazy/index.js") != lazy
    assert static_assets.version("entry.js") != before


def test_a_module_also_imported_statically_is_preloaded(tree):
    tree("entry.js", 'import "./a.js";\nconst later = () => import("./shared.js");\n')
    tree("a.js", 'import "./shared.js";\n')
    tree("shared.js", "export const s = 1;\n")
    tree("both.js", 'import "./shared.js";\nconst again = () => import("./shared.js");\n')

    assert static_assets.preloads("entry.js") == [static_assets.asset_url("a.js"), static_assets.asset_url("shared.js")]
    assert static_assets.preloads("both.js") == [static_assets.asset_url("shared.js")]


def test_theme_bundles_only_plain_renderer_factories_and_versions_the_result(tree):
    entry = "themes/test/index.js"
    tree(entry, "import { create as row } from './row.js';\nimport { create as pane } from './pane.js';\n")
    tree("themes/test/pane.js", "export function create(deps) {\n  return import.meta.url;\n}\n")
    leaf = "themes/test/row.js"
    tree(leaf, "// Renderer\nexport function create(deps) {\n  return deps.name;\n}\n")
    version, body = static_assets.rewritten(entry)
    assert b"const row = function create(deps)" in body
    assert b"from './row.js" not in body
    assert b"from './pane.js?v=" in body
    assert static_assets.preloads(entry) == [static_assets.asset_url("themes/test/pane.js")]

    tree(leaf, "import './lib.js';\nexport function create(deps) {\n  return deps.name;\n}\n")
    tree("themes/test/lib.js", "export const x = 2;\n")
    changed, body = static_assets.rewritten(entry)
    assert changed != version
    assert b"from './row.js?v=" in body
    assert static_assets.asset_url(leaf) in static_assets.preloads(entry)


def test_a_gz_file_is_served_as_it_is():
    """The spell dictionary is gzip on disk and the page inflates it itself:
    compressing it again cost a pass on the server and a second in the browser."""
    from app import main

    app = Starlette(
        routes=[Mount("/static", main.VersionedStaticFiles(directory=str(static_assets.ROOT)))],
        middleware=[Middleware(GZipMiddleware, minimum_size=1024)],
    )
    raw = (static_assets.ROOT / "dict" / "en-US.bin.gz").read_bytes()
    got = TestClient(app).get("/static/dict/en-US.bin.gz", headers={"accept-encoding": "gzip"})

    assert got.status_code == 200
    assert "content-encoding" not in got.headers
    assert got.content == raw
    # The same middleware does compress a plain file of that size.
    plain = TestClient(app).get("/static/dict/LICENSE", headers={"accept-encoding": "gzip"})
    assert plain.headers.get("content-encoding") == "gzip"


def _static_get(path, accept):
    """Headers and the bytes on the wire (not decoded) of one /static GET
    through the app's static mount behind GZipMiddleware."""
    from app import main

    app = Starlette(
        routes=[Mount("/static", main.VersionedStaticFiles(directory=str(static_assets.ROOT)))],
        middleware=[Middleware(GZipMiddleware, minimum_size=1024)],
    )
    with TestClient(app).stream("GET", path, headers={"accept-encoding": accept}) as got:
        assert got.status_code == 200
        return got.headers, b"".join(got.iter_raw())


def test_a_plain_script_names_accept_encoding_once(tree):
    """GZipMiddleware adds Vary to a plain body it could compress; the static
    mount used to add its own as well ("Accept-Encoding, Accept-Encoding")."""
    tree("big.js", "export const x = '" + "a" * 4000 + "';\n")
    tree("small.js", "export const y = 1;\n")

    headers, raw = _static_get("/static/big.js", "identity")
    assert "content-encoding" not in headers
    assert headers["vary"] == "Accept-Encoding"
    # Under the minimum nothing is ever compressed, so the body does not vary.
    headers, raw = _static_get("/static/small.js", "gzip")
    assert "content-encoding" not in headers
    assert "vary" not in headers


BIG = "export const x = '" + "a" * 4000 + "';\n"


def _revalidate(path, accept, etag):
    """Status and headers of a conditional /static GET."""
    from app import main

    app = Starlette(
        routes=[Mount("/static", main.VersionedStaticFiles(directory=str(static_assets.ROOT)))],
        middleware=[Middleware(GZipMiddleware, minimum_size=1024)],
    )
    got = TestClient(app).get(path, headers={"accept-encoding": accept, "if-none-match": etag})
    return got.status_code, got.headers


def test_scripts_go_out_in_the_best_coding_the_client_takes(tree):
    """Browsers get brotli; q-values rank the codings and q=0 refuses one."""
    tree("big.js", BIG)
    body = static_assets.rewritten("big.js")[1]

    headers, raw = _static_get("/static/big.js", "gzip, deflate, br, zstd")
    assert headers["content-encoding"] == "br" and brotli.decompress(raw) == body
    assert headers["vary"] == "Accept-Encoding"
    for accept in ("gzip, br;q=0", "br;q=0.5, gzip", "gzip"):
        headers, raw = _static_get("/static/big.js", accept)
        assert headers["content-encoding"] == "gzip" and gzip.decompress(raw) == body
    assert _static_get("/static/big.js", "*")[0]["content-encoding"] == "br"
    assert "content-encoding" not in _static_get("/static/big.js", "identity")[0]
    for accept in ("br;q=0, gzip;q=0", "*;q=0", "deflate", ""):
        assert static_assets.served("big.js", accept) == (static_assets.version("big.js"), body, None)


def test_each_coding_has_its_own_validator(tree):
    """A cache holding br bytes must never have them confirmed by the gzip
    validator, or the other way round."""
    tree("big.js", BIG)
    version = static_assets.version("big.js")
    tags = {accept: _static_get("/static/big.js", accept)[0]["etag"] for accept in ("br", "gzip", "identity")}
    assert tags == {"br": f'"{version}-br"', "gzip": f'"{version}-gzip"', "identity": f'"{version}"'}

    for accept, tag in tags.items():
        status, headers = _revalidate("/static/big.js", accept, tag)
        assert status == 304 and headers["etag"] == tag
    status, headers = _revalidate("/static/big.js", "br", tags["gzip"])
    assert status == 200 and headers["content-encoding"] == "br"
    status, headers = _revalidate("/static/big.js", "gzip", tags["br"])
    assert status == 200 and headers["content-encoding"] == "gzip"


def test_without_brotli_installed_scripts_go_out_as_before(tree, monkeypatch):
    """A deployment that has not installed requirements.txt yet: gzip, and a
    plain body for a client that takes only br."""
    monkeypatch.setattr(static_assets, "brotli", None)
    tree("big.js", BIG)
    version = static_assets.version("big.js")

    headers, raw = _static_get("/static/big.js", "gzip, deflate, br, zstd")
    assert headers["content-encoding"] == "gzip" and headers["etag"] == f'"{version}-gzip"'
    assert gzip.decompress(raw) == static_assets.rewritten("big.js")[1]
    assert "content-encoding" not in _static_get("/static/big.js", "br")[0]
    static_assets.warm(compress=True)
    assert not static_assets._warming


def test_startup_serves_gzip_until_the_background_pass_has_brotli(tree, monkeypatch):
    """warm() returns before the slow brotli pass ends; meanwhile a browser
    gets gzip instead of waiting on the compressor."""
    tree("big.js", BIG)
    release, qualities = threading.Event(), []

    class SlowBrotli:
        @staticmethod
        def compress(data, quality):
            qualities.append(quality)
            release.wait(5)
            return brotli.compress(data, quality=quality)

    monkeypatch.setattr(static_assets, "brotli", SlowBrotli)
    static_assets.warm(compress=True)
    try:
        assert static_assets.served("big.js", "gzip, br")[2] == "gzip"
    finally:
        release.set()
    wait_until(lambda: not static_assets._warming)
    assert static_assets.served("big.js", "gzip, br")[2] == "br"
    assert qualities == [static_assets.BROTLI_QUALITY]

    # A process that never freezes recompresses an edit on demand, quickly.
    tree("big.js", BIG + "export const y = 2;\n")
    assert static_assets.served("big.js", "gzip, br")[2] == "br"
    assert qualities == [static_assets.BROTLI_QUALITY, static_assets.BROTLI_QUALITY_LIVE]
