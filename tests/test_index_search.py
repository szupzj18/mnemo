import contextlib
import glob
import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from helpers import DemoHome

from mnemo import kb as kb_mod
from mnemo.index import Index
from mnemo.search import DEFAULT_KINDS, build_match, recent, search, search_sql


def quiet_demo():
    with contextlib.redirect_stdout(io.StringIO()):
        return DemoHome()


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.demo = quiet_demo()
        self.demo.activate()
        self.idx = Index(self.demo.db)
        self.stats = self.idx.sync(home=self.demo.home)

    def tearDown(self):
        self.idx.close()
        self.demo.deactivate()
        self.demo.cleanup()

    def test_full_index(self):
        self.assertEqual(self.stats["files_new"], 6)
        self.assertEqual(self.stats["messages"], 53)
        counts = self.idx.counts()
        self.assertEqual({k: v["files"] for k, v in counts.items()}, {"claude": 2, "codex": 2, "dsh": 1, "pi": 1})

    def test_incremental_sync_is_a_noop_when_nothing_changed(self):
        stats = self.idx.sync(home=self.demo.home)
        self.assertEqual((stats["files_new"], stats["files_updated"], stats["files_removed"]), (0, 0, 0))

    def test_appended_and_removed_files(self):
        pi_file = glob.glob(self.demo.path(".pi", "agent", "sessions", "*", "*.jsonl"))[0]
        with open(pi_file, "a") as f:
            f.write('{"type":"message","timestamp":"2026-09-19T13:20:00Z",'
                    '"message":{"role":"user","content":[{"type":"text","text":"zebra crossing"}]}}\n')
        os.utime(pi_file, (time.time() + 5, time.time() + 5))
        stats = self.idx.sync(home=self.demo.home)
        self.assertEqual(stats["files_updated"], 1)
        self.assertEqual(len(search(self.idx, "zebra")), 1)

        os.remove(pi_file)
        stats = self.idx.sync(home=self.demo.home)
        self.assertEqual(stats["files_removed"], 0, "the archived copy stands in for it")
        self.assertEqual(len(search(self.idx, "zebra")), 1)

        os.environ["MNEMO_ARCHIVE"] = "off"
        try:
            stats = self.idx.sync(home=self.demo.home)
        finally:
            del os.environ["MNEMO_ARCHIVE"]
        self.assertEqual(stats["files_removed"], 1)
        self.assertEqual(search(self.idx, "zebra"), [])

    def test_sync_if_stale_throttles(self):
        self.assertIsNone(self.idx.sync_if_stale(min_interval=60))
        self.idx.db.execute("UPDATE meta SET value = ? WHERE key = 'last_sync'", (str(time.time() - 120),))
        stats = self.idx.sync_if_stale(min_interval=60)
        self.assertIsNotNone(stats)
        self.assertEqual(stats["files_removed"], 0)  # HOME is the demo home


class SearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo = quiet_demo()
        cls.idx = Index(cls.demo.db)
        cls.idx.sync(home=cls.demo.home)

    @classmethod
    def tearDownClass(cls):
        cls.idx.close()
        cls.demo.cleanup()

    def test_build_match_ands_terms_and_adds_cjk_grams(self):
        # Assert the query shape, not the FTS column names (an index detail).
        self.assertRegex(build_match("retry budget"), r'^\((\w+) : "retry"\*\) AND \(\1 : "budget"\*\)$')
        m = build_match("退避")
        self.assertRegex(m, r'\w+ : "退避"\*')
        self.assertIn('grams : (("退避"))', m)

    def test_quotes_are_escaped(self):
        self.assertIn('"a""b"', build_match('a"b'))

    def test_prefix_match_and_snippet_marks(self):
        hits = search(self.idx, "back")
        self.assertTrue(hits)
        self.assertTrue(all("[[" in h["snippet"] for h in hits))

    def test_and_semantics(self):
        self.assertEqual(len(search(self.idx, "retry budget")), len(search(self.idx, "budget retry")))
        self.assertEqual(search(self.idx, "backoff zzzunmatched"), [])

    def test_filters(self):
        self.assertEqual({h["source"] for h in search(self.idx, "backoff", sources=["pi"])}, {"pi"})
        self.assertTrue(all("relay" in h["cwd"] for h in search(self.idx, "backoff", cwd="relay")))
        self.assertTrue(all(h["ts"] >= "2026-09-25" for h in search(self.idx, "backoff", since="2026-09-25")))
        kinds = {h["kind"] for h in search(self.idx, "backoff", kinds=["tool_call"])}
        self.assertEqual(kinds, {"tool_call"})

    def test_search_plan_keeps_fts5_streaming_rank(self):
        # Aliasing bm25() to "rank" shadows FTS5's hidden rank column: ORDER BY
        # rank then sorts every match through a temp B-tree instead of letting
        # FTS5 stream rows in rank order (~2.4x slower on a 66k-match query).
        sql = search_sql(["messages MATCH ?", "kind IN ('text', 'summary')"])
        rows = self.idx.db.execute("EXPLAIN QUERY PLAN " + sql, ("demo", 10)).fetchall()
        plan = " ".join(str(r[-1]) for r in rows).upper()
        self.assertNotIn("TEMP B-TREE", plan)

    def test_limit(self):
        self.assertEqual(len(search(self.idx, "backoff", limit=3)), 3)


class CwdFilterEscapeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "index.db")
        self.home = os.path.join(tmp.name, "home")
        self.kb_dir = os.path.join(tmp.name, "kb")
        sessions = [
            ("sess-under", "/work/my_project_repo", "needle underscore match"),
            ("sess-wild-under", "/work/myXprojectXrepo", "needle wildcard underscore decoy"),
            ("sess-pct", "/work/dir_100%_done", "needle percent match"),
            ("sess-wild-pct", "/work/dir_1000_done", "needle wildcard percent decoy"),
            ("sess-slash", r"C:\work\my_project", "needle backslash match"),
        ]
        for sid, cwd, body in sessions:
            proj = os.path.join(self.home, ".claude", "projects", sid)
            os.makedirs(proj, exist_ok=True)
            with open(os.path.join(proj, sid + ".jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "type": "user", "sessionId": sid, "cwd": cwd,
                    "timestamp": "2026-10-01T10:00:00Z",
                    "message": {"role": "user", "content": body},
                }) + "\n")
        os.makedirs(self.kb_dir, exist_ok=True)
        for card_name, card_scope, card_title in [
            ("under-card.md", "cwd:/work/my_project_repo", "Escape wildcard in SQL LIKE"),
            ("decoy-card.md", "cwd:/work/myXprojectXrepo", "Decoy wildcard card"),
        ]:
            with open(os.path.join(self.kb_dir, card_name), "w", encoding="utf-8") as f:
                f.write(
                    "---\n"
                    "type: gotcha\n"
                    "scope:\n"
                    "- %s\n"
                    "sources:\n"
                    "- claude@demo:/work/s.jsonl#1\n"
                    "created: 2026-10-01\n"
                    "verified: 2026-10-01\n"
                    "---\n"
                    "# %s\n\n"
                    "Use needle keyword here.\n" % (card_scope, card_title)
                )
        env_patch = patch.dict(os.environ, {
            "HOME": self.home,
            "MNEMO_KB": "on",
            "MNEMO_KB_DIR": self.kb_dir,
            "MNEMO_ARCHIVE": "off",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.idx = Index(self.db_path)
        self.addCleanup(self.idx.close)
        self.idx.sync(home=self.home)

    def test_search_and_recent_escape_cwd_wildcards_literally(self):
        for needle_cwd, expected_sids in [
            ("my_project_repo", {"sess-under"}),
            ("MY_PROJECT_REPO", {"sess-under"}),
            ("100%", {"sess-pct"}),
            (r"C:\work\my_project", {"sess-slash"}),
        ]:
            hits = search(self.idx, "needle", cwd=needle_cwd, kinds=DEFAULT_KINDS)
            self.assertEqual({h["session_id"] for h in hits}, expected_sids, needle_cwd)
            rec = recent(self.idx, cwd=needle_cwd)
            self.assertEqual({r["session_id"] for r in rec}, expected_sids, needle_cwd)

    def test_search_with_kb_cards_filters_cwd_with_underscores(self):
        hits = search(
            self.idx,
            "needle",
            cwd="my_project_repo",
            kinds=kb_mod.default_kinds(DEFAULT_KINDS),
        )
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["kind"], "knowledge")
        self.assertEqual(hits[0]["card"]["id"], "under-card")
        self.assertEqual(hits[0]["cwd"], "/work/my_project_repo")
        self.assertEqual(hits[1]["session_id"], "sess-under")


if __name__ == "__main__":
    unittest.main()
