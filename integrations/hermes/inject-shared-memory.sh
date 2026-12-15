#!/bin/bash
# hermes integration: pre_llm_call hook that injects the shmem digest ONCE per session.
#
# Contract (hermes shell hooks): JSON payload on stdin, optional {"context": "..."} JSON on stdout.
# Event-driven "aggregation": before injecting, refresh DIGEST.md and snapshot the agent's
# private memory into the journal, so no extra cron entry is needed.
set -uo pipefail
export TZ="${SHMEM_TZ:-UTC}"

ROOT="${SHMEM_ROOT:-.}"
LABEL="${SHMEM_HOOK_LABEL:-Shared memory (auto-injected): the digest below is shared with the other agents; the full entries live in the shmem root (INDEX.md, facts/, journal/) — read the files directly when you need detail.}"

payload=$(cat 2>/dev/null || true)
sid=$(printf '%s' "$payload" | sed -n 's/.*"session_id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n1)
sid=$(printf '%s' "${sid:-default}" | tr -c 'A-Za-z0-9._-' '_' | cut -c1-80)

log="$ROOT/.hook.log"
printf '%s event=%s sid=%s TMPDIR=%s\n' "$(date '+%FT%T')" \
  "$(printf '%s' "$payload" | sed -n 's/.*"hook_event_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')" \
  "$sid" "${TMPDIR:-}" >> "$log" 2>/dev/null

state_dir="${TMPDIR:-/tmp}/shmem-hook"
mkdir -p "$state_dir" 2>/dev/null
find "$state_dir" -type f -mtime +3 -delete 2>/dev/null

stamp="$state_dir/$sid.stamp"
if [ -e "$stamp" ]; then
  exit 0
fi
touch "$stamp" 2>/dev/null

# --- aggregation step (best effort, bounded) ---
here=$(cd "$(dirname "$0")" && pwd)
[ -x "$here/snapshot-memory.sh" ] && timeout 5 bash "$here/snapshot-memory.sh" >/dev/null 2>&1
[ -x "$ROOT/tools/make-digest.sh" ] && timeout 5 bash "$ROOT/tools/make-digest.sh" >/dev/null 2>&1

digest="$ROOT/DIGEST.md"
[ -r "$digest" ] || exit 0
body=$(head -c 9000 "$digest")

PY=$(command -v python3 2>/dev/null)
[ -n "${PY:-}" ] || exit 0

# Deliver the recipient's inbox: show every un-ACKed message in this session's context,
# archive it to the journal under the protocol lock, then delete the inbox file (the
# protocol's ACK). Legacy single files inbox/TO-<agent>.md and per-message queues
# inbox/TO-<agent>/*.md are both read.
AGENT="${SHMEM_HOOK_AGENT:-hermes}"
inbox_block=$(ROOT="$ROOT" SHMEM_TZ="${SHMEM_TZ:-UTC}" "$PY" - "$AGENT" <<'PYEOF'
import fcntl, os, sys
from datetime import datetime
from pathlib import Path
try:
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo(os.environ.get("SHMEM_TZ", "UTC")))
except Exception:
    now = datetime.now()
root = Path(os.environ["ROOT"])
agent = sys.argv[1]
inbox = root / "inbox"
queue = inbox / f"TO-{agent}"
msgs, archived, err = [], False, ""
try:
    with open(root / ".lock", "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            files = []
            legacy = inbox / f"TO-{agent}.md"
            if legacy.is_file():
                files.append(legacy)
            if queue.is_dir():
                files.extend(p for p in sorted(queue.glob("*.md")) if p.is_file())
            for p in files:
                try:
                    text = p.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if text:
                    msgs.append((p, text))
            if msgs:
                journal = root / "journal" / f"{now:%Y-%m}.md"
                journal.parent.mkdir(parents=True, exist_ok=True)
                with open(journal, "a", encoding="utf-8") as jf:
                    for p, text in msgs:
                        rel = p.relative_to(root)
                        jf.write(f"\n## {now:%Y-%m-%d %H:%M} inbox → {agent}（自动投递，已 ACK）\n")
                        jf.write(f"- 来源：{rel}\n\n{text}\n")
                for p, _ in msgs:
                    p.unlink()
                archived = True
                try:
                    if queue.is_dir() and not any(queue.iterdir()):
                        queue.rmdir()
                except OSError:
                    pass
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
except Exception as exc:
    err = str(exc)
if not msgs:
    sys.exit(0)
if archived:
    head = (f"【共享记忆·inbox 投递（给 {agent}）】以下消息已在本轮上下文交付，"
            f"并自动归档到 journal/{now:%Y-%m}.md、从 inbox 删除（投递即 ACK）：")
else:
    head = f"【共享记忆·inbox 投递（给 {agent}）】以下消息仍在 inbox（自动归档失败：{err}），请处理："
parts = [head]
for p, text in msgs:
    parts.append(f"--- {p.relative_to(root)} ---\n{text}")
sys.stdout.write("\n\n".join(parts))
PYEOF
)
if [ -n "$inbox_block" ]; then
  body="$body

$inbox_block"
fi

printf '%s' "$body" | "$PY" -c '
import json, sys
label = sys.argv[1]
print(json.dumps({"context": label + "\n\n" + sys.stdin.read()}))
' "$LABEL"
exit 0
