"""The tool servers answer only a caller holding this start's key: without it any local process could use them."""
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from core import tools

app = Starlette(routes=[Route("/mcp", lambda req: PlainTextResponse("in"), methods=["GET", "POST"])])


def test_no_key_no_tools():
    client = TestClient(tools.keyed(app))
    assert client.post("/mcp").status_code == 401
    assert client.post("/mcp", headers={"Authorization": "Bearer guess"}).status_code == 401
    assert client.post("/mcp?key=guess").status_code == 401


def test_the_key_works_as_header_or_in_the_url():
    client = TestClient(tools.keyed(app))
    assert client.post("/mcp", headers={"Authorization": f"Bearer {tools.TOOLS_KEY}"}).text == "in"
    assert client.post(f"/mcp?key={tools.TOOLS_KEY}").text == "in"
