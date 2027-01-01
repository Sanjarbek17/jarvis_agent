"""Tests for preserving Jarvis app and web sessions across cluster failovers (ticket 0f1eceb0)."""
import asyncio
import hashlib
import json
import pathlib
import shutil
import subprocess
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient

from core import appserver, cluster, state_sync
from scripts import node_agent


def _patch_cluster_dirs(monkeypatch, tmp_path: pathlib.Path, node: str = "namangan"):
    var_dir = tmp_path / "var"
    state_dir = var_dir / "state"
    cfg_dir = tmp_path / "config"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(state_sync, "VAR", var_dir)
    monkeypatch.setattr(cluster, "STATE", state_dir)
    monkeypatch.setattr(state_sync, "STATE", state_dir)
    monkeypatch.setattr(state_sync, "HERE", tmp_path)
    monkeypatch.setattr(cluster, "LEASE_FILE", state_dir / "cluster_lease.json")
    monkeypatch.setattr(cluster, "LOCAL_FILE", state_dir / "cluster_local.json")
    monkeypatch.setattr(cluster, "NODE_NAME", node)
    monkeypatch.setattr(cluster, "IS_MAC", node == "mac")
    return var_dir, state_dir, cfg_dir


def _hash(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def test_unpack_state_merges_app_sessions_without_wiping_local(tmp_path, monkeypatch):
    src_root = tmp_path / "src"
    _, src_state, _ = _patch_cluster_dirs(monkeypatch, src_root, "namangan")
    h1 = _hash("phone-session")
    h_shared = _hash("shared-session")
    (src_state / "app_sessions.json").write_text(json.dumps({
        h1: {"device": "Redmi", "created": 100.0, "used": 120.0, "from": "1.1.1.1"},
        h_shared: {"device": "Chrome", "created": 90.0, "used": 150.0, "from": "2.2.2.2"},
    }))

    blob, _ = state_sync.pack_state(cluster.NODE_NAME, cluster.tier_of(), seq=1, state_ts=1000.0)

    dst_root = tmp_path / "dst"
    _, dst_state, _ = _patch_cluster_dirs(monkeypatch, dst_root, "andijon")
    h2 = _hash("web-session")
    (dst_state / "app_sessions.json").write_text(json.dumps({
        h2: {"device": "Website: Safari on Mac", "created": 110.0, "used": 130.0, "from": "3.3.3.3"},
        h_shared: {"device": "Chrome", "created": 95.0, "used": 110.0, "mac_known": 99.0, "from": "2.2.2.2"},
    }))

    state_sync.unpack_state(blob)
    merged = json.loads((dst_state / "app_sessions.json").read_text())
    assert h1 in merged
    assert h2 in merged
    assert merged[h_shared]["created"] == 90.0
    assert merged[h_shared]["used"] == 150.0
    assert merged[h_shared]["mac_known"] == 99.0


def test_empty_or_corrupt_incoming_sessions_never_wipe_local(tmp_path, monkeypatch):
    target = tmp_path / "app_sessions.json"
    h1 = _hash("keep-me")
    target.write_text(json.dumps({h1: {"device": "Redmi", "created": 100.0, "used": 100.0}}))

    appserver.merge_sessions_from_bytes(b"{}", target_path=target)
    assert h1 in json.loads(target.read_text())

    appserver.merge_sessions_from_bytes(b"not-json", target_path=target)
    assert h1 in json.loads(target.read_text())


def test_logout_and_logoutall_revocations_survive_cluster_merges(tmp_path, monkeypatch):
    sess_a = tmp_path / "node_a_sessions.json"
    sess_b = tmp_path / "node_b_sessions.json"
    monkeypatch.setattr(appserver, "SESSIONS", sess_a)
    monkeypatch.setattr(appserver, "CHATS", tmp_path / "chats")
    appserver._code.clear()
    appserver._code_times.clear()

    h_a = _hash("tok-a")
    h_b = _hash("tok-b")
    now = time.time()
    sess_a.write_text(json.dumps({
        h_a: {"device": "Phone", "created": now - 20, "used": now - 10},
        h_b: {"device": "Web", "created": now - 20, "used": now - 10},
    }))
    sess_b.write_text(sess_a.read_text())

    client = TestClient(appserver.app)
    # Single logout on Node A revokes tok-a and returns revoked=True when reused
    assert client.post("/api/logout", headers={"Authorization": "Bearer tok-a"}).json() == {"ok": True}
    r_revoked = client.get("/api/projects", headers={"Authorization": "Bearer tok-a"})
    assert r_revoked.status_code == 401 and r_revoked.json().get("revoked") is True

    # Unknown token does NOT claim revoked=True
    r_unknown = client.get("/api/projects", headers={"Authorization": "Bearer never-existed"})
    assert r_unknown.status_code == 401 and not r_unknown.json().get("revoked")

    # Merging Node B (which still had tok-a) into Node A must NOT resurrect tok-a, while keeping tok-b
    appserver.merge_sessions_from_bytes(sess_b.read_bytes(), target_path=sess_a)
    merged_a = json.loads(sess_a.read_text())
    assert h_a not in merged_a
    assert h_b in merged_a

    # Merging Node A into Node B removes tok-a on Node B too
    appserver.merge_sessions_from_bytes(sess_a.read_bytes(), target_path=sess_b)
    merged_b = json.loads(sess_b.read_text())
    assert h_a not in merged_b
    assert h_b in merged_b

    # /logoutall on Node A revokes tok-b as well
    assert appserver.end_all_sessions() == 1
    assert appserver.load_sessions() == {}
    r_all = client.get("/api/projects", headers={"Authorization": "Bearer tok-b"})
    assert r_all.status_code == 401 and r_all.json().get("revoked") is True

    # Merging old Node B snapshot into Node A must NOT resurrect tok-b
    appserver.merge_sessions_from_bytes(sess_b.read_bytes(), target_path=sess_a)
    assert appserver._extract_sessions(json.loads(sess_a.read_text())) == {}

    # A new login created AFTER /logoutall survives merges with the revocation record
    h_new = _hash("tok-new")
    later = time.time() + 10
    sess_b.write_text(json.dumps({
        h_new: {"device": "NewPhone", "created": later, "used": later},
    }))
    appserver.merge_sessions_from_bytes(sess_b.read_bytes(), target_path=sess_a)
    assert h_new in appserver.load_sessions()


def test_node_agent_cluster_sessions_endpoints_and_peer_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CLUSTER_TOKEN", "cluster-secret")
    monkeypatch.setenv("JARVIS_NODE_URLS", json.dumps({"andijon": "https://node-andijon.invalid"}))
    monkeypatch.setattr(cluster, "NODE_NAME", "namangan")

    local_sessions = tmp_path / "namangan_sessions.json"
    peer_sessions = tmp_path / "andijon_sessions.json"
    h_local = _hash("local-tok")
    h_peer = _hash("peer-tok")
    local_sessions.write_text(json.dumps({h_local: {"device": "Mac", "created": 100.0, "used": 100.0}}))
    peer_sessions.write_text(json.dumps({h_peer: {"device": "Redmi", "created": 200.0, "used": 200.0}}))

    monkeypatch.setattr(appserver, "SESSIONS", local_sessions)

    # Build a node_agent app backed by peer_sessions when serving HTTP
    ops = node_agent.ClusterOps(
        node_name="andijon",
        is_jarvis_running=lambda: False,
        start_jarvis=lambda: True,
        stop_jarvis=lambda: True,
        has_session=lambda: True,
        check_internet=lambda: True,
    )
    agent_app = node_agent.build_app(ops)

    async def _exercise():
        # Point appserver.SESSIONS at peer_sessions inside ASGI calls to simulate the remote peer
        transport = httpx.ASGITransport(app=agent_app)

        class _PeerProxyClient(httpx.AsyncClient):
            async def request(self, method, url, **kwargs):
                orig = appserver.SESSIONS
                appserver.SESSIONS = peer_sessions
                try:
                    return await super().request(method, url, **kwargs)
                finally:
                    appserver.SESSIONS = orig

        async with _PeerProxyClient(transport=transport, base_url="https://node-andijon.invalid") as client:
            # Unauthorized fails
            unauth = await client.get("/cluster/sessions")
            assert unauth.status_code == 401

            # Harvest from peer merges peer-tok into local_sessions
            await cluster.harvest_sessions_from_peers(client=client)
            assert h_peer in json.loads(local_sessions.read_text())
            assert h_local in json.loads(local_sessions.read_text())

            # Push to peer merges local-tok into peer_sessions
            pushed = await cluster.push_sessions_to_peers(client=client)
            assert pushed == ["andijon"]
            peer_data = json.loads(peer_sessions.read_text())
            assert h_local in peer_data and h_peer in peer_data

    asyncio.run(_exercise())


def _run_web_js(cases_js: str) -> dict:
    node = shutil.which("node")
    assert node, "node is needed to test web/app.js"
    app_js = pathlib.Path(appserver.__file__).resolve().parent.parent / "web" / "app.js"
    script = f"""
const fs = require('fs');
const vm = require('vm');

class El {{
  constructor(tag) {{
    this.tagName = tag;
    this.attrs = {{}};
    this.style = {{}};
    this.dataset = {{}};
    this.className = '';
    this.classList = {{ add() {{}}, remove() {{}}, toggle() {{}}, contains() {{ return false; }} }};
    this.children = [];
    this.listeners = {{}};
  }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k]; }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }}
  set textContent(v) {{ this.children = [String(v || '')]; }}
  get textContent() {{ return this.children.map(c => typeof c === 'string' ? c : c.textContent).join(''); }}
  append(...kids) {{ this.children.push(...kids.filter(k => k != null)); }}
  replaceChildren(...kids) {{ this.children = kids.filter(k => k != null); }}
  remove() {{ this.removed = true; }}
  querySelector() {{ return null; }}
  focus() {{}}
}}

let nowMs = 100000;
const storage = new Map([['jarvis.session', 'saved-session-token']]);
const elements = new Map([['root', new El('div')], ['toasts', new El('div')]]);
const bodyEl = new El('body');
let loginCount = 0;

function mkRes(status, bodyObj = {{}}) {{
  const text = JSON.stringify(bodyObj);
  return {{
    ok: status >= 200 && status < 300,
    status,
    headers: {{ get: () => null }},
    clone() {{ return mkRes(status, bodyObj); }},
    async json() {{ return JSON.parse(text); }},
  }};
}}

let fetchHandler = async () => mkRes(200, []);

const ctx = {{
  console, Math, Number, String, Array, Set, Map, JSON, RegExp, Object, Error, Promise, URLSearchParams,
  encodeURIComponent, decodeURIComponent,
  Date: {{ now: () => nowMs }},
  setTimeout: (fn, _ms) => {{ fn(); return 1; }},
  clearTimeout() {{}},
  setInterval: () => 1,
  clearInterval() {{}},
  localStorage: {{
    getItem: k => storage.has(k) ? storage.get(k) : null,
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  }},
  navigator: {{ userAgent: 'Chrome', mediaDevices: null }},
  location: {{ hash: '#/' }},
  window: {{ isSecureContext: true, addEventListener() {{}} }},
  document: {{
    hidden: false, title: 'Jarvis', body: bodyEl,
    createElement: tag => new El(tag),
    createElementNS: (_, tag) => new El(tag),
    createDocumentFragment: () => new El('#fragment'),
    getElementById: id => elements.get(id) || (id === 'offline' ? bodyEl.children.find(c => c.attrs?.id === 'offline' && !c.removed) || null : null),
    querySelector: () => null,
    addEventListener() {{}},
  }},
  fetch: (...args) => fetchHandler(...args),
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(app_js))}, 'utf8'), ctx);
const origShowLogin = ctx.showLogin;
ctx.showLogin = () => {{ loginCount++; return origShowLogin(); }};

(async () => {{
  {cases_js}
}})().then(
  out => console.log(JSON.stringify(out)),
  err => {{ console.error(err); process.exit(1); }}
);
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_web_preserves_session_on_transient_401_and_recovers():
    out = _run_web_js("""
    let calls = 0;
    fetchHandler = async (path) => {
      calls++;
      // First 4 calls return transient 401 (no revoked:true), then failover finishes and returns 200
      if (calls <= 4) return mkRes(401, { error: 'unauthorized', login: true });
      if (path === '/api/projects') return mkRes(200, [{ name: 'General', about: '' }]);
      return mkRes(200, []);
    };

    // showApp hits transient 401 (initial + retry = 2 calls), preserves saved session!
    await ctx.showApp();
    const keptAfterFirst = storage.get('jarvis.session');
    const loginAfterFirst = loginCount;

    // 5s later, another poll hits transient 401 (calls 3 & 4), still inside 20s grace window
    nowMs += 5000;
    await ctx.pollProjects();
    const keptAfterSecond = storage.get('jarvis.session');

    // 3s later, failover finishes -> 200 recovers projects and resets failure tracking
    nowMs += 3000;
    await ctx.pollProjects();
    return {
      keptAfterFirst,
      loginAfterFirst,
      keptAfterSecond,
      keptAfterRecovery: storage.get('jarvis.session'),
      loginAfterRecovery: loginCount,
      projectsLoaded: ctx.eval ? null : undefined,
      hasOfflineBanner: !!ctx.document.getElementById('offline'),
    };
    """)
    assert out["keptAfterFirst"] == "saved-session-token"
    assert out["loginAfterFirst"] == 0
    assert out["keptAfterSecond"] == "saved-session-token"
    assert out["keptAfterRecovery"] == "saved-session-token"
    assert out["loginAfterRecovery"] == 0
    assert out["hasOfflineBanner"] is False


def test_web_logs_out_immediately_on_revoked_and_eventually_on_persistent_401():
    out = _run_web_js("""
    // Case 1: explicit revoked=true clears session immediately
    fetchHandler = async () => mkRes(401, { error: 'unauthorized', login: true, revoked: true });
    let err1 = null;
    try { await ctx.api('/api/projects'); } catch (e) { err1 = e.status; }
    const afterRevoked = {
      status: err1,
      stored: ctx.localStorage.getItem('jarvis.session'),
      logins: loginCount,
    };

    // Case 2: persistent unknown-token 401 clears session after >= 3 checks and >= 20s grace window
    storage.set('jarvis.session', 'stale-token');
    vm.runInContext("session = 'stale-token'; resetAuthFailures();", ctx);
    fetchHandler = async () => mkRes(401, { error: 'unauthorized', login: true });

    try { await ctx.api('/api/projects'); } catch {}
    const afterCheck1 = ctx.localStorage.getItem('jarvis.session');
    nowMs += 10000;
    try { await ctx.api('/api/projects'); } catch {}
    const afterCheck2 = ctx.localStorage.getItem('jarvis.session');
    nowMs += 11000;
    try { await ctx.api('/api/projects'); } catch {}
    const afterCheck3 = ctx.localStorage.getItem('jarvis.session');

    return {
      afterRevoked,
      afterCheck1,
      afterCheck2,
      afterCheck3,
      finalLogins: loginCount,
      hasOfflineBanner: !!ctx.document.getElementById('offline'),
    };
    """)
    assert out["afterRevoked"] == {"status": 401, "stored": None, "logins": 1}
    assert out["afterCheck1"] == "stale-token"
    assert out["afterCheck2"] == "stale-token"
    assert out["afterCheck3"] is None
    assert out["finalLogins"] == 2
    assert out["hasOfflineBanner"] is False
