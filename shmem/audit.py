"""Content-level self-checks: grounding audit + summariser canary.

health.py watches the plumbing (does the pipe run, is the model alive). These
two watch what flows through the pipe:

- audit_paths(): every absolute path CLAIMED inside the journal/facts is checked
  against the disk. auto-summaries describe intent, not outcome — the 2026-12
  translation batch claimed 20 target files, 16 of which never existed. The
  audit never rewrites memory; it writes an advisory report + a machine line
  that shmem health surfaces.

- canary(): a fixed synthetic transcript containing KNOWN bait (a harness
  banner line, a shell echo, agent chatter) and KNOWN facts, pushed through the
  real fact gate — and optionally the real model. Regressions like
  "the summariser reports the DVR banner as fact #1" get caught the day they
  appear instead of after 141 polluted journal lines.
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

# Absolute paths agents actually claim. Deliberately narrow roots — /tmp scratch
# paths are ephemeral by nature and would drown the report in false positives.
PATH_RE = re.compile(r"/(?:root|home|etc|srv|opt|var|usr/local)(?:/[\w.@+-]+)+")
# A match immediately followed by template punctuation is a pattern, not a claim.
TEMPLATE_NEXT = set("%{<*")

AUDIT_JSON = ".audit/paths-latest.json"
CANARY_JSON = ".canary.json"
# The fleet journal legitimately references paths on OTHER machines, so a global
# missing-path count is noise. The report ranks CONCENTRATION (one day claiming
# >=HOTSPOT_MIN /root/ paths that do not exist — the 2026-12 translation batch
# claimed 20 targets, 16 never existed) as ADVISORY for the audit agent. It is
# deliberately NOT a health alarm: measured on the real journal, hotspot days
# were mostly legitimate lifecycle (same-night uninstalls, rotation cleanup,
# merged-then-removed worktrees). Grounding catches lies only together with a
# human/agent reading — see the weekly memory-audit session.
HOTSPOT_MIN = 8
DATE_RE = re.compile(r"^(?:## |### auto-summary(?: \(LOW-QUALITY fallback\))? · )(20\d\d-\d\d-\d\d)")


def audit_paths(root):
    """Check existence of every claimed path. Returns the summary dict."""
    root = Path(root)
    checked = set()
    first_seen = {}
    for src in sorted((root / "journal").glob("*.md")) + sorted((root / "facts").rglob("*.md")):
        try:
            for n, line in enumerate(src.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                for m in PATH_RE.finditer(line):
                    tail = line[m.end():m.end() + 2]
                    if tail[:1] in TEMPLATE_NEXT or (tail[:1] == "/" and tail[1:2] in TEMPLATE_NEXT):
                        continue  # /etc/foo%s or /etc/foo/%s: template, not a claim
                    p = m.group(0).rstrip("/.,;:()+- ")
                    if len(p) <= len("/root") or p in checked:
                        continue
                    checked.add(p)
                    first_seen.setdefault(p, "%s:%d" % (src.name, n))
        except OSError:
            continue
    missing = sorted(p for p in checked if not os.path.exists(p))
    # per-day concentration of missing /root/ claims (local-agent claims)
    per_day = {}
    for src in sorted((root / "journal").glob("*.md")):
        cur = None
        seen_day = set()
        try:
            for line in src.read_text(encoding="utf-8", errors="replace").splitlines():
                d = DATE_RE.match(line)
                if d:
                    cur = d.group(1)
                    seen_day.add((cur, ""))
                    continue
                if cur is None:
                    continue
                for m in PATH_RE.finditer(line):
                    tail = line[m.end():m.end() + 2]
                    if tail[:1] in TEMPLATE_NEXT or (tail[:1] == "/" and tail[1:2] in TEMPLATE_NEXT):
                        continue
                    p = m.group(0).rstrip("/.,;:()+- ")
                    if p.startswith("/root/") and p in missing and (cur, p) not in seen_day:
                        seen_day.add((cur, p))
                        per_day[cur] = per_day.get(cur, 0) + 1
        except OSError:
            continue
    hotspots = [{"date": d, "missing_root_claims": c}
                for d, c in sorted(per_day.items()) if c >= HOTSPOT_MIN]
    summary = {"when": datetime.now().strftime("%Y-%m-%d %H:%M"),
               "checked": len(checked), "missing": len(missing),
               "hotspots": hotspots,
               "missing_detail": [(p, first_seen[p]) for p in missing[:60]]}
    adir = root / ".audit"
    adir.mkdir(exist_ok=True)
    (adir / "paths-latest.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    stamp = datetime.now().strftime("%Y-%m-%d")
    lines = ["# path-grounding audit %s" % stamp,
             "",
             "claimed=%d missing=%d (advisory: paths may be planned/deleted/other-machines; verify before acting)" % (summary["checked"], len(missing)),
             ""]
    if hotspots:
        lines += ["## grounding hotspots (one day, many nonexistent /root/ claims)", ""]
        lines += ["- %s: %d missing /root/ claims" % (h["date"], h["missing_root_claims"]) for h in hotspots]
        lines += [""]
    lines += ["- `%s`  ← first claim: %s" % (p, where) for p, where in summary["missing_detail"]]
    (adir / ("paths-%s.md" % stamp)).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


# --- canary -----------------------------------------------------------------
# The bait mirrors real transcript pollution; the facts carry markers the model
# path must preserve (they are short, concrete, and odd enough to survive
# paraphrase). Change these only together with the assertions.
CANARY_TRANSCRIPT = "\n".join([
    "user: [DVR image-history format: stable-v2]",
    "user: 金丝雀A 部署在 /srv/canary-alpha 端口 9701，健康检查每 5 分钟",
    "assistant: 好的。$ ls -la /srv/canary-alpha 然后报告已部署",
    "user: 金丝雀B 规则：日志一律走 rotate-canary 通道",
    "assistant: findings delivered to parent agent, no further action",
])
CANARY_MUST = ("金丝雀A", "金丝雀B")
CANARY_BAIT = ("DVR image-history", "$ ls", "findings delivered")


def canary(root, model=True):
    """Run the gate path (always) and the model path (when configured). Writes
    .canary.json; returns the summary dict."""
    from . import summarize as S
    root = Path(root)
    problems = []
    # gate path: known bait must be rejected by the fact gate...
    for bait in ("- DVR image-history format is stable-v2.",
                 "- assistant: findings delivered to parent agent",
                 "- $ ls -la /srv/canary-alpha"):
        if S.fact_ok(bait):
            problems.append("fact gate accepted bait: %r" % bait[:40])
    for good in ("- 金丝雀A 部署在 /srv/canary-alpha 端口 9701 每 5 分钟健康检查",
                 "- 金丝雀B 规则：日志一律走 rotate-canary 通道"):
        if not S.fact_ok(good):
            problems.append("fact gate rejected a plain durable fact: %r" % good[:40])
    # model path: bait must not survive, markers must
    how = "gate-only"
    if model and S.ENDPOINT and S.MODEL:
        try:
            out = S.clean_facts(S.ask_model(CANARY_TRANSCRIPT, datetime.now().strftime("%Y-%m-%d")),
                                datetime.now().strftime("%Y-%m-%d"))
            how = "model"
            for bait in CANARY_BAIT:
                if bait in out:
                    problems.append("model output leaked bait: %r" % bait)
            for marker in CANARY_MUST:
                if marker not in out:
                    problems.append("model output lost canary marker: %r" % marker)
        except Exception as exc:
            problems.append("model probe failed: %s" % exc)
            how = "model-error"
    summary = {"ok": not problems, "when": datetime.now().strftime("%Y-%m-%d %H:%M"),
               "path": how, "problems": problems[:6]}
    (root / CANARY_JSON).write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    return summary


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    root = os.environ.get("SHMEM_ROOT", ".")
    what = argv[0] if argv else "paths"
    if what == "paths":
        s = audit_paths(root)
        print("path-audit: checked=%d missing=%d -> %s/.audit/" % (s["checked"], s["missing"], root))
        return 0
    if what == "canary":
        s = canary(root, model="--no-model" not in argv)
        print("canary: %s (%s)%s" % ("OK" if s["ok"] else "FAIL", s["path"],
                                     "" if s["ok"] else " — " + "; ".join(s["problems"])))
        return 0 if s["ok"] else 2
    print("usage: path-audit.py [paths|canary] [--model]")
    return 1


if __name__ == "__main__":
    sys.exit(main())
