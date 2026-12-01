"""Exercise persistent policy deployment without touching the host udev configuration."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


POLICY = Path(__file__).resolve().parents[1] / "tools" / "pi5_csi_irq"
RULE = "80-bcamsync-pi5-csi-irq.rules"


class PolicyInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        source = self.root / "checkout"
        source.mkdir()
        self.log = self.root / "events"
        self.rule = self.root / "rules" / RULE
        self.helper = self.root / "libexec" / "bcamsync-pi5-csi-irq"
        self.installer = source / "install.sh"
        # Redirect just the two system directories into the test installation.
        installer = (POLICY / "install.sh").read_text()
        installer = installer.replace("rule_dir=/etc/udev/rules.d", 'rule_dir="$TEST_ROOT/rules"')
        installer = installer.replace("helper_dir=/usr/local/libexec", 'helper_dir="$TEST_ROOT/libexec"')
        self.assertNotIn("=/etc/", installer)
        self.assertNotIn("=/usr/local/", installer)
        self.installer.write_text(installer)
        self.source_helper = source / "apply.sh"
        self.source_helper.write_text('#!/bin/sh\necho apply >> "$TEST_ROOT/events"\n')
        shutil.copyfile(POLICY / RULE, source / RULE)
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        for name, body in {"id": 'echo "${TEST_UID:-0}"', "udevadm": 'echo "$*" >> "$TEST_ROOT/events"'}.items():
            path = fake_bin / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        self.env = dict(os.environ, TEST_ROOT=str(self.root), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"])

    def launch(self, *args, **env):
        return subprocess.run(["sh", str(self.installer), *args], cwd=self.root, text=True, capture_output=True,
                              env={**self.env, **env})

    def test_install_update_and_remove(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.rule.read_bytes(), (POLICY / RULE).read_bytes())
        self.assertEqual(self.helper.read_bytes(), self.source_helper.read_bytes())
        self.assertTrue(os.access(self.helper, os.X_OK))
        self.source_helper.write_text('#!/bin/sh\necho updated >> "$TEST_ROOT/events"\n')
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.helper.read_bytes(), self.source_helper.read_bytes())
        result = self.launch("--remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.rule.exists())
        self.assertFalse(self.helper.exists())
        self.assertEqual(self.log.read_text().splitlines(), [
            "control --reload", "apply", "control --reload", "updated", "control --reload", "settle",
        ])

    def test_requires_root_and_propagates_application_failure(self):
        self.assertNotEqual(self.launch(TEST_UID="1000").returncode, 0)
        self.assertFalse(self.rule.exists())
        self.assertFalse(self.log.exists())
        self.source_helper.write_text("#!/bin/sh\nexit 9\n")
        self.assertEqual(self.launch().returncode, 9)


if __name__ == "__main__":
    unittest.main()
