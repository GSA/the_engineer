#!/usr/bin/env python3
"""Tests for the private workspace scratch eval (the_engineer#2g7x)."""

import tempfile
import unittest

import eval_workspace_tmp


class EvalTests(unittest.TestCase):
    def test_shared_scratch_collides_and_private_scratch_does_not(self):
        with tempfile.TemporaryDirectory() as root:
            result = eval_workspace_tmp.evaluate(root)
        self.assertEqual(result["before"], {"aaaa1111_s1": False, "bbbb2222_s1": True})
        self.assertEqual(result["after"], {"aaaa1111_s1": True, "bbbb2222_s1": True})


if __name__ == "__main__":
    unittest.main()
