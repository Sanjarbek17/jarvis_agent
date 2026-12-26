"""Jarvis's own web search and page fetch. Runs in the Jarvis process (the server), never on the Mac.

search(): keyed Brave API if set, else a one-shot `claude -p` with only WebSearch allowed (runs on Anthropic's side), then DuckDuckGo fetched via ssh from hetzner-small, then direct Bing/DDG/Mojeek. fetch(): downloads a page and returns its text.
fetch refuses addresses on private networks so the brain can't be pointed at the server's own services.
"""
import asyncio
import base64
import html
import ipaddress
import json
import logging
import os
import re
import shlex
import socket
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx

log = logging.getLogger(__name__)

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
MAX_FETCH_BYTES = 2_000_000
MAX_TEXT = 12_000


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", s))).strip()


def _real_url(href: str) -> str:
    """Bing wraps result links as bing.com/ck/a?...&u=a1<base64 of the real url>."""
    href = html.unescape(href)
    if "bing.com/ck/a" in href:
        u = (parse_qs(urlparse(href).query).get("u") or [""])[0]
        if u.startswith("a1"):
            raw = u[2:]
            try:
                return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
            except Exception:
                return href
    return href


def parse_results(page: str, limit: int = 8) -> list[dict]:
    out = []
    for blk in page.split('<li class="b_algo"')[1:]:
        h2 = re.search(r"<h2[^>]*>.*?<a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>", blk, re.S)
        if not h2:
            continue
        p = re.search(r"<p[^>]*>(.*?)</p>", blk, re.S)
        snippet = _clean(re.sub(r'<a class="b_algoReadMore".*?</a>', "", p.group(1), flags=re.S)) if p else ""
        out.append({"title": _clean(h2.group(2)), "url": _real_url(h2.group(1)), "snippet": snippet})
        if len(out) >= limit:
            break
    return out


_STOP = {"the", "a", "an", "of", "to", "in", "for", "and", "or", "best", "how", "what", "is", "on", "with"}
_PAGE_HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}


def parse_ddg(page: str, limit: int = 8) -> list[dict]:
    """DuckDuckGo's html.duckduckgo.com results (links are wrapped as /l/?uddg=<url>)."""
    out = []
    for blk in page.split('class="result__a"')[1:]:
        m = re.search(r'href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        href = html.unescape(m.group(1))
        real = (parse_qs(urlparse(href).query).get("uddg") or [href])[0]
        sn = re.search(r'class="result__snippet"[^>]*>(.*?)</(?:a|td|div)>', blk, re.S)
        out.append({"title": _clean(m.group(2)), "url": real, "snippet": _clean(sn.group(1)) if sn else ""})
        if len(out) >= limit:
            break
    return out


def parse_mojeek(page: str, limit: int = 8) -> list[dict]:
    out = []
    for blk in page.split('<li class="r')[1:]:
        m = re.search(r'<a[^>]*class="title"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S) or \
            re.search(r'<a[^>]*href="([^"]+)"[^>]*class="title"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        sn = re.search(r'<p class="s">(.*?)</p>', blk, re.S)
        out.append({"title": _clean(m.group(2)), "url": html.unescape(m.group(1)), "snippet": _clean(sn.group(1)) if sn else ""})
        if len(out) >= limit:
            break
    return out


def relevant(query: str, results: list[dict]) -> bool:
    """Bing answers requests it distrusts (datacenter / odd regions) with an empty page or with unrelated
    stock results (homepages, a local weather page). Real results mention the query's words somewhere."""
    words = {w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2 and w not in _STOP}
    if not words:
        return bool(results)
    hit = 0
    for r in results:
        text = f"{r['title']} {r['snippet']} {r['url']}".lower()
        if sum(w in text for w in words) >= min(2, len(words)):
            hit += 1
    return hit >= max(1, len(results) // 3)


async def _brave_api(c: httpx.AsyncClient, query: str, limit: int) -> list[dict]:
    key = os.environ.get("BRAVE_API_KEY", "")
    if not key:
        return []
    r = await c.get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": limit},
                    headers={"X-Subscription-Token": key, "Accept": "application/json"})
    r.raise_for_status()
    return [{"title": _clean(x.get("title", "")), "url": x.get("url", ""), "snippet": _clean(x.get("description", ""))}
            for x in (r.json().get("web") or {}).get("results", [])[:limit]]


async def _html_engine(c: httpx.AsyncClient, url: str, parser, **kw) -> list[dict]:
    r = await c.get(url, **kw)
    if r.status_code != 200:   # DuckDuckGo answers 202 + a bot-check page
        return []
    return parser(r.text)


SEARCH_HOST = os.environ.get("JARVIS_SEARCH_SSH_HOST", "hetzner-small")


async def _via_host(url: str, params: dict | None = None) -> tuple[int, str]:
    """GET a page by running curl on SEARCH_HOST over ssh (a non-Uzbek address the engines don't block).
    Nothing is installed or left running there; nothing listens, so it is not reachable from outside."""
    if not SEARCH_HOST:
        return 0, ""
    cmd = ["curl", "-s", "-4", "-m", "20", "-A", UA, "-H", "Accept-Language: en-US,en;q=0.9",
           "-w", "\n%{http_code}", "-G", url]
    for k, v in (params or {}).items():
        cmd += ["--data-urlencode", f"{k}={v}"]
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SEARCH_HOST, shlex.join(cmd),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 35)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    body, _, code = out.decode("utf-8", "replace").rpartition("\n")
    return (int(code) if code.strip().isdigit() else 0), body


CLAUDE_MODEL = os.environ.get("JARVIS_SEARCH_MODEL", "claude-haiku-5-5")
CLAUDE_TIMEOUT = 90
_CLAUDE_PROMPT = (
    "Use the WebSearch tool to search the web for: {query}\n"
    "Reply with ONLY a JSON array of up to {limit} objects {{\"title\", \"url\", \"snippet\"}} taken from the real "
    "search results (one short factual sentence of snippet each). Never invent a URL. No other text. "
    "If the search returns nothing, reply [].")


def parse_claude_results(text: str, limit: int = 8) -> list[dict]:
    m = re.search(r"\[.*\]", text or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else []
    except json.JSONDecodeError:
        return []
    out = []
    for x in data if isinstance(data, list) else []:
        if isinstance(x, dict) and str(x.get("url", "")).startswith(("http://", "https://")):
            out.append({"title": _clean(str(x.get("title", ""))), "url": str(x["url"]),
                        "snippet": _clean(str(x.get("snippet", "")))})
    return out[:limit]


async def _claude_search(query: str, limit: int) -> list[dict]:
    """One-shot `claude -p` allowed only the built-in WebSearch tool: the search runs on Anthropic's side, so
    this server's address doesn't matter. Uses the shared Claude login (no extra key, no extra charge)."""
    import shutil
    if not shutil.which("claude"):
        return []
    try:
        from core import accounts
        accounts.apply_claude_token()
    except Exception:
        pass
    proc = await asyncio.create_subprocess_exec(
        "claude", "-p", _CLAUDE_PROMPT.format(query=json.dumps(query), limit=limit), "--model", CLAUDE_MODEL,
        "--setting-sources", "", "--strict-mcp-config", "--tools", "WebSearch", "--allowedTools", "WebSearch",
        "--no-session-persistence", "--output-format", "json", cwd="/tmp",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), CLAUDE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    env = json.loads(out)
    if env.get("is_error"):
        raise RuntimeError(str(env.get("result") or env.get("api_error") or "error")[:120])
    return parse_claude_results(env.get("result") or "", limit)


async def _ddg_via_host(query: str, limit: int) -> list[dict]:
    code, body = await _via_host("https://html.duckduckgo.com/html/", {"q": query})
    return parse_ddg(body, limit) if code == 200 else []


async def search(query: str, limit: int = 8) -> str:
    """Try a keyed API if configured, then DuckDuckGo fetched from SEARCH_HOST (non-Uzbek address), then Bing, DuckDuckGo and Mojeek. An engine only counts when its
    results actually relate to the query, so a distrusted request falls through to the next engine
    instead of ending as "No results." or a page of unrelated homepages."""
    query = query.strip()
    if not query:
        return "Nothing to search for."
    q = quote_plus(query)
    engines = [
        ("Brave API", lambda c: _brave_api(c, query, limit)),
        ("Claude WebSearch", lambda c: _claude_search(query, limit)),
        (f"DuckDuckGo via {SEARCH_HOST}", lambda c: _ddg_via_host(query, limit)),
        ("Bing", lambda c: _html_engine(c, f"https://www.bing.com/search?q={q}&setlang=en", lambda t: parse_results(t, limit))),
        ("DuckDuckGo", lambda c: _html_engine(c, "https://html.duckduckgo.com/html/", lambda t: parse_ddg(t, limit),
                                              params={"q": query})),
        ("Mojeek", lambda c: _html_engine(c, f"https://www.mojeek.com/search?q={q}", lambda t: parse_mojeek(t, limit))),
    ]
    tried = []
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=_PAGE_HEADERS) as c:
        for name, run in engines:
            try:
                results = await run(c)
            except Exception as e:
                if name != "Brave API":
                    tried.append(f"{name}: {type(e).__name__}")
                log.warning("web_search engine %s failed: %r", name, e)
                continue
            if name in ("Brave API", "Claude WebSearch") and results:
                return _format(results)
            if results and relevant(query, results):
                return _format(results)
            if name != "Brave API":
                tried.append(f"{name}: {'unrelated results' if results else 'nothing'}")
    return ("Web search is unavailable from this server right now (" + "; ".join(tried) + "). That does NOT mean "
            "nothing exists; the search engines refuse this server's address. Tell Sanjar plainly instead of guessing.")


def _format(results: list[dict]) -> str:
    return "\n\n".join(f"{i}. {x['title']}\n{x['url']}\n{x['snippet']}" for i, x in enumerate(results, 1))


def _public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    return all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


def html_to_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", page)
    page = re.sub(r"(?i)<(br|/p|/div|/li|/h\d|/tr)[^>]*>", "\n", page)
    text = html.unescape(re.sub(r"<[^>]+>", " ", page))
    lines = (re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.split("\n"))
    return "\n".join(ln for ln in lines if ln)


async def fetch(url: str) -> str:
    url = url.strip()
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return "Only http(s) addresses can be fetched."
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, headers={"User-Agent": UA}) as c:
            for _ in range(5):   # follow redirects by hand so every hop is checked
                host = urlparse(url).hostname or ""
                if not await asyncio.to_thread(_public, host):
                    return "Refused: that address is not on the public internet."
                async with c.stream("GET", url) as r:
                    if r.is_redirect and r.headers.get("location"):
                        url = str(httpx.URL(url).join(r.headers["location"]))
                        continue
                    if r.status_code >= 400:
                        return f"Fetch failed: HTTP {r.status_code}"
                    body = b""
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_FETCH_BYTES:
                            break
                    ctype = r.headers.get("content-type", "")
                    enc = r.encoding or "utf-8"
                break
            else:
                return "Fetch failed: too many redirects."
    except Exception as e:
        return f"Fetch failed: {e}"
    text = body.decode(enc, "replace")
    if "html" in ctype or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        text = html_to_text(text)
    return text[:MAX_TEXT] + ("\n[cut]" if len(text) > MAX_TEXT else "")
