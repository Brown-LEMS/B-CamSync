"""Exercise the deployed Pi 5 IRQ policy against fixture device bindings."""

import fcntl
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


POLICY = Path(__file__).resolve().parents[1] / "tools/pi5_csi_irq/apply.sh"


class HostRoutingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.proc = self.root / "proc"
        self.sys = self.root / "sys"
        self.model = self.proc / "device-tree/model"
        self.model.parent.mkdir(parents=True)
        self.model.write_bytes(b"Raspberry Pi 5 Model B Rev 1.1\0")
        self.driver = self.sys / "bus/i2c/drivers/arducam-pivariety"
        self.driver.mkdir(parents=True)
        for number, address in ((51, "80000"), (52, "88000")):
            sensor = self.sys / f"devices/{number}-000c"
            node = self.sys / f"firmware/devicetree/base/rp1/i2c@{address}/arducam_pivariety@c"
            node.mkdir(parents=True)
            sensor.mkdir(parents=True)
            (sensor / "of_node").symlink_to(node)
            (self.driver / sensor.name).symlink_to(sensor)
        self.cfe = self.sys / "bus/platform/drivers/rp1-cfe"
        self.cfe.mkdir(parents=True)
        for name in ("1f00110000.csi", "1f00128000.csi"):
            (self.cfe / name).mkdir()
        self.irqs = self.proc / "interrupts"
        self.irqs.write_text("   CPU0   CPU1   CPU2   CPU3\n"
                             "1111: 5 0 0 0 rp1_irq_chip 48 Level rp1-cfe\n"
                             " 799: 2 0 0 0 rp1_irq_chip 47 Level rp1-cfe\n"
                             " 800: 6 0 0 0 another_chip  8 Level rp1-cfe\n"
                             " 801: 1 0 0 0 rp1_irq_chip 10 Level another-driver\n")
        self.first = self.proc / "irq/799/smp_affinity_list"
        self.second = self.proc / "irq/1111/smp_affinity_list"
        for path, value in ((self.first, "1,3"), (self.second, "0-3")):
            path.parent.mkdir(parents=True)
            path.write_text(value + "\n")

    def apply(self, inject=""):
        # macOS supplies flock(2) through fcntl but does not ship the Linux flock CLI.
        lock = ""
        if not shutil.which("flock"):
            lock = '''flock() { "$fixture_python" -c 'import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX)' "$3"; }'''
        script = f'source "$1"; fixture_python=$4; {lock}\n{inject}\napply_policy "$2" "$3"'
        return subprocess.run(["bash", "-c", script, "test", POLICY, self.proc, self.sys, sys.executable],
                              capture_output=True, text=True, timeout=10)

    def masks(self):
        return self.first.read_text().strip(), self.second.read_text().strip()

    def test_both_ports_and_receivers_set_dynamic_irqs(self):
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("799 on CPU2, IRQ 1111 on CPU3", result.stdout)
        self.assertEqual(self.masks(), ("2", "3"))
        times = [p.stat().st_mtime_ns for p in (self.first, self.second)]
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(times, [p.stat().st_mtime_ns for p in (self.first, self.second)])

    def test_single_board_or_incomplete_driver_binding_leaves_masks_untouched(self):
        (self.cfe / "1f00110000.csi").rmdir()
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.masks(), ("1,3", "0-3"))
        (self.cfe / "1f00110000.csi").mkdir()
        (self.driver / "51-000c").unlink()
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.masks(), ("1,3", "0-3"))

    def test_unrelated_ports_and_other_pi_models_do_not_change_affinity(self):
        self.model.write_bytes(b"Raspberry Pi 4 Model B Rev 1.1\0")
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.masks(), ("1,3", "0-3"))
        self.model.write_bytes(b"Raspberry Pi 5 Model B Rev 1.1\0")
        node = self.driver / "51-000c/of_node"
        node.unlink()
        other_bus = self.sys / "firmware/devicetree/base/rp1/i2c@70000/sensor@c"
        other_bus.mkdir(parents=True)
        node.symlink_to(other_bus)
        self.assertEqual(self.apply().returncode, 0)
        self.assertEqual(self.masks(), ("1,3", "0-3"))

    def test_eligible_but_missing_irq_or_cpu_is_reported(self):
        original = self.irqs.read_text()
        for text in (original.replace("CPU3", "CPU4"), original.replace("47 Level rp1-cfe", "47 Level other")):
            with self.subTest(text=text):
                self.irqs.write_text(text)
                self.assertNotEqual(self.apply().returncode, 0)
                self.assertEqual(self.masks(), ("1,3", "0-3"))

    def test_failure_after_second_write_restores_both_previous_masks(self):
        result = self.apply('''
            eval "$(declare -f set_affinity | sed '1s/set_affinity/write_mask/')"
            set_affinity() { write_mask "$@" && [[ $2 != 3 ]]; }
        ''')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.masks(), ("1,3", "0-3"))

    def test_busy_capture_lock_prevents_partial_writes(self):
        with self.first.open() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            # Check the kernel lock without waiting for the deployment timeout.
            result = self.apply('''flock() {
                "$fixture_python" -c 'import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)' "$3"
            }''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CSI IRQ routing is busy", result.stderr)
        self.assertEqual(self.masks(), ("1,3", "0-3"))


if __name__ == "__main__":
    unittest.main()
