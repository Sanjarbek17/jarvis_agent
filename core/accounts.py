"""Automatic Antigravity (`agy`) account pool, OS credential switching, and cluster sync.

Tracks saved Google/Antigravity OAuth credentials in `var/state/agy_accounts.json`
(gitignored, mode 0600) and records which account was last applied on this specific host
in `var/state/agy_applied.json` (excluded from cluster state sync).

Security invariant: NEVER log, print, commit, or write raw tokens, refresh tokens,
id tokens, or base64 credential blobs to logs, tickets, or git. Only account emails,
timestamps, and quota percentages may appear in logs or status text.
"""
import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import AGY_CLI, IS_MAC, JARVIS_ENGINE, NODE_NAME, STATE

log = logging.getLogger("jarvis.accounts")

ACCOUNTS_FILE = STATE / "agy_accounts.json"
APPLIED_FILE = STATE / "agy_applied.json"

KEYCHAIN_SERVICE = "gemini"
KEYCHAIN_ACCOUNT = "antigravity"
# Newer Antigravity builds keep the login under this account name instead; read it first, and write
# every name that exists so whichever one the app uses sees a switch.
KEYCHAIN_ACCOUNTS = ("antigravity-unified", KEYCHAIN_ACCOUNT)
KEYRING_PREFIX = "go-keyring-base64:"

LINUX_TOKEN_PATHS: list[Path] = [
    Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
    Path.home() / ".gemini" / "jetski-standalone-oauth-token",
]

# A snap-installed `agy` sees a private HOME (~/snap/antigravity-cli/common), so it never reads
# ~/.gemini; the token must also be written inside the snap's own .gemini folder.
def snap_token_paths() -> list[Path]:
    """Token path inside the snap's private home, when `agy` is a snap (created on demand)."""
    if not Path("/snap/antigravity-cli").exists():
        return []
    return [Path.home() / "snap" / "antigravity-cli" / "common" / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"]


DEFAULT_COOLDOWN = 30 * 60
FIVE_HOURS = 5 * 3600
ONE_WEEK = 7 * 24 * 3600
PROBE_TIMEOUT = 20.0

LIMIT_TEXT = re.compile(
    r"hit your (\S+ )?limit|usage limit reached|out of (extra )?usage|"
    r"individual quota reached|MODEL_CAPACITY_EXHAUSTED|Allocation Quota Reached|"
    r"RESOURCE_EXHAUSTED|quota (exceeded|reached|exhausted)",
    re.I,
)

_generation = 0
_switch_lock: asyncio.Lock | None = None
_switch_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_lock() -> asyncio.Lock:
    """Return an asyncio.Lock bound to the currently running event loop."""
    global _switch_lock, _switch_lock_loop
    loop = asyncio.get_running_loop()
    if _switch_lock is None or _switch_lock_loop is not loop:
        _switch_lock = asyncio.Lock()
        _switch_lock_loop = loop
    return _switch_lock


def generation() -> int:
    """Monotonic counter bumped whenever this host switches its active account."""
    return _generation


def _bump_generation() -> int:
    global _generation
    _generation += 1
    return _generation


def _norm_email(email: str | None) -> str:
    return (email or "").strip().lower()


def _token_expiry_ts(payload: dict) -> float:
    """Parse token expiry ISO string to epoch seconds (0.0 if missing/invalid)."""
    tok = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(tok, dict):
        return 0.0
    exp = tok.get("expiry")
    if not exp or not isinstance(exp, str):
        return 0.0
    try:
        return datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _valid_payload(payload: object) -> bool:
    return (
        isinstance(payload, dict)
        and bool(_norm_email(payload.get("id_token_email")))
        and isinstance(payload.get("token"), dict)
        and bool(payload["token"])
    )


def _write_json_0600(path: Path, data: dict) -> None:
    """Atomically write JSON with 0600 permissions so credentials stay private."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    raw = json.dumps(data, separators=(",", ":"))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _read_json(path: Path, default: dict) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return dict(default)


def _decode_keyring_value(val: str) -> dict | None:
    text = (val or "").strip()
    if not text:
        return None
    if text.startswith(KEYRING_PREFIX):
        try:
            text = base64.b64decode(text[len(KEYRING_PREFIX):]).decode("utf-8")
        except Exception:
            return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if _valid_payload(data) else None


def _encode_keyring_value(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return KEYRING_PREFIX + base64.b64encode(raw).decode("ascii")


def read_os_credential() -> dict | None:
    """Read the active `agy` OAuth payload from OS Keychain (Mac) or token file (Linux)."""
    if IS_MAC:
        for acct in KEYCHAIN_ACCOUNTS:
            try:
                r = subprocess.run(
                    ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", acct, "-w"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if r.returncode == 0 and r.stdout.strip():
                    decoded = _decode_keyring_value(r.stdout)
                    if decoded:
                        return decoded
            except Exception as e:
                log.debug("macOS keychain read skipped/failed: %s", type(e).__name__)
    for path in LINUX_TOKEN_PATHS:
        if path.is_file():
            data = _read_json(path, {})
            if _valid_payload(data):
                return data
    return None


def write_os_credential(payload: dict) -> bool:
    """Write an `agy` OAuth payload to macOS Keychain and/or Linux token files."""
    if not _valid_payload(payload):
        return False
    wrote = False
    if IS_MAC:
        encoded = _encode_keyring_value(payload)
        # Pass the secret via stdin (`security -i`) so it never appears in process args (`ps`).
        # Omit `-T` so updating an existing item only modifies its password (`SecKeychainItemModifyContent`)
        # without calling `SecKeychainItemSetAccess` (which prompts SecurityAgent for ACL changes);
        # on creation `/usr/bin/security` is already trusted by default, matching `agy` (go-keyring).
        targets = [KEYCHAIN_ACCOUNT] + [
            a for a in KEYCHAIN_ACCOUNTS
            if a != KEYCHAIN_ACCOUNT and subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", a],
                capture_output=True, timeout=5).returncode == 0
        ]
        for acct in targets:
            cmd_line = f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {acct} -w {encoded}\n"
            try:
                r = subprocess.run(["security", "-i"], input=cmd_line, capture_output=True, text=True, timeout=20)
                if r.returncode == 0:
                    wrote = True
                else:
                    log.warning("macOS keychain update failed (rc=%s)", r.returncode)
            except Exception as e:
                log.warning("macOS keychain update error: %s", type(e).__name__)
        # Keep file fallback synced if it already exists on Mac
        if LINUX_TOKEN_PATHS[0].exists():
            with contextlib.suppress(OSError):
                _write_json_0600(LINUX_TOKEN_PATHS[0], payload)
                wrote = True
    else:
        primary = LINUX_TOKEN_PATHS[0]
        try:
            _write_json_0600(primary, payload)
            wrote = True
        except OSError as e:
            log.warning("failed writing token file %s: %s", primary, e)
        for extra in LINUX_TOKEN_PATHS[1:]:
            if extra.exists():
                with contextlib.suppress(OSError):
                    _write_json_0600(extra, payload)
        for snap_tok in snap_token_paths():
            with contextlib.suppress(OSError):
                _write_json_0600(snap_tok, payload)
    return wrote


def _clean_removed(raw: object) -> dict[str, float]:
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            email = _norm_email(k)
            with contextlib.suppress(TypeError, ValueError):
                if email and float(v) > 0:
                    out[email] = float(v)
    return out


def _is_removed(store: dict, email: str, acct: dict | None) -> bool:
    """An account is gone if it was removed after it was last added (a later re-login brings it back)."""
    at = float((store.get("removed") or {}).get(email) or 0.0)
    return bool(at) and float((acct or {}).get("added_at") or 0.0) <= at


def _default_store() -> dict:
    return {
        "active_email": "",
        "switched_at": 0.0,
        "switched_by": "",
        "preferred_engine": "",
        "engine_at": 0.0,
        "engine_by": "",
        "fallback_engine": "",
        "fallback_at": 0.0,
        "fallback_until": 0.0,
        "fallback_by": "",
        "fallback_reason": "",
        "accounts": {},
        "removed": {},   # email -> when it was removed; stops other nodes from bringing it back
    }


def normalize_engine(name: str | None) -> str:
    """Normalize an engine name ('claude', 'antigravity', 'auto') or return '' if unrecognized."""
    low = str(name or "").strip().lower()
    if low == "claude":
        return "claude"
    if low in ("antigravity", "gemini", "agy"):
        return "antigravity"
    if low in ("auto", "default", "reset"):
        return "auto"
    return ""


def load_store() -> dict:
    raw = _read_json(ACCOUNTS_FILE, {})
    store = _default_store()
    store["active_email"] = _norm_email(raw.get("active_email"))
    store["switched_at"] = float(raw.get("switched_at") or 0.0)
    store["switched_by"] = str(raw.get("switched_by") or "")
    pref_eng = normalize_engine(raw.get("preferred_engine"))
    store["preferred_engine"] = pref_eng if pref_eng in ("antigravity", "claude") else ""
    store["engine_at"] = float(raw.get("engine_at") or 0.0)
    store["engine_by"] = str(raw.get("engine_by") or "")
    fb_eng = str(raw.get("fallback_engine") or "").strip().lower()
    store["fallback_engine"] = fb_eng if fb_eng == "claude" else ""
    store["fallback_at"] = float(raw.get("fallback_at") or 0.0)
    store["fallback_until"] = float(raw.get("fallback_until") or 0.0)
    store["fallback_by"] = str(raw.get("fallback_by") or "")
    store["fallback_reason"] = str(raw.get("fallback_reason") or "")
    accts = raw.get("accounts")
    if isinstance(accts, dict):
        clean: dict[str, dict] = {}
        for k, v in accts.items():
            email = _norm_email(k)
            if email and isinstance(v, dict) and _valid_payload(v.get("payload")):
                clean[email] = dict(v, email=email)
        store["accounts"] = clean
    store["removed"] = _clean_removed(raw.get("removed"))
    for email in [e for e, a in store["accounts"].items() if _is_removed(store, e, a)]:
        del store["accounts"][email]
    return store


def _set_fallback(
    store: dict,
    engine: str,
    until: float = 0.0,
    reason: str = "",
    now: float | None = None,
) -> bool:
    """Update fallback fields on `store`. Returns True if `fallback_engine` transitioned."""
    now = time.time() if now is None else now
    target = "claude" if str(engine or "").strip().lower() == "claude" else ""
    prev = str(store.get("fallback_engine") or "").strip().lower()
    prev_at = float(store.get("fallback_at") or 0.0)
    store["fallback_engine"] = target
    store["fallback_at"] = max(now, prev_at + 0.001)
    store["fallback_until"] = float(until or 0.0) if target else 0.0
    store["fallback_by"] = NODE_NAME
    store["fallback_reason"] = str(reason or "") if target else ""
    return prev != target


def manual_engine() -> str:
    """Return manually pinned engine ('antigravity' or 'claude'), or '' when following default."""
    return str(load_store().get("preferred_engine") or "").strip().lower()


def configured_engine(base_engine: str | None = None) -> str:
    """Return the desired primary engine ('antigravity' or 'claude'), ignoring temporary quota fallback."""
    base = (JARVIS_ENGINE if base_engine is None else base_engine).strip().lower()
    pref = manual_engine()
    return pref if pref in ("antigravity", "claude") else base


def active_engine(base_engine: str | None = None) -> str:
    """Return the effective engine ('antigravity' or 'claude'), accounting for manual switch and Claude fallback."""
    store = load_store()
    pref = str(store.get("preferred_engine") or "").strip().lower()
    base = (JARVIS_ENGINE if base_engine is None else base_engine).strip().lower()
    target = pref if pref in ("antigravity", "claude") else base
    if target != "antigravity":
        return target
    if str(store.get("fallback_engine") or "").strip().lower() == "claude":
        return "claude"
    return "antigravity"


def is_claude_fallback(base_engine: str | None = None) -> bool:
    """True when desired engine is Antigravity and Jarvis is currently in temporary Claude fallback mode."""
    return configured_engine(base_engine) == "antigravity" and active_engine(base_engine) == "claude"


def fallback_info(now: float | None = None) -> dict:
    """Non-secret snapshot of the current Claude fallback state."""
    now = time.time() if now is None else now
    store = load_store()
    pref = str(store.get("preferred_engine") or "").strip().lower()
    configured = pref if pref in ("antigravity", "claude") else JARVIS_ENGINE
    eng = str(store.get("fallback_engine") or "").strip().lower()
    active = configured == "antigravity" and eng == "claude"
    until = float(store.get("fallback_until") or 0.0)
    return {
        "active": active,
        "engine": "claude" if active else configured,
        "at": float(store.get("fallback_at") or 0.0),
        "until": until if (active and until > now) else (until if active else 0.0),
        "by": str(store.get("fallback_by") or ""),
        "reason": str(store.get("fallback_reason") or "") if active else "",
    }


def save_store(store: dict) -> None:
    _write_json_0600(ACCOUNTS_FILE, store)


def load_applied() -> dict:
    raw = _read_json(APPLIED_FILE, {})
    return {
        "email": _norm_email(raw.get("email")),
        "switched_at": float(raw.get("switched_at") or 0.0),
    }


def save_applied(email: str, switched_at: float) -> None:
    _write_json_0600(APPLIED_FILE, {"email": _norm_email(email), "switched_at": float(switched_at)})


def _upsert_account(store: dict, payload: dict, now: float | None = None) -> bool:
    """Add or refresh an account entry in `store` from `payload`. Returns True if store changed."""
    if not _valid_payload(payload):
        return False
    now = time.time() if now is None else now
    email = _norm_email(payload.get("id_token_email"))
    accounts = store.setdefault("accounts", {})
    existing = accounts.get(email)
    if existing is None:
        accounts[email] = {
            "email": email,
            "payload": payload,
            "added_at": now,
            "updated_at": now,
            "limited_until": 0.0,
            "limit_set_at": 0.0,
            "limit_reason": "",
            "quota_5h_remaining": None,
            "quota_5h_resets_at": 0.0,
            "quota_weekly_remaining": None,
            "quota_weekly_resets_at": 0.0,
            "quota_checked_at": 0.0,
        }
        return True
    old_payload = existing.get("payload") or {}
    if payload != old_payload:
        old_exp = _token_expiry_ts(old_payload)
        new_exp = _token_expiry_ts(payload)
        if new_exp >= old_exp or not old_payload:
            existing["payload"] = payload
            existing["updated_at"] = now
            return True
    return False


def _apply_store_active_to_os(store: dict, os_email: str, applied: dict) -> bool:
    """Write `store['active_email']` to the OS credential if newer/unapplied. Returns True if applied."""
    active = _norm_email(store.get("active_email"))
    store_ts = float(store.get("switched_at") or 0.0)
    acct = (store.get("accounts") or {}).get(active)
    if not active or not acct or not _valid_payload(acct.get("payload")):
        return False
    applied_email = _norm_email(applied.get("email"))
    applied_ts = float(applied.get("switched_at") or 0.0)
    needs = store_ts > applied_ts or (not applied_email and store_ts > 0 and os_email != active)
    if not needs:
        return False
    if os_email == active:
        save_applied(active, store_ts)
        return False
    if write_os_credential(acct["payload"]):
        save_applied(active, store_ts)
        _bump_generation()
        log.info("applied switched account %s on %s", active, NODE_NAME)
        return True
    return False


def reconcile_local(allow_initial_claim: bool = True) -> bool:
    """Keep `agy_accounts.json`, `agy_applied.json`, and the OS credential in sync.

    - If the cluster store has a newer `switched_at` than `agy_applied.json`, apply it locally.
    - Otherwise, if the OS credential changed to another email (manual switch on Mac) or no
      active account is set yet (`allow_initial_claim=True`), record the OS credential as active.
    - If the OS credential holds a refreshed token for the same account, update `payload`.

    Returns True if `agy_accounts.json` changed (so callers can propagate to peers).
    """
    store = load_store()
    applied = load_applied()
    os_cred = read_os_credential()
    os_email = _norm_email(os_cred.get("id_token_email")) if os_cred else ""
    now = time.time()
    changed = False

    store_active = _norm_email(store.get("active_email"))
    store_ts = float(store.get("switched_at") or 0.0)
    applied_email = applied["email"]
    applied_ts = applied["switched_at"]

    # Always enroll the current OS credential first so a local account is never lost.
    if os_cred and _upsert_account(store, os_cred, now=now):
        changed = True

    # 1. Cluster / store has a newer switch not yet applied on this host.
    if store_active and store_active in store["accounts"] and (
        store_ts > applied_ts or (not applied_email and store_ts > 0 and not allow_initial_claim)
    ):
        _apply_store_active_to_os(store, os_email, applied)
        if changed:
            save_store(store)
        return changed

    # 2. Manual switch on this host, or initial bootstrap claim.
    if os_cred and os_email:
        manual_switch = bool(applied_email and os_email != applied_email and store_ts <= applied_ts)
        initial_claim = allow_initial_claim and not store_active
        if manual_switch or initial_claim:
            store["active_email"] = os_email
            store["switched_at"] = now
            store["switched_by"] = NODE_NAME
            entry = store["accounts"][os_email]
            if float(entry.get("limited_until") or 0.0) <= now:
                entry["limited_until"] = 0.0
                entry["limit_reason"] = ""
                if store.get("fallback_engine"):
                    _set_fallback(store, "", now=now)
            save_store(store)
            save_applied(os_email, now)
            _bump_generation()
            log.info("enrolled %s account %s on %s", "manual" if manual_switch else "initial", os_email, NODE_NAME)
            return True
        if os_email == store_active and (not applied_email or applied_ts < store_ts):
            save_applied(os_email, store_ts)

    if changed:
        save_store(store)
    return changed


def apply_if_needed() -> bool:
    """Apply `store['active_email']` to the OS credential if `store` is newer than `agy_applied.json`."""
    store = load_store()
    applied = load_applied()
    os_cred = read_os_credential()
    os_email = _norm_email(os_cred.get("id_token_email")) if os_cred else ""
    if os_cred and _upsert_account(store, os_cred):
        save_store(store)
    return _apply_store_active_to_os(store, os_email, applied)


def merge_stores(local: dict, incoming: dict) -> dict:
    """Merge two `agy_accounts.json` structures without losing accounts or newer switches."""
    merged = _default_store()
    l_accts = local.get("accounts") if isinstance(local.get("accounts"), dict) else {}
    i_accts = incoming.get("accounts") if isinstance(incoming.get("accounts"), dict) else {}

    l_rem, i_rem = _clean_removed(local.get("removed")), _clean_removed(incoming.get("removed"))
    merged["removed"] = {e: max(l_rem.get(e, 0.0), i_rem.get(e, 0.0)) for e in {*l_rem, *i_rem}}
    all_emails = sorted({_norm_email(k) for k in (*l_accts.keys(), *i_accts.keys())} - {""})
    for email in all_emails:
        la = l_accts.get(email) if isinstance(l_accts.get(email), dict) else None
        ia = i_accts.get(email) if isinstance(i_accts.get(email), dict) else None
        if la and not ia:
            if _valid_payload(la.get("payload")):
                merged["accounts"][email] = dict(la, email=email)
            continue
        if ia and not la:
            if _valid_payload(ia.get("payload")):
                merged["accounts"][email] = dict(ia, email=email)
            continue
        assert la is not None and ia is not None
        l_valid = _valid_payload(la.get("payload"))
        i_valid = _valid_payload(ia.get("payload"))
        if not l_valid and not i_valid:
            continue
        base = dict(la if l_valid else ia, email=email)
        other = ia if l_valid else la
        if l_valid and i_valid:
            l_key = (_token_expiry_ts(la["payload"]), float(la.get("updated_at") or 0.0))
            i_key = (_token_expiry_ts(ia["payload"]), float(ia.get("updated_at") or 0.0))
            if i_key > l_key:
                base["payload"] = ia["payload"]
                base["updated_at"] = max(float(la.get("updated_at") or 0.0), float(ia.get("updated_at") or 0.0))
        base["added_at"] = min(
            x for x in (float(la.get("added_at") or 0.0), float(ia.get("added_at") or 0.0)) if x > 0
        ) if (la.get("added_at") or ia.get("added_at")) else 0.0

        # Newest limit observation wins
        if float(other.get("limit_set_at") or 0.0) > float(base.get("limit_set_at") or 0.0):
            base["limited_until"] = float(other.get("limited_until") or 0.0)
            base["limit_set_at"] = float(other.get("limit_set_at") or 0.0)
            base["limit_reason"] = str(other.get("limit_reason") or "")

        # Newest quota check wins
        if float(other.get("quota_checked_at") or 0.0) > float(base.get("quota_checked_at") or 0.0):
            for qk in ("quota_5h_remaining", "quota_5h_resets_at", "quota_weekly_remaining", "quota_weekly_resets_at", "quota_checked_at"):
                base[qk] = other.get(qk)
        merged["accounts"][email] = base

    for email in [e for e, a in merged["accounts"].items() if _is_removed(merged, e, a)]:
        del merged["accounts"][email]
    l_ts = float(local.get("switched_at") or 0.0)
    i_ts = float(incoming.get("switched_at") or 0.0)
    l_email = _norm_email(local.get("active_email"))
    i_email = _norm_email(incoming.get("active_email"))

    if i_ts > l_ts and i_email in merged["accounts"]:
        merged["active_email"] = i_email
        merged["switched_at"] = i_ts
        merged["switched_by"] = str(incoming.get("switched_by") or "")
    elif l_email in merged["accounts"]:
        merged["active_email"] = l_email
        merged["switched_at"] = l_ts
        merged["switched_by"] = str(local.get("switched_by") or "")
    elif i_email in merged["accounts"]:
        merged["active_email"] = i_email
        merged["switched_at"] = i_ts
        merged["switched_by"] = str(incoming.get("switched_by") or "")

    l_eng_at = float(local.get("engine_at") or 0.0)
    i_eng_at = float(incoming.get("engine_at") or 0.0)
    l_pref = normalize_engine(local.get("preferred_engine"))
    i_pref = normalize_engine(incoming.get("preferred_engine"))
    if i_eng_at > l_eng_at:
        src_eng = incoming
    elif l_eng_at > i_eng_at:
        src_eng = local
    else:
        src_eng = incoming if (i_pref in ("antigravity", "claude") and l_pref not in ("antigravity", "claude")) else local
    pref = normalize_engine(src_eng.get("preferred_engine"))
    merged["preferred_engine"] = pref if pref in ("antigravity", "claude") else ""
    merged["engine_at"] = float(src_eng.get("engine_at") or 0.0)
    merged["engine_by"] = str(src_eng.get("engine_by") or "")

    l_fb_at = float(local.get("fallback_at") or 0.0)
    i_fb_at = float(incoming.get("fallback_at") or 0.0)
    l_fb_eng = str(local.get("fallback_engine") or "").strip().lower()
    i_fb_eng = str(incoming.get("fallback_engine") or "").strip().lower()
    if i_fb_at > l_fb_at:
        src_fb = incoming
    elif l_fb_at > i_fb_at:
        src_fb = local
    else:
        src_fb = incoming if (i_fb_eng == "claude" and l_fb_eng != "claude") else local
    fb_eng = str(src_fb.get("fallback_engine") or "").strip().lower()
    merged["fallback_engine"] = fb_eng if fb_eng == "claude" else ""
    merged["fallback_at"] = float(src_fb.get("fallback_at") or 0.0)
    merged["fallback_until"] = float(src_fb.get("fallback_until") or 0.0) if merged["fallback_engine"] else 0.0
    merged["fallback_by"] = str(src_fb.get("fallback_by") or "")
    merged["fallback_reason"] = str(src_fb.get("fallback_reason") or "") if merged["fallback_engine"] else ""
    return merged


def export_store() -> dict:
    reconcile_local(allow_initial_claim=True)
    return _with_claude_token(load_store())


def export_for_cluster(is_active_host: bool = False) -> dict:
    """Export account pool for a peer. Standby hosts share discovered tokens without claiming active switch."""
    reconcile_local(allow_initial_claim=is_active_host)
    return _with_claude_token(load_store())


def merge_from_cluster(incoming: dict, apply: bool = True) -> dict:
    """Merge an incoming cluster account payload into local store and optionally apply to OS."""
    if not isinstance(incoming, dict):
        return {"active_email": active_email(), "switched_at": 0.0, "applied": False}
    incoming = dict(incoming)
    merge_claude_token(incoming.pop("claude_token", None))
    reconcile_local(allow_initial_claim=False)
    local = load_store()
    before_email = _norm_email(local.get("active_email"))
    before_fb = str(local.get("fallback_engine") or "").lower()
    before_pref = str(local.get("preferred_engine") or "").lower()
    merged = merge_stores(local, incoming)
    save_store(merged)
    if (
        _norm_email(merged.get("active_email")) != before_email
        or str(merged.get("fallback_engine") or "").lower() != before_fb
        or str(merged.get("preferred_engine") or "").lower() != before_pref
    ):
        _bump_generation()
    applied_now = apply_if_needed() if apply else False
    return {
        "active_email": merged.get("active_email", ""),
        "switched_at": float(merged.get("switched_at") or 0.0),
        "preferred_engine": merged.get("preferred_engine", ""),
        "engine_at": float(merged.get("engine_at") or 0.0),
        "fallback_engine": merged.get("fallback_engine", ""),
        "fallback_at": float(merged.get("fallback_at") or 0.0),
        "applied": applied_now,
    }


def merge_from_bytes(raw: bytes, target_path: Path | None = None) -> None:
    """Merge serialized `agy_accounts.json` bytes during cluster state unpack."""
    try:
        incoming = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    if isinstance(incoming, dict):
        dst = target_path or ACCOUNTS_FILE
        local = _read_json(dst, _default_store()) if target_path else load_store()
        merged = merge_stores(local, incoming)
        _write_json_0600(dst, merged)


def active_email() -> str:
    store = load_store()
    if email := _norm_email(store.get("active_email")):
        return email
    os_cred = read_os_credential()
    return _norm_email(os_cred.get("id_token_email")) if os_cred else ""


def list_emails() -> list[str]:
    return sorted(load_store().get("accounts", {}).keys())


def _effective_account_status(acct: dict, now: float) -> dict:
    """Compute non-stale quota and limit fields for one account at `now`."""
    until = float(acct.get("limited_until") or 0.0)
    reason = str(acct.get("limit_reason") or "") if until > now else ""
    if until <= now:
        until = 0.0

    q5 = acct.get("quota_5h_remaining")
    r5 = float(acct.get("quota_5h_resets_at") or 0.0)
    q5_reset = False
    if r5 > 0 and r5 <= now:
        q5 = None
        r5 = 0.0
        q5_reset = True

    qw = acct.get("quota_weekly_remaining")
    rw = float(acct.get("quota_weekly_resets_at") or 0.0)
    qw_reset = False
    if rw > 0 and rw <= now:
        qw = None
        rw = 0.0
        qw_reset = True

    # Keep `limited` consistent with active 0% readings (pctBar turns red below 0.5%).
    if q5 is not None and float(q5) < 0.005:
        if r5 > now:
            if r5 > until:
                until = r5
                reason = reason or "5h"
        elif until <= now:
            q5 = None
    if qw is not None and float(qw) < 0.005:
        if rw > now:
            if rw > until:
                until = rw
                reason = "weekly"
        elif until <= now:
            qw = None

    return {
        "limited": until > now,
        "limited_until": until if until > now else 0.0,
        "limit_reason": reason if until > now else "",
        "quota_5h_remaining": q5,
        "quota_5h_resets_at": r5,
        "quota_5h_reset": q5_reset,
        "quota_weekly_remaining": qw,
        "quota_weekly_resets_at": rw,
        "quota_weekly_reset": qw_reset,
    }


def status_summary(now: float | None = None) -> list[dict]:
    """Non-secret account pool summary (never includes tokens)."""
    now = time.time() if now is None else now
    store = load_store()
    active = _norm_email(store.get("active_email"))
    out = []
    for email, acct in sorted(store.get("accounts", {}).items()):
        eff = _effective_account_status(acct, now)
        out.append({
            "email": email,
            "active": email == active,
            **eff,
            "updated_at": acct.get("updated_at", 0.0),
        })
    return out


def status_text() -> str:
    """Short non-secret status line for `get_status`: always names the engine in use."""
    items = status_summary()
    pref = manual_engine()
    mode = "manual" if pref in ("antigravity", "claude") else "auto"
    if not items:
        return f"Engine: Claude ({mode})" if active_engine() == "claude" else ""
    cur = next((x for x in items if x["active"]), None)
    ready = sum(1 for x in items if not x["limited"])
    cur_email = cur["email"] if cur else "none"
    if is_claude_fallback():
        fb = fallback_info()
        until = float(fb.get("until") or 0.0)
        reset_note = f", resets at {time.strftime('%H:%M', time.localtime(until))}" if until > time.time() else ""
        return f"Engine: Claude fallback (all {len(items)} Antigravity accounts limited{reset_note}; active {cur_email})"
    if active_engine() == "claude":
        return f"Engine: Claude ({mode}; Antigravity account {cur_email}, {ready}/{len(items)} available)"
    return f"Engine: Antigravity ({mode}; account {cur_email}, {ready}/{len(items)} available)"


def _record_quota(store: dict, email: str, quota: dict, now: float | None = None) -> None:
    now = time.time() if now is None else now
    acct = store.get("accounts", {}).get(email)
    if not acct or not quota:
        return
    g5 = quota.get("gemini_5h") or {}
    gw = quota.get("gemini_weekly") or {}
    if g5:
        acct["quota_5h_remaining"] = g5.get("remaining")
        acct["quota_5h_resets_at"] = float(g5.get("resets_at") or 0.0)
    if gw:
        acct["quota_weekly_remaining"] = gw.get("remaining")
        acct["quota_weekly_resets_at"] = float(gw.get("resets_at") or 0.0)
    acct["quota_checked_at"] = now


def _hit_this_window(acct: dict | None, quota: dict | None, now: float) -> bool:
    """`acct` was refused for its limit in the 5-hour window `quota` still reports (it hasn't reset since)."""
    set_at = float((acct or {}).get("limit_set_at") or 0.0)
    r5 = float(((quota or {}).get("gemini_5h") or {}).get("resets_at") or 0.0)
    return bool(set_at) and r5 > now and set_at > r5 - FIVE_HOURS


def _hit_this_week(acct: dict | None, quota: dict | None, now: float) -> bool:
    """`acct` was refused for its limit in the weekly window `quota` still reports (ticket 0f7d5ebb)."""
    set_at = float((acct or {}).get("limit_set_at") or 0.0)
    rw = float(((quota or {}).get("gemini_weekly") or {}).get("resets_at") or 0.0)
    return bool(set_at) and rw > now and set_at > rw - ONE_WEEK


def _hits(acct: dict | None, quota: dict | None, now: float) -> dict:
    """The after-hit flags `_quota_exhausted` needs for `acct`."""
    return {"after_hit": _hit_this_window(acct, quota, now), "after_weekly_hit": _hit_this_week(acct, quota, now)}


def _quota_exhausted(
    quota: dict | None, now: float | None = None, after_hit: bool = False, after_weekly_hit: bool = False,
) -> tuple[bool, float, str]:
    """Return (exhausted, resets_at, reason) from parsed `usagewatch` Gemini quota dict.

    after_hit: the account was already refused in this window. Its 5-hour bucket then refills a
    trickle (~1%) well before the reset time, which the next request uses up again, so it only
    counts as available again once it's back to GEMINI_RESUME_AT (ticket afbdc95d).

    after_weekly_hit: the same for the weekly bucket. After a weekly hit it refills a trickle too
    (0% -> 0.3% within minutes), which only counted as "used up" at exactly 0: the next reading looked
    like a reset, the fallback ended and Sanjar got a false "limit has reset" (ticket 0f7d5ebb)."""
    from .usagewatch import GEMINI_RESUME_AT, GEMINI_WEEKLY_RESUME_AT

    if not quota:
        return False, 0.0, ""
    now = time.time() if now is None else now
    gw = quota.get("gemini_weekly") or {}
    if gw and gw.get("remaining") is not None and float(gw["remaining"]) <= 0.0:
        wreset = float(gw.get("resets_at") or 0.0)
        if wreset > now or not wreset:
            return True, wreset or (now + DEFAULT_COOLDOWN), "weekly"
    if after_weekly_hit and gw and gw.get("remaining") is not None and float(gw["remaining"]) < GEMINI_WEEKLY_RESUME_AT:
        wreset = float(gw.get("resets_at") or 0.0)
        if wreset > now:
            return True, wreset, "weekly"
    g5 = quota.get("gemini_5h") or {}
    if g5 and (g5.get("status") == "rejected" or (g5.get("remaining") is not None and float(g5["remaining"]) <= 0.0)):
        r5 = float(g5.get("resets_at") or 0.0)
        return True, r5 or (now + DEFAULT_COOLDOWN), "5h"
    if after_hit and g5 and g5.get("remaining") is not None and float(g5["remaining"]) < GEMINI_RESUME_AT:
        r5 = float(g5.get("resets_at") or 0.0)
        if r5 > now:
            return True, r5, "5h"
    return False, 0.0, ""


async def probe_current_quota(timeout: float = PROBE_TIMEOUT) -> dict | None:
    """Query `agy usage --json` for the currently active OS account and return parsed quota dict."""
    from . import usagewatch

    if configured_engine() != "antigravity" or not AGY_CLI:
        return None
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            AGY_CLI,
            "usage",
            "--json",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except Exception as e:
        log.debug("agy usage probe failed: %s", type(e).__name__)
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.kill()
        return None
    try:
        raw = json.loads(out.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    return usagewatch.parse_gemini_quota_summary(raw)


def _candidate_sort_key(acct: dict, now: float) -> tuple:
    gw_rem = acct.get("quota_weekly_remaining")
    gw_rst = float(acct.get("quota_weekly_resets_at") or 0.0)
    weekly_ok = 1 if (gw_rem is None or float(gw_rem) > 0.0 or (gw_rst and gw_rst <= now)) else 0
    g5_rem = acct.get("quota_5h_remaining")
    rem_score = float(g5_rem) if g5_rem is not None else 0.5
    if gw_rem is not None and (not gw_rst or gw_rst > now):
        rem_score = min(rem_score, float(gw_rem))
    return (weekly_ok, rem_score, -float(acct.get("limit_set_at") or 0.0))


@dataclass
class SwitchResult:
    switched: bool
    newly_switched: bool = False
    old_email: str = ""
    new_email: str = ""
    earliest_reset: float = 0.0
    synced_nodes: list[str] = field(default_factory=list)
    reason: str = ""
    fallback_engine: str = ""
    fallback_activated: bool = False
    returned_from_fallback: bool = False
    target_limited: bool = False


@dataclass
class EngineSwitchResult:
    switched: bool
    changed: bool = False
    old_engine: str = ""
    new_engine: str = ""
    preferred_engine: str = ""
    active_email: str = ""
    synced_nodes: list[str] = field(default_factory=list)
    reason: str = ""
    account_switched: bool = False
    old_email: str = ""
    account_limited: bool = False


def claude_cli() -> str:
    """Return path to the local `claude` CLI binary if installed, else ''."""
    candidates = [
        os.environ.get("CLAUDE_CLI", ""),
        shutil.which("claude") or "",
        str(Path.home() / ".local" / "bin" / "claude"),
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return ""


CLAUDE_TOKEN_FILE = STATE / "claude_token.json"   # synced to every node with the rest of var/state
CLAUDE_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
CLAUDE_CONFIG_FILE = Path.home() / ".claude.json"


def _read_claude_config_account() -> dict[str, str]:
    """Read non-secret Claude account metadata (email, org) from ~/.claude.json if present."""
    data = _read_json(CLAUDE_CONFIG_FILE, {})
    oauth = data.get("oauthAccount") if isinstance(data, dict) else None
    if not isinstance(oauth, dict):
        return {"email": "", "org": ""}
    email = str(oauth.get("emailAddress") or "").strip().lower()
    org = str(oauth.get("organizationName") or "").strip()
    return {"email": email, "org": org}


def _read_claude_token_meta() -> dict[str, str]:
    """Read non-secret Claude account metadata stored alongside the shared token."""
    data = _read_json(CLAUDE_TOKEN_FILE, {})
    if not isinstance(data, dict):
        return {"email": "", "org": ""}
    return {
        "email": str(data.get("email") or "").strip().lower(),
        "org": str(data.get("org") or "").strip(),
    }


def claude_account_info() -> dict[str, str]:
    """Return non-secret active Claude account metadata (`email`, `org`)."""
    env_email = os.environ.get("CLAUDE_ACCOUNT_EMAIL", "").strip().lower()
    env_org = os.environ.get("CLAUDE_ACCOUNT_ORG", "").strip()
    if env_email:
        return {"email": env_email, "org": env_org}
    order = (
        (_read_claude_config_account, _read_claude_token_meta)
        if IS_MAC
        else (_read_claude_token_meta, _read_claude_config_account)
    )
    first = order[0]()
    second = order[1]()
    return {
        "email": first["email"] or second["email"],
        "org": first["org"] or second["org"],
    }


def save_claude_token(token: str, email: str = "", org: str = "") -> None:
    """Save the long-lived token from `claude setup-token` (shared by all nodes) and use it here."""
    token = token.strip()
    if not token.startswith("sk-ant-"):
        raise ValueError("not a Claude token (expected it to start with sk-ant-)")
    meta = _read_claude_config_account()
    acct_email = (email or meta["email"]).strip().lower()
    acct_org = (org or meta["org"]).strip()
    payload: dict = {"token": token, "saved_at": time.time()}
    if acct_email:
        payload["email"] = acct_email
    if acct_org:
        payload["org"] = acct_org
    _write_json_0600(CLAUDE_TOKEN_FILE, payload)
    apply_claude_token()


def _backfill_claude_token_meta() -> None:
    """Mac only: the shared token file may have been saved without the account's email/org. Servers have no
    Claude login file to read them from, so add them from the Mac's login (non-secret) and let it sync."""
    data = _read_json(CLAUDE_TOKEN_FILE, {})
    if not isinstance(data, dict) or not data.get("token") or (data.get("email") and data.get("org")):
        return
    meta = _read_claude_config_account()
    fill = {k: v for k, v in meta.items() if v and not data.get(k)}
    if fill:
        with contextlib.suppress(OSError):
            _write_json_0600(CLAUDE_TOKEN_FILE, {**data, **fill})


def _with_claude_token(store: dict) -> dict:
    """The account payload sent to peers also carries the shared Claude token (never saved into agy_accounts.json)."""
    data = _read_json(CLAUDE_TOKEN_FILE, {})
    if isinstance(data, dict) and str(data.get("token") or "").strip():
        return {**store, "claude_token": data}
    return store


def merge_claude_token(incoming: object) -> bool:
    """Keep the newer of the local and incoming shared Claude token (by `saved_at`). A token saved on any node
    must win over the older copy the lease holder pushes, or it is overwritten within a minute. True if replaced."""
    if not isinstance(incoming, dict):
        return False
    token = str(incoming.get("token") or "").strip()
    if not token.startswith("sk-ant-"):
        return False
    local = _read_json(CLAUDE_TOKEN_FILE, {})
    local_at = float(local.get("saved_at") or 0.0) if isinstance(local, dict) else 0.0
    try:
        incoming_at = float(incoming.get("saved_at") or 0.0)
    except (TypeError, ValueError):
        return False
    if incoming_at <= local_at:
        return False
    _write_json_0600(CLAUDE_TOKEN_FILE, incoming)
    apply_claude_token()
    return True


def merge_claude_token_bytes(raw: bytes) -> bool:
    """Same as merge_claude_token for a synced `claude_token.json` file's bytes (cluster state unpack)."""
    try:
        incoming = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return merge_claude_token(incoming)


def claude_token_saved() -> bool:
    """True if a shared Claude token is saved (so Claude can be used here even with no account name known)."""
    return bool(str(_read_json(CLAUDE_TOKEN_FILE, {}).get("token") or "").strip())


def apply_claude_token() -> bool:
    """Off the Mac, put the shared Claude token into this process's environment, so every `claude`
    Jarvis starts (all inherit os.environ) is logged in without a separate login per server.
    A copied normal login would break on the other machines the first time one of them refreshes
    it; the setup-token one doesn't refresh. The Mac keeps its own claude.ai login."""
    if IS_MAC:
        _backfill_claude_token_meta()
        return False
    with contextlib.suppress(OSError):
        os.chmod(CLAUDE_TOKEN_FILE, 0o600)   # cluster sync writes files with default permissions
    token = str(_read_json(CLAUDE_TOKEN_FILE, {}).get("token") or "").strip()
    if not token or os.environ.get(CLAUDE_TOKEN_ENV) == token:
        return False
    os.environ[CLAUDE_TOKEN_ENV] = token
    log.info("Claude token applied from %s", CLAUDE_TOKEN_FILE.name)
    return True


CLAUDE_TOKEN_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")


def find_claude_token(text: str) -> str:
    """The sk-ant token pasted anywhere in `text` ('' if none); the longest match wins."""
    found = CLAUDE_TOKEN_RE.findall(text or "")
    return max(found, key=len) if found else ""


def claude_token_status() -> dict:
    """Non-secret facts about the saved shared Claude token: saved, email, org, saved_at, last4, applied here.
    Jarvis reads this instead of guessing (and never tells Sanjar to redo a step without checking it)."""
    data = _read_json(CLAUDE_TOKEN_FILE, {})
    token = str(data.get("token") or "").strip() if isinstance(data, dict) else ""
    info = claude_account_info()
    return {
        "saved": bool(token),
        "email": info["email"],
        "org": info["org"],
        "saved_at": float(data.get("saved_at") or 0.0) if token else 0.0,
        "last4": token[-4:] if token else "",
        "in_env": bool(token) and (IS_MAC or os.environ.get(CLAUDE_TOKEN_ENV) == token),
        "file": str(CLAUDE_TOKEN_FILE),
    }


async def verify_claude_token(token: str, timeout: float = 90.0) -> tuple[bool, str]:
    """Make one tiny real call with this token. (ok, detail): the token is never part of detail."""
    cli = claude_cli()
    if not cli:
        return False, "the claude CLI isn't installed on this node"
    env = {**os.environ, CLAUDE_TOKEN_ENV: token}
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            cli, "-p", "Reply with the single word: ok", "--max-turns", "1",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
        return False, "the check call timed out"
    except OSError as e:
        return False, f"couldn't run claude ({type(e).__name__})"
    text = out.decode("utf-8", "replace").strip()
    if proc.returncode == 0 and text:
        return True, "a test call worked"
    return False, (text.replace(token, "[secret]")[:200] or f"claude exited with {proc.returncode}")


async def capture_claude_token(text: str) -> str:
    """Sanjar pasted a message holding an sk-ant token (app chat or Telegram DM): check it with a real call,
    save it straight into the token store, switch the engine to Claude, sync it to the servers, and return a
    plain confirmation with no secret in it. '' if `text` holds no token. Call this BEFORE the text is
    redacted, or no one can ever read the token again."""
    token = find_claude_token(text)
    if not token:
        return ""
    ok, detail = await verify_claude_token(token)
    if not ok:
        return (f"That token didn't work ({detail}), so I did not save it. Run `claude setup-token` again "
                "and paste the new one.")
    try:
        save_claude_token(token)
    except (ValueError, OSError) as e:
        return f"Couldn't save the token: {e}"
    st = claude_token_status()
    who = st["email"] or "an account whose email I couldn't read"
    lines = [f"✅ Claude token saved for {who} (ends …{st['last4']}); a test call worked."]
    try:
        sw = await switch_engine("claude")
        lines.append("✅ Engine is now Claude." if sw.switched else f"⚠️ Saved, but didn't switch the engine ({sw.reason}).")
    except Exception as e:
        log.warning("engine switch after token capture failed: %s", type(e).__name__)
        lines.append("⚠️ Saved, but switching the engine failed; say 'switch to claude'.")
    synced = await _sync_to_cluster()
    lines.append("✅ Servers:" + (sync_note(synced).replace(" Synced to:", " synced to", 1) or " no peers reachable (it syncs later)."))
    return "\n".join(lines)


def claude_fallback_enabled() -> bool:
    """True if falling back to Claude when all Antigravity accounts hit quota is enabled & available."""
    raw = os.environ.get("JARVIS_CLAUDE_FALLBACK", "1").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return bool(claude_cli())


async def _sync_to_cluster() -> list[str]:
    from . import cluster

    try:
        peers = await cluster.push_accounts_to_peers()
    except Exception as e:
        log.warning("cluster account push failed: %s", type(e).__name__)
        peers = []
    return [NODE_NAME, *(n for n in peers if n != NODE_NAME)]   # the switch itself was made here


def sync_note(synced: list[str], fmt=lambda n: n) -> str:
    """' Synced to: namangan, andijon, mac.' plus the nodes it didn't reach, for switch replies."""
    if not synced:
        return ""
    note = " Synced to: " + ", ".join(fmt(n) for n in synced) + "."
    if missed := unsynced_nodes(synced):
        note += f" Not reached yet: {', '.join(fmt(n) for n in missed)} (offline or asleep; it catches up when it's back)."
    return note


def unsynced_nodes(synced: list[str]) -> list[str]:
    """Cluster nodes a switch didn't reach yet (they pick it up when they're back)."""
    from . import cluster
    if not cluster.cluster_token():
        return []
    # servers skipped for failover (madaniyat) still receive syncs, so they can be missed too
    names = dict.fromkeys([*cluster.tier_order(), *(n for n, _ in cluster.other_peers(cluster.NODE_NAME))])
    return [n for n in names if n not in synced]


def _reset_usagewatch(email: str, quota: dict | None) -> None:
    from . import usagewatch

    with contextlib.suppress(Exception):
        usagewatch.reset_for_account_switch(email, quota)


async def _real_reset(store: dict, email: str, cur: str, now: float) -> tuple[float, str]:
    """(when `email`'s quota really comes back, "5h"/"weekly") after it was refused; (0.0, "") if unknown.

    Without it a hit reported without a reset time (chat, auto-answer, memory...) only got
    DEFAULT_COOLDOWN (30 min): then it looked free again, the trickle its bucket had refilled let
    Jarvis switch back to it, the next request was refused, and engine/account flipped every ~30 min
    until the real reset (ticket 1dbdf53e). Workers do report a reset time, but it's the 5-hour
    window's even when the weekly bucket is what's used up, so the fallback ended hours early
    (ticket 0f7d5ebb): the latest of all known resets wins."""
    acct = store.get("accounts", {}).get(email) or {}
    if email == cur:                     # its credential is the one in use: ask agy for the live quota
        quota = await probe_current_quota()
        if quota:
            _record_quota(store, email, quota, now=now)
            exhausted, q_reset, q_reason = _quota_exhausted(quota, now=now, after_hit=True, after_weekly_hit=True)
            if exhausted and q_reset > now:
                return q_reset, q_reason
    best = (0.0, "")
    r5 = float(acct.get("quota_5h_resets_at") or 0.0)
    rem = acct.get("quota_5h_remaining")
    if r5 > now and (rem is None or float(rem) < _resume_at()):
        best = (r5, "5h")                # its last reading: this window is still used up
    rw = float(acct.get("quota_weekly_resets_at") or 0.0)
    wrem = acct.get("quota_weekly_remaining")
    if rw > now and wrem is not None and float(wrem) < _weekly_resume_at() and rw > best[0]:
        best = (rw, "weekly")
    return best


def _resume_at() -> float:
    from .usagewatch import GEMINI_RESUME_AT
    return GEMINI_RESUME_AT


def _weekly_resume_at() -> float:
    from .usagewatch import GEMINI_WEEKLY_RESUME_AT
    return GEMINI_WEEKLY_RESUME_AT


async def handle_usage_limit(
    failed_email: str = "",
    resets_at: float = 0.0,
    reason: str = "quota",
) -> SwitchResult:
    """Mark `failed_email` limited and automatically switch to another available account.

    Safe under concurrent worker hits: if another worker already switched away from
    `failed_email`, returns `switched=True, newly_switched=False` without disturbing the new account.
    """
    if configured_engine() != "antigravity":
        return SwitchResult(switched=False, old_email=failed_email, earliest_reset=resets_at, reason="not_antigravity")

    async with _get_lock():
        await asyncio.to_thread(reconcile_local, True)
        now = time.time()
        store = load_store()
        accounts = store.get("accounts", {})
        cur = _norm_email(store.get("active_email"))
        target = _norm_email(failed_email) or cur
        cooldown_until = float(resets_at or 0.0)
        real_kind = ""
        if target and target in accounts:
            real_until, real_kind = await _real_reset(store, target, cur, now)
            if real_until > cooldown_until:
                cooldown_until = real_until  # e.g. the weekly reset, not the reported 5-hour one
            else:
                real_kind = ""
        if cooldown_until <= now:
            cooldown_until = now + DEFAULT_COOLDOWN

        if target and target in accounts:
            accounts[target]["limited_until"] = max(float(accounts[target].get("limited_until") or 0.0), cooldown_until)
            accounts[target]["limit_set_at"] = now
            accounts[target]["limit_reason"] = real_kind if real_kind == "weekly" else reason

        # Another worker (or manual switch) already moved us off `target`.
        if cur and target and cur != target and cur in accounts:
            cur_until = float(accounts[cur].get("limited_until") or 0.0)
            if cur_until <= now:
                save_store(store)
                return SwitchResult(switched=True, newly_switched=False, old_email=target, new_email=cur)

        candidates = [
            acct for email, acct in accounts.items()
            if email != target and float(acct.get("limited_until") or 0.0) <= now
        ]
        candidates.sort(key=lambda a: _candidate_sort_key(a, now), reverse=True)

        orig_payload = (accounts.get(cur) or {}).get("payload")
        chosen_email = ""
        chosen_quota: dict | None = None

        for cand in candidates:
            c_email = cand["email"]
            if not await asyncio.to_thread(write_os_credential, cand["payload"]):
                continue
            quota = await probe_current_quota()
            if quota:
                _record_quota(store, c_email, quota, now=now)
                exhausted, q_reset, q_reason = _quota_exhausted(quota, now=now, **_hits(cand, quota, now))
                if exhausted:
                    cand["limited_until"] = q_reset
                    cand["limit_set_at"] = now
                    cand["limit_reason"] = q_reason
                    log.info("skipping candidate account %s: %s quota already exhausted", c_email, q_reason)
                    continue
            chosen_email = c_email
            chosen_quota = quota
            break

        if chosen_email:
            sw_ts = time.time()
            was_fb = str(store.get("fallback_engine") or "").lower() == "claude"
            store["active_email"] = chosen_email
            store["switched_at"] = sw_ts
            store["switched_by"] = NODE_NAME
            if was_fb:
                _set_fallback(store, "", now=sw_ts)
            save_store(store)
            await asyncio.to_thread(save_applied, chosen_email, sw_ts)
            _bump_generation()
            _reset_usagewatch(chosen_email, chosen_quota)
            synced = await _sync_to_cluster()
            log.info(
                "auto-switched Antigravity account %s -> %s (synced: %s)",
                target or "unknown",
                chosen_email,
                ",".join(synced) or "none",
            )
            return SwitchResult(
                switched=True,
                newly_switched=True,
                old_email=target,
                new_email=chosen_email,
                synced_nodes=synced,
                returned_from_fallback=was_fb,
            )

        # No available candidates: restore original credential if we probed others, then report earliest reset.
        if orig_payload and candidates:
            await asyncio.to_thread(write_os_credential, orig_payload)
        resets = [float(a.get("limited_until") or 0.0) for a in accounts.values() if float(a.get("limited_until") or 0.0) > now]
        earliest = min(resets) if resets else cooldown_until
        fb_engine = ""
        fb_activated = False
        if accounts and claude_fallback_enabled():
            fb_engine = "claude"
            fb_activated = _set_fallback(store, "claude", until=earliest, reason=reason or "all_accounts_limited", now=now)
            if fb_activated:
                _bump_generation()
        save_store(store)
        synced = await _sync_to_cluster()
        log.warning(
            "all %d Antigravity account(s) reached usage limit; earliest reset at %.0f%s",
            len(accounts),
            earliest,
            " (falling back to Claude)" if fb_engine == "claude" else "",
        )
        return SwitchResult(
            switched=False,
            newly_switched=False,
            old_email=target,
            earliest_reset=earliest,
            synced_nodes=synced,
            reason="all_accounts_limited",
            fallback_engine=fb_engine,
            fallback_activated=fb_activated,
        )


async def check_available_after_limit(probe_early: bool = False, probe_all: bool = False) -> SwitchResult | None:
    """Called while waiting on a usage limit or running in Claude fallback:
    detects manual switches, expired account cooldowns, or early Antigravity resets.
    probe_all (in Claude fallback): read every account's live quota, also those still marked limited, and
    switch to the first with both its 5-hour and weekly usage free (Claude is at 80%, ticket b9f896e7)."""
    if configured_engine() != "antigravity":
        return None
    async with _get_lock():
        before_email = active_email()
        before_fb = str(load_store().get("fallback_engine") or "").strip().lower()
        changed = await asyncio.to_thread(reconcile_local, True)
        now = time.time()
        store = load_store()
        accounts = store.get("accounts", {})
        cur = _norm_email(store.get("active_email"))
        in_fallback = str(store.get("fallback_engine") or "").strip().lower() == "claude"

        # Manual switch to a fresh account on Mac
        if changed and cur and cur != before_email:
            cur_acct = accounts.get(cur) or {}
            if float(cur_acct.get("limited_until") or 0.0) <= now:
                was_fb = before_fb == "claude" or in_fallback
                if in_fallback:
                    _set_fallback(store, "", now=now)
                    save_store(store)
                    _bump_generation()
                _reset_usagewatch(cur, None)
                synced = await _sync_to_cluster()
                return SwitchResult(
                    switched=True,
                    newly_switched=True,
                    old_email=before_email,
                    new_email=cur,
                    synced_nodes=synced,
                    returned_from_fallback=was_fb,
                )

        # Any account whose cooldown expired while current account is waiting or in Claude fallback
        cur_until = float((accounts.get(cur) or {}).get("limited_until") or 0.0)
        if (cur and cur_until > now) or in_fallback:
            ready = [
                a for e, a in accounts.items()
                if (in_fallback or e != cur) and (float(a.get("limited_until") or 0.0) <= now
                                                  or (probe_all and in_fallback))
            ]
            ready.sort(
                key=lambda a: (*_candidate_sort_key(a, now), 1 if a["email"] == cur else 0),
                reverse=True,
            )
            orig_payload = (accounts.get(cur) or {}).get("payload")
            probed_other = False
            for cand in ready:
                c_email = cand["email"]
                if c_email != cur:
                    probed_other = True
                if not await asyncio.to_thread(write_os_credential, cand["payload"]):
                    continue
                quota = await probe_current_quota()
                if not quota and float(cand.get("limited_until") or 0.0) > now:
                    continue                   # still marked limited and no reading says otherwise (probe_all)
                if quota:
                    _record_quota(store, c_email, quota, now=now)
                    exhausted, q_reset, q_reason = _quota_exhausted(quota, now=now, **_hits(cand, quota, now))
                    if exhausted:
                        cand["limited_until"] = q_reset
                        cand["limit_set_at"] = now
                        cand["limit_reason"] = q_reason
                        continue
                sw_ts = time.time()
                cand["limited_until"] = 0.0
                cand["limit_reason"] = ""
                store["active_email"] = c_email
                store["switched_at"] = sw_ts
                store["switched_by"] = NODE_NAME
                if in_fallback:
                    _set_fallback(store, "", now=sw_ts)
                save_store(store)
                await asyncio.to_thread(save_applied, c_email, sw_ts)
                _bump_generation()
                _reset_usagewatch(c_email, quota)
                synced = await _sync_to_cluster()
                return SwitchResult(
                    switched=True,
                    newly_switched=True,
                    old_email=cur,
                    new_email=c_email,
                    synced_nodes=synced,
                    returned_from_fallback=in_fallback,
                )
            if orig_payload and probed_other:
                await asyncio.to_thread(write_os_credential, orig_payload)

            # While in Claude fallback, periodically probe the active account for an early reset.
            if probe_early and in_fallback and cur and cur in accounts:
                cur_acct = accounts[cur]
                if float(cur_acct.get("limited_until") or 0.0) > now:
                    await asyncio.to_thread(write_os_credential, cur_acct["payload"])
                    quota = await probe_current_quota()
                    if quota:
                        _record_quota(store, cur, quota, now=now)
                        exhausted, q_reset, q_reason = _quota_exhausted(quota, now=now, **_hits(cur_acct, quota, now))
                        if not exhausted:
                            sw_ts = time.time()
                            cur_acct["limited_until"] = 0.0
                            cur_acct["limit_reason"] = ""
                            _set_fallback(store, "", now=sw_ts)
                            store["active_email"] = cur
                            store["switched_at"] = sw_ts
                            store["switched_by"] = NODE_NAME
                            save_store(store)
                            await asyncio.to_thread(save_applied, cur, sw_ts)
                            _bump_generation()
                            _reset_usagewatch(cur, quota)
                            synced = await _sync_to_cluster()
                            return SwitchResult(
                                switched=True,
                                newly_switched=True,
                                old_email=cur,
                                new_email=cur,
                                synced_nodes=synced,
                                returned_from_fallback=True,
                            )
                        cur_acct["limited_until"] = q_reset
                        cur_acct["limit_set_at"] = now
                        cur_acct["limit_reason"] = q_reason
                        resets = [float(a.get("limited_until") or 0.0) for a in accounts.values() if float(a.get("limited_until") or 0.0) > now]
                        if resets:
                            store["fallback_until"] = min(resets)
            save_store(store)
        return None


def resolve_account(spec: str, store: dict | None = None) -> tuple[str, str]:
    """Resolve an email, 1-based index, or unique prefix/substring to a saved account email."""
    st = load_store() if store is None else store
    accounts = st.get("accounts", {})
    emails = sorted(accounts.keys())
    raw = (spec or "").strip()
    if not raw:
        return "", "empty"
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(emails):
            return emails[idx - 1], ""
        return "", f"invalid_index:{raw}"
    low = _norm_email(raw)
    if low in accounts:
        return low, ""
    prefix = [e for e in emails if e.startswith(low)]
    if len(prefix) == 1:
        return prefix[0], ""
    if len(prefix) > 1:
        return "", f"ambiguous_account:{raw}"
    substr = [e for e in emails if low in e]
    if len(substr) == 1:
        return substr[0], ""
    if len(substr) > 1:
        return "", f"ambiguous_account:{raw}"
    return "", f"unknown_account:{low}"


async def switch_engine(target: str = "") -> EngineSwitchResult:
    """Explicitly switch active engine ('claude', 'antigravity'/'gemini', 'auto', or '' to toggle) and sync cluster."""
    async with _get_lock():
        await asyncio.to_thread(reconcile_local, True)
        now = time.time()
        store = load_store()
        old_pref = str(store.get("preferred_engine") or "").strip().lower()
        old_fb = str(store.get("fallback_engine") or "").strip().lower()
        old_base = old_pref if old_pref in ("antigravity", "claude") else JARVIS_ENGINE
        old_eff = "claude" if (old_base == "antigravity" and old_fb == "claude") else old_base

        norm = normalize_engine(target)
        if (target or "").strip() and not norm:
            return EngineSwitchResult(
                switched=False,
                old_engine=old_eff,
                new_engine=old_eff,
                preferred_engine=old_pref,
                active_email=_norm_email(store.get("active_email")),
                reason=f"unknown_engine:{target}",
            )

        if not norm:
            desired = "claude" if old_eff == "antigravity" else "antigravity"
            pref_val = desired
        elif norm == "auto":
            desired = JARVIS_ENGINE
            pref_val = ""
        else:
            desired = norm
            pref_val = norm

        if desired == "claude" and not claude_cli():
            return EngineSwitchResult(
                switched=False,
                old_engine=old_eff,
                new_engine=old_eff,
                preferred_engine=old_pref,
                active_email=_norm_email(store.get("active_email")),
                reason="claude_cli_missing",
            )
        if desired == "antigravity" and not AGY_CLI:
            return EngineSwitchResult(
                switched=False,
                old_engine=old_eff,
                new_engine=old_eff,
                preferred_engine=old_pref,
                active_email=_norm_email(store.get("active_email")),
                reason="agy_cli_missing",
            )

        store["preferred_engine"] = pref_val
        store["engine_at"] = max(now, float(store.get("engine_at") or 0.0) + 0.001)
        store["engine_by"] = NODE_NAME
        if old_fb:
            _set_fallback(store, "", now=now)
        save_store(store)

        cur_email = _norm_email(store.get("active_email"))
        old_email = cur_email
        acct_switched = False
        acct_limited = False

        if desired == "antigravity":
            accounts = store.get("accounts", {})
            if cur_email and cur_email in accounts:
                cur_acct = accounts[cur_email]
                if float(cur_acct.get("limited_until") or 0.0) > now:
                    quota = await probe_current_quota()
                    if quota:
                        _record_quota(store, cur_email, quota, now=now)
                        exhausted, q_reset, q_reason = _quota_exhausted(quota, now=now, **_hits(cur_acct, quota, now))
                        if not exhausted:
                            cur_acct["limited_until"] = 0.0
                            cur_acct["limit_reason"] = ""
                            _reset_usagewatch(cur_email, quota)
                        else:
                            cur_acct["limited_until"] = q_reset
                            cur_acct["limit_set_at"] = now
                            cur_acct["limit_reason"] = q_reason
                            acct_limited = True
                    else:
                        acct_limited = True

                if acct_limited:
                    cands = [
                        a for e, a in accounts.items()
                        if e != cur_email and float(a.get("limited_until") or 0.0) <= now
                    ]
                    cands.sort(key=lambda a: _candidate_sort_key(a, now), reverse=True)
                    orig_payload = cur_acct.get("payload")
                    probed_other = False
                    for cand in cands:
                        probed_other = True
                        if not await asyncio.to_thread(write_os_credential, cand["payload"]):
                            continue
                        cq = await probe_current_quota()
                        if cq:
                            _record_quota(store, cand["email"], cq, now=now)
                            exh, qr, qrs = _quota_exhausted(cq, now=now, **_hits(cand, cq, now))
                            if exh:
                                cand["limited_until"] = qr
                                cand["limit_set_at"] = now
                                cand["limit_reason"] = qrs
                                continue
                        sw_ts = time.time()
                        store["active_email"] = cand["email"]
                        store["switched_at"] = sw_ts
                        store["switched_by"] = NODE_NAME
                        await asyncio.to_thread(save_applied, cand["email"], sw_ts)
                        _reset_usagewatch(cand["email"], cq)
                        cur_email = cand["email"]
                        acct_switched = True
                        acct_limited = False
                        break
                    if not acct_switched and orig_payload and probed_other:
                        await asyncio.to_thread(write_os_credential, orig_payload)

            save_store(store)

        changed = old_eff != desired or old_pref != pref_val or bool(old_fb) or acct_switched
        if changed:
            _bump_generation()
        synced = await _sync_to_cluster()
        log.info(
            "switched engine %s -> %s (pref=%s, acct=%s, synced=%s)",
            old_eff,
            desired,
            pref_val or "auto",
            cur_email or "none",
            ",".join(synced) or "none",
        )
        return EngineSwitchResult(
            switched=True,
            changed=old_eff != desired or old_pref != pref_val,
            old_engine=old_eff,
            new_engine=desired,
            preferred_engine=pref_val,
            active_email=cur_email,
            synced_nodes=synced,
            account_switched=acct_switched,
            old_email=old_email,
            account_limited=acct_limited,
        )


async def switch_to_account(email: str = "") -> SwitchResult:
    """Explicitly switch to `email` (or next best available account if `email` is empty) and sync cluster."""
    async with _get_lock():
        await asyncio.to_thread(reconcile_local, True)
        now = time.time()
        store = load_store()
        accounts = store.get("accounts", {})
        cur = _norm_email(store.get("active_email"))
        was_fb = str(store.get("fallback_engine") or "").strip().lower() == "claude"
        pref_eng = str(store.get("preferred_engine") or "").strip().lower()

        if (email or "").strip():
            target, err = resolve_account(email, store)
            if err:
                return SwitchResult(switched=False, old_email=cur, reason=err)
            acct = accounts[target]
        else:
            cands = [
                a for e, a in accounts.items()
                if (was_fb or e != cur) and float(a.get("limited_until") or 0.0) <= now
            ]
            if not cands:
                cands = [a for e, a in accounts.items() if e != cur]
            cands.sort(key=lambda a: _candidate_sort_key(a, now), reverse=True)
            if not cands:
                return SwitchResult(switched=False, old_email=cur, reason="no_other_account")
            acct = cands[0]
            target = acct["email"]

        if not await asyncio.to_thread(write_os_credential, acct["payload"]):
            return SwitchResult(switched=False, old_email=cur, reason="write_failed")

        sw_ts = time.time()
        quota = await probe_current_quota()
        exhausted = False
        if quota:
            _record_quota(store, target, quota, now=sw_ts)
            exhausted, q_reset, q_reason = _quota_exhausted(quota, now=sw_ts, **_hits(acct, quota, sw_ts))
            if exhausted:
                acct["limited_until"] = q_reset
                acct["limit_set_at"] = sw_ts
                acct["limit_reason"] = q_reason
        if not exhausted:
            acct["limited_until"] = 0.0
            acct["limit_reason"] = ""
            if was_fb and pref_eng != "claude":
                _set_fallback(store, "", now=sw_ts)
        store["active_email"] = target
        store["switched_at"] = sw_ts
        store["switched_by"] = NODE_NAME
        save_store(store)
        await asyncio.to_thread(save_applied, target, sw_ts)
        _bump_generation()
        _reset_usagewatch(target, quota)
        synced = await _sync_to_cluster()
        log.info("switched Antigravity account %s -> %s (synced: %s)", cur or "none", target, ",".join(synced) or "none")
        return SwitchResult(
            switched=True,
            newly_switched=(target != cur or (was_fb and pref_eng != "claude" and not exhausted)),
            old_email=cur,
            new_email=target,
            synced_nodes=synced,
            returned_from_fallback=(was_fb and pref_eng != "claude" and not exhausted),
            target_limited=exhausted,
        )
