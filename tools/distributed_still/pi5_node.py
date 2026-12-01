"""Run the single-Pi still example and stream its two PNGs back to the workstation."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import threading


MODULES = ("opencv_sync.py", "still_pair.py", "still_exposure.py", "opencv_still.py")


def run(output):
    # The workstation keeps stdin open for the lifetime of the job. EOF also
    # cancels a run whose cameras are still starting or waiting for the trigger.
    trigger = threading.Event()
    def read_trigger(commands):
        if commands.readline() == b"shoot\n":
            trigger.set()
            commands.read(1)
        os.kill(os.getpid(), signal.SIGINT)

    def request_on_ready():
        output.write(b'{"event":"ready"}\n')
        output.flush()
        trigger.wait()

    with tempfile.TemporaryDirectory(prefix="bcamsync-pi5-still-") as temporary:
        scratch = Path(temporary)
        commands = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
        sources = json.loads(commands.readline())
        for name in MODULES:
            (scratch / name).write_text(sources[name])
        threading.Thread(target=read_trigger, args=(commands,), daemon=True).start()
        sys.path.insert(0, temporary)
        from opencv_still import main

        try:
            bindings = None
            with ExitStack() as stack:
                if "pi5_irq.py" in sources:
                    (scratch / "pi5_irq.py").write_text(sources["pi5_irq.py"])
                    from pi5_irq import split_csi_irqs

                    for sig in (signal.SIGHUP, signal.SIGTERM):
                        previous = signal.signal(sig, signal.default_int_handler)
                        stack.callback(signal.signal, sig, previous)
                    bindings = stack.enter_context(split_csi_irqs())
                    print("CSI IRQ affinity: " + ", ".join(f"IRQ {b['irq']} on CPU{b['cpu']}" for b in bindings),
                          flush=True)
                shot = main(["--output", temporary, *sys.argv[1:]], request_on_ready=request_on_ready)
        except (OSError, RuntimeError, ValueError) as error:
            output.write(json.dumps({"event": "error", "message": str(error)}).encode() + b"\n")
            output.flush()
            raise
        metadata = json.loads((shot / "metadata.json").read_text())
        if bindings is not None:
            metadata["csi_irq_affinity"] = bindings
        images = [shot / filename for filename in ("board-1.png", "board-2.png")]
        for frame, path in zip(metadata["frames"], images, strict=True):
            with path.open("rb") as source:
                frame["sha256"] = hashlib.file_digest(source, "sha256").hexdigest()
            frame["length"] = path.stat().st_size
        output.write(json.dumps({"event": "saved", "metadata": metadata}).encode() + b"\n")
        for path in images:
            with path.open("rb") as source:
                shutil.copyfileobj(source, output)
        output.flush()


if __name__ == "__main__":
    # Both the example and the native camera library print diagnostics on fd 1.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as protocol:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        try:
            run(protocol)
        except KeyboardInterrupt:
            sys.exit("Pi 5 shot cancelled")
        except (OSError, ValueError, RuntimeError, EOFError) as error:
            sys.exit(f"Pi 5 capture failed: {error}")
