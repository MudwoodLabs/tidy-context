"""fhc-update --links and arm.sh --log, against a throwaway HOME (no pull: that needs a remote)."""
import os
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
UPDATE = os.path.join(REPO, "tools", "fhc-update")
ARM = os.path.join(REPO, "skills", "fhc-delegate", "arm.sh")


class UpdateLinksTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = {"HOME": self.home, "PATH": os.environ["PATH"]}

    def run_update(self, *a):
        return subprocess.run([UPDATE, *a], env=self.env, capture_output=True, text=True)

    def test_links_point_into_the_clone(self):
        r = self.run_update("--links")
        self.assertEqual(r.returncode, 0, r.stderr)
        for name, target in [("fhc", "fhc"), ("fhc-undo", "tools/fhc-undo"), ("fhc-history", "tools/fhc-history"),
                             ("fhc-update", "tools/fhc-update"), ("fhc-local", "tools/fhc-local"),
                             ("fhc-model-check", "tools/fhc-model-check")]:
            p = os.path.join(self.home, ".local", "bin", name)
            self.assertTrue(os.path.islink(p), name)
            self.assertEqual(os.path.realpath(p), os.path.join(REPO, target))
        s = os.path.join(self.home, ".claude", "skills", "fhc-delegate")
        self.assertTrue(os.path.islink(s))
        self.assertEqual(os.path.realpath(s), os.path.join(REPO, "skills", "fhc-delegate"))
        self.assertTrue(os.path.isfile(os.path.join(s, "SKILL.md")))
        self.assertEqual(self.run_update("--links").returncode, 0)     # idempotent
        hooks = subprocess.run(["git", "-C", REPO, "config", "core.hooksPath"], capture_output=True, text=True)
        self.assertEqual(hooks.stdout.strip(), "githooks")
        self.assertIn("no private list", r.stderr)                     # this HOME has none

    def test_old_hand_copy_is_moved_not_deleted(self):
        s = os.path.join(self.home, ".claude", "skills", "fhc-delegate")
        os.makedirs(s)
        with open(os.path.join(s, "SKILL.md"), "w") as f:
            f.write("old copy")
        r = self.run_update("--links")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.islink(s))
        old = os.path.join(self.home, ".cache", "fhc")
        kept = [d for d in os.listdir(old) if d.startswith("old-skill-")]
        self.assertEqual(len(kept), 1)
        with open(os.path.join(old, kept[0], "SKILL.md")) as f:
            self.assertEqual(f.read(), "old copy")
        self.assertIn("moved the old hand copy", r.stdout)

    def test_bad_argument(self):
        self.assertEqual(self.run_update("--nope").returncode, 2)


class ArmLogTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = {"HOME": self.home, "PATH": os.environ["PATH"]}
        self.env.pop("FHC_DELEGATE_MODE", None)

    def arm(self, *a, **extra):
        return subprocess.run([ARM, *a], env={**self.env, **extra}, capture_output=True, text=True)

    def log(self, **extra):
        r = subprocess.run([ARM, "--log"], env={**self.env, **extra}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_env_wins(self):
        p = os.path.join(self.home, "x", "d.jsonl")
        self.assertEqual(self.log(FHC_DELEGATE_LOG=p), p)
        self.assertTrue(os.path.isdir(os.path.join(self.home, "x")))

    def test_default_or_bench(self):
        bench = os.path.join(REPO, "bench")
        want = (os.path.join(REPO, "bench", "delegations.jsonl") if os.path.isdir(bench)
                else os.path.join(self.home, ".local", "share", "fhc-delegate", "delegations.jsonl"))
        self.assertEqual(self.log(), want)

    def test_arm_modes_unchanged(self):
        r = subprocess.run([ARM], env={**self.env, "FHC_DELEGATE_MODE": "fhc"}, capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "fhc mode=fhc")
        r = subprocess.run([ARM], env={**self.env, "FHC_DELEGATE_MODE": "bogus"}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)

    def test_default_mode_is_fhc(self):
        self.assertNotIn("FHC_DELEGATE_MODE", self.env)
        r = self.arm()
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "fhc mode=fhc"), r.stderr)
        r = self.arm("--show")
        self.assertEqual(r.stdout.strip(), "mode=fhc (from default)")

    def test_random_mode_is_refused(self):
        def refused(**env):
            for a in ((), ("--show",)):
                r = self.arm(*a, **env)
                self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
                self.assertIn("fhc or stock", r.stderr)

        refused(FHC_DELEGATE_MODE="random")
        for _ in range(20):
            self.assertEqual(self.arm().stdout.strip(), "fhc mode=fhc")
        os.makedirs(os.path.join(self.home, ".config", "fhc-delegate"))
        with open(os.path.join(self.home, ".config", "fhc-delegate", "mode"), "w") as f:
            f.write("random\n")
        refused()

    def test_mode_file_first_word(self):
        os.makedirs(os.path.join(self.home, ".config", "fhc-delegate"))
        with open(os.path.join(self.home, ".config", "fhc-delegate", "mode"), "w") as f:
            f.write("stock  # note\n")
        self.assertEqual(self.arm().stdout.strip(), "stock mode=stock")


if __name__ == "__main__":
    unittest.main()
