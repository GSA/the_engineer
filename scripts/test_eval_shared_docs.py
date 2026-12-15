#!/usr/bin/env python3
"""Tests for the shared-docs replay eval aggregation (the_engineer#a96f)."""

import unittest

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


if __name__ == "__main__":
    unittest.main()
