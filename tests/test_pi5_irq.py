"""Check temporary CSI IRQ routing, delivery verification and rollback."""

from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "distributed_still"))
import pi5_irq


class IrqRoutingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.proc = Path(temporary.name)
        self.enterContext(patch.object(pi5_irq, "_PROC", self.proc))
        self.enterContext(patch.object(pi5_irq.os, "geteuid", return_value=0))
        self.a = self.proc / "irq" / "802" / "smp_affinity_list"
        self.b = self.proc / "irq" / "791" / "smp_affinity_list"
        for path, permitted in [(self.a, "1,3"), (self.b, "0-3")]:
            path.parent.mkdir(parents=True)
            path.write_text(permitted + "\n")
        self.counts()

    def counts(self, a="200 0 0 0", b="200 0 0 0"):
        (self.proc / "interrupts").write_text(
            "    CPU0 CPU1 CPU2 CPU3\n"
            f"802:  {a}  rp1_irq_chip 48 Level rp1-cfe\n"
            f"791:  {b}  rp1_irq_chip 47 Level rp1-cfe\n"
            "792:  700 0 0 0  rp1_irq_chip 46 Level rp1-other\n")

    def assert_restored(self):
        self.assertEqual((self.a.read_text().strip(), self.b.read_text().strip()), ("1,3", "0-3"))

    def test_dynamic_irqs_use_separate_cpus_and_count_only_during_capture(self):
        with pi5_irq.split_csi_irqs() as bindings:
            self.assertEqual((self.a.read_text().strip(), self.b.read_text().strip()), ("3", "2"))
            with self.assertRaisesRegex(RuntimeError, "already managing"):
                with pi5_irq.split_csi_irqs():
                    self.fail("overlapping capture entered")
            self.counts(a="200 0 0 13", b="200 0 12 0")
        self.assertEqual(bindings, [dict(irq=791, cpu=2, previous_affinity="0-3", interrupt_count=12),
                                    dict(irq=802, cpu=3, previous_affinity="1,3", interrupt_count=13)])
        self.assert_restored()

    def test_restore_on_interrupted_capture(self):
        with self.assertRaises(KeyboardInterrupt):
            with pi5_irq.split_csi_irqs():
                raise KeyboardInterrupt
        self.assert_restored()

    def test_restore_after_partial_setup(self):
        set_affinity = pi5_irq._set_affinity

        def interrupt_after_write(path, cpus):
            set_affinity(path, cpus)
            if path == self.a and cpus == "3":
                raise OSError("interrupted write")

        with patch.object(pi5_irq, "_set_affinity", side_effect=interrupt_after_write):
            with self.assertRaisesRegex(OSError, "interrupted write"):
                with pi5_irq.split_csi_irqs():
                    self.fail("partially configured capture entered")
        self.assert_restored()

    def test_cancellation_during_cleanup_restores_both_masks(self):
        set_affinity = pi5_irq._set_affinity

        def interrupt_restore(path, cpus):
            if path == self.a and cpus == "1,3":
                signal.raise_signal(signal.SIGINT)
            set_affinity(path, cpus)

        with patch.object(pi5_irq, "_set_affinity", side_effect=interrupt_restore):
            with self.assertRaises(KeyboardInterrupt):
                with pi5_irq.split_csi_irqs():
                    self.counts(a="200 0 0 13", b="200 0 12 0")
        self.assert_restored()

    def test_reject_inactive_or_misrouted_interrupts(self):
        for counts in ["200 0 0 0", "201 0 0 12"]:
            with self.subTest(counts=counts):
                self.counts()
                with self.assertRaisesRegex(RuntimeError, "not delivered exclusively"):
                    with pi5_irq.split_csi_irqs():
                        self.counts(a=counts, b="200 0 11 0")
                self.assert_restored()

    def test_sudo_failure_reports_the_path_and_reason(self):
        with patch.object(pi5_irq.os, "geteuid", return_value=1000), patch.object(
                pi5_irq.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr="permission denied")
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "791/smp_affinity_list to 2: permission denied"):
                with pi5_irq.split_csi_irqs():
                    self.fail("capture with denied permission entered")
        self.assertEqual(run.call_args.args[0], ["sudo", "-n", "tee", str(self.b)])
        self.assert_restored()

    def test_unsupported_machine_does_not_touch_affinity(self):
        (self.proc / "interrupts").write_text("    CPU0 CPU1\n791: 1 0 rp1_irq_chip 47 Level rp1-cfe\n")
        with self.assertRaisesRegex(RuntimeError, "two RP1 CFE"):
            with pi5_irq.split_csi_irqs():
                self.fail("unsupported capture entered")
        self.assert_restored()


if __name__ == "__main__":
    unittest.main()
