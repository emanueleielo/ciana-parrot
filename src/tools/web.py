"""Web search and fetch tools."""

import asyncio
import logging
from typing import Optional

from html.parser import HTMLParser

import httpx
from langchain_core.tools import tool
from markdownify import markdownify

from ..config import WebConfig

logger = logging.getLogger(__name__)

MAX_CONTENT_LENGTH = 15_000
# Bytes read from a web_fetch response before giving up on the rest. The
# result is cut to MAX_CONTENT_LENGTH characters anyway; this stops a huge
# or endless body from being buffered (and markdownified) in memory.
MAX_DOWNLOAD_BYTES = 2_000_000

# Module-level config, set by init_web_tools()
_brave_api_key: Optional[str] = None
_fetch_timeout: int = 30


def init_web_tools(config: WebConfig) -> None:
    """Initialize web tools with config values."""
    global _brave_api_key, _fetch_timeout
    _brave_api_key = config.brave_api_key
    _fetch_timeout = config.fetch_timeout


@tool
async def web_search(query: str, max_results: int = 5) -> str:
    """Search the web for information. Returns a summary of search results."""
    if _brave_api_key:
        return await _brave_search(query, max_results)
    return await _ddg_search(query, max_results)


async def _brave_search(query: str, max_results: int) -> str:
    """Search via Brave Search API."""
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": max_results},
            headers={"X-Subscription-Token": _brave_api_key},
        )
        resp.raise_for_status()
        data = resp.json()
    results = []
    for item in data.get("web", {}).get("results", [])[:max_results]:
        results.append(f"**{item['title']}**\n{item['url']}\n{item.get('description', '')}")
    return "\n\n---\n\n".join(results) if results else "No results found."


async def _ddg_search(query: str, max_results: int) -> str:
    """Search via DuckDuckGo HTML (no API key needed)."""
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={"User-Agent": "CianaParrot/0.1"},
        )
        resp.raise_for_status()
    # Parse simple results from DDG HTML
    class DDGParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.results: list[dict] = []
            self._in_title = False
            self._snippet_depth = 0
            self._current: dict = {}

        def handle_starttag(self, tag, attrs):
            attrs_d = dict(attrs)
            cls = attrs_d.get("class", "")
            if tag == "a" and "result__a" in cls:
                self._in_title = True
                self._current = {"title": "", "url": attrs_d.get("href", ""), "snippet": ""}
            elif tag == "a" and "result__snippet" in cls:
                self._snippet_depth = 1
            elif tag == "a" and self._snippet_depth > 0:
                self._snippet_depth += 1

        def handle_endtag(self, tag):
            if tag == "a" and self._in_title:
                self._in_title = False
            elif tag == "a" and self._snippet_depth > 0:
                self._snippet_depth -= 1
                if self._snippet_depth == 0 and self._current:
                    self.results.append(self._current)
                    self._current = {}

        def handle_data(self, data):
            if self._in_title and self._current:
                self._current["title"] += data
            elif self._snippet_depth > 0 and self._current:
                self._current["snippet"] += data

    parser = DDGParser()
    parser.feed(resp.text)
    results = parser.results[:max_results]
    if not results:
        return "No results found."
    return "\n\n---\n\n".join(
        f"**{r['title']}**\n{r['url']}\n{r['snippet']}" for r in results
    )


async def _read_capped(resp: httpx.Response, limit: int) -> tuple[str, bool]:
    """Read at most *limit* bytes of a streamed response; return (text, truncated)."""
    body = bytearray()
    truncated = False
    async for chunk in resp.aiter_bytes():
        body += chunk
        if len(body) > limit:
            del body[limit:]
            truncated = True
            break
    try:
        text = body.decode(resp.charset_encoding or "utf-8", errors="replace")
    except LookupError:  # unknown charset in Content-Type
        text = body.decode("utf-8", errors="replace")
    return text, truncated


async def _fetch(url: str) -> tuple[str, str, bool]:
    async with httpx.AsyncClient(timeout=_fetch_timeout) as client:
        async with client.stream(
            "GET",
            url,
            follow_redirects=True,
            headers={"User-Agent": "CianaParrot/0.1"},
        ) as resp:
            resp.raise_for_status()
            text, truncated = await _read_capped(resp, MAX_DOWNLOAD_BYTES)
            return resp.headers.get("content-type", ""), text, truncated


@tool
async def web_fetch(url: str) -> str:
    """Fetch a URL and return its content as clean markdown."""
    try:
        # httpx timeouts are per read; also bound the whole download so a
        # server trickling bytes can't hold the agent turn indefinitely.
        content_type, text, truncated = await asyncio.wait_for(
            _fetch(url), timeout=_fetch_timeout * 2)
        if "html" in content_type:
            text = markdownify(text, strip=["script", "style", "nav", "footer"])
        if truncated or len(text) > MAX_CONTENT_LENGTH:
            return text[:MAX_CONTENT_LENGTH] + "\n\n... (truncated)"
        return text
    except asyncio.TimeoutError:
        return f"Error fetching {url}: timed out"
    except Exception as e:
        return f"Error fetching {url}: {e}"
