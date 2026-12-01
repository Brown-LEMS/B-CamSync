# Pi 5 Python examples

For setup from a blank card, follow the [fresh Pi walkthrough](../docs/pi-from-scratch.md), starting with Raspberry Pi Imager and SSH username/password configuration.

The six standalone preview scripts use application-owned libcamera capture with either local OpenCV windows or an HTTP web page. Each B0267 board supplies four views in one grayscale strip. The preview scripts use a 5120×800, 8-bit sensor mode, a 1280×200 preview, 40 fps, 10 ms exposure, and analogue gain 1.0. The [paired still example](#save-one-synchronized-still-pair) saves the full-size strips.

| Hardware | OpenCV windows | HTTP web preview | Synchronization |
| --- | --- | --- | --- |
| One Pi 5, one B0267 board | [`single_board.py`](single_board.py) | [`single_board_http.py`](single_board_http.py) | None: these scripts do not import this library |
| One Pi 5, two B0267 boards | [`opencv_sync.py`](opencv_sync.py) | [`opencv_sync_http.py`](opencv_sync_http.py) | `SyncSession` with one reusable `CameraTiming` adapter per board |
| Two Pi 5 nodes, one or two B0267 boards each | [`two_nodes_sync.py`](two_nodes_sync.py) | [`two_nodes_sync_http.py`](two_nodes_sync_http.py) | One group of detected boards with network clock estimation; [setup below](#two-pi-5-nodes-with-one-or-two-boards-each) |

Complete [installation](../docs/installation.md#python) with the compatible vendor camera stack. The OpenCV-window scripts below need a graphical session on the Pi; the HTTP alternatives later in this guide need no Pi display. Start the single-board window preview without arguments:

```sh
.venv/bin/python examples/single_board.py
```

Start synchronized preview with two boards:

```sh
.venv/bin/python examples/opencv_sync.py
```

The scripts enumerate libcamera devices, sort their IDs, and select the first one or two. They print the selected IDs and, for dual-board capture, the reference board. Enumeration does not identify board models; these examples expect the selected devices to be B0267 boards. Missing devices produce an error. No JSON configuration or additional example files are needed. Press q or Esc in an OpenCV window, or Ctrl+C in the terminal, to exit.

The one-Pi examples qualify each board with three consecutive valid frames. A startup cancellation or an expired two-second startup window reopens capture on the affected board, up to 20 retries. The terminal prints one line per retry and one when each board is ready. Use `-v` or `--verbose` for libcamera diagnostics and a `B-CamSync startup` JSON record per attempt. For two boards, the synchronization session starts after both streams qualify and their latest timestamps are within two frame periods. The status field `ready` indicates when synchronization itself is ready. [Startup measurement tool](../tools/README.md#capture-and-recording)

To inspect IDs or choose specific boards, use:

```sh
.venv/bin/python examples/single_board.py --list
.venv/bin/python examples/single_board.py 'CAMERA_ID'
.venv/bin/python examples/opencv_sync.py 'REFERENCE_CAMERA_ID' 'SECOND_CAMERA_ID'
```

All six scripts support `--list`, which uses the camera SDK without opening cameras or importing OpenCV/NumPy. It can run in a plain SSH terminal. The synchronization scripts also require the installed synchronization core. Explicit IDs preserve their supplied order; use them when additional cameras are attached or the physical reference board must stay fixed. The two-node examples can run `--list` without network arguments or clock executables.

The dual-board example constructs its single-node configuration in `sync_config()` and uses the first board as the phase reference. The application submits requests and reports sensor metadata through `CameraTiming`; this library chooses frame-period corrections automatically. The capture thread continues during synchronization shutdown so the adapter can confirm baseline restoration before cameras close.

The terminal reports synchronization state changes. With `-v`, it also shows phase, p95, and maximum error once per second. Preview is available during startup and continues if synchronization stops or faults; a visible image alone does not establish synchronization. Readiness uses sensor timestamps and does not replace optical validation. See [the first-run guide](../docs/getting-started.md) for interpretation.

## Save one synchronized still pair

On one Pi 5 with two B0267 boards, run this command to wait for synchronization, capture one pair and exit. It works over SSH.

```sh
.venv/bin/python examples/opencv_still.py --output stills
```

To choose when to take the shot, wait for the prompt and press Enter. During the wait both boards keep running. The exposure budget starts when you request the shot.

```sh
.venv/bin/python examples/opencv_still.py --shutter 1/1000 --on-enter --fps 30 --wait 5 --output stills
```

Keep a steady, visible scene in all four views of each board until the ready prompt. Before synchronization, the example samples image brightness at the requested shutter, changes to a probe shutter, then restores the requested shutter. Each view must brighten or darken in the expected direction and reverse that change on restoration. A failed check causes both cameras to close and reopen for a fresh check, with at most three opens for optical verification. If all attempts fail, the shot stops before the ready prompt. Check the lighting, view coverage and target position if the scene is too dark, saturated or moving during this step.

The default is 40 Hz with a one-second budget. Set the manual exposure of both boards with `--shutter` in seconds, for example `1/100` (default), `1/1000` for the 20 µs target or `1/4000` for the 5 µs target. Each frame in `metadata.json` includes the requested and camera-reported exposure in microseconds (`requested_exposure_us` and `exposure_us`). Choose `--wait 5` to allow the selector more time to wait for a small recent board-to-board timestamp difference. Near the deadline it nominates the next eligible pair. Both target frame numbers are fixed before exposure. A missed frame or a timestamp outside the requested window causes the command to exit with an error. The achieved timestamp difference is measured for each shot.

Each successful shot creates a new subdirectory with `board-1.png`, `board-2.png` and `metadata.json`. Each PNG holds the four grayscale views on its board in one strip. Each frame records its camera ID, target and captured frame numbers, raw sensor timestamp in nanoseconds on the Pi boot clock and a `shutter_check` containing the successful attempt, requested and probe settings, reported exposures and four view-brightness values at each of the three stages. The shot summary gives the absolute timestamp difference in microseconds and request-to-exposure time in milliseconds. The shutter check verifies a response to changing exposure. Read the optical target to measure exposure timing independently. For use outside this repository, copy [opencv_still.py](opencv_still.py), [opencv_sync.py](opencv_sync.py), [still_pair.py](still_pair.py) and [still_exposure.py](still_exposure.py) into the same directory. Use `--list` to list camera IDs or supply the reference and follower IDs in that order.

From a workstation, use the [single-Pi remote still tool](../tools/README.md#remote-stills-with-two-boards-on-one-pi-5) for two boards on one Pi 5, or the [two-Pi remote still tool](../tools/README.md#remote-paired-stills) for one board per Pi. Both retrieve the paired full-resolution images and metadata.

## Choose when the dual-board preview starts

On a single Pi, both dual-board scripts accept `--start-at`. Camera capture and synchronization run throughout startup. The option selects which exposures are eligible for display.

| Option | First eligible preview image |
| --- | --- |
| `first` (default) | The latest available image as soon as preview opens. |
| `aligned` | An image at or beyond that board's inclusive `aligned_from_sequence`. The group has reached initial alignment and may still have `ready=False`. |
| `ready` | An image whose sensor timestamp is at or after the application first observes `ready=True`. Older buffered images are skipped. |

```sh
.venv/bin/python examples/opencv_sync.py --start-at aligned
.venv/bin/python examples/opencv_sync_http.py --start-at ready
```

The examples display the latest eligible image from each board, so preview can skip the exact boundary frame. An application that needs that frame can retain buffers by camera sequence. After preview opens, it continues through a later synchronization fault and reports group status separately. [Selecting buffered frames in an application](../docs/integration.md#choose-the-first-frames-to-use)

## HTTP web preview

Choose either command below on the Pi, including in a plain SSH session; no Pi graphical desktop is needed:

```sh
.venv/bin/python examples/single_board_http.py
# Or, with two boards:
.venv/bin/python examples/opencv_sync_http.py
```

Open `http://PI_IP:8000/` in a browser on a computer that can reach the Pi, replacing `PI_IP` with its existing address. The scripts listen on `0.0.0.0:8000` by default; `--bind` and `--port` change the listening address and port. Camera ID arguments and `--list` work as in the OpenCV examples. Each HTTP example is independent and needs no other example file.

The page refreshes latest JPEG snapshots at approximately 10 fps while acquisition remains configured at 40 fps. The dual-board page also shows synchronization state and phase metrics. HTTP requests read encoded snapshots and never access camera requests or control synchronization. Closing a tab leaves capture running; use Ctrl+C in the Pi terminal to stop the application. OpenCV is used only to encode JPEGs, with no `imshow` or `waitKey` calls; no Web framework or extra Python dependency is required.

Recording, SSH desktop preview, and managed capture applications live in [`tools/`](../tools/README.md). Configuration templates for those tools and multi-node deployments live in [`docs/configs/`](../docs/configs). Synthetic acquisition fixtures and CMake installation checks live in `tests/`.

## Two Pi 5 nodes with one or two boards each

Run the same standalone script on each Pi, selecting its identity with `--node`. Both Pis must have the compatible B0267 camera stack, the same B-CamSync core build, and the same example revision. Neither script imports another example or requires the managed add-on or a JSON configuration file.

Board counts are automatic. Each Pi selects up to two local camera IDs and exchanges its detected count with the other Pi before opening cameras. Both then build the same synchronization group from those counts: 1+1, 1+2, 2+1, or 2+2 boards. Missing second boards have no placeholder image or synchronization unit, and there is no board-count argument. Each node still needs at least one camera. The startup exchange briefly uses TCP 58080 on node-a and closes before the core starts; no additional port configuration is needed. Membership is fixed for that run; restart both applications after changing the connected boards.

Connect both Pis to an existing, mutually reachable IPv4 network; use wired Ethernet for this setup. Provide both nodes' addresses identically on both command lines. This example uses `network_mode="existing"`, so it does not change interface addresses, discover nodes through multicast, or require NetworkManager link setup. Use stable addresses for the duration of a run, such as DHCP reservations. Camera IDs are local to each Pi and can be identical on different Pis; only logical board IDs are shared across the group.

Install chrony on both Pis:

```sh
sudo apt update
sudo apt install chrony
command -v chronyd
command -v chronyc
```

`clock_mode="network"` uses the core's private chronyd processes to estimate clock mappings between the Pis. The core manages these processes and does not use them to adjust the system clock. You do not need to edit the system chrony configuration. Allow the nodes to communicate over TCP 58080 for synchronization control and UDP 58081 for private clock estimation, and allow your computer to reach each Pi's HTTP port 8000 for browser preview. Network clock quality must satisfy the configured bound before the group can become ready; working SSH or visible pictures alone does not establish clock or phase quality.

The following addresses are examples; replace them with your actual addresses. Start in either order, in a terminal on each Pi:

```sh
# On Pi A:
.venv/bin/python examples/two_nodes_sync_http.py \
  --node node-a --address-a 192.168.0.105 --address-b 192.168.0.106

# On Pi B:
.venv/bin/python examples/two_nodes_sync_http.py \
  --node node-b --address-a 192.168.0.105 --address-b 192.168.0.106
```

Each process enumerates local cameras and selects up to the first two sorted IDs. It prints their mapping to `board-a1` and, if present, `board-a2` on Pi A; Pi B uses `board-b1` and, if present, `board-b2`. All detected boards share the reference `board-a1`: the first selected board on Pi A. The first board on Pi B is another follower, rather than a second reference. If each Pi has just one board, the commands above automatically create a two-board group.

To select local devices explicitly, append one or two IDs from that Pi's `--list` output, preserving quotes around each ID:

```sh
.venv/bin/python examples/two_nodes_sync_http.py --list
.venv/bin/python examples/two_nodes_sync_http.py \
  --node node-a --address-a 192.168.0.105 --address-b 192.168.0.106 \
  'FIRST_LOCAL_CAMERA_ID' 'SECOND_LOCAL_CAMERA_ID'
```

Open `http://192.168.0.105:8000/` and `http://192.168.0.106:8000/` on your computer. Each page shows only that Pi's detected strips, with a compact node/group status above the images and collapsed group timing details below. Images stay local to their capture application; synchronization traffic carries timing and controls, rather than video. Both Pis may use HTTP port 8000 because they have different IP addresses. `--bind` and `--port` select the local HTTP listener as in the single-Pi examples. Refresh the whole page when switching between examples in an existing browser tab.

For OpenCV windows on each Pi's graphical desktop, replace `two_nodes_sync_http.py` with `two_nodes_sync.py` and keep the same network and optional camera arguments. No remote image relay or combined four-board browser page is provided by these minimal examples.

Before capture, each script prints its detected local count and waits for the other node's inventory; Ctrl+C cancels that wait. Once counts agree, preview starts while synchronization joins the group and estimates clocks. The terminal reports waiting nodes, clock validity/uncertainty, global readiness, and phase/p95/max for the detected logical boards. During `aligned`, the terminal and web status show the first aligned camera sequence for every board. At `ready=True`, the group has passed the configured quality windows. The default targets are p95 ≤ 0.5 ms and max ≤ 1 ms across two settled windows. These two-node demos explicitly allow 0.2 ms (200 µs) of clock mapping uncertainty in both clock validation and phase estimation; the core's default remains 0.1 ms. This is a demo acceptance budget, not an improvement in measured clock precision. A later sample exceeding 200 µs still ends synchronization and requires an explicit restart. These are acceptance thresholds, not measured results from a two-Pi experiment. The example checks use simulated devices; two physical Pis and their connected B0267 boards still require a joint device run and separate optical validation.

Press Ctrl+C in an HTTP terminal, or q/Esc in an OpenCV window, to stop that local application. Stopping either node ends synchronization throughout the joined group and restores baseline frame periods. The other node continues its local preview, reports the group stop or fault, and marks readiness false. A disconnected peer also ends synchronization after communication failure detection. Close both applications and start both explicitly for a new round; the examples do not automatically restart synchronization. Closing a browser tab does not stop capture.
