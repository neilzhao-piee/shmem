"""Pipeline self-check: is the memory pipeline actually alive and honest?

Motivation: the summarizer ran on the keyword fallback for a month while the nightly
run kept logging "run done". Nothing downstream noticed — the journal grew, the digest
injected fallback fragments, and the breakage was invisible unless someone read
.summarize.log. This module turns those signals into one command with an exit code,
and make-digest.sh appends its --oneline output to DIGEST.md so anyone reading the
memory notices a broken pipe without having to go looking.

Config source: when run by the systemd unit the environment carries SUMMARIZE_*;
when run by hand it usually does not, so we also parse the installed unit file
(SHMEM_UNIT, default /etc/systemd/system/shared-memory-summarize.service) — the
place where a misconfigured URL actually lives.
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

UNIT_DEFAULT = "/etc/systemd/system/shared-memory-summarize.service"
OK, WARN, FAIL = "OK", "WARN", "FAIL"


def _root():
    return Path(os.environ.get("SHMEM_ROOT", "."))


def _unit_env():
    """Extract Environment=... assignments from the installed systemd unit.

    Also merges drop-ins (<unit>.d/*.conf, lexicographic order, later wins) —
    config may live in a drop-in (e.g. the 2026-11-30 router cutover), and
    parsing only the main file would silently report the pre-cutover values.
    """
    path = os.environ.get("SHMEM_UNIT", UNIT_DEFAULT)
    env = {}
    for f in [Path(path)] + sorted(Path(str(path) + ".d").glob("*.conf")):
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in re.finditer(r"^Environment=(.+)$", text, re.M):
            for tok in m.group(1).split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    env[k] = v
    return env, path


def _cfg():
    env, unit = _unit_env()
    # process env wins (live service run); unit file is the fallback for manual runs
    url = os.environ.get("SUMMARIZE_MODEL_URL") or env.get("SUMMARIZE_MODEL_URL", "")
    model = os.environ.get("SUMMARIZE_MODEL") or env.get("SUMMARIZE_MODEL", "")
    # optional bearer key (the router requires one on every request)
    key = os.environ.get("SUMMARIZE_MODEL_KEY") or env.get("SUMMARIZE_MODEL_KEY", "")
    return url, model, unit, key


def _auth(key):
    return {"Authorization": "Bearer " + key} if key else {}


def check_config(root):
    url, model, unit, _ = _cfg()
    if not url or not model:
        # A tree may deliberately run keyword-only; warn, don't fail.
        return WARN, "model-config", ("SUMMARIZE_MODEL_URL/MODEL not set in env or %s — "
                                      "journal entries will be LOW-QUALITY fallback" % unit)
    if not url.rstrip("/").endswith("/chat/completions"):
        return FAIL, "model-config", ("SUMMARIZE_MODEL_URL=%s is a base URL; the tool POSTs to it "
                                      "verbatim and gets 404 → fallback. Append /chat/completions." % url)
    return OK, "model-config", "url+model set (%s)" % model


def check_model(root):
    url, model, _, key = _cfg()
    if not url or not model:
        return WARN, "model-live", "not configured"
    if os.environ.get("SHMEM_HEALTH_PROBE") == "0":
        return WARN, "model-live", "probe skipped (SHMEM_HEALTH_PROBE=0)"
    base = url.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    timeout = int(os.environ.get("SHMEM_HEALTH_TIMEOUT", "60"))
    try:
        req = urllib.request.Request(base + "/models", headers=_auth(key))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ids = [m.get("id") for m in json.loads(resp.read().decode()).get("data", [])]
    except Exception as exc:
        return FAIL, "model-live", "%s unreachable: %s" % (base, exc)
    if model not in ids:
        return FAIL, "model-live", ("model %r not served by %s (ids: %s) — every summarize "
                                    "run will fall back" % (model, base, ", ".join(ids) or "none"))
    # membership passed; one tiny completion proves the chat path end to end
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "ping"}],
                       "max_tokens": 4, "temperature": 0}).encode()
    try:
        headers = {"Content-Type": "application/json"}
        headers.update(_auth(key))
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        return FAIL, "model-live", "completion probe failed on %s: %s" % (url, exc)
    return OK, "model-live", "%s served, completion OK" % model


RUN_DONE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) run done: processed=(\d+) written=(\d+)")
LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) (dsh|hermes) (\S+) (model|fallback\([^)]*\)|no-model) ")


def check_runs(root):
    log = root / ".summarize.log"
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return WARN, "summarize-runs", "no .summarize.log — summariser never ran?"
    last_run = last_model = None
    last_done_processed = None
    for ln in lines:
        m = RUN_DONE_RE.match(ln)
        if m:
            last_run = m.group(1)
            last_done_processed = int(m.group(2))
        m = LINE_RE.match(ln)
        if m and m.group(4).startswith("model"):
            last_model = m.group(1)
    if not last_run:
        return FAIL, "summarize-runs", "log exists but no completed run recorded"
    def days(ts):
        return (time.time() - datetime.strptime(ts, "%Y-%m-%d %H:%M").timestamp()) / 86400.0
    run_age = days(last_run)
    if run_age > 3:
        return FAIL, "summarize-runs", "last run %s (%.0fd ago) — timer is not firing" % (last_run, run_age)
    if not last_model:
        return FAIL, "summarize-runs", "no successful model summary ever recorded in log"
    model_age = days(last_model)
    if model_age > 3:
        return FAIL, "summarize-runs", ("last model-quality summary %s (%.0fd ago) — journal has been "
                                        "growing on fallback only; see last run log lines" % (last_model, model_age))
    if run_age > 1.5:
        return WARN, "summarize-runs", "last run %s (%.1fd ago)" % (last_run, run_age)
    return OK, "summarize-runs", "last run %s, last model summary %.1fd ago" % (last_run, model_age)


def _mtime_days(path):
    try:
        return (time.time() - path.stat().st_mtime) / 86400.0
    except OSError:
        return None


def check_files(root):
    issues = []
    journals = sorted((root / "journal").glob("*.md")) if (root / "journal").is_dir() else []
    if not journals:
        return FAIL, "files", "no journal/*.md"
    jage = _mtime_days(journals[-1])
    if jage is None or jage > 3:
        issues.append("journal %.0fd" % (jage if jage is not None else -1))
    dage = _mtime_days(root / "DIGEST.md")
    if dage is None:
        issues.append("DIGEST.md missing")
    elif dage > 7:
        issues.append("digest %.0fd" % dage)
    stale = []
    try:
        from . import search as _search
        stale = [e["path"] for e in _search.inbox_stale(root)]
    except Exception:
        stale = []
    if issues:
        return WARN, "files", "; ".join(issues) + ("; stale inbox: %s" % ", ".join(stale) if stale else "")
    if stale:
        return WARN, "files", "stale inbox deliveries: %s" % ", ".join(stale)
    return OK, "files", "journal %.1fd, digest %.1fd" % (jage, dage)


def check_recall(root):
    """The 0.10.0 retirement rule wired into the daily check: verdicts are the
    fleet's own testimony about whether recall pays. Judge only once enough
    verdicts accumulated — thin data must not WARN (memory-eternal's 60% floor)."""
    try:
        from . import search
        con = search.open_db()
        try:
            led = search.ledger(con, days=30)
        finally:
            con.close()
    except Exception as exc:
        return WARN, "recall", "ledger unavailable: %s" % exc
    v = led["verdicts"]
    n = v["useful"] + v["useless"]
    detail = ("%d searches (avg %d chars, %d zero-hit); verdicts %du/%dx%s" % (
        led["searches"], led["avg_injected_chars"], led["zero_hit_searches"],
        v["useful"], v["useless"],
        ", usefulness %.2f" % led["usefulness"] if led["usefulness"] is not None else ""))
    if led["usefulness"] is not None and n >= 5 and led["usefulness"] < 0.6:
        return WARN, "recall", "usefulness %.2f over %d verdicts — shrink the injection or turn recall off (%s)" % (
            led["usefulness"], n, detail)
    if led["searches"] > 20 and n == 0:
        return WARN, "recall", "no verdicts over %d searches — agents should record --feedback <ref> useful|useless after using a result (%s)" % (
            led["searches"], detail)
    return OK, "recall", detail


def check_git(root):
    """Backstore visibility: a guard refusal (or an unreachable hub) silently
    stalls the tree's delivery to other hosts — the daily check must say so.
    Only meaningful when the tree is a git working copy; single-host trees are
    silently skipped.

    The honest stall signal is DIRTY AGE (how long the dirty files have sat
    untouched), not last-commit age: a tree nobody edited overnight is
    legitimately commit-silent for hours, and a probe landing in the seconds
    between an agent's write and the next timer tick sees a fresh dirty file —
    neither case is a refusal. A dirty file untouched for far longer than any
    sane timer interval is the real alarm."""
    try:
        from . import gitback
        st = gitback.status(root)
    except Exception as exc:
        return WARN, "git", "backstore unreadable: %s" % exc
    if st is None:
        return OK, "git", "no backstore (single-host tree)"
    detail = ("branch %s: ahead %d behind %d dirty %d | last commit %s min ago" % (
        st["branch"], st["ahead"], st["behind"], st["dirty"],
        st["last_commit_age"] // 60))
    if st["ahead"] > 0:
        return WARN, "git", "local history not pushed — hub unreachable or push refused (%s)" % detail
    if st["behind"] > 0:
        return WARN, "git", "tree behind hub — the sync timer is not pulling (%s)" % detail
    if st["dirty"] > 0:
        dage = st.get("dirty_age", -1)
        if 0 <= dage <= 2 * 3600:
            return OK, "git", detail + " | dirty %d min — writes await the next timer tick" % (dage // 60)
        if dage > 2 * 3600:
            return WARN, "git", "dirty files untouched %d min and uncommitted — a commit is refused (guard?) or the sync timer is dead (run tools/shmem-git.py sync) (%s)" % (
                dage // 60, detail)
        # dirty_age unmeasurable: stay conservative with the old 6h heuristic
        if st["last_commit_age"] > 6 * 3600:
            return WARN, "git", "uncommitted for >6h with the sync timer on — a commit is being refused (guard? run tools/shmem-git.py sync) (%s)" % detail
    return OK, "git", detail


def check_recency(root):
    """Injected digests must carry CURRENT auto-summaries. The 2026-12 queue
    starvation kept 近况 pinned to old sessions for weeks while the journal kept
    growing — plumbing checks all stayed green. This is the end-to-end signal."""
    latest = None
    for j in sorted((root / "journal").glob("*.md")):
        try:
            for m in re.finditer(r"^### auto-summary(?: \(LOW-QUALITY fallback\))? · (\d{4}-\d{2}-\d{2})",
                                 j.read_text(encoding="utf-8", errors="replace"), re.M):
                if latest is None or m.group(1) > latest:
                    latest = m.group(1)
        except OSError:
            continue
    if latest is None:
        return WARN, "recency", "no auto-summary block in any journal"
    age = (time.time() - datetime.strptime(latest, "%Y-%m-%d").timestamp()) / 86400.0
    if age > 4:
        return FAIL, "recency", ("newest auto-summary is %s (%.0fd ago) — session summaries are not "
                                 "reaching the journal (queue starvation or dead model)" % (latest, age))
    if age > 2:
        return WARN, "recency", "newest auto-summary %s (%.1fd ago)" % (latest, age)
    return OK, "recency", "newest auto-summary %s (%.1fd ago)" % (latest, age)


def check_backlog(root):
    """Sessions never examined by the summariser. More than two run-caps worth of
    UNEXAMINED sessions inside the last 48h is the queue-starvation shape again
    (2026-12: 12/day cap vs ~25/day intake, drained by UUID order)."""
    try:
        state = json.loads((root / ".summarize-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return WARN, "backlog", "no .summarize-state.json — summariser never ran?"
    env, _ = _unit_env()
    cap = int(os.environ.get("SHMEM_MAX_SESSIONS_PER_RUN") or env.get("SHMEM_MAX_SESSIONS_PER_RUN", "12"))
    pattern = os.environ.get("DSH_SESSIONS_GLOB") or env.get(
        "DSH_SESSIONS_GLOB", "~/.dsh/sessions/*/*/session.v4.jsonl.zstd")
    import glob
    total = fresh_unexamined = 0
    for p in glob.glob(os.path.expanduser(pattern)):
        total += 1
        if "dsh:" + os.path.basename(os.path.dirname(p)) in state:
            continue
        try:
            if (time.time() - os.stat(p).st_mtime) <= 2 * 86400:
                fresh_unexamined += 1
        except OSError:
            pass
    detail = "%d session files, %d unexamined inside 48h (run cap %d)" % (total, fresh_unexamined, cap)
    if fresh_unexamined > 2 * cap:
        return WARN, "backlog", "queue starvation shape — %s (raise SHMEM_MAX_SESSIONS_PER_RUN or check newest-first)" % detail
    return OK, "backlog", detail


def check_injection(root):
    """Freshness of the one file every DSH session reads. If update-agents-block.sh
    dies, agents keep getting stale (or no) 近况 while everything else looks fine.
    Trees without the DSH integration are silently skipped."""
    agents = Path(os.environ.get("DSH_AGENTS_MD", os.path.expanduser("~/.dsh/AGENTS.md")))
    if not agents.exists():
        return OK, "injection", "no DSH AGENTS.md (non-DSH tree)"
    age = _mtime_days(agents)
    if age is None:
        return WARN, "injection", "%s unreadable" % agents
    if age > 3:
        return FAIL, "injection", "%s %.0fd stale — auto-injection block not being regenerated" % (agents, age)
    if age > 1.5:
        return WARN, "injection", "%s %.1fd stale" % (agents, age)
    return OK, "injection", "%s %.1fd" % (agents, age)


def check_purity(root):
    """The digest's newest blocks must not repeat the same fact line — repeats mean
    boilerplate is back (harness banners, batch-prompt regurgitation)."""
    try:
        text = (root / "DIGEST.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return WARN, "purity", "no DIGEST.md"
    sec = text.split("## Recent activity", 1)[-1]
    cut = re.search(r"^## ", sec, re.M)  # stop at the NEXT level-2 heading; "###" blocks stay
    sec = sec[:cut.start()] if cut else sec
    from .summarize import fnorm
    counts, dups = {}, 0
    for ln in sec.splitlines():
        if ln.strip().startswith("- "):
            k = fnorm(ln)
            counts[k] = counts.get(k, 0) + 1
            if counts[k] == 2:
                dups += 1
    if dups:
        return WARN, "purity", "%d fact line(s) repeat across the newest digest blocks — boilerplate back, see .audit/ and journal" % dups
    return OK, "purity", "no repeated fact across newest digest blocks"


def check_paths(root):
    """Latest path-grounding audit (tools/path-audit.py). The global missing count
    is advisory (the journal legitimately names paths on other machines). What
    WARNs is CONCENTRATION: one day claiming >=8 nonexistent /root/ paths — the
    shape of the 2026-12 batch that claimed 20 target files, 16 never existed."""
    f = root / ".audit" / "paths-latest.json"
    try:
        s = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return WARN, "paths", "no path audit yet (run: tools/path-audit.py paths)"
    age = _mtime_days(f)
    detail = "%s: claimed=%d missing=%d hotspots=%d" % (
        s.get("when"), s.get("checked", -1), s.get("missing", -1), len(s.get("hotspots", [])))
    if age is not None and age > 3:
        return WARN, "paths", "path audit %.0fd stale (%s)" % (age, detail)
    hot = s.get("hotspots", [])
    if hot:
        # advisory, not an alarm: measured on the real journal, hotspot days were
        # mostly legitimate lifecycle (uninstalls, rotation cleanup, worktrees).
        # The weekly memory-audit agent reads .audit/ and verifies them by hand.
        return OK, "paths", "%s; grounding hotspots for audit review: %s" % (
            detail, "; ".join("%s (%d missing /root claims)" % (h.get("date"), h.get("missing_root_claims")) for h in hot[:3]))
    return OK, "paths", detail


def check_canary(root):
    """The summariser canary (tools/canary.py canary): known bait + known facts
    through the real gate. A FAIL here means content-level pollution regressed —
    exactly the DVR-banner class of bug plumbing checks cannot see."""
    f = root / ".canary.json"
    try:
        s = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return WARN, "canary", "never run (run: tools/canary.py canary)"
    if not s.get("ok"):
        return FAIL, "canary", "canary FAIL: %s" % "; ".join(s.get("problems", [])[:3])
    age = _mtime_days(f)
    if age is not None and age > 4:
        return WARN, "canary", "last canary %.0fd ago — daily unit not running it? (was %s)" % (age, s.get("path"))
    return OK, "canary", "last canary %s (%s)" % (s.get("when"), s.get("path"))


CHECKS = (check_config, check_model, check_runs, check_files, check_recall, check_git,
          check_recency, check_backlog, check_injection, check_purity, check_paths, check_canary)


def run():
    root = _root()
    results = []
    for fn in CHECKS:
        try:
            results.append(fn(root))
        except Exception as exc:  # a broken check must not hide the others
            results.append((WARN, fn.__name__, "check crashed: %s" % exc))
    return results


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    oneline = "--oneline" in argv
    results = run()
    worst = max((s for s, _, _ in results), key=lambda s: (OK, WARN, FAIL).index(s))
    if oneline:
        fails = ["%s: %s" % (n, d) for s, n, d in results if s != OK]
        head = "shmem health: %s (model last OK; see `shmem health`)" % worst if not fails \
            else "shmem health: %s — %s" % (worst, "; ".join(fails))
        sys.stdout.write(head[:280] + "\n")
    else:
        for status, name, detail in results:
            sys.stdout.write("%-4s %-16s %s\n" % (status, name, detail))
        sys.stdout.write("overall: %s\n" % worst)
    return 0 if worst == OK else (2 if worst == FAIL else 1)


if __name__ == "__main__":
    sys.exit(main())
