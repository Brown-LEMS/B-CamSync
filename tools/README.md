# Developer tools

Minimal Pi 5 preview examples live in [`examples/`](../examples/README.md). This directory retains the larger capture, recording, remote-preview, and management applications for development.

## CI workflows

| Workflow | Trigger | Jobs | Scope |
| --- | --- | --- | --- |
| `native.yml` | Push and pull request | 1 ARM64 job | GCC software checks for the core, managed fake capture, Python interfaces, and Release tools |
| `full-validation.yml` | Manual | 2 ARM64 jobs | Full GCC core/Release/SDK/package checks and Clang sanitizer/fuzz/static-analysis checks |
| `wheels.yml` | Manual | 5 ARM64 builds + 1 publication job | Build and install-test CPython 3.11–3.15 core wheels, then publish a public Release |

Maintainers can run full validation or publish wheels using an account with permission to dispatch workflows:

```sh
gh workflow run full-validation.yml --repo Brown-LEMS/B-CamSync --ref main
# Replace the fixed rolling prerelease with the selected commit's wheels.
gh workflow run wheels.yml --repo Brown-LEMS/B-CamSync --ref main
# Publish a persistent version and give the wheel metadata the same version.
gh workflow run wheels.yml --repo Brown-LEMS/B-CamSync --ref main -f version=0.2.0
```

The optional version accepts `X.Y.Z` or `vX.Y.Z`. Empty input updates the same `rolling` Release and moves its tag to the selected workflow commit; it is marked as a prerelease. A supplied version creates a separate `vX.Y.Z` Release, with matching Python package metadata, and leaves rolling unchanged. Existing versioned Releases are rejected rather than overwritten, and an existing version tag must already point to the selected commit. Versioned Releases persist independently of later rolling builds. Rolling retains the source package version, so its installer always reinstalls even when that version is unchanged.

The five build jobs must all succeed before [`publish_wheels.py`](publish_wheels.py) runs. It verifies the complete wheel set and metadata. Initial rolling publication and versioned releases upload through a draft before becoming public. Later rolling updates keep the same Release published, replace its wheel assets in place, and update its tag and notes without unpublishing or republishing it. Publication is serialized across workflow runs. An interrupted initial upload leaves a draft; an interrupted rolling replacement leaves the Release published. An existing rolling draft can be completed by a later build; remove a failed versioned draft before retrying that version. GitHub Release immutability must be disabled for rolling updates; the publisher rejects an immutable rolling Release.

The workflows are independent. Publishing wheels does not trigger full validation. Daily checks do not advance the installable build. Authentication for publication uses the workflow's automatic `GITHUB_TOKEN` with write permission only in the publication job; Pi users download anonymously.

## Install a Release wheel

[`install_ci_wheel.py`](install_ci_wheel.py) uses only the Python standard library and pip to install from the public `rolling` Release. It requires no GitHub CLI, account, or token:

```sh
.venv/bin/python tools/install_ci_wheel.py
.venv/bin/python tools/install_ci_wheel.py --release v0.2.0
.venv/bin/python tools/install_ci_wheel.py --download-only dist/ci
```

It matches standard CPython 3.11–3.15 on Linux aarch64, requires glibc 2.36 or later, prints the selected Release and commit, checks asset size and SHA-256, and reinstalls only that core wheel into the running venv. It installs no camera SDK, OpenCV, or managed capture add-on. Missing, incompatible, or corrupt assets end the command. The default repository is `Brown-LEMS/B-CamSync`; `--repo OWNER/REPO` selects another public repository. See [installation](../docs/installation.md#install-a-prebuilt-core-wheel-recommended) for Pi setup and runtime dependencies.

The manual Actions wheel matrix uses [`wheels.Dockerfile`](wheels.Dockerfile) and [`build_wheel.sh`](build_wheel.sh), separately from the full GCC/Clang validation image. Each wheel is installed into a clean environment and exercises the core boundary, adapter behavior, and Release-tool tests before upload. Reproduce an ARM64 build locally with:

```sh
docker build --platform linux/arm64 -f tools/wheels.Dockerfile --build-arg PYTHON_VERSION=3.11 -t bcamsync-wheel .
mkdir -p build-linux/wheels
docker run --rm --platform linux/arm64 \
  --mount "type=bind,source=$PWD,target=/src,readonly" \
  --mount "type=bind,source=$PWD/build-linux/wheels,target=/wheels" bcamsync-wheel
.venv/bin/python -m unittest discover -s tools -p 'test_*wheel*.py' -v
```

## Capture and recording

Use the startup check on a Pi 5 with a working camera environment. It runs the selected [HTTP preview example](../examples/README.md#http-web-preview) in ten fresh processes and reports the success ratio. Set the cable position before each run and choose the same cameras in the same order for comparisons.

```sh
.venv/bin/python tools/check_camera_startup.py
```

Choose mode 1 for one board or mode 2 for two. Pick from the displayed camera numbers. For two boards, enter two numbers separated by a space, with the reference board first. To check each port individually with both boards connected, run single-board mode once per port.

The check runs the preview with `--verbose` to collect libcamera timeouts and per-attempt events while printing one summary per round. It uses a loopback HTTP listener and needs no browser or Pi display. A round passes when all selected boards publish a JPEG within 16 seconds, the log contains no libcamera frontend timeout, and the example shuts down cleanly. Dual-board startup uses the example's normal synchronization path without waiting for phase lock. The check pauses 0.5 seconds between processes and returns exit status 1 if any round fails.

To measure recovery and phase lock, supply two explicit camera IDs and a new results directory. Each fresh process can use up to 20 stream restarts per board during startup. The measurement records each attempt, the first JPEG from each board, the time when the application reports synchronization ready, and whether shutdown completed. The first deadline covers camera startup and HTTP publication. The synchronization deadline starts once both JPEGs are available.

```sh
.venv/bin/python -u tools/check_camera_startup.py \
  --camera-ids "$reference_id" "$second_id" --rounds 200 \
  --output-dir results/startup-200 --camera-timeout 100 --sync-timeout 30
```

Inspect `rounds.jsonl` for per-round outcomes and `001.log` onward for complete application output. When launching this check as a background job on the Pi, use `nohup env --default-signal=INT` before the command so the example receives the Ctrl+C used for normal shutdown.

[`opencv_capture.py`](opencv_capture.py) is the previous application-owned libcamera pipeline with synchronization reports, restart checks, browser preview, and optional MJPG AVI recording. It uses the installed synchronization core, Python libcamera, OpenCV, and NumPy. Copy its configuration template and replace both `camera_id` placeholders with the IDs reported by libcamera:

```sh
cp docs/configs/external_one_node_pi5.json group.json
.venv/bin/python -c 'import libcamera; manager = libcamera.CameraManager.singleton(); print([camera.id for camera in manager.cameras])'
```

Run synchronization checks, then record into a new directory to preserve previous files:

```sh
mkdir -p results
.venv/bin/python tools/opencv_capture.py group.json --seconds 60 --repeat 2 --output results/sync.json
.venv/bin/python tools/opencv_capture.py group.json --seconds 5 --repeat 1 \
  --video-dir results/mjpg-01 --output results/recording-sync.json
```

The recording run writes `board-a1.avi` and `board-a2.avi`, each a 1280×200 MJPG strip with four views. Check `passed` in the JSON report and decode both videos before relying on the result. Recording starts after readiness or a terminal synchronization failure; failure leaves the report unsuccessful and capture/recording continue for the requested duration. This is application behavior, separate from this library's synchronization core.

[`managed/capture.py`](managed/capture.py), [`managed/preview.py`](managed/preview.py), and [`managed/preview_record.py`](managed/preview_record.py) use the optional managed capture add-on. Keep the two browser scripts together. [`manage_group.py`](manage_group.py) uses the separately installed host client. Their deployment commands and managed recording format are described in [deployment](../docs/deployment.md).

## Remote paired stills

Run [remote_still.py](remote_still.py) on the development workstation to take one synchronized shot of an optical target with one B0267 on each Pi. The default SSH targets are `bapd8@192.168.0.100` (reference) and `bapd8@192.168.0.101` (follower). Each Pi needs a working checkout at `~/B-CamSync`, its project virtual environment, libcamera, the B-CamSync core, NumPy, OpenCV and chrony. The workstation needs Python 3.11 or later and noninteractive SSH access to both Pis.

```sh
# Target with 0.25 ms graduations
.venv/bin/python tools/remote_still.py --shutter 1/100 --on-enter --output results/target-stills

# Target with 0.02 ms graduations
.venv/bin/python tools/remote_still.py --shutter 1/1000 --on-enter --output results/target-stills
```

The shutter is the manual exposure time on both boards, in seconds (`1/100` by default). Press Enter at the ready prompt to request the shot. Omit `--on-enter` for an automatic shot once both boards are ready. As in the [single-Pi example](../examples/README.md#save-one-synchronized-still-pair), `--wait 1` (default) or `--wait 5` limits the time from the reference receiving the request to both exposures. PNG encoding and SSH transfer can finish after that deadline.

To override the default nodes, pass two positional SSH destinations in reference/follower order. For SSH aliases, also supply the Pi-to-Pi Ethernet addresses with `--address-a` and `--address-b`. Use `--remote-dir` for another checkout location. The launcher stages its worker and capture code in a temporary directory for each run and uses the Pi checkout's synchronization configuration.

The tool uses recent paired timestamps to select a future aligned frame index, reserving one extra frame period to deliver the nomination over SSH. Each Pi arms its own camera sequence and copies the corresponding full-resolution grayscale strip. Both exposures must follow the later arm time and fall within the requested window. The workstation publishes a shot directory after it has verified both downloads against the SHA-256 hashes from the Pis. The lossless `board-a1.png` and `board-b1.png` each retain all four 1280 × 800 views. Use the target visible in these images to measure exposure skew. The timestamp difference in `metadata.json` is computed in the estimated common clock domain. Each frame records its requested exposure (`requested_exposure_us`) and camera-reported exposure (`exposure_us`) in microseconds, along with the node address, sensor and mapped timestamps, mapping uncertainty and nominated and captured sequence numbers.

## Remote stills with two boards on one Pi 5

Run [remote_pi5_still.py](remote_pi5_still.py) on the development workstation. It defaults to `bapd8@192.168.0.106` and the project virtual environment in `~/B-CamSync`. The Pi runs the [single-Pi still example](../examples/README.md#save-one-synchronized-still-pair) from a temporary copy of the workstation's example files. Choose the shutter for the target's graduation.

```sh
# Target with 20 µs graduations
.venv/bin/python tools/remote_pi5_still.py --shutter 1/1000 --on-enter --output results/pi5-target-stills

# Target with 5 µs graduations (250 µs requested exposure)
.venv/bin/python tools/remote_pi5_still.py --shutter 1/4000 --on-enter --output results/pi5-target-stills
```

On the dual-B0267 Pi 5 at 5120 × 800 and 40 Hz, a verified `1/4000` shot reported 245 µs on both boards. The sensor sets exposure in 24.5 µs lines in this mode. Use the per-frame `exposure_us` field when comparing the illuminated span with the target graduations.

Add `--split-csi-irqs` to run the two RP1 camera frame interrupts on separate cores for the shot. The Pi assigns the two camera IRQs, in ascending IRQ order, to CPUs 2 and 3 before opening the cameras. This option requires permission to write IRQ affinity on the Pi (noninteractive `sudo` for an unprivileged camera user). The worker verifies interrupt counts on the selected CPUs and restores the original affinity masks before returning the images. The shot's `csi_irq_affinity` records each Linux IRQ number, CPU, previous mask and interrupt count. IRQ numbers can change on reboot. The `sensor_timestamp_ns` fields retain the values delivered by the camera stack.

Keep a visibly lit, steady scene in all four views of both boards during startup. Before synchronization, the Pi measures the response at the requested shutter, temporarily changes the shutter, then restores it. A failed optical check reopens both cameras, with at most three opens for this check. Press Enter when both boards are ready. Omit `--on-enter` for an automatic request. The same `--fps` (default 40), `--shutter` (default 1/100 s) and `--wait` (1 or 5 s) options apply. The Pi timestamps the request, nominates the two future camera sequences and captures them on its shared boot clock. Pass an optional SSH target to use a different Pi, or specify both `--camera-id-a` and `--camera-id-b` to override the default sorted camera order.

The workstation verifies both PNG hashes and each frame's `shutter_check` before publishing `board-1.png` (A, reference), `board-2.png` (B, follower) and `metadata.json`. The check records the successful optical attempt, shutter settings, three reported exposures and three sets of four view-brightness values. Each 5120 × 800 strip contains its four views from left to right. Each frame records the camera ID, nominated and captured sequences, requested and reported exposure in microseconds, and sensor timestamp. Here `timestamp_difference_us` is the absolute difference between sensor timestamps on the same Pi. The two-Pi tool calculates this field after mapping the clocks of both Pis. Use the illuminated pattern on the target to measure exposure skew and an independently calibrated reference to establish absolute exposure duration.

## Dual-Pi aiming preview

Run [remote_dual_preview.py](remote_dual_preview.py) on a workstation with FFmpeg's `ffplay` installed. It uses the same default SSH targets, camera selection and shutter settings as the paired still tool. For the 0.02 ms target, open the window with:

```sh
.venv/bin/python tools/remote_dual_preview.py --shutter 1/1000
```

The top row shows the reference Pi and the bottom row shows the follower. Each row contains the board's four views and displays its address, frame sequence and camera-reported exposure. Both cameras run at 40 fps by default and each sends its latest view at 8 fps. Use `--preview-fps` to change the display rate. The two live rows update independently for framing and focus. Press Q or Esc in the window, or close it, to release both cameras before taking a synchronized full-resolution still.

## Remote desktop preview

Run `remote_preview.py` on your development workstation. It uses Python 3.11 or later, OpenSSH, and FFmpeg's `ffplay`; it imports no B-CamSync package, camera SDK, OpenCV, or NumPy. The remote Pi must already have this repository, its working camera environment, and a completed camera configuration. SSH must work noninteractively using your normal host configuration, keys, and known-host entry.

Start the existing external-capture application remotely and open one local window per board:

```sh
.venv/bin/python tools/remote_preview.py pi5 \
  --remote-dir /home/bapd8/B-CamSync --config group.json
```

Replace `pi5` with your SSH alias or `user@host`, and use the absolute checkout path on the Pi. `--config` is a remote path, relative to that checkout by default. `--remote-python` defaults to the checkout's `.venv/bin/python`. The tool runs `tools/opencv_capture.py --http-preview --continuous --repeat 1`, forwards the Pi's loopback HTTP port through SSH, and feeds JPEG images to local ffplay windows. Each board image contains its four camera views. It starts no recording and installs or copies no remote files.

To view a preview application that is already running:

```sh
.venv/bin/python tools/remote_preview.py pi5 --attach --remote-port 8765
```

Close any player window, press Q/Esc in a player, or press Ctrl+C in the terminal to close the tool. Launch mode sends Ctrl+C to the remote application it started so the application can restore synchronization controls and release cameras. Attach mode only closes the local players and tunnel; the existing remote application keeps running. An interrupted SSH connection can prevent confirmation of remote cleanup; the tool reports that explicitly.

The local forwarding port is selected automatically and binds only to `127.0.0.1`. `--local-port` selects a fixed port, and `--remote-port` defaults to 8765. Preview defaults to 10 fps independently of acquisition; use `--fps 5` to reduce preview traffic and `--width 960` to resize local windows. Launch mode also sets the remote preview encoder rate; attach mode only changes the local polling rate. Remote progress and synchronization status are printed in the terminal. The tool waits up to `--startup-timeout 60` seconds for startup; transport failures and stale previews end the tool rather than displaying an indefinitely frozen image.

Run its standalone checks with the project environment:

```sh
.venv/bin/python -m unittest discover -s tools -p test_remote_preview.py -v
```

These checks use a local HTTP server and substitute SSH/player executables to exercise process ownership and data flow without opening cameras or windows.
