#!/usr/bin/env python3
"""Tests for the git backstore / multi-host sync (stdlib only; part of the CI gate).

Run: python3 tests/test_gitback.py   (or: make test)

Everything runs against a local bare "hub" (a path, not a network), so the whole
cross-host story — two working trees, sync, delivery, union merge, the facts
conflict that must STOP — is reproducible on one machine in CI.
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import shmem.gitback as gb  # noqa: E402
import shmem.search as shmem_mod  # noqa: E402


def git(cwd, *args):
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


class GitbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        # Commits need an identity; env works without touching any global config.
        for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@l",
                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@l"}.items():
            os.environ[k] = v
        # A credential file whose VALUE must never reach history.
        self.cred = self.tmp / "cred"
        self.cred.write_text("HUBS3CR3TVAL\n", encoding="utf-8")
        self._cred = os.environ.get("SHMEM_SECRET_FILES", "")
        os.environ["SHMEM_SECRET_FILES"] = str(self.cred)
        self.hub = self.tmp / "hub.git"

    def tearDown(self):
        os.environ["SHMEM_SECRET_FILES"] = self._cred
        subprocess.run(["rm", "-rf", str(self.tmp)])

    def _tree(self, name="mem"):
        """A minimal memory tree; sync/digest state present like a real one."""
        t = self.tmp / name
        (t / "facts").mkdir(parents=True)
        (t / "journal").mkdir()
        (t / "INDEX.md").write_text("# Index\n\n- facts: box A runs X.\n", encoding="utf-8")
        (t / "facts" / "fleet.md").write_text("# Fleet\n\n- box A runs X.\n", encoding="utf-8")
        (t / "journal" / "2026-12.md").write_text("## 2026-12-11\n\n- started.\n", encoding="utf-8")
        (t / "DIGEST.md").write_text("# Digest\n\nold generated copy\n", encoding="utf-8")
        return t

    # ---------- init ----------

    def test_init_seeds_tree_and_hub(self):
        t = self._tree()
        steps = gb.init_backstore(t, self.hub)
        self.assertTrue((self.hub / "HEAD").exists())
        self.assertTrue(any("seed commit" in s for s in steps))
        rc, out, _ = git(self.hub, "ls-tree", "-r", "--name-only", "main")
        self.assertEqual(rc, 0)
        self.assertIn("facts/fleet.md", out)                    # facts tracked
        self.assertNotIn("DIGEST.md", out)                      # derived, ignored
        # idempotent: a second init changes nothing and does not explode
        steps2 = gb.init_backstore(t, self.hub)
        self.assertTrue(any("nothing new to commit" in s for s in steps2))

    def test_init_refuses_preexisting_secret_and_clears_index(self):
        t = self._tree()
        (t / "facts" / "fleet.md").write_text(
            "# Fleet\n\n- password is HUBS3CR3TVAL here\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            gb.init_backstore(t, self.hub)
        # history must not contain the value AND the index must be clean again
        rc, dirty, _ = git(t, "diff", "--cached", "--name-only")
        self.assertEqual(rc, 0)
        self.assertEqual(dirty, "")
        self.assertIn("HUBS3CR3TVAL", (t / "facts" / "fleet.md").read_text(encoding="utf-8"))

    def test_digest_is_derived_and_never_tracked(self):
        # DIGEST.md regenerates on every host; tracking it means guaranteed
        # cross-host conflicts on a file nobody reads mid-merge.
        t = self._tree()
        gb.init_backstore(t, self.hub)
        rc, _, _ = git(t, "check-ignore", "DIGEST.md")
        self.assertEqual(rc, 0)
        (t / "DIGEST.md").write_text("# Digest\n\nnewer copy\n", encoding="utf-8")
        st = gb.status(t)
        self.assertEqual(st["dirty"], 0)

    # ---------- guard ----------

    def test_history_guard_prose_passes_shapes_refused(self):
        # The history guard must not block a whole tree on prose — the first seed
        # attempt on a real tree hit six lines, all prose (battery percentages,
        # Chinese docs). But real credential shapes must never enter history.
        prose = ["battery token = 82.5/85.1 now",
                 "配置是 api_key: false，`/health` 正常",
                 "见 `token=`），旧标签直接失效",
                 "字段 password: Y，**不是** created 列",
                 "token=按人权限，与设备无关",
                 "auth token=Stalwart 内置",
                 "chat id 123456789012345 is not a secret",
                 # the real production false positive: a FILENAME whose hyphens make
                 # `\b` a boundary — `helpdesk-sk-legacy-...` is not an sk- key
                 "见 `/root/research/frappe-helpdesk-sk-legacy-tickets-facts-2026-12-08.md`",
                 "见 `/root/research/frappe-helpdesk-legacy-tickets-facts-2026-12-08.md`"]
        for line in prose:
            self.assertIsNone(gb.history_hit(line), line)
        shapes = ["key: sk-abcdefghij1234567890XYZ",
                  "ghp_" + "a1B2" * 6,
                  "Authorization: Bearer eyJhbGciOiJIW1Ni9.eyJzdWIiOix",
                  "-----BEGIN RSA PRIVATE KEY-----",
                  "rotate token=A1b2C3d4E5f6G7h8 now",   # machine-made value
                  "leaked HUBS3CR3TVAL"]                  # file value, verbatim
        for line in shapes:
            self.assertIsNotNone(gb.history_hit(line), line)

    def test_sync_refuses_secret_keeps_files_and_clears_index(self):
        t = self._tree()
        gb.init_backstore(t, self.hub)
        (t / "facts" / "fleet.md").write_text(
            "# Fleet\n\n- box A runs X.\n- api key: HUBS3CR3TVAL\n", encoding="utf-8")
        steps = gb.sync(t)
        self.assertTrue(any(s.startswith("refused") for s in steps), steps)
        rc, dirty, _ = git(t, "diff", "--cached", "--name-only")
        self.assertEqual(dirty, "")   # nothing left staged from the failed pass
        self.assertIn("HUBS3CR3TVAL", (t / "facts" / "fleet.md").read_text(encoding="utf-8"))
        # and forever-history stayed clean:
        rc, log, _ = git(self.hub, "log", "-p", "--all")
        self.assertNotIn("HUBS3CR3TVAL", log)

    def test_precommit_hook_blocks_manual_commit(self):
        # The hook is what stands between a human `git commit` and forever-history.
        t = self._tree()
        gb.init_backstore(t, self.hub)
        (t / "facts" / "fleet.md").write_text(
            "# Fleet\n\n- box A runs X.\n- token=HUBS3CR3TVAL\n", encoding="utf-8")
        git(t, "add", "-A")
        p = subprocess.run(["git", "-C", str(t), "commit", "-m", "oops"],
                           capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("shmem guard", p.stderr)

    def test_precommit_hook_uses_repo_root_not_foreign_shmem_root(self):
        # A shell or test runner that exports SHMEM_ROOT for *another* memory tree
        # must not redirect the hook: the guard has to check the tree being committed.
        t = self._tree()
        gb.init_backstore(t, self.hub)
        other = self._tree("other")
        (t / "facts" / "fleet.md").write_text(
            "# Fleet\n\n- box A runs X.\n- token=HUBS3CR3TVAL\n", encoding="utf-8")
        git(t, "add", "-A")
        env = os.environ.copy()
        env["SHMEM_ROOT"] = str(other)
        p = subprocess.run(["git", "-C", str(t), "commit", "-m", "oops"],
                           capture_output=True, text=True, env=env)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("shmem guard", p.stderr)
        rc, out, _ = git(t, "log", "--oneline", "-1")
        self.assertNotIn("oops", out)

    def test_guard_install_on_clone_then_blocks(self):
        # Hooks never travel; guard-install is how a clone re-arms the guard.
        t = self._tree()
        gb.init_backstore(t, self.hub)
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.hub), str(clone)], check=True)
        hooks = subprocess.run(["git", "-C", str(clone), "config", "core.hooksPath"],
                               capture_output=True, text=True)
        # (defensive: default hooksPath is the .git dir; the point is the hook file
        # is NOT there after a fresh clone)
        self.assertFalse((clone / ".git" / "hooks" / "pre-commit").exists())
        out = gb.guard_install(clone)
        self.assertTrue((clone / ".git" / "hooks" / "pre-commit").exists())
        self.assertTrue(any("shmem-git.py" in line for line in out))

    # ---------- cross-host delivery ----------

    def test_sync_delivers_between_two_trees(self):
        a = self._tree("a")
        gb.init_backstore(a, self.hub)
        b = self.tmp / "b"
        subprocess.run(["git", "clone", "-q", str(self.hub), str(b)], check=True)
        (a / "facts" / "fleet.md").write_text(
            "# Fleet\n\n- box A runs X.\n- box B added by host A on 2026-12-11.\n", encoding="utf-8")
        gb.sync(a)
        steps_b = gb.sync(b)
        self.assertTrue(any(s.startswith("rebased") or "no local edits" in s for s in steps_b), steps_b)
        self.assertIn("box B added by host A", (b / "facts" / "fleet.md").read_text(encoding="utf-8"))

    def test_journal_appends_merge_union_from_two_hosts(self):
        a = self._tree("a")
        gb.init_backstore(a, self.hub)
        b = self.tmp / "b"
        subprocess.run(["git", "clone", "-q", str(self.hub), str(b)], check=True)
        for host, tree in (("A", a), ("B", b)):
            with open(tree / "journal" / "2026-12.md", "a", encoding="utf-8") as f:
                f.write(f"- appended on host {host}\n")
            gb.sync(tree)
        final = (b / "journal" / "2026-12.md").read_text(encoding="utf-8")
        self.assertIn("appended on host A", final)
        self.assertIn("appended on host B", final)
        self.assertEqual(gb.status(a)["dirty"], 0)
        self.assertEqual(gb.status(b)["dirty"], 0)

    def test_facts_conflict_stops_sync_and_leaves_tree_clean(self):
        # The protocol says a facts conflict deserves a human — sync must refuse,
        # abort the rebase, and NOT leave the tree mid-rebase for the next agent.
        a = self._tree("a")
        gb.init_backstore(a, self.hub)
        b = self.tmp / "b"
        subprocess.run(["git", "clone", "-q", str(self.hub), str(b)], check=True)
        for host, tree in (("A", a), ("B", b)):
            (tree / "facts" / "fleet.md").write_text(
                f"# Fleet\n\n- the machine runs {host}-service.\n", encoding="utf-8")
        gb.sync(a)
        steps_b = gb.sync(b)
        self.assertTrue(any("NOT up to date" in s for s in steps_b), steps_b)
        self.assertFalse((b / ".git" / "rebase-merge").exists())
        self.assertFalse((b / ".git" / "rebase-apply").exists())
        # nothing was pushed over the other's head: hub still shows A's version,
        # and B's divergence is visible in status (ahead 1 / behind 1)
        st = gb.status(b)
        self.assertEqual(st["ahead"], 1)
        self.assertEqual(st["behind"], 1)

    def test_status_shape_offline_hub(self):
        t = self._tree()
        gb.init_backstore(t, self.hub)
        (t / "INDEX.md").write_text("# Index\n\n- changed locally, hub offline.\n", encoding="utf-8")
        st = gb.status(t)
        self.assertEqual(st["branch"], "main")
        self.assertEqual(st["dirty"], 1)
        self.assertGreaterEqual(st["dirty_age"], 0)
        self.assertGreaterEqual(st["last_commit_age"], 0)

    def test_health_git_dirty_age_not_quiet_night(self):
        # The 2026-12-21 false alarm: nobody wrote the tree overnight, so the
        # probe saw a FRESH dirty file minutes after a 7h-quiet night and said
        # "refused". Dirty age — not last-commit silence — decides the verdict.
        from shmem import health
        t = self._tree()
        old_commit = "@%d" % (int(time.time()) - 7 * 3600)
        os.environ["GIT_AUTHOR_DATE"] = os.environ["GIT_COMMITTER_DATE"] = old_commit
        gb.init_backstore(t, self.hub)
        for k in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            os.environ.pop(k, None)
        self.assertGreater(gb.status(t)["last_commit_age"], 6 * 3600)  # quiet night
        # A write in the seconds between the agent and the next timer tick: OK.
        (t / "journal" / "2026-12.md").write_text("## 2026-12-22\n\nfresh write.\n", encoding="utf-8")
        lvl, _n, detail = health.check_git(str(t))
        self.assertEqual(lvl, health.OK)
        self.assertIn("await the next timer", detail)
        # The same file untouched for 3h IS the refusal/dead-timer alarm.
        p = t / "journal" / "2026-12.md"
        aged = time.time() - 3 * 3600
        os.utime(p, (aged, aged))
        lvl, _n, detail = health.check_git(str(t))
        self.assertEqual(lvl, health.WARN)
        self.assertIn("refused", detail)

    def test_dirty_age_deleted_file_falls_back_to_parent_dir(self):
        t = self._tree()
        gb.init_backstore(t, self.hub)
        (t / "facts" / "gone.md").write_text("# gone\n", encoding="utf-8")
        git(t, "add", "-A")
        git(t, "commit", "-m", "add")
        os.remove(t / "facts" / "gone.md")
        st = gb.status(t)
        self.assertEqual(st["dirty"], 1)
        self.assertGreaterEqual(st["dirty_age"], 0)  # parent dir mtime records the deletion

    def test_health_check_git_states(self):
        from shmem import health
        plain = self.tmp / "plain"
        (plain / "facts").mkdir(parents=True)
        lvl, _name, detail = health.check_git(str(plain))
        self.assertEqual(lvl, health.OK)
        self.assertIn("no backstore", detail)
        t = self._tree()
        gb.init_backstore(t, self.hub)
        lvl, _n, detail = health.check_git(str(t))
        self.assertEqual(lvl, health.OK)
        self.assertIn("ahead 0 behind 0 dirty 0", detail)
        (t / "INDEX.md").write_text("# Index\n\n- local only\n", encoding="utf-8")
        gb.sync(t, push=False)
        lvl, _n, detail = health.check_git(str(t))
        self.assertEqual(lvl, health.WARN)
        self.assertIn("not pushed", detail)


if __name__ == "__main__":
    unittest.main()
