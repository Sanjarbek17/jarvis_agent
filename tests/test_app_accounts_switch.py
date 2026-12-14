"""Ticket 984496e8, ff9f2959: the website switches account / engine and hides the active account from All accounts."""
import shutil
import subprocess

import pytest
from starlette.testclient import TestClient

from core import appserver, accounts, chatcmd, config

AUTH = {"Authorization": "Bearer home-token"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("APP_TOKEN", "home-token")
    sent = []

    async def fake_execute(text):
        sent.append(text)
        return "✅ done"

    monkeypatch.setattr(chatcmd, "execute", fake_execute)
    monkeypatch.setattr(accounts, "resolve_account",
                        lambda spec, store=None: ("b@x.com", "") if spec in ("2", "b@x.com") else ("", "unknown"))
    return TestClient(appserver.app), sent


def test_needs_login(client):
    c, _ = client
    assert c.post("/api/accounts/switch", json={"engine": "claude"}).status_code in (401, 403)


def test_switch_account_and_engine(client):
    c, sent = client
    assert c.post("/api/accounts/switch", json={"account": "2"}, headers=AUTH).json() == {"reply": "✅ done", "ok": True}
    c.post("/api/accounts/switch", json={"engine": "claude"}, headers=AUTH)
    c.post("/api/accounts/switch", json={"engine": "auto"}, headers=AUTH)
    assert sent == ["/account b@x.com", "/claude", "/engine auto"]


def test_bad_requests(client):
    c, sent = client
    assert c.post("/api/accounts/switch", json={"account": "nope"}, headers=AUTH).status_code == 400
    assert c.post("/api/accounts/switch", json={"engine": "x"}, headers=AUTH).status_code == 400
    assert sent == []


def test_accounts_card_does_not_duplicate_active_account():
    node = shutil.which("node")
    assert node, "node is needed to run web/app.js checks"
    script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");

function makeNode(tag) {
  return {
    tagName: tag.toUpperCase(),
    className: "",
    textContent: "",
    style: {},
    children: [],
    dataset: {},
    classList: { add() {}, remove() {}, toggle() {} },
    addEventListener() {},
    setAttribute(k, v) { this[k] = v; },
    append(...kids) {
      for (const k of kids) {
        if (k == null || k === false) continue;
        this.children.push(typeof k === "string" ? { textContent: k, children: [] } : k);
      }
    },
    replaceChildren(...kids) { this.children = []; this.append(...kids); },
    querySelectorAll() { return []; },
  };
}
function collectText(el) {
  if (!el) return "";
  return (el.textContent || "") + (el.children || []).map(collectText).join(" ");
}

const sandbox = {
  console, Math, Date, JSON, Array, Object, Boolean, String, Number, Set, Map,
  encodeURIComponent, decodeURIComponent,
  window: { isSecureContext: false, addEventListener() {}, location: { hash: "#/workers" } },
  navigator: {},
  location: { hash: "#/workers" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  document: {
    hidden: false,
    body: makeNode("body"),
    addEventListener() {},
    getElementById: () => makeNode("div"),
    createElement: makeNode,
    createTextNode: (t) => ({ textContent: String(t), children: [] }),
  },
  setInterval: () => 1,
  clearInterval() {},
  setTimeout: () => 1,
  clearTimeout() {},
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
};
vm.runInNewContext(src, sandbox);

const base = {
  claude_account: "sanjar@claude.ai",
  limits: {
    claude_account: "sanjar@claude.ai",
    claude_org: "Humanola",
    claude: { remaining: 0.8, weekly_remaining: 0.6 },
    gemini: { remaining: 0.7, weekly_remaining: 0.5 },
  },
  accounts: [
    { email: "a@x.com", active: false, limited: false, quota_5h_remaining: 1.0, quota_weekly_remaining: 0.4 },
    { email: "b@x.com", active: true, limited: false, quota_5h_remaining: 0.7, quota_weekly_remaining: 0.5 },
    { email: "c@x.com", active: false, limited: true, limited_until: 1800000000, quota_5h_remaining: 0.0, quota_weekly_remaining: 0.9 },
  ],
};

// When Gemini b@x.com is active, All accounts omits b@x.com instead of duplicating it.
const gemCard = sandbox.accountsCard({ ...base, active_engine: "antigravity", active_account: "b@x.com" });
const gemRows = gemCard.children.filter(c => (c.className || "").includes("acct-row")).map(collectText);
if (gemRows.length !== 3) throw new Error("Expected 3 rows when Gemini active, got: " + JSON.stringify(gemRows));
if (gemRows.some(r => r.includes("b@x.com"))) throw new Error("Active Gemini account duplicated: " + JSON.stringify(gemRows));
if (!gemRows[0].includes("sanjar@claude.ai") || !gemRows[1].includes("a@x.com") || !gemRows[2].includes("c@x.com")) {
  throw new Error("Unexpected Gemini rows: " + JSON.stringify(gemRows));
}

// When Claude is active, All accounts omits Claude and keeps all Gemini accounts (marking Selected).
const clCard = sandbox.accountsCard({ ...base, active_engine: "claude", active_account: "sanjar@claude.ai" });
const clRows = clCard.children.filter(c => (c.className || "").includes("acct-row")).map(collectText);
if (clRows.length !== 3) throw new Error("Expected 3 rows when Claude active, got: " + JSON.stringify(clRows));
if (clRows.some(r => r.includes("sanjar@claude.ai"))) throw new Error("Active Claude account duplicated: " + JSON.stringify(clRows));
if (!clRows[1].includes("b@x.com") || !clRows[1].includes("Selected")) {
  throw new Error("Expected b@x.com marked Selected when Claude active: " + JSON.stringify(clRows));
}

// When only one active account exists and no others, All accounts is omitted.
const onlyOne = sandbox.accountsCard({
  active_engine: "antigravity",
  active_account: "b@x.com",
  limits: {},
  accounts: [{ email: "b@x.com", active: true, limited: false }],
});
if (onlyOne !== null) throw new Error("Expected null when no other accounts exist");

// Ticket 284d5e2e: expired 5h reading shows "5h: Reset" instead of red 0% bar next to Available,
// active 0% reading marks Limited + updates readyCount, and Weekly shows reset time.
const nowSec = Math.floor(Date.now() / 1000);
const mismatchData = {
  active_engine: "antigravity",
  active_account: "active@x.com",
  limits: {
    claude_account: "sanjar@claude.ai",
    claude_org: "Humanola",
    claude: { remaining: 0.9, weekly_remaining: 0.76, weekly_resets_str: "Sun 02:00" },
    gemini: { remaining: 1.0, weekly_remaining: 1.0 },
  },
  accounts: [
    { email: "active@x.com", active: true, limited: false, quota_5h_remaining: 1.0, quota_weekly_remaining: 1.0, quota_weekly_resets_at: nowSec + 86400 * 3 },
    { email: "stale@x.com", active: false, limited: false, quota_5h_remaining: 0.0, quota_5h_resets_at: nowSec - 3600, quota_weekly_remaining: 0.53, quota_weekly_resets_at: nowSec + 86400 * 2 },
    { email: "zero@x.com", active: false, limited: false, quota_5h_remaining: 0.0, quota_5h_resets_at: nowSec + 3600, quota_weekly_remaining: 0.62, quota_weekly_resets_at: nowSec + 86400 * 4 },
  ],
};
const mCard = sandbox.accountsCard(mismatchData);
const mRows = mCard.children.filter(c => (c.className || "").includes("acct-row")).map(collectText);
if (!mRows[0].includes("Weekly: 76% left · resets Sun 02:00")) {
  throw new Error("Expected Claude weekly reset time: " + mRows[0]);
}
if (!mRows[1].includes("Available") || mRows[1].includes("0% left") || !mRows[1].includes("5h: Reset") || !mRows[1].includes("Weekly: 53% left · resets ")) {
  throw new Error("Expected stale@x.com Available + 5h: Reset + weekly reset: " + mRows[1]);
}
if (!mRows[2].includes("Limited · until") || !mRows[2].includes("5h: 0% left") || !mRows[2].includes("Weekly: 62% left · resets ")) {
  throw new Error("Expected zero@x.com Limited + 5h: 0% left + weekly reset: " + mRows[2]);
}
const statusCardText = collectText(sandbox.activeStatusCard(mismatchData));
if (!statusCardText.includes("2/3 available")) {
  throw new Error("Expected 2/3 available (zero@x.com excluded): " + statusCardText);
}
console.log("OK");
"""
    res = subprocess.run(
        [node, "-e", script, str(config.HERE / "web" / "app.js")],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert res.stdout.strip() == "OK"


def test_status_summary_expires_stale_5h_and_enforces_active_zero_quota(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(accounts, "ACCOUNTS_FILE", tmp_path / "agy_accounts.json")
    now = 1_800_000_000.0
    def _p(email: str) -> dict:
        return {"token": {"access_token": "tok"}, "id_token_email": email}

    accounts.save_store({
        "active_email": "active@x.com",
        "accounts": {
            "active@x.com": {
                "email": "active@x.com",
                "payload": _p("active@x.com"),
                "limited_until": 0.0,
                "quota_5h_remaining": 1.0,
                "quota_5h_resets_at": now + 10_000,
                "quota_weekly_remaining": 0.9,
                "quota_weekly_resets_at": now + 200_000,
            },
            # Expired 5h window: limited_until & quota_5h_resets_at are both in the past
            "stale@x.com": {
                "email": "stale@x.com",
                "payload": _p("stale@x.com"),
                "limited_until": now - 3600,
                "limit_reason": "worker_quota",
                "quota_5h_remaining": 0.0,
                "quota_5h_resets_at": now - 3600,
                "quota_weekly_remaining": 0.5307,
                "quota_weekly_resets_at": now + 300_000,
            },
            # Active 0% 5h window even if limited_until was not set
            "zero5h@x.com": {
                "email": "zero5h@x.com",
                "payload": _p("zero5h@x.com"),
                "limited_until": 0.0,
                "quota_5h_remaining": 0.0,
                "quota_5h_resets_at": now + 7200,
                "quota_weekly_remaining": 0.62,
                "quota_weekly_resets_at": now + 400_000,
            },
            # Active 0% weekly window even if limited_until expired early
            "zerowk@x.com": {
                "email": "zerowk@x.com",
                "payload": _p("zerowk@x.com"),
                "limited_until": now - 10,
                "quota_5h_remaining": 0.8,
                "quota_5h_resets_at": now + 5000,
                "quota_weekly_remaining": 0.0,
                "quota_weekly_resets_at": now + 150_000,
            },
            # Expired cooldown with no reset timestamp: must not stay 0% while Available
            "noreset@x.com": {
                "email": "noreset@x.com",
                "payload": _p("noreset@x.com"),
                "limited_until": now - 60,
                "quota_5h_remaining": 0.0,
                "quota_5h_resets_at": 0.0,
                "quota_weekly_remaining": 0.7,
                "quota_weekly_resets_at": now + 100_000,
            },
        },
    })
    by_email = {item["email"]: item for item in accounts.status_summary(now=now)}

    stale = by_email["stale@x.com"]
    assert stale["limited"] is False
    assert stale["quota_5h_remaining"] is None
    assert stale["quota_5h_reset"] is True
    assert stale["quota_weekly_remaining"] == 0.5307
    assert stale["quota_weekly_resets_at"] == now + 300_000

    z5 = by_email["zero5h@x.com"]
    assert z5["limited"] is True
    assert z5["limited_until"] == now + 7200
    assert z5["limit_reason"] == "5h"

    zw = by_email["zerowk@x.com"]
    assert zw["limited"] is True
    assert zw["limited_until"] == now + 150_000
    assert zw["limit_reason"] == "weekly"

    nr = by_email["noreset@x.com"]
    assert nr["limited"] is False
    assert nr["quota_5h_remaining"] is None

    monkeypatch.setattr(time, "time", lambda: now)
    line = chatcmd._format_account_line(1, stale)
    assert "5h: reset" in line and "weekly: 53% (resets " in line
