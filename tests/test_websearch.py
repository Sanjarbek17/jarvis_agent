import asyncio

from core import websearch

PAGE = ('<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?p=x&amp;u=a1aHR0cHM6Ly93d3cucHl0aG9uLm9yZy8&amp;ntb=1">'
        'Welcome to <strong>Python.org</strong></a></h2><p class="b_lineclamp2">The mission &amp; more'
        '<a class="b_algoReadMore" href="x">Read more</a></p></li>')


def test_parse_results_decodes_real_url():
    r = websearch.parse_results(PAGE)
    assert r == [{"title": "Welcome to Python.org", "url": "https://www.python.org/", "snippet": "The mission & more"}]


def test_fetch_refuses_private_and_bad_schemes():
    assert "Refused" in asyncio.run(websearch.fetch("http://127.0.0.1:8000/"))
    assert "Only http" in asyncio.run(websearch.fetch("file:///etc/passwd"))


def test_html_to_text_drops_scripts():
    assert websearch.html_to_text("<head><title>t</title></head><script>x()</script><p>Hi</p><p>there</p>") == "Hi\nthere"


def test_tools_registered():
    from core.tools import make_server
    names = {t.name for t in asyncio.run(make_server("Chat").list_tools())}
    assert {"web_search", "web_fetch"} <= names


def test_relevant_rejects_stock_results():
    junk = [{"title": "ChatGPT", "url": "https://chatgpt.com/", "snippet": "Continue with Google"},
            {"title": "OpenAI", "url": "https://openai.com/", "snippet": "Research"}]
    assert not websearch.relevant("best open source image to video model", junk)
    ok = [{"title": "Wan 2.1: open source image to video model", "url": "https://x.org/wan", "snippet": ""}]
    assert websearch.relevant("best open source image to video model", ok)


def test_parse_ddg():
    page = ('<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fpython.org%2F&amp;rut=1">'
            'Python <b>tutorial</b></a><a class="result__snippet" href="x">Learn it</a>')
    assert websearch.parse_ddg(page) == [{"title": "Python tutorial", "url": "https://python.org/", "snippet": "Learn it"}]


def test_search_falls_through_and_reports_block(monkeypatch):
    class R:
        status_code = 200
        text = '<li class="b_no">no results</li>'
    class C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, *a, **k):
            r = R(); r.status_code = 202 if "duckduckgo" in a[0] else 200; return r
    async def no_claude(*a, **k): return []
    async def no_host(*a, **k): return 0, ""
    monkeypatch.setattr(websearch.httpx, "AsyncClient", C)
    monkeypatch.setattr(websearch, "_claude_search", no_claude)  # keep the test offline: no real claude / ssh
    monkeypatch.setattr(websearch, "_via_host", no_host)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    out = asyncio.run(websearch.search("best open source image to video model"))
    assert "unavailable" in out and "Bing: nothing" in out and out != "No results."


def test_search_uses_ssh_host_first(monkeypatch):
    page = ('<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fhf.co%2Fm">Image to video models</a>'
            '<a class="result__snippet" href="x">open source image to video model list</a>')
    seen = {}
    async def fake(url, params=None):
        seen["url"], seen["params"] = url, params
        return 200, page
    async def no_claude(*a, **k): return []
    monkeypatch.setattr(websearch, "_claude_search", no_claude)  # no real claude on the shared login (ticket b971ba26)
    monkeypatch.setattr(websearch, "_via_host", fake)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    out = asyncio.run(websearch.search("open source image to video model"))
    assert "https://hf.co/m" in out and seen["params"] == {"q": "open source image to video model"}


def test_via_host_quotes_the_query(monkeypatch):
    captured = {}
    class P:
        async def communicate(self): return b"body\n200", b""
    async def fake_exec(*a, **k):
        captured["a"] = a; return P()
    monkeypatch.setattr(websearch.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(websearch, "SEARCH_HOST", "h")
    code, body = asyncio.run(websearch._via_host("https://x/", {"q": "a; rm -rf /"}))
    assert (code, body) == (200, "body") and "'q=a; rm -rf /'" in captured["a"][-1]


def test_parse_claude_results_keeps_only_real_urls():
    txt = 'Here: [{"title":"A","url":"https://a.com","snippet":"s"},{"title":"B","url":"nope"},"x"]'
    assert websearch.parse_claude_results(txt) == [{"title": "A", "url": "https://a.com", "snippet": "s"}]
    assert websearch.parse_claude_results("sorry") == []


def test_search_prefers_claude_websearch(monkeypatch):
    async def fake(q, n): return [{"title": "T", "url": "https://t.com", "snippet": "about the anything topic"}]
    monkeypatch.setattr(websearch, "_claude_search", fake)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    assert "https://t.com" in asyncio.run(websearch.search("anything topic"))


def test_relevant_rejects_hyphenated_skill_junk():
    junk = [{"title": "Instagram", "url": "https://www.instagram.com/?hl=en", "snippet": ""},
            {"title": "I - Wikipedia", "url": "https://en.wikipedia.org/wiki/I", "snippet": ""},
            {"title": "Kendrick Lamar - i (Official Video)", "url": "https://www.youtube.com/watch?v=8aShfolR6w8", "snippet": ""}]
    assert not websearch.relevant("i-have-adhd", junk)
