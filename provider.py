"""Camofox web-search provider — Google SERP via a self-hosted camofox-browser server.

Search-only. Drives the official ``camofox-browser`` REST server
(jo-inc/camofox-browser) through its ``@google_search`` macro, parses the
accessibility snapshot for organic results, and resolves Google's encrypted
``goto`` redirects to real destination URLs with plain HTTP 302 reads.

No API keys, no vendor account, no metasearch layer — one self-hosted
container is the entire dependency.

Concurrency & browser lifecycle (v1.1):
- The camofox server starts the browser on demand, stops it shortly after the
  last session goes idle, and restarts it (fresh identity) after ~30 min.
  Every search can therefore land on a cold or freshly-restarted browser.
- Each search uses a FRESH TAB (create → navigate → snapshot → delete) — a
  persistent tab goes stale across browser restarts (the 410 "browser was
  restarted" failure class).
- An empty SERP or a tab lost mid-search retries once after a delay (covers
  the cold-start window); a Google bot wall fails immediately (retrying a
  wall just hammers it).
- The server may fall back from Google to DuckDuckGo when Google rejects the
  (fresh) browser identity — the navigate response says which engine served
  the SERP, and both result formats are parsed (v1.2).
- Searches serialize per process (thread lock): two concurrent searches must
  not race the browser lifecycle or each other.

Config keys::

    web:
      search_backend: "camofox_search"   # explicit per-capability
      backend: "camofox_search"          # shared fallback

Env vars::

    CAMOFOX_URL=http://camofox:9377
"""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from plugins.web._common import (
    BaseWebSearchProvider,
    provider_env,
    run_search,
    search_ok,
    setup_schema,
    titled_rows,
)

logger = logging.getLogger(__name__)

# One shared camofox session per provider (stable identity across searches);
# tabs are per-search, session lifecycle is server-managed.
_USER_ID = "hermes-websearch"
_SESSION_KEY = "websearch"
_MACRO = "@google_search"
_SETTLE_SECONDS = 3.5  # SERP render budget measured against the local server
_COLD_RETRY_DELAY = 6.0  # pause before retry 2 (browser cold/restart start-up)
_RETRY_BACKOFF = 2.0  # pause after a lost-tab failure, before retry
_GOOGLE_HOPS = 3  # goto chains are normally a single 302
_FETCH_TIMEOUT = 15  # per-request timeout (s)
_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"

# Serialize searches within this process (threads) — see module docstring.
_SEARCH_LOCK = threading.Lock()

# Organic SERP blocks in the a11y snapshot:
#   - link "Title" [eN]:
#     - /url: https://www.google.com/goto?url=CAES...
#     - cite: https://example.com › path
#     - text: ... (title/domain noise — ignored)
_URL_RE = re.compile(r"/url:\s*(\S+)")
_CITE_RE = re.compile(r"^\s*-\s*cite:\s*(.+?)\s*$", re.M)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Suppress automatic redirects so we can read each 302 Location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        return None


def _parse_serp(snapshot: str, engine: str = "google") -> list[dict[str, str]]:
    """Organic results from a SERP a11y snapshot.

    engine: "google" (goto/cite format) or "duckduckgo" (direct-URL format,
    used when the camofox server fell back from Google).

    A Google block is organic iff it carries a ``cite:`` line and its href is
    one of Google's encrypted redirect wrappers (``/goto?`` / ``/url?``) —
    that filter drops internal SERP chrome (settings, privacy, terms) by
    construction.
    """
    if engine == "duckduckgo":
        return _parse_serp_ddg(snapshot)
    results: list[dict[str, str]] = []
    for chunk in snapshot.split('- link "'):
        if not chunk:
            continue
        title = chunk.split('" [e', 1)[0].strip()
        am = _URL_RE.search(chunk)
        cm = _CITE_RE.search(chunk)
        if not (am and cm and title):
            continue
        href = am.group(1)
        if not href.startswith("http") or ("/goto?" not in href and "/url?" not in href):
            continue
        # a11y ``text:`` lines are title/domain noise — description stays empty (honest output)
        results.append({"title": title, "url": href, "cite": cm.group(1).strip(), "description": ""})
    return results


def _parse_serp_ddg(snapshot: str) -> list[dict[str, str]]:
    """Organic results from a DuckDuckGo SERP a11y snapshot.

    Each result is an ``article:`` block whose first external (non-DDG)
    ``/url:`` is the real destination — no encrypted redirects to resolve.
    The trailing ``text:`` line is a genuine snippet (unlike Google's).
    """
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for block in snapshot.split("- article:")[1:]:
        url = None
        for m in _URL_RE.finditer(block):
            u = m.group(1)
            if u.startswith("http") and "duckduckgo.com" not in u:
                url = u
                break
        if not url or url in seen:
            continue
        seen.add(url)
        m = re.search(r'heading "(.*)" \[level=2\]', block)
        if not m:
            m = re.search(r'- link "(.*)" \[e\d+\]:\s*\n\s+- /url: ' + re.escape(url), block)
        title = (m.group(1) if m else url)
        title = re.sub(r"<[^>]*>?", "", title).strip() or url  # drop a11y markup, incl. truncated tags
        snippet = ""
        for m in re.finditer(r"^\s*- text:\s*(.+?)\s*$", block, re.M):
            snippet = m.group(1)  # last text line = the result snippet
        rows.append({
            "title": title,
            "url": url,
            "cite": urllib.parse.urlsplit(url).netloc,
            "description": snippet,
        })
    return rows


def _resolve_url(href: str, cite: str) -> str:
    """Follow Google's encrypted goto hops to the real destination URL.

    Hops are plain HTTP 302s (read via Location header); some chains end in a
    200 JS-redirect interstitial, which is detected by the still-google.com
    check and falls through to the same fallback. Falls back to the ``cite``
    domain prefix when resolution fails — the row still points at the right
    site, never at a dead redirect.
    """
    url = href
    for _ in range(_GOOGLE_HOPS):
        if "/goto?" not in url and "/url?" not in url:
            break
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
            opener = urllib.request.build_opener(_NoRedirect())
            with opener.open(req, timeout=_FETCH_TIMEOUT) as resp:
                url = resp.geturl()  # 200 → final, or a JS interstitial (checked after loop)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location", "")
            if not location:
                break
            url = location if location.startswith("http") else urllib.parse.urljoin(url, location)
        except Exception:
            break
    if url.startswith("http") and "google.com" not in url:
        return url
    prefix = (cite or "").split(" ›")[0].strip()
    return prefix if prefix.startswith("http") else url


class CamofoxSearchWebSearchProvider(BaseWebSearchProvider):
    """Google search through a self-hosted camofox-browser server."""

    NAME = "camofox_search"
    DISPLAY_NAME = "Camofox (Google)"
    KEY_ENV = "CAMOFOX_URL"
    EXTRACT = False  # extract stays on the crawl4ai provider
    KEYLESS = False

    # --- capability -------------------------------------------------------
    def supports_search(self) -> bool:
        return True

    # --- search -----------------------------------------------------------
    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        return run_search("Camofox", logger, lambda: self._search(query, limit))

    def _search(self, query: str, limit: int) -> dict[str, Any]:
        limit = max(1, min(int(limit or 5), 20))
        base_url = provider_env("CAMOFOX_URL").rstrip("/")
        if not base_url:
            return {"success": False, "error": "CAMOFOX_URL is not set"}
        with _SEARCH_LOCK:
            for attempt in (1, 2):
                try:
                    engine, snapshot = self._fetch_serp(base_url, query)
                except RuntimeError as exc:
                    if attempt == 1 and self._tab_lost(str(exc)):
                        logger.info("camofox tab lost mid-search (browser restart) — retrying: %s", str(exc)[:120])
                        time.sleep(_RETRY_BACKOFF)
                        continue
                    raise
                low = snapshot.lower()
                if "unusual traffic" in low or "detected unusual" in low or "not a robot" in low:
                    return {"success": False, "error": "Google bot wall (unusual traffic) — back off and retry later."}
                raw = _parse_serp(snapshot, engine)
                if raw:
                    for row in raw:
                        row["url"] = _resolve_url(row["url"], row["cite"])  # no-op for direct URLs
                    web_results = titled_rows(raw[:limit], "description")
                    logger.info("Camofox search '%s': %d results via %s (limit %d)%s",
                                query, len(web_results), engine, limit, " [retry]" if attempt == 2 else "")
                    return search_ok(web_results)
                if attempt == 1:
                    logger.info("Camofox search '%s': empty SERP — retrying after %.0fs (browser cold start?)",
                                query, _COLD_RETRY_DELAY)
                    time.sleep(_COLD_RETRY_DELAY)
                    continue
                return {
                    "success": False,
                    "error": "No organic results parsed — query returned nothing or the SERP layout changed.",
                }

    @staticmethod
    def _tab_lost(message: str) -> bool:
        return "410" in message or "no longer exists" in message or "browser_restarted" in message

    # --- camofox REST helpers ----------------------------------------------
    def _fetch_serp(self, base_url: str, query: str):
        """One fresh tab per attempt: create → navigate → settle → snapshot → delete.

        Returns (engine, snapshot): engine is the search engine the server
        actually served (it may fall back from Google to DuckDuckGo).
        """
        tab_id = self._create_tab(base_url)
        try:
            nav = self._request(base_url, f"/tabs/{tab_id}/navigate",
                                {"userId": _USER_ID, "macro": _MACRO, "query": query}, method="POST")
            if nav.get("fallbackFrom"):
                logger.warning("camofox fell back from %s to %s (Google likely rejected the fresh identity)",
                               nav.get("fallbackFrom"), nav.get("searchEngine"))
            time.sleep(_SETTLE_SECONDS + random.uniform(0.0, 1.0))
            data = self._request(base_url, f"/tabs/{tab_id}/snapshot?userId={_USER_ID}", None, method="GET")
            return str(nav.get("searchEngine") or "google"), str(data.get("snapshot", ""))
        finally:
            self._delete_tab(base_url, tab_id)

    def _create_tab(self, base_url: str) -> str:
        data = self._request(base_url, "/tabs", {"userId": _USER_ID, "sessionKey": _SESSION_KEY}, method="POST")
        tab_id = str(data.get("tabId") or "")
        if not tab_id:
            raise RuntimeError(f"camofox /tabs returned no tabId: {data!r}")
        return tab_id

    def _delete_tab(self, base_url: str, tab_id: str) -> None:
        try:
            self._request(base_url, f"/tabs/{tab_id}?userId={_USER_ID}", None, method="DELETE")
        except Exception:
            pass  # best effort — the server recycles tabs regardless

    def _request(self, base_url: str, path: str, payload, method: str) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "User-Agent": "hermes-web-camofox-search/1.2"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(300).decode(errors="replace")
            except Exception:
                pass
            raise RuntimeError(f"camofox HTTP {exc.code} on {path}: {detail or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"cannot reach camofox at {base_url}: {exc.reason}") from exc

    # --- setup picker -------------------------------------------------------
    def get_setup_schema(self) -> dict[str, Any]:
        return setup_schema(
            "Camofox (Google)",
            "free · self-hosted",
            "Google search through your own camofox-browser container — no API keys.",
            "CAMOFOX_URL",
            "Camofox server URL (e.g. http://camofox:9377)",
            "https://github.com/jo-inc/camofox-browser",
        )
