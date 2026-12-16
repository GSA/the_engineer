#!/usr/bin/env python3
"""Tests for the shared-docs replay eval aggregation (the_engineer#a96f)."""

import unittest
from unittest import mock

import eval_shared_docs


def pr(created, merged, entries, merge_commits=0):
    return {"created": created, "merged": merged, "entries": entries, "merge_commits": merge_commits}


class ReplayTests(unittest.TestCase):
    def test_counts_are_aggregate_and_use_the_check_thresholds(self):
        big = [("README.md", 5, 30, False)]
        small = [("README.md", 1, 1, False)]
        status = [("context/status.md", 1, 0, False)]
        prs = [
            pr("2026-01-01T00:00:00Z", "2026-01-05T00:00:00Z", small),
            pr("2026-01-02T00:00:00Z", "2026-01-06T00:00:00Z", big, merge_commits=1),
            pr("2026-01-03T00:00:00Z", "2026-01-07T00:00:00Z", status),
            pr("2026-01-10T00:00:00Z", "2026-01-11T00:00:00Z", [("src/a.py", 9, 9, False)]),
        ]
        result = eval_shared_docs.replay(prs, since="2026-01-01T00:00:00Z")
        self.assertEqual(result["prs"], 4)
        self.assertEqual((result["warn"], result["fail"]), (1, 1))
        self.assertEqual((result["updated_from_base"], result["updated_from_base_flagged"]), (1, 1))
        self.assertEqual(result["overlapped"], 1)  # the second PR was open while the first merged, both on README.md
        self.assertEqual(result["updated_from_base_flagged_or_overlapped"], 1)

    def test_overlap_history_before_the_cutoff_counts_but_is_not_reported(self):
        shared = [("README.md", 1, 1, False)]
        prs = [pr("2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z", shared),  # before the window
               pr("2026-01-02T00:00:00Z", "2026-01-12T00:00:00Z", shared)]  # opened before, merged inside
        result = eval_shared_docs.replay(prs, since="2026-01-10T00:00:00Z")
        self.assertEqual((result["prs"], result["overlapped"]), (1, 1))

    def test_output_names_no_paths_or_numbers(self):
        result = eval_shared_docs.replay([pr("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z",
                                             [("README.md", 1, 1, False)])], since="2026-01-01T00:00:00Z")
        self.assertTrue(all(isinstance(value, int) for value in result.values()))

    def test_merge_totals_sums_every_key(self):
        self.assertEqual(eval_shared_docs.merge_totals([{"prs": 1, "warn": 0}, {"prs": 2, "warn": 1}]),
                         {"prs": 3, "warn": 1})


class FetchPrsTests(unittest.TestCase):
    """The merged-PR listing is capped; a full page must fail rather than undercount."""

    SINCE = __import__("datetime").datetime(2026, 1, 1)

    def fake_gh(self, listing):
        def gh_json(*args):
            if args[:2] == ("pr", "list"):
                self.assertEqual(args[args.index("--limit") + 1], "3")
                return listing
            return [[]]
        return gh_json

    def listing(self, count):
        return [{"number": n, "createdAt": "2026-01-01T00:00:00Z", "mergedAt": "2026-01-02T00:00:00Z"}
                for n in range(1, count + 1)]

    def test_listing_below_the_cap_is_complete(self):
        with mock.patch.object(eval_shared_docs, "gh_json", self.fake_gh(self.listing(2))):
            self.assertEqual(len(eval_shared_docs.fetch_prs("o/r", self.SINCE, limit=3)), 2)

    def test_listing_that_reaches_the_cap_is_an_explicit_error(self):
        with mock.patch.object(eval_shared_docs, "gh_json", self.fake_gh(self.listing(3))):
            with self.assertRaisesRegex(RuntimeError, "incomplete.*3"):
                eval_shared_docs.fetch_prs("o/r", self.SINCE, limit=3)

    def test_main_exits_nonzero_without_printing_totals_when_truncated(self):
        with mock.patch.object(eval_shared_docs, "gh_json", self.fake_gh(self.listing(3))), \
                mock.patch.object(eval_shared_docs, "PR_LIMIT", 3), \
                mock.patch("sys.stdout") as out, mock.patch("sys.stderr"):
            self.assertEqual(eval_shared_docs.main(["o/r"]), 1)
        out.write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
