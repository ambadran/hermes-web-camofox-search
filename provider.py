"""Camofox web-search provider — Google SERP via a self-hosted camofox-browser server.

Search-only. Drives the official ``camofox-browser`` REST server
(jo-inc/camofox-browser) through its ``@google_search`` macro, parses the
accessibility snapshot for organic results, and resolves Google's encrypted
``goto`` redirects to real destination URLs with plain HTTP 302 reads.

No API keys, no vendor account, no metasearch layer — one self-hosted
container is the entire dependency.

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
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from plugins.web._common import (
    BaseWebSearchProvider,
    provider_env,
    run_search,
    search_ok,
    setup_schema,
    titled_rows,
)

logger = logging.getLogger(__name__)

# One persistent camofox session per provider instance; the server idle-recycles
# it after 30 min and _ensure_tab() recreates it transparently.
_USER_ID = "hermes-websearch"
_SESSION_KEY = "websearch"
_MACRO = "@google_search"
_SETTLE_SECONDS = 3.5  # SERP render budget measured against the local server
_GOOGLE_HOPS = 3  # goto chains are normally a single 302
_FETCH_TIMEOUT = 15  # per-request timeout (s)
_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"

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


def _parse_serp(snapshot: str) -> list[dict[str, str]]:
    """Organic results from a camofox a11y snapshot.

    A block is organic iff it carries a ``cite:`` line and its href is one of
    Google's encrypted redirect wrappers (``/goto?`` / ``/url?``) — that
    filter drops internal SERP chrome (settings, privacy, terms) by
    construction.
    """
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

    def __init__(self) -> None:
        self._tab_id: Optional[str] = None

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
        tab_id = self._ensure_tab(base_url)
        self._navigate(base_url, tab_id, query)
        time.sleep(_SETTLE_SECONDS + random.uniform(0.0, 1.0))
        snapshot = str(self._get(base_url, f"/tabs/{tab_id}/snapshot").get("snapshot", ""))
        low = snapshot.lower()
        if "unusual traffic" in low or "detected unusual" in low or "not a robot" in low:
            return {
                "success": False,
                "error": "Google bot wall (unusual traffic) — back off and retry later.",
            }
        raw = _parse_serp(snapshot)
        if not raw:
            return {
                "success": False,
                "error": "No organic results parsed — query returned nothing or the SERP layout changed.",
            }
        for row in raw:
            row["url"] = _resolve_url(row["url"], row["cite"])
        web_results = titled_rows(raw[:limit], "description")
        logger.info("Camofox search '%s': %d results (limit %d)", query, len(web_results), limit)
        return search_ok(web_results)

    # --- camofox REST helpers ----------------------------------------------
    def _ensure_tab(self, base_url: str) -> str:
        if self._tab_id:
            return self._tab_id
        data = self._request(base_url, "/tabs", {"userId": _USER_ID, "sessionKey": _SESSION_KEY}, method="POST")
        self._tab_id = str(data.get("tabId") or "")
        if not self._tab_id:
            raise RuntimeError(f"camofox /tabs returned no tabId: {data!r}")
        return self._tab_id

    def _navigate(self, base_url: str, tab_id: str, query: str) -> None:
        body = {"userId": _USER_ID, "macro": _MACRO, "query": query}
        try:
            self._request(base_url, f"/tabs/{tab_id}/navigate", body, method="POST")
        except Exception:
            # Stale tab — the server idle-recycled the session. Recreate once.
            if self._tab_id == tab_id:
                self._tab_id = None
                fresh = self._ensure_tab(base_url)
                self._request(base_url, f"/tabs/{fresh}/navigate", body, method="POST")
            else:
                raise

    def _get(self, base_url: str, path: str) -> dict[str, Any]:
        sep = "&" if "?" in path else "?"
        return self._request(base_url, f"{path}{sep}userId={_USER_ID}", None, method="GET")

    def _request(self, base_url: str, path: str, payload: Optional[dict[str, Any]], method: str) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(
            base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "User-Agent": "hermes-web-camofox-search/1.0"},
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
