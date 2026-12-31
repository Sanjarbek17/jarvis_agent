"""Jarvis's long-term memory: facts and past conversations that survive restarts, /clear and new calls.

Everything lives in var/state/memory/items.jsonl (one item per line, with its embedding). Kinds:
  fact  - something Sanjar told Jarvis to keep: a preference, decision, name, plan ("remember" tool)
  chat  - one Telegram exchange (his message + Jarvis's reply), logged automatically
  call  - one turn of a call, logged automatically; old call transcripts are indexed once at start
Search is by meaning (Gemini embeddings, works across Uzbek / Russian / English), with a keyword
fallback when embeddings are unavailable, so nothing breaks offline.

Items are linked, because one chat covers many topics and a single line out of context is useless:
- `thread`: items about the same topic share a thread id. A small fast Claude model (TOPIC_MODEL,
  through the `claude` CLI, so no Gemini rate limit) sees the
  new exchange and the labels of recent threads and says which thread it continues, or that it is
  a new topic (with a short label), plus any other threads it relates to (`related` links). This
  runs in the background after the reply, so it costs no time. Embedding similarity alone can't do
  this: all chat messages look alike to it. If the model is unavailable, a short follow-up within
  CONTINUE_WINDOW stays in the last thread, anything else starts a new one. All chunks of one call
  transcript are one thread.
- `prev`: the item said just before it in the same channel, so neighbours can be pulled in too.
Recall returns whole threads in time order, not isolated messages.

Secrets never go in: every text is scrubbed first (values from the .env files, API hashes, tokens,
login links, "password X"). The whole Telegram chat with Sanjar is imported once at start
(backfill_telegram: older history in batches, skipping what's stored already), then only newer
messages on later starts.
"""
import asyncio
import functools
import json
import logging
import os
import re
import time
import uuid

import numpy as np
from google import genai
from google.genai import types

from . import accounts
from .config import AGY_BRAIN_MODEL, AGY_CLI, CALLS, DEV, GEMINI_API_KEY, HERE, JARVIS_ENGINE, STATE

log = logging.getLogger("jarvis.memory")
DIR = STATE / "memory"
ITEMS = DIR / "items.jsonl"
INDEXED = DIR / "indexed_calls.json"   # call transcript files already put into memory
MODEL, DIM = "gemini-embedding-001", 768
EMBED_TIMEOUT = 2.0                    # a call turn must not wait long for memory
# assigns exchanges to threads. Claude via the `claude` CLI (Sanjar: Gemini's free tier allows only
# ~5 requests/minute). Haiku: fast and cheap, and this runs after every exchange.
TOPIC_MODEL = "claude-haiku-5-5"
TOPIC_TIMEOUT = 90
THREADS = DIR / "threads.json"         # thread id -> {"label", "last", "count", "related": [...]}
CONTINUE_WINDOW = 10 * 60              # seconds
SHORT_FOLLOWUP = 6                     # words: "ok do it" right after = same thread
THREAD_ITEMS = 12                      # at most this many items of one thread in recall
RECENT_THREADS = 30                    # thread labels shown to the topic model
TG_STATE = DIR / "tg_backfill.json"    # {"last_id": newest Telegram message id already imported}
BACKFILL_BATCH = 25                    # exchanges threaded in one topic-model call

_gemini = genai.Client(api_key=GEMINI_API_KEY)
_items: list[dict] | None = None       # loaded lazily
_matrix: np.ndarray | None = None      # normalized vectors of _items (rows with no vector are zero)


def _load() -> list[dict]:
    global _items, _matrix
    if _items is None:
        DIR.mkdir(parents=True, exist_ok=True)
        _items, gone = [], set()
        if ITEMS.exists():
            for line in ITEMS.read_text().splitlines():
                try:
                    it = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if it.get("forget"):
                    gone.add(it["forget"])
                else:
                    _items.append(it)
        _items = [it for it in _items if it["id"] not in gone]
        _matrix = None
    return _items


def _vectors() -> np.ndarray:
    global _matrix
    items = _load()
    if _matrix is None or len(_matrix) != len(items):
        m = np.zeros((len(items), DIM), dtype=np.float32)
        for i, it in enumerate(items):
            if it.get("vec"):
                v = np.asarray(it["vec"], dtype=np.float32)
                m[i] = v / (np.linalg.norm(v) or 1)
        _matrix = m
    return _matrix


async def _embed(texts: list[str], query: bool = False) -> list[list[float]] | None:
    try:
        r = await asyncio.wait_for(_gemini.aio.models.embed_content(
            model=MODEL, contents=texts, config=types.EmbedContentConfig(
                output_dimensionality=DIM, task_type="RETRIEVAL_QUERY" if query else "RETRIEVAL_DOCUMENT")),
            EMBED_TIMEOUT if query else 30)
        return [e.values for e in r.embeddings]
    except Exception as e:
        log.warning("embedding failed (%r); keyword search only for now", e)
        return None


_last: dict[str, dict] = {}            # channel -> last item added there (for threads and prev links)
_thread_lock = asyncio.Lock()          # threads.json is read, then written after a model call


# --- secrets -------------------------------------------------------------------------------------

SECRET_KEY = re.compile(r"KEY|HASH|TOKEN|SECRET|PASS|API_ID", re.I)
# dev defaults that are also everyday words; scrubbing them would blank out normal talk
NOT_SECRET = {"postgres", "password", "admin", "localhost", "secret", "changeme", "root", "default",
              "development", "production", "redis", "django", "jarvis"}
SECRET_PATTERNS = [
    re.compile(r"\b[0-9a-f]{32}\b"),                                   # Telegram API hash and alike
    re.compile(r"\b(?:ntn_|secret_|AIza|sk-|ghp_|github_pat_|xox[bp]-)[\w\-]{10,}"),
    re.compile(r"tg://login\?token=[\w\-=%]+"),
    re.compile(r"(?i)\b(?:TG_)?API_(?:ID|HASH)\s*[=:]\s*\S+"),
]
# "my 2fa is X", "password: X", "parol X": only when X looks like a password (has a digit)
PASSWORD_SAID = re.compile(r"(?i)\b(2fa|2-fa|password|passcode|parol|пароль)(\s+(?:is|:|=|-)?\s*)"
                           r"(?=\S*\d)(?=\S*[a-zA-Z])\S{4,}")


def _secret_values() -> tuple[str, ...]:
    """Secret values from this project's .env and the ones under ~/dev (keys like *KEY*, *PASS*), read again
    every 10 min so accounts made after Jarvis started (e.g. a new Instagram password) are hidden too."""
    return _read_secret_values(int(time.time() // 600))


@functools.lru_cache(maxsize=1)
def _read_secret_values(_bucket: int) -> tuple[str, ...]:
    found = set()
    for env in [HERE / ".env", *DEV.glob("*/.env"), *DEV.glob("*/*/.env"), *DEV.glob("*/*/*/.env")]:
        try:
            lines = env.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            k, sep, v = line.partition("=")
            v = v.strip().strip("'\"")
            if sep and SECRET_KEY.search(k) and len(v) >= 6 and v.lower() not in NOT_SECRET:
                found.add(v)
    return tuple(sorted(found, key=len, reverse=True))


def scrub(text: str) -> str:
    for v in _secret_values():
        text = text.replace(v, "[secret]")
    for p in SECRET_PATTERNS:
        text = p.sub("[secret]", text)
    return PASSWORD_SAID.sub(lambda m: m.group(1) + m.group(2) + "[secret]", text)


def scrub_existing() -> int:
    """Scrub items stored before scrubbing existed; rewrites items.jsonl. Returns how many changed."""
    if not ITEMS.exists():
        return 0
    lines, changed = [], 0
    for line in ITEMS.read_text().splitlines():
        try:
            it = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "text" in it and (clean := scrub(it["text"])) != it["text"]:
            it["text"], changed = clean, changed + 1
        lines.append(json.dumps(it, ensure_ascii=False))
    if changed:
        tmp = ITEMS.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n")
        os.replace(tmp, ITEMS)
        global _items
        _items = None                      # reload with the clean texts
        log.info("scrubbed secrets out of %d memory items", changed)
    return changed


def _threads() -> dict[str, dict]:
    try:
        return json.loads(THREADS.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_threads(t: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    THREADS.write_text(json.dumps(t, ensure_ascii=False, indent=1))


TOPIC_PROMPT = """You file one new exchange from Sanjar's assistant into conversation threads.
Threads (id: label), most recent first:
{threads}
The previous exchange in this conversation was in thread: {last}

New exchange:
{text}

Answer with JSON only: {{"thread": "<an existing id, or new>", "label": "<if new: 3-8 word topic label, in English>", "related": ["<ids of other threads it clearly connects to>"]}}
Pick an existing thread when the exchange continues that topic (also short follow-ups like "ok do it"
that continue the previous exchange). Use "new" only for a genuinely different topic."""


RETRYABLE_ENGINE_ERRORS = (
    "empty conversation id",
    "failed to start conversation",
    "initialized by another opener",
)


async def _ask_claude_json(prompt: str, model: str = TOPIC_MODEL, timeout: float = TOPIC_TIMEOUT) -> dict:
    """One quick, tool-less Claude/Antigravity call through the CLI; returns the JSON object it answers with."""
    max_tries = 3
    for attempt in range(max_tries):
        run_engine = accounts.active_engine(JARVIS_ENGINE)
        if run_engine == "antigravity":
            cmd = [
                AGY_CLI,
                "-p", prompt,
                "--model", AGY_BRAIN_MODEL,
                "--output-format", "json",
                "--dangerously-skip-permissions",
            ]
        else:
            cmd = [
                "claude", "-p", prompt, "--model", model, "--output-format", "json", "--tools", "",
                "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence"
            ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        try:
            envelope = json.loads(out)
        except (json.JSONDecodeError, ValueError) as je:
            if attempt < max_tries - 1:
                log.warning("engine returned invalid JSON (%r), retrying (%d/%d)...", je, attempt + 1, max_tries)
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            raise
        if envelope.get("is_error") or envelope.get("status") == "ERROR":
            err = str(envelope.get("error") or envelope.get("result") or "")
            if attempt < max_tries - 1 and run_engine == "antigravity" and accounts.LIMIT_TEXT.search(err):
                sw = await accounts.handle_usage_limit(accounts.active_email(), reason="memory_quota")
                if sw.switched or sw.fallback_engine == "claude":
                    continue
            if attempt < max_tries - 1 and any(sub in err.lower() for sub in RETRYABLE_ENGINE_ERRORS):
                log.warning("engine startup error (%s), retrying (%d/%d)...", err[:120], attempt + 1, max_tries)
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            raise RuntimeError(f"engine error: {err[:200]}")
        text = envelope.get("response") or envelope.get("result") or ""
        m = re.search(r"\{.*\}", text, re.S)       # tolerate ```json fences or stray words around it
        if not m:
            if attempt < max_tries - 1:
                log.warning("no JSON in answer, retrying (%d/%d)...", attempt + 1, max_tries)
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            raise ValueError(f"no JSON in topic answer: {text[:200]!r}")
        return json.loads(m.group(0))


async def _pick_thread(text: str, channel: str, said: str, now: float) -> tuple[str, list[str]]:
    """(thread id, related thread ids) for a new item — see the module docstring."""
    async with _thread_lock:
        return await _pick_thread_locked(text, channel, said, now)


async def _pick_thread_locked(text: str, channel: str, said: str, now: float) -> tuple[str, list[str]]:
    threads = _threads()
    last = _last.get(channel)
    last_thread = last["thread"] if last and now - last["ts"] < CONTINUE_WINDOW else ""
    recent = sorted(threads.items(), key=lambda kv: -kv[1].get("last", 0))[:RECENT_THREADS]
    try:
        listing = "\n".join(f"{tid}: {t.get('label', '')}" for tid, t in recent) or "(none yet)"
        prompt = TOPIC_PROMPT.format(threads=listing, last=last_thread or "(none)", text=text[:2500])
        ans = await _ask_claude_json(prompt)
        tid = str(ans.get("thread", "new")).strip()
        related = [x for x in ans.get("related", []) if x in threads and x != tid]
        if tid not in threads:
            tid = uuid.uuid4().hex[:8]
            threads[tid] = {"label": str(ans.get("label") or text[:60]).strip()[:80], "count": 0, "related": []}
    except Exception as e:
        log.warning("topic model failed (%r); threading by time only", e)
        related = []
        if last_thread and len(said.split()) <= SHORT_FOLLOWUP:
            tid = last_thread
        else:
            tid = uuid.uuid4().hex[:8]
            threads[tid] = {"label": (said or text)[:60].replace("\n", " "), "count": 0, "related": []}
    t = threads.setdefault(tid, {"label": (said or text)[:60], "count": 0, "related": []})
    t["last"], t["count"] = now, t.get("count", 0) + 1
    for rid in related:   # links go both ways
        t.setdefault("related", [])
        if rid not in t["related"]:
            t["related"].append(rid)
        other = threads[rid].setdefault("related", [])
        if tid not in other:
            other.append(tid)
    _save_threads(threads)
    return tid, related


def _link(threads: dict, tid: str, related: list[str]) -> None:
    for rid in related:   # links go both ways
        t = threads[tid].setdefault("related", [])
        if rid not in t:
            t.append(rid)
        other = threads[rid].setdefault("related", [])
        if tid not in other:
            other.append(tid)


async def add(text: str, kind: str, source: str = "", thread: str = "", said: str = "") -> str:
    """Store one memory item, linked into a thread, and return its id. `said`: Sanjar's own words
    (used to spot short follow-ups); `thread`: force a thread (e.g. one per call transcript)."""
    text = scrub(text.strip())[:4000]
    if not text:
        return ""
    vec = await _embed([text])
    now = time.time()
    channel = source or kind
    if not thread:
        thread, _ = await _pick_thread(text, channel, said or text, now)
    elif thread not in (th := _threads()):
        th[thread] = {"label": text[:60].replace("\n", " "), "last": now, "count": 1, "related": []}
        _save_threads(th)
    prev = _last.get(channel)
    it = {"id": uuid.uuid4().hex[:8], "ts": now, "kind": kind, "source": source, "text": text,
          "thread": thread, "prev": prev["id"] if prev else "",
          "vec": [round(x, 5) for x in vec[0]] if vec else None}
    _last[channel] = it
    _load().append(it)
    with ITEMS.open("a") as f:
        f.write(json.dumps(it, ensure_ascii=False) + "\n")
    return it["id"]


def forget(item_id: str) -> bool:
    items = _load()
    if not any(it["id"] == item_id for it in items):
        return False
    with ITEMS.open("a") as f:
        f.write(json.dumps({"forget": item_id}) + "\n")
    _items[:] = [it for it in items if it["id"] != item_id]
    global _matrix
    _matrix = None
    return True


_WORD = re.compile(r"\w+", re.U)


def _keyword_scores(query: str, items: list[dict]) -> np.ndarray:
    q = {w for w in _WORD.findall(query.lower()) if len(w) > 2}
    if not q:
        return np.zeros(len(items))
    return np.array([len(q & set(_WORD.findall(it["text"].lower()))) / len(q) for it in items])


async def search(query: str, k: int = 6, kinds: tuple[str, ...] = ()) -> list[tuple[float, dict]]:
    """Best matching memories for `query`, as (score, item), best first."""
    items = _load()
    if not items or not query.strip():
        return []
    qv = await _embed([query[:2000]], query=True)
    if qv:
        v = np.asarray(qv[0], dtype=np.float32)
        scores = _vectors() @ (v / (np.linalg.norm(v) or 1))
        scores = scores + 0.5 * _keyword_scores(query, items) * (scores == 0)   # items stored offline
    else:
        scores = _keyword_scores(query, items)
    now = time.time()
    ranked = []
    for s, it in zip(scores, items):
        if kinds and it["kind"] not in kinds:
            continue
        s = float(s) + (0.05 if it["kind"] == "fact" else 0) + 0.02 * np.exp(-(now - it["ts"]) / (30 * 86400))
        ranked.append((s, it))
    ranked.sort(key=lambda p: -p[0])
    return ranked[:k]


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


_INTERNAL_PREFIXES = (
    "[DAILY SUMMARY]",
    "[WORKER REPORT",
    "[SELF-CHECK]",
    "[UPDATE]",
    "[PROJECTS UPDATED]",
    "[RECENT CONTEXT",
)
_ACK_WORDS = frozenset({
    "ok", "okay", "k", "yes", "yeah", "yep", "no", "nope", "thanks", "thank you", "ty",
    "good", "great", "nice", "done", "got it", "sure", "fine", "cool",
    "ha", "xa", "hop", "rahmat", "yaxshi", "tushunarli",
    "ок", "да", "нет", "ага", "понял", "спасибо", "хорошо", "ясно",
})


def _should_skip_auto_context(text: str) -> bool:
    """True when an incoming prompt is internal telemetry or a brief acknowledgement needing no memory lookup."""
    s = (text or "").strip()
    if not s or s.startswith(_INTERNAL_PREFIXES):
        return True
    if "?" not in s:
        norm = re.sub(r"[^\w\s]+", "", s, flags=re.U).strip().lower()
        if not norm or norm in _ACK_WORDS or (len(norm) < 4 and norm.isalpha()):
            return True
    return False


def threads_for(
    hits: list[tuple[float, dict]],
    max_threads: int = 3,
    max_related: int = 2,
    max_items: int = THREAD_ITEMS,
) -> list[tuple[str, list[dict]]]:
    """Expand search hits into their whole threads (plus each hit's direct neighbours, and threads
    linked as related), each in time order, best-matching first: [(label, items), ...]."""
    items = _load()
    meta = _threads()
    order, seen = [], set()
    for _, it in hits:
        t = it.get("thread") or it["id"]
        if t not in seen:
            seen.add(t)
            order.append((t, it))
    for t, hit in list(order[:max_threads]):     # one hop along "related" links
        if max_related <= 0:
            break
        for rid in meta.get(t, {}).get("related", [])[:max_related]:
            if rid not in seen:
                seen.add(rid)
                latest = max((it for it in items if it.get("thread") == rid), key=lambda it: it["ts"], default=None)
                if latest:
                    order.append((rid, latest))
    out = []
    limit_threads = max_threads + max(0, max_related)
    for t, hit in order[:limit_threads]:
        chain = sorted((it for it in items if (it.get("thread") or it["id"]) == t), key=lambda it: it["ts"])
        if len(chain) > max_items:   # keep the hit and the latest ones
            keep = {hit["id"]} | {it["id"] for it in chain[-(max_items - 1):]}
            chain = [it for it in chain if it["id"] in keep]
        out.append((meta.get(t, {}).get("label", ""), chain))
    return out


def format_threads(threads: list[tuple[str, list[dict]]], per_item: int = 500, total: int = 6000) -> str:
    parts, used = [], 0
    for label, chain in threads:
        if not chain:
            continue
        head = (f"Thread «{label or 'untitled'}» ({len(chain)} items, "
                f"{_when(chain[0]['ts'])} → {_when(chain[-1]['ts'])}):")
        lines = [head] + [f"  - [{it['kind']} {_when(it['ts'])} id={it['id']}] "
                          f"{it['text'][:per_item].replace(chr(10), ' / ')}" for it in chain]
        block = "\n".join(lines)
        if used + len(block) > total and parts:
            break
        parts.append(block)
        used += len(block)
    return "\n".join(parts)


def _strong(hits: list[tuple[float, dict]], min_score: float, margin: float = 0.05) -> list[tuple[float, dict]]:
    """Hits above `min_score` and close to the best one: weak matches would drag whole unrelated
    threads in, since everything scores somewhat similar."""
    if not hits or hits[0][0] < min_score:
        return []
    return [h for h in hits if h[0] >= max(min_score, hits[0][0] - margin)]


async def recall_text(query: str, min_score: float = 0.60) -> str:
    hits = _strong(await search(query, k=8), min_score)
    return format_threads(threads_for(hits)) if hits else ""


def _own_chat(it: dict, origin: str) -> bool:
    """An exchange belongs to one conversation (its `source`: "app:<chat id>"). A brain bound to one app chat
    (origin) must not be handed another chat's exchanges as "earlier notes": "is it done?" would then be
    answered about work from there (ticket 33f95b67). Chat exchanges stored before they were tagged
    (source "") can't be told apart, so they are left out too. Facts and calls have no owner themselves;
    what they carry from another chat is the thread they are linked into: see _scope_chain."""
    return not origin or it.get("kind") != "chat" or it.get("source", "") == origin


def _scope_chain(label: str, chain: list[dict], origin: str) -> tuple[str, list[dict]]:
    """A thread holding another chat's exchanges is that chat's work. Judged on the whole thread, not on
    the trimmed chain (the foreign exchange may have been trimmed out). Then only this chat's own
    exchanges and the facts (lasting, for every chat) are given, without the thread's label; calls and
    the other chat's exchanges are dropped (ticket 4c0f484b, 1dbfab0a)."""
    if not chain:
        return label, chain
    t = chain[0].get("thread") or chain[0]["id"]
    if all(_own_chat(it, origin) for it in _load() if (it.get("thread") or it["id"]) == t):
        return label, chain
    return "", [it for it in chain if it.get("kind") != "call" and _own_chat(it, origin)]


_OVERFETCH = 6     # an app chat drops other chats' hits after the search, so fetch more to still fill k


async def context_for(
    text: str,
    k: int = 4,
    min_score: float = 0.72,
    seen_ids: set[str] | None = None,
    origin: str = "",
) -> str:
    """Compact memory block (unseen linked thread items) to put in front of Sanjar's message, or "".
    origin: the app chat ("app:<id>") this is for; other chats' exchanges are left out."""
    if _should_skip_auto_context(text):
        return ""
    hits = _strong(await search(text, k * _OVERFETCH if origin else k), min_score)
    hits = [h for h in hits if _own_chat(h[1], origin)][:k]
    if not hits:
        return ""
    raw_threads = threads_for(hits, max_threads=1, max_related=1, max_items=6)
    filtered: list[tuple[str, list[dict]]] = []
    for label, chain in raw_threads:
        label, chain = _scope_chain(label, chain, origin)
        fresh = [it for it in chain if seen_ids is None or it["id"] not in seen_ids]
        if fresh:
            filtered.append((label, fresh))
    formatted = format_threads(filtered, per_item=280, total=1600)
    if not formatted:
        return ""
    if seen_ids is not None:
        for _, fresh in filtered:
            for it in fresh:
                if f"id={it['id']}]" in formatted:
                    seen_ids.add(it["id"])
    return "[MEMORY — earlier notes; use recall if you need more]\n" + formatted + "\n\n"


async def log_exchange(channel: str, said: str, reply: str, source: str = "") -> None:
    """Keep one exchange (Sanjar's words and Jarvis's reply) so later sessions can find it.
    source: the app chat it happened in ("app:<id>"), so another chat isn't handed it as its own."""
    if said.strip() and reply.strip():
        await add(f"Sanjar: {said.strip()[:1800]}\nJarvis: {reply.strip()[:1800]}", channel, source=source, said=said)


def mark_indexed(filename: str) -> None:
    """A transcript whose turns were already logged live: don't index it again."""
    done = set(json.loads(INDEXED.read_text())) if INDEXED.exists() else set()
    done.add(filename)
    DIR.mkdir(parents=True, exist_ok=True)
    INDEXED.write_text(json.dumps(sorted(done)))


async def index_file(f) -> int:
    """Put one call transcript into memory, in chunks, and mark it done."""
    text = f.read_text(errors="replace")
    added = 0
    for i in range(0, len(text), 1500):
        chunk = text[i:i + 1500].strip()
        if chunk:
            await add(f"(call {f.stem}) {chunk}", "call", f.name, thread=f"call-{f.stem}")
            added += 1
    mark_indexed(f.name)
    return added


async def backfill_calls() -> int:
    """Index call transcripts saved before memory existed (and any missed ones), once each."""
    if not CALLS.exists():
        return 0
    done = set(json.loads(INDEXED.read_text())) if INDEXED.exists() else set()
    added = 0
    for f in sorted(CALLS.glob("*.txt")):
        if f.name not in done:
            added += await index_file(f)
    if added:
        log.info("indexed %d chunks of old call transcripts into memory", added)
    return added


# --- importing the Telegram chat history ---------------------------------------------------------

BATCH_TOPIC_PROMPT = """You file a run of past exchanges between Sanjar and his assistant Jarvis into conversation threads.
Existing threads (id: label), most recent first:
{threads}

Exchanges, oldest first:
{items}

Answer with JSON only: {{"items": [{{"n": <exchange number>, "thread": "<an existing id, or new:<word>>", "label": "<for a new thread: 3-8 word topic label, in English>", "related": ["<existing ids it clearly connects to>"]}}]}}
One entry for every exchange. Exchanges of this run on the same new topic share the same "new:<word>".
Continue an existing thread when the topic continues (also short follow-ups like "ok", "?" or "do it"
belong to the exchange before them). Start a new thread only for a genuinely different topic."""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _exchanges(messages: list[dict]) -> list[dict]:
    """Sanjar's message(s) and Jarvis's answer(s) after them become one exchange; Jarvis's own
    notices (ticket done, needs me) with nothing from Sanjar before them become one too."""
    out, cur = [], None
    for m in messages:
        text = (m.get("text") or "").strip()
        if not text:
            continue
        if cur is None or (not m["out"] and cur["jarvis"]):   # Sanjar speaks after an answer: next one
            cur = {"first_id": m["id"], "ts": m["ts"], "sanjar": [], "jarvis": []}
            out.append(cur)
        (cur["jarvis"] if m["out"] else cur["sanjar"]).append(text)
    for x in out:
        said, reply = "\n".join(x["sanjar"]), "\n".join(x["jarvis"])
        x["said"] = said
        x["text"] = scrub(((f"Sanjar: {said[:1800]}\n" if said else "") + (f"Jarvis: {reply[:1800]}" if reply else "")).strip())
        x["key"] = _norm(scrub(reply))[:100] if len(reply) >= 15 else _norm(scrub(said))[:100]
    return out


def _known(x: dict, stored: list[str], sources: set[str]) -> bool:
    if f"tg:{x['first_id']}" in sources:
        return True
    return len(x["key"]) >= 15 and any(x["key"] in t for t in stored)


async def _thread_batch(batch: list[dict]) -> list[tuple[str, list[str]]]:
    """Thread ids for a run of old exchanges, in one topic-model call (time-only if it fails)."""
    async with _thread_lock:
        threads = _threads()
        recent = sorted(threads.items(), key=lambda kv: -kv[1].get("last", 0))[:RECENT_THREADS]
        listing = "\n".join(f"{tid}: {t.get('label', '')}" for tid, t in recent) or "(none yet)"
        items = "\n\n".join(f"#{i + 1} ({time.strftime('%Y-%m-%d %H:%M', time.localtime(x['ts']))})\n{x['text'][:700]}"
                             for i, x in enumerate(batch))
        picks: dict[int, dict] = {}
        try:
            ans = await _ask_claude_json(BATCH_TOPIC_PROMPT.format(threads=listing, items=items))
            picks = {int(p["n"]): p for p in ans.get("items", []) if str(p.get("n", "")).isdigit()}
        except Exception as e:
            log.warning("topic model failed on a backfill batch (%r); threading by time only", e)
        new_ids: dict[str, str] = {}
        result, prev = [], None
        for i, x in enumerate(batch):
            p = picks.get(i + 1)
            tid = str(p.get("thread", "")).strip() if p else ""
            related = [r for r in (p.get("related", []) if p else []) if r in threads]
            if tid.startswith("new") or (p and tid not in threads):
                tid = new_ids.setdefault(tid or f"new{i}", uuid.uuid4().hex[:8])
                threads.setdefault(tid, {"label": str(p.get("label") or x["text"][:60]).strip()[:80],
                                         "count": 0, "related": []})
            elif not p:                  # no answer: a quick follow-up stays in the previous thread
                if prev and x["ts"] - prev[1] < CONTINUE_WINDOW and len(x["said"].split()) <= SHORT_FOLLOWUP:
                    tid = prev[0]
                else:
                    tid = uuid.uuid4().hex[:8]
                    threads[tid] = {"label": (x["said"] or x["text"])[:60].replace("\n", " "), "count": 0, "related": []}
            t = threads[tid]
            t["last"], t["count"] = max(t.get("last", 0), x["ts"]), t.get("count", 0) + 1
            related = [r for r in related if r != tid]
            _link(threads, tid, related)
            result.append((tid, related))
            prev = (tid, x["ts"])
        _save_threads(threads)
        return result


async def _embed_batch(texts: list[str]) -> list | None:
    """Embeddings for many texts; waits and retries when Gemini's rate limit hits."""
    for attempt in range(4):
        vecs = await _embed(texts)
        if vecs:
            return vecs
        await asyncio.sleep(20 * (attempt + 1))
    return None


async def backfill_chat(messages: list[dict]) -> int:
    """Put old Telegram messages ({"id", "ts", "out", "text"}, oldest first) into memory as
    threaded chat exchanges, skipping ones memory already has. Returns how many were added."""
    items = _load()
    stored = [_norm(it["text"]) for it in items if it["kind"] not in ("call", "fact")]
    sources = {it.get("source", "") for it in items}
    todo = [x for x in _exchanges(messages) if not _known(x, stored, sources)]
    added, prev_id = 0, ""
    for i in range(0, len(todo), BACKFILL_BATCH):
        batch = todo[i:i + BACKFILL_BATCH]
        threads = await _thread_batch(batch)
        vecs = await _embed_batch([x["text"] for x in batch])
        with ITEMS.open("a") as f:
            for j, (x, (tid, _)) in enumerate(zip(batch, threads)):
                it = {"id": uuid.uuid4().hex[:8], "ts": x["ts"], "kind": "chat", "source": f"tg:{x['first_id']}",
                      "text": x["text"][:4000], "thread": tid, "prev": prev_id,
                      "vec": [round(v, 5) for v in vecs[j]] if vecs else None}
                prev_id = it["id"]
                items.append(it)
                f.write(json.dumps(it, ensure_ascii=False) + "\n")
                added += 1
        log.info("chat backfill: %d/%d exchanges in memory", added, len(todo))
    return added


def _media_label(m) -> str:
    if getattr(m, "voice", None):
        return "[voice message]"
    if getattr(m, "photo", None):
        return "[photo]"
    if getattr(m, "file", None) is not None:
        return f"[file {getattr(m.file, 'name', None) or ''}]".replace(" ]", "]")
    return ""


async def backfill_telegram(tg, owner_id: int) -> int:
    """Import Telegram messages with Sanjar newer than the last import (all of them the first time),
    through Jarvis's own connection."""
    after = json.loads(TG_STATE.read_text()).get("last_id", 0) if TG_STATE.exists() else 0
    messages = []
    async for m in tg.iter_messages(owner_id, reverse=True, min_id=after):
        text = m.raw_text or ""
        label = _media_label(m)
        messages.append({"id": m.id, "ts": m.date.timestamp(), "out": bool(m.out),
                         "text": f"{label} {text}".strip() if label else text})
    if not messages:
        return 0
    added = await backfill_chat(messages)
    DIR.mkdir(parents=True, exist_ok=True)
    TG_STATE.write_text(json.dumps({"last_id": messages[-1]["id"], "at": time.time()}))
    log.info("chat backfill: %d messages read, %d new exchanges added", len(messages), added)
    return added
