#!/usr/bin/env python3
"""Aggregate recent conversation history from the connected agents into the shared journal.

Incremental: only sessions that changed since the last run are processed. For each
session it builds a compact transcript (user requests + assistant text; tool results
skipped), asks the configured model for durable facts, and appends the result to
journal/<YYYY-MM>.md under flock. If the model is unreachable (or not configured) it
falls back to deterministic keyword extraction, so the timer always produces something.

Session sources are pluggable adapters; two are included out of the box:
  - DSH agent:   JSONL (zstd) session files (DSH_SESSIONS_GLOB)
  - hermes:      SQLite state database (HERMES_STATE_DB)

To add another agent, write a generator that yields
    (session_key, change_marker, title, transcript, "YYYY-MM-DD")
and register it in SOURCES below. change_marker should be a value that changes
whenever the session grows (mtime:size, highest message id, ...) AND it must lead
with the session's last-activity epoch ("<epoch>:<id>") — the quiet guard
(SHMEM_QUIET_SECONDS) parses that first field, so an adapter without it
re-summarizes an active session on every run: observed in production, where
bare message-id markers made the daily backfill re-spend model calls on the
same growing sessions, pass after pass.

Scheduled by a systemd user timer (see units/shmem-summarize.timer) or any cron.
"""
import argparse
import glob
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from fcntl import LOCK_EX, LOCK_UN, flock

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("SHMEM_TZ", "UTC"))
except Exception:
    TZ = timezone.utc

ROOT = os.environ.get("SHMEM_ROOT", ".")
STATE = os.path.join(ROOT, ".summarize-state.json")
RETRY = os.path.join(ROOT, ".summarize-retry.json")
LOG = os.path.join(ROOT, ".summarize.log")
LOCK = os.path.join(ROOT, ".lock")

ENDPOINT = os.environ.get("SUMMARIZE_MODEL_URL", "")
MODEL = os.environ.get("SUMMARIZE_MODEL", "")
MODEL_KEY = os.environ.get("SUMMARIZE_MODEL_KEY", "")
MODEL_TIMEOUT = int(os.environ.get("SUMMARIZE_MODEL_TIMEOUT", "120"))
MAX_TOKENS = int(os.environ.get("SUMMARIZE_MAX_TOKENS", "4000"))

MAX_SESSIONS_PER_RUN = int(os.environ.get("SHMEM_MAX_SESSIONS_PER_RUN", "12"))
MAX_FALLBACK_RETRIES = int(os.environ.get("SUMMARIZE_FALLBACK_RETRIES", "3"))
MAX_TRANSCRIPT_CHARS = 3500
MAX_OUTPUT_BYTES = int(os.environ.get("SHMEM_MAX_OUTPUT_BYTES", "4000"))
FACT_FAMILY_MAX = int(os.environ.get("SHMEM_FACT_FAMILY_MAX", "5"))
MIN_CONTENT_CHARS = 300
QUIET_SECONDS = int(os.environ.get("SHMEM_QUIET_SECONDS", "600"))

DECISION_RE = re.compile(
    r"(决定|改用|改成|确认|已部署|部署到|修复|根因|版本|commit|路径|端口|约定|规则|不能|必须|限制|发现|验证"
    r"|decided|changed|confirmed|deployed|fixed|root cause|version|commit|path|port|agreed|rule|must|limit|found)"
)

# Process chatter observed leaking into real journals: agent progress talk ("report
# delivered"), transcript echoes ("assistant: ...", "[model changed: ...]") and echoed
# shell commands. A durable fact never reads like any of these.
BULLET_RE = re.compile(r"^[-*]\s*")
ECHO_RE = re.compile(r"^(?:user|assistant)\s*:|\[(?:model changed|system-reminder|context reset)[:\]]", re.I)
SHELL_RE = re.compile(
    r"^(?:\$ |> |echo\b|grep\b|sed\b|awk\b|curl\b|cat\b|ls\b|systemctl\b|journalctl\b|git\b|ssh\b|python3? -)")
CHATTER_RE = re.compile(
    r"\b(?:report|findings|summary)\b.{0,40}\b(?:delivered|follows|complete|attached|sent)\b"
    r"|\b(?:delivered|sent|acknowledged|reported)\b.{0,40}\b(?:agent|parent|user|thread)\b"
    r"|\bno further action\b|\bawaiting (?:your |the )?(?:reply|input|confirmation)\b",
    re.I)


def fnorm(line):
    """Normalized exact-match key for cross-block fact dedup."""
    return re.sub(r"\s+", " ", line.lstrip("- ").strip().casefold())


# Family key for near-duplicate detection: normalize to alphanumerics (latin + CJK),
# collapse runs to one space, take a fixed prefix. Paraphrases of the same
# boilerplate ("The DVR image-history format is stable-v2" / "…格式为 stable-v2…")
# land on one key even though seen_facts' exact-match dedup misses them.
def fkey(line):
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", line.lower()).strip()
    return s[:48]


def fact_ok(line):
    """Line-level gate shared by the model path and the keyword fallback.

    The fallback used to write raw DECISION_RE lines into the journal unfiltered —
    that is how "assistant: ..." echoes got in. One gate, both paths."""
    body = BULLET_RE.sub("", line).strip()
    if len(body) < 12:
        return False  # too short to carry a date/source, the hallmark of chatter
    if PARAPHRASE_RE.search(body):
        return False  # model-paraphrased harness banner (see NOISE_PREFIX DVR entries)
    return not (is_noise(body) or ECHO_RE.search(body) or SHELL_RE.match(body) or CHATTER_RE.search(body))


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (datetime.now(TZ).strftime("%Y-%m-%d %H:%M"), msg))
    except Exception:
        pass


def load_state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(state):
    # Atomic replace: a kill landing mid-write must never leave truncated json
    # behind — load_state reads that as {} and every session gets re-summarized,
    # which is exactly the disaster per-session saving exists to prevent.
    try:
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATE)
    except Exception as exc:
        log("state write failed: %s" % exc)


def load_retry():
    try:
        with open(RETRY, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_retry(retry):
    try:
        tmp = RETRY + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(retry, fh, ensure_ascii=False)
        os.replace(tmp, RETRY)
    except Exception as exc:
        log("retry state write failed: %s" % exc)


def note_fallback(sid, marker, retry, wrote_block, how=""):
    """Remember a session that fell back to keyword extraction so a later run
    (once the model is back) retries it instead of leaving the low-quality block
    permanently. The entry is dropped after MAX_FALLBACK_RETRIES attempts, so a
    host with a permanently dead model does not retry every session forever."""
    rec = retry.get(sid) if isinstance(retry.get(sid), dict) else {}
    same = rec.get("marker") == marker
    attempts = (rec.get("attempts", 0) if same else 0) + 1
    written = (bool(rec.get("written")) if same else False) or bool(wrote_block)
    if attempts >= MAX_FALLBACK_RETRIES:
        retry.pop(sid, None)
        log("%s fallback retries exhausted after %d attempt(s) (%s)" % (sid, attempts, how))
    else:
        retry[sid] = {"marker": marker, "attempts": attempts, "written": written}
    save_retry(retry)


def mark_done(state, sid, marker):
    """Advance a session's marker and commit it to disk immediately.

    2026-11-26 production: a run killed by its own timeout had appended journal
    blocks for 12 sessions but persisted no markers (save_state used to run only
    at the very end), so the next pass re-summarized all of them — and because
    the model is not deterministic, the near-duplicate blocks missed the
    exact-text dedup; 8 duplicates had to be removed by hand. Every marker
    advance is now its own save. The journal is written BEFORE the marker, so
    the worst remaining race is one session wide: a kill between block-append
    and marker-save re-summarizes just the session in flight."""
    state[sid] = marker
    save_state(state)


def quiet_skip(marker, now=None):
    """True if the marker is mtime-based and the session was written recently.

    A still-growing session would be re-summarized on every run; skipping it
    without advancing the marker defers it to the next run. Non-mtime markers
    (e.g. highest message id) are not guarded.
    """
    try:
        mtime = int(str(marker).split(":")[0])
    except ValueError:
        return False
    return (now if now is not None else time.time()) - mtime < QUIET_SECONDS


def seen_blocks(journal_path):
    """Existing auto-summary blocks in the journal, for dedup.

    Reads EVERY monthly journal file, not just the current one: session markers churn
    (mtime changes even when content does not), so a session summarized in October gets
    picked up again in November — with only the current month loaded for dedup, its
    block was re-appended verbatim into the new month's file."""
    blocks = set()
    for path in glob.glob(os.path.join(os.path.dirname(journal_path), "*.md")):
        try:
            with open(path, encoding="utf-8") as fh:
                blocks.update(re.findall(r"### auto-summary[^\n]*\n(?:- .*\n)*", fh.read()))
        except OSError:
            continue
    return blocks


NOISE_PREFIX = (
    "<system-reminder>", "current runtime context", "time sampled", "instructions from:",
    "this is an automatically generated checkpoint", "you are an ai agent powered by",
    "the following workspace instructions", "the working directory changed",
    # DSH vision-replay ("DVR") banner: injected as a pseudo user message into EVERY
    # session. The summariser model reported it as durable fact #1 — 141 identical
    # junk bullets entered one month's journal. Filter at transcript AND fact gate.
    "dvr image-history format", "[dvr image-history format",
)

PARAPHRASE_RE = re.compile(r"DVR.{0,30}(?:format|格式).{0,12}stable-v\d+", re.I)


def is_noise(text):
    low = text[:120].lower()
    return any(low.startswith(p) for p in NOISE_PREFIX)


def blocks_text(content):
    """Flatten message content (list of blocks or plain string) to text only."""
    if isinstance(content, str):
        return content.strip()
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                t = (b.get("text") or "").strip()
                if t:
                    out.append(t)
    return "\n".join(out)


def read_jsonl_zstd(path):
    try:
        import zstandard
        return zstandard.ZstdDecompressor().decompress(open(path, "rb").read())
    except ImportError:
        r = subprocess.run(["zstd", "-d", "-c", path], capture_output=True, timeout=20)
        return r.stdout if r.returncode == 0 else b""
    except Exception as exc:
        log("read %s: %s" % (path, exc))
        return b""


def dsh_sessions():
    """Adapter: DSH agent session files (JSONL, zstd-compressed).

    Yielded NEWEST-activity first. The queue is capped per run, and plain glob
    order (session UUIDs) lets an old backlog starve the recent sessions — the
    journal and every injected digest then lag days behind what the fleet just
    did, which reads to the user as "the agent has forgotten recent memory".
    hermes_sessions already orders this way; dsh now matches it.
    """
    pattern = os.path.expanduser(os.environ.get(
        "DSH_SESSIONS_GLOB", "~/.dsh/sessions/*/*/session.v4.jsonl.zstd"))
    items = []
    for path in sorted(glob.glob(pattern)):
        raw = read_jsonl_zstd(path)
        if not raw:
            continue
        try:
            st = os.stat(path)
            marker = "%d:%d" % (int(st.st_mtime), st.st_size)
        except Exception:
            continue
        lines, first_user = [], ""
        last_time = 0
        for line in raw.decode("utf-8", "replace").splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            t = rec.get("type")
            data = rec.get("data") or {}
            if rec.get("time"):
                last_time = max(last_time, int(rec["time"]))
            if t == "user/message":
                txt = blocks_text(data.get("content"))
                if txt and not is_noise(txt):
                    lines.append("user: %s" % txt[:400])
                    if not first_user:
                        first_user = txt[:200]
            elif t == "assistant/message":
                msg = data.get("message") or {}
                txt = blocks_text(msg.get("content"))
                if txt:
                    lines.append("assistant: %s" % txt[:300])
        if lines:
            date = datetime.fromtimestamp(last_time / 1000.0, TZ).strftime("%Y-%m-%d")
            items.append((last_time, os.path.basename(os.path.dirname(path)),
                          marker, first_user, "\n".join(lines), date))
    for _, key, marker, title, transcript, date in sorted(items, key=lambda t: -t[0]):
        yield key, marker, title, transcript, date


def hermes_sessions():
    """Adapter: hermes SQLite state database (sessions + messages tables)."""
    db = os.path.expanduser(os.environ.get("HERMES_STATE_DB", "~/.hermes/state.db"))
    if not os.path.exists(db):
        return
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    except Exception as exc:
        log("hermes db: %s" % exc)
        return
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "select id, title, last_activity_at from sessions "
        "where archived=0 and hidden=0 order by last_activity_at desc limit 40"
    ).fetchall()
    for r in rows:
        msgs = con.execute(
            "select role, content, id from messages where session_id=? and active=1 "
            "and role in ('user','assistant') order by id",
            (r["id"],),
        ).fetchall()
        lines, first_user, max_id = [], "", 0
        for m in msgs:
            max_id = max(max_id, m["id"])
            txt = (m["content"] or "").strip()
            if not txt:
                continue
            if m["role"] == "user":
                if is_noise(txt):
                    continue
                lines.append("user: %s" % txt[:400])
                if not first_user:
                    first_user = txt[:200]
            else:
                lines.append("assistant: %s" % txt[:300])
        if lines:
            date = datetime.fromtimestamp(r["last_activity_at"], TZ).strftime("%Y-%m-%d")
            # epoch-prefixed marker: the quiet guard then covers hermes too —
            # a bare max_id made active hermes sessions reprocess every run.
            yield r["id"], "%d:%d" % (int(r["last_activity_at"] or 0), max_id), r["title"] or first_user[:120], "\n".join(lines), date
    con.close()


def marker_equivalent(prev, marker):
    """One migration rule: old hermes states stored the bare message-id marker.
    The new form prefixes it with the activity epoch; the session has NOT grown,
    so migrating the marker in place must not spend a second model call."""
    if prev is None:
        return False
    if prev == marker:
        return True
    return str(prev).isdigit() and str(marker).split(":")[-1] == str(prev)


SOURCES = (("dsh", dsh_sessions), ("hermes", hermes_sessions))


def fail_reason(exc):
    """Name a failure precisely enough to act on. `fallback(HTTPError)` told the
    operator nothing; `fallback(HTTPError 404)` says the endpoint path is wrong."""
    if isinstance(exc, urllib.error.HTTPError):
        return "HTTPError %s" % exc.code
    if isinstance(exc, urllib.error.URLError):
        return "URLError %s" % (exc.reason,)
    return type(exc).__name__


def endpoint_warning(url):
    """A base URL is the most common misconfiguration, and it fails silently every
    night. Do not guess the path — say what the tool actually does."""
    if url and not url.rstrip("/").endswith("/chat/completions"):
        return ("SUMMARIZE_MODEL_URL=%s does not end in /chat/completions. The tool POSTs to it "
                "verbatim, so a 404 from here on means the URL is a base URL, not that the model "
                "is down." % url)
    return None


def ask_model(transcript, date):
    prompt = (
        "You are a memory archivist. Extract ONLY durable facts from the transcript below "
        "— things that remain true later: decisions, configuration, paths, ports, versions, "
        "root causes, agreements. Output format — line 1 must be exactly "
        "'TOPIC: <short session topic, at most 10 words, in the session's own language>'; "
        "Hard requirements: each fact starts with '- ', one line per "
        "fact, at most 6 facts; the only date you may use is the session date "
        + date + " (never invent other dates); write only what the transcript explicitly states, "
        "no speculation; if there is nothing durable output exactly NONE; "
        "never write passwords or keys — locations only.\n\nSession date: " + date + "\nTranscript:\n" + transcript[:MAX_TRANSCRIPT_CHARS]
    )
    body = json.dumps(
        {
            "model": MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": MAX_TOKENS,
            "temperature": 0,
        }
    ).encode()
    headers = {"Content-Type": "application/json"}
    if MODEL_KEY:
        headers["Authorization"] = "Bearer " + MODEL_KEY
    req = urllib.request.Request(ENDPOINT, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=MODEL_TIMEOUT) as resp:
        d = json.loads(resp.read().decode("utf-8", "replace"))
    c = (d.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    return c.strip()


YEAR_RE = re.compile(r"\b(20\d{2})\b")
# Never let a credential value into shared memory; locations are fine.
SECRET_RE = re.compile(
    r"(?:password|passwd|密码|密钥|token|secret|api[ _-]?key)\s*(?:[:=＝]\s*|[A-Za-z0-9]{6,})",
    re.I,
)


TOPIC_RE = re.compile(r"^\s*TOPIC\s*[:：]\s*(.+)$", re.I)


def split_topic(raw):
    """The model output may lead with a 'TOPIC: …' line — a short human heading.
    Returns (topic_or_None, rest_text). clean_facts would drop the line anyway;
    splitting first gives the journal block a readable title instead of the raw
    first prompt sentence, which made every subagent session look identical-noisy."""
    lines = (raw or "").splitlines()
    for i, line in enumerate(lines[:2]):  # tolerate one blank/stray line before it
        m = TOPIC_RE.match(line)
        if m and m.group(1).strip():
            return m.group(1).strip(), "\n".join(lines[i + 1:])
    return None, raw or ""


def clean_title(text):
    """One-line, whitespace-collapsed, capped title: a long task prompt must never
    become the journal heading verbatim."""
    t = re.sub(r"\s+", " ", (text or "")).strip()
    return (t[:97] + "…") if len(t) > 100 else t


def clean_facts(text, date):
    """Keep only bullet lines that pass every gate: no secrets, no invented dates,
    no process chatter, no transcript echoes, no echoed shell commands."""
    out, seen = [], set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("-"):
            continue
        if is_noise(line.lstrip("- ")) or is_noise(line.lstrip("- ").split(":", 1)[-1]):
            continue  # process chatter can also arrive via the model/assistant path
        if SECRET_RE.search(line):
            continue
        m = YEAR_RE.search(line)
        if m and m.group(1) != date[:4]:
            continue
        if not fact_ok(line):
            continue
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
    return "\n".join(out[:6])


def heuristic(transcript):
    """Keyword fallback. Output is normalized to bullets so clean_facts — and with it
    the shared fact_ok gate — always applies; raw unfiltered lines must never reach
    the journal through a fallback path."""
    out = []
    for line in transcript.splitlines():
        line = line.strip()
        if line and DECISION_RE.search(line) and fact_ok(line):
            out.append("- " + BULLET_RE.sub("", line))
    return "\n".join(out[:6])


def main(argv=None):
    # Everything this tool needs comes from the environment (SHMEM_ROOT, the session
    # sources, SUMMARIZE_MODEL_*). An unexpected argument means the caller meant
    # something else — refuse instead of running a write against the memory tree.
    argparse.ArgumentParser(
        prog="shmem summarize",
        description="summarize agent sessions into journal/ (configured entirely by environment)").parse_args(argv)
    state = load_state()
    retry = load_retry()
    month = datetime.now(TZ).strftime("%Y-%m")
    os.makedirs(os.path.join(ROOT, "journal"), exist_ok=True)
    journal = os.path.join(ROOT, "journal", "%s.md" % month)
    seen = seen_blocks(journal)
    # Cross-block FACT dedup. Batch subagents share their prompt boilerplate, and
    # each session re-regurgitated the same "facts" into its own block — one
    # translation batch wrote 24 near-identical blocks in 2026-12. Seed with every
    # fact line any journal already carries: a block whose facts are all known
    # writes nothing, and new facts are counted once per run.
    seen_facts = set()
    fam = {}
    for path in glob.glob(os.path.join(os.path.dirname(journal), "*.md")):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("- "):
                        seen_facts.add(fnorm(line))
                        fam[fkey(line)] = fam.get(fkey(line), 0) + 1
        except Exception:
            pass
    processed = written = 0
    if not ENDPOINT or not MODEL:
        log("no SUMMARIZE_MODEL_URL/SUMMARIZE_MODEL configured — using keyword fallback only")
    else:
        warn = endpoint_warning(ENDPOINT)
        if warn:
            log(warn)

    # Round-robin the sources instead of draining dsh first: under a per-run cap
    # a dsh backlog alone would eat every slot and starve hermes entirely.
    queues = []
    for name, fn in SOURCES:
        try:
            queues.append((name, list(fn())))
        except Exception as exc:  # one broken source must not stop the other
            log("%s sessions: %s" % (name, fail_reason(exc)))
    output_full = False
    for idx in range(max([len(q) for _, q in queues] or [0])):
        if output_full:
            break
        for agent, items in queues:
            if idx >= len(items):
                continue
            if processed >= MAX_SESSIONS_PER_RUN:
                break
            key, marker, title, transcript, date = items[idx]
            sid = "%s:%s" % (agent, key)
            rec = retry.get(sid)
            pending_retry = isinstance(rec, dict) and rec.get("marker") == marker
            if state.get(sid) == marker and not pending_retry:
                continue
            if not pending_retry and marker_equivalent(state.get(sid), marker):
                mark_done(state, sid, marker)  # legacy marker format; session unchanged
                continue
            if quiet_skip(marker):
                continue  # still growing; marker not advanced, picked up next run
            if len(transcript) < MIN_CONTENT_CHARS:
                mark_done(state, sid, marker)
                continue
            if ENDPOINT and MODEL:
                try:
                    raw_facts, how = ask_model(transcript, date), "model"
                except Exception as exc:
                    raw_facts, how = heuristic(transcript), "fallback(%s)" % fail_reason(exc)
            else:
                raw_facts, how = "", "no-model"
            topic, facts_text = split_topic(raw_facts)
            facts = clean_facts(facts_text, date)
            if not facts:
                facts = clean_facts(heuristic(transcript), date)
            if facts:
                keep = []
                for l in facts.splitlines():
                    if fnorm(l) in seen_facts:
                        continue
                    k = fkey(l)
                    if fam.get(k, 0) >= FACT_FAMILY_MAX:
                        log("%s: family-capped fact (%d near-identical already journalled): %s"
                            % (sid, fam[k], l[:70]))
                        continue
                    keep.append(l)
                facts = "\n".join(keep)
            processed += 1
            is_fallback = how.startswith("fallback")
            if not facts or facts.strip().upper() == "NONE":
                mark_done(state, sid, marker)  # looked at, nothing durable; commit the marker
                if is_fallback:
                    note_fallback(sid, marker, retry, False, how)
                elif sid in retry:
                    retry.pop(sid, None)
                    save_retry(retry)
                continue
            if written + len(facts) > MAX_OUTPUT_BYTES:
                mark_done(state, sid, marker)
                output_full = True
                break
            if is_fallback and pending_retry and rec.get("written"):
                # This marker already has its low-quality fallback block; count the
                # retry attempt and wait for a run where the model works.
                note_fallback(sid, marker, retry, False, how)
                continue
            safe_title = clean_title(SECRET_RE.sub("[redacted]", topic or title or key))
            # Keyword-fallback output must announce itself in the journal, not just in
            # the log: a low-quality block that reads like a normal auto-summary
            # pollutes retrieval and injected digests silently. The marker text stays
            # constant (the reason goes to the log) so dedup remains stable across runs.
            tag = " (LOW-QUALITY fallback)" if how.startswith("fallback") else ""
            block = "\n### auto-summary%s · %s · %s · %s\n%s\n" % (tag, date, agent, safe_title, facts)
            key_block = block.lstrip("\n")
            if key_block in seen:
                mark_done(state, sid, marker)  # identical facts already delivered
                if is_fallback:
                    note_fallback(sid, marker, retry, True, how)
                elif sid in retry:
                    retry.pop(sid, None)
                    save_retry(retry)
                continue
            seen.add(key_block)
            with open(LOCK, "w") as lf:
                flock(lf, LOCK_EX)
                try:
                    with open(journal, "a", encoding="utf-8") as fh:
                        fh.write(block)
                finally:
                    flock(lf, LOCK_UN)
            mark_done(state, sid, marker)  # only after the block is on disk
            for line in facts.splitlines():
                seen_facts.add(fnorm(line))
                k = fkey(line)
                fam[k] = fam.get(k, 0) + 1
            written += len(facts)
            log("%s %s %s (%d chars)" % (agent, key, how, len(facts)))
            if is_fallback:
                note_fallback(sid, marker, retry, True, how)
            elif sid in retry:
                retry.pop(sid, None)
                save_retry(retry)

    if written:
        try:
            subprocess.run(["bash", os.path.join(ROOT, "tools", "make-digest.sh")], timeout=20)
        except Exception:
            pass
    log("run done: processed=%d written=%d" % (processed, written))
    print("processed=%d written=%d" % (processed, written))


if __name__ == "__main__":
    main()
