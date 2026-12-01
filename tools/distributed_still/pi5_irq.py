"""Temporarily route the Pi 5's two RP1 camera interrupts to separate CPUs."""

from contextlib import contextmanager, ExitStack
import fcntl
import os
from pathlib import Path
import signal
import subprocess


_PROC = Path("/proc")


def _camera_counts():
    """Read cumulative interrupt counts keyed by RP1 CFE IRQ and online CPU."""
    with (_PROC / "interrupts").open() as source:
        cpus = [int(cpu.removeprefix("CPU")) for cpu in source.readline().split()]
        counts = {}
        for line in source:
            fields = line.split()
            if fields[-1:] == ["rp1-cfe"] and "rp1_irq_chip" in fields:
                irq = int(fields[0].removesuffix(":"))
                counts[irq] = dict(zip(cpus, map(int, fields[1:1 + len(cpus)]), strict=True))
    if len(counts) != 2 or not {2, 3}.issubset(cpus):
        raise RuntimeError("Splitting CSI IRQs requires two RP1 CFE interrupts and online CPUs 2 and 3")
    return counts


def _set_affinity(path, cpus):
    if path.read_text().strip() == cpus:
        return
    if os.geteuid() == 0:
        path.write_text(cpus + "\n")
    else:
        result = subprocess.run(["sudo", "-n", "tee", str(path)], input=cpus + "\n",
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if result.returncode:
            raise RuntimeError(f"Cannot set {path} to {cpus}: {result.stderr.strip()}")
    if path.read_text().strip() != cpus:
        raise RuntimeError(f"Kernel did not retain IRQ affinity {cpus} in {path}")


def _restore_affinity(path, cpus):
    # A disconnect can deliver both SIGHUP and SIGINT while sudo is restoring the mask.
    pending = []

    def defer(signum, frame):
        pending.append(signum)

    with ExitStack() as handlers:
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            previous = signal.signal(sig, defer)
            handlers.callback(signal.signal, sig, previous)
        _set_affinity(path, cpus)
    if pending:
        signal.raise_signal(pending[0])


@contextmanager
def split_csi_irqs():
    """Pin the two camera IRQs for one capture and restore their original allowed CPU lists."""
    irqs = sorted(_camera_counts())
    paths = [_PROC / "irq" / str(irq) / "smp_affinity_list" for irq in irqs]
    bindings = []
    with ExitStack() as stack:
        # A second capture must not change the masks between our snapshot and restoration.
        lock = stack.enter_context(paths[0].open())
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another capture is already managing the CSI IRQs") from error
        for irq, cpu, path in zip(irqs, (2, 3), paths, strict=True):
            original = path.read_text().strip()
            stack.callback(_restore_affinity, path, original)
            _set_affinity(path, str(cpu))
            bindings.append(dict(irq=irq, cpu=cpu, previous_affinity=original))
        before = _camera_counts()
        yield bindings
        after = _camera_counts()
        for binding, path in zip(bindings, paths, strict=True):
            irq, cpu = binding["irq"], binding["cpu"]
            if irq not in before or irq not in after or before[irq].keys() != after[irq].keys():
                raise RuntimeError(f"IRQ topology changed during capture for CSI IRQ {irq}")
            delta = {core: count - before[irq][core] for core, count in after[irq].items()}
            if (path.read_text().strip() != str(cpu) or delta[cpu] <= 0
                    or any(n != 0 for core, n in delta.items() if core != cpu)):
                raise RuntimeError(f"CSI IRQ {irq} was not delivered exclusively to CPU {cpu}: {delta}")
            binding["interrupt_count"] = delta[cpu]
