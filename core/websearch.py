"""Jarvis's own web search and page fetch. Runs in the Jarvis process (the server), never on the Mac.

search(): Bing's HTML results page, parsed (no API key). fetch(): downloads a page and returns its text.
fetch refuses addresses on private networks so the brain can't be pointed at the server's own services.
"""
import asyncio
import base64
import html
import ipaddress
import re
import socket
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx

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


async def search(query: str, limit: int = 8) -> str:
    query = query.strip()
    if not query:
        return "Nothing to search for."
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as c:
            r = await c.get(f"https://www.bing.com/search?q={quote_plus(query)}&setlang=en")
            r.raise_for_status()
    except Exception as e:
        return f"Web search failed: {e}"
    results = parse_results(r.text, limit)
    if not results:
        return "No results."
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
