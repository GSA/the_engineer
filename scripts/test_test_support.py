import os
from pathlib import Path
import pwd
import unittest

import local_env
import test_support


class PrivateEnvironmentTests(unittest.TestCase):
    def test_fixture_isolates_state_and_every_home_lookup(self):
        real_home, real_state = Path.home(), local_env.STATE
        inner = unittest.TestCase()
        env = test_support.private_environment(inner)
        try:
            self.assertEqual(local_env.STATE, env.state)
            self.assertEqual(env.state, env.root / "environment")
            for seen in (Path.home(), Path(os.environ["HOME"]), Path(pwd.getpwuid(os.getuid()).pw_dir)):
                self.assertEqual(seen, env.home)
            self.assertTrue(env.home.is_dir())
            self.assertNotIn(real_home, (env.home, *env.home.parents))
        finally:
            inner.doCleanups()
        self.assertEqual((Path.home(), local_env.STATE), (real_home, real_state))
        self.assertFalse(env.root.exists())

    def test_fixture_accepts_a_state_name_and_other_home_attributes(self):
        class Holder:
            HOME = Path("/unpatched")

        inner = unittest.TestCase()
        env = test_support.private_environment(inner, state="checkout/.local/environment", homes=(Holder,))
        try:
            self.assertEqual(env.state, env.root / "checkout/.local/environment")
            self.assertEqual(Holder.HOME, env.home)
        finally:
            inner.doCleanups()
        self.assertEqual(Holder.HOME, Path("/unpatched"))


if __name__ == "__main__":
    unittest.main()
