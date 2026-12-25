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
