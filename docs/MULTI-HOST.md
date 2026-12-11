# Multi-host memory: git as the sync layer

shmem is single-host where it counts — `flock` serializes writers on **one** host, and
that host runs the timers. When a second machine (a laptop, a spoke) needs the same
memory tree, the transport is git: the markdown was chosen partly so that it can be.

This is the supported path, implemented by `tools/shmem-git.py` (`shmem/gitback.py`).

## Topology

```
        <hub>  (bare repo — the ONLY point hosts push to)
       /     \
  host A       host B
  (authoritative: runs the timers)   (a laptop: offline reads, occasional writes)
```

Deliberately **hub-and-spoke, not peer-to-peer**: nobody pushes into another machine's
working tree, so a sync can never overwrite a file another agent is mid-edit on. The
worst a sync can do is refuse and report a conflict.

The hub can be anything git speaks: a path or a `git+ssh://` URL on a machine you
control, or a private GitHub repo. For a spoke that must not be able to touch anything
else, use a restricted deploy key authorized only on that repo.

## Wire it up

One-time, on the authoritative host:

```sh
SHMEM_ROOT=/root/shared-memory python3 tools/shmem-git.py init \
    --hub /srv/git/shared-memory.git
```

A URL hub (`https://…`, `git@…:…`, `ssh://…`) must already **exist on the git
host** — `init` never creates a remote repo, only local bare ones. (The host's
git transport must also work non-interactively: an ssh deploy key per repo, or a
git credential helper for https.)

This creates the bare hub if needed, turns the tree into a working copy, writes
`.gitignore` (all derived state) and `.gitattributes` (`journal/* merge=union`),
installs the **secret-guard pre-commit hook**, refuses to seed if the tree already
contains credential material, and pushes.

On every other host, clone and re-arm the guard (hooks never travel):

```sh
git clone /srv/git/shared-memory.git /root/shared-memory
SHMEM_ROOT=/root/shared-memory python3 tools/shmem-git.py guard-install
```

The guard needs `SHMEM_SECRET_FILES` (paths only, never values) in its almost-empty
hook environment: list them once in `<root>/.git-shmem.env`, which is git-ignored.

Then run the sync on a timer on every host (`units/shmem-git-sync.{service,timer}`, or
`make install-units SHMEM_GIT_HUB=...`), and check it with `shmem-git.py status` or
`shmem health`.

## What sync does (and refuses to do)

`commit local edits → rebase onto the hub → push`, serialized per tree by a lock file.

* **Journal appends merge automatically** (`merge=union`): two hosts writing the same
  month on the same day is normal operation, not a conflict.
* **A `facts/` conflict STOPS the sync**: two machines disagreeing about current truth
  deserves a human. The rebase is aborted, nothing is lost, `status` shows ahead/behind,
  and the next successful sync happens after someone resolves it.
* **Secrets cannot enter history**: the staged blobs are guard-checked before every
  commit — timer-run or manual (`git commit` hits the same hook). A refusal clears the
  index so a later hookless commit cannot smuggle the staged value in; the files keep
  the edits.
* **Offline is fine**: commits pile up locally (`ahead N`), the next sync pushes them.

## Failure notes (read once, then forget)

* History is derived like the index: a corrupted repo is re-cloned from the hub, not
  autopsied; if the hub is gone, any fully-synced tree can rebuild it.
* `DIGEST.md` is intentionally untracked — each host regenerates it from the markdown.
  A fresh clone runs `make digest` on its first timer pass.
* `git pull --rebase --autostash` means a *dirty-but-unstaged* file cannot block the
  sync; only committed divergence can conflict. Keep long edits out of the git path or
  commit early — commits are cheap and this is git's whole point.
* Do not enable the sync timer and also hand-edit on two hosts inside the same timer
  interval without reading the conflict note above: the union merge covers the journal
  only, by design.
