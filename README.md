# cabletest-live

A bootable USB stick that tests USB-C and Thunderbolt cables group by group of
wires. It covers PC to PC links (link width, protocol and iperf3 throughput over
Thunderbolt networking), a loopback between two ports of one PC, Dell WD19/WD15
and Thunderbolt docks, the USB-C cable to a Promethean board, and a Chromebook's
USB-C port. It also has a wiggle test that watches the connection hundreds of
times a second while you flex the cable.

It is Debian 13 (trixie) with a backports kernel, booting with Secure Boot on
through the standard shim, so no BIOS changes or MOK enrolment are needed. The
system copies itself into RAM, so the stick can come out after boot. It has
full hardware access (root, Thunderbolt approval, DisplayPort AUX, raw USB
requests), which Windows would not give a script. Results go to the stick's
FAT32 partition as CSV and text.

The tech-facing guide is [`image/STICK-README.txt`](image/STICK-README.txt). It
is copied onto every stick as `README.txt`.

## Make a stick

The build writes these files to `dist/`:

| File | Use |
|---|---|
| `cabletest-live-YYYYMMDD.img` | Write to a stick with Rufus (DD image mode), balenaEtcher, or `dd`. Makes one FAT32 partition labelled `CABLETEST`. |
| `cabletest-live-YYYYMMDD-files.zip` | Or format any stick FAT32, label it `CABLETEST`, and unzip this onto it. This keeps a bigger stick's full size. |
| `cabletest-live-YYYYMMDD.sha256` | Checksums of the two above. |
| `cabletest-live-YYYYMMDD-packages.txt` | Every Debian package (and version) in the image. |

To write a stick from Windows without Rufus, open an admin PowerShell and run
`powershell -ExecutionPolicy Bypass -File image\write-stick.ps1 -Drive E`. It
shows which USB disk drive E: is and what's on it, asks before erasing the
whole stick, writes the newest image, and reads it back to check it.

Boot chain: `EFI/BOOT/BOOTX64.EFI` (shim, Microsoft-signed) loads `grubx64.efi`
(Debian-signed GRUB), which loads the Debian-signed kernel. The stick is
UEFI-only, so legacy BIOS boot is not supported.

## What it proves, wire by wire

USB-C wire groups as the report names them. Set 1 is TX1/RX1 and set 2 is
TX2/RX2, as the port's mux presents them after taking the plug's orientation
into account. A row is OK only if something actually used those wires during
the test. Otherwise it shows `--` (not tested) rather than guessing.

| Wire group | Proven by | Not testable when |
|---|---|---|
| Set 1 | USB 3 device at 5/10 Gb/s (single-lane USB 3 always uses set 1); DP lanes 2-3 locked in 4-lane mode; Thunderbolt/USB4 lane 0 up | Nothing on the far end uses USB 3, 4-lane DP or Thunderbolt |
| Set 2 | DP lanes 0-1 locked (read from the DPCD), plus symbol error counters; Thunderbolt/USB4 lane 1 (link bonded x2) | No display and no Thunderbolt link |
| SBU1/SBU2 | DP AUX answers (DPCD reads); Thunderbolt/USB4 sideband (the link can't come up without it) | No display and no Thunderbolt link |
| D+/D- | A USB 2.0 device behind the cable answers requests (WD19 USB 2.0 hub, the board's touch controller) | PC to PC, loopback and Chromebook (both ends are USB hosts) |
| CC | The far end is detected (Type-C partner), or anything else came up | - |
| VBUS/GND | Power flows into this PC (watts from UCSI/PD), or a USB PD contract exists while this PC supplies power (the sink can't attach without VBUS) | This PC supplies power without a PD contract |
| E-marker | Cable identity read over UCSI (speed, 3 A or 5 A, passive or active). Over 3 A flowing implies a 5 A e-marker (dock captive cables excepted) | The PC's firmware doesn't report cable identity (common) |

PC to PC also runs iperf3 in both directions over `thunderbolt-net` (MTU 65522)
and reports the link as the kernel negotiated it: USB4 Gen 2/Gen 3, x1 or x2,
or Thunderbolt 3 mode. Both PCs boot the stick. The PC with the lower
Thunderbolt UUID drives the test, and the other shows the same results from its
own side. If both start at once, the higher one gives way. If one PC finished
before the other booted, the late one says it's ready and the test runs again.
Only the end that powers the cable's chip can read the e-marker, so each PC
passes its reading to the other.

**Max speed** compares the link with what both ends and the cable's e-marker
allow. Both hosts and the e-marker rated for faster lanes than the link trained
at is a WARN: the cable is likely worn. A cable that isn't rated faster, or
whose rating can't be read, is only noted.

**Loopback** tests a cable with one PC: both ends go into Thunderbolt/USB4
ports of the same PC. Each port sees the other as a host, so two
`thunderbolt-net` interfaces come up. The far end's interface moves into its
own network namespace next to an iperf3 server, so the traffic really crosses
the cable instead of being short-circuited by the kernel. Ports on different
controllers (Meteor Lake has two) bond both lanes and test set 2. On one
controller the kernel keeps the loop on lane 0, so set 2 shows as not tested,
and the wait screen lists which ports sit on which controller.

**Chromebook**: a Chromebook can't boot the stick, so this PC checks what it
can see of the Chromebook's port: the USB-C attach (CC), power (VBUS), the
e-marker and, on Chromebooks with USB4 ports, the USB4 link. Chromebooks are
recognised by Google's USB PD identity. If a Chromebook doesn't report one,
press C. The wiggle test then watches the attach and the power while you work
the plug in the Chromebook's port.

Verdict: FAIL if any wire group failed or the wiggle test caught a dropout.
CHECK if something is degraded (USB request errors, symbol errors, a link
slower than the cable allows, an expected device missing). PASS otherwise.

## Wiggle test

Watches every signal the cable carries, at the same time:

| Signal | How often |
|---|---|
| USB `GET_DESCRIPTOR` to the USB 3 device, the USB 2.0 device and the dock/touch controller (raw ioctl, one thread each) | every 2 ms; a reply slower than 25 ms counts as a stall |
| DisplayPort lane status (DPCD 0x202-0x205) | 100 Hz |
| DisplayPort symbol error counters | 20 Hz |
| DisplayPort link rate and lane count | 4 Hz |
| Type-C partner, power contract, USB device list, Thunderbolt link (lanes, lane speed) | every 20 ms, plus kernel uevents |
| Network counters (both ends of a loopback); iperf3 throughput while it runs (PC to PC, loopback) | every 100 ms |
| Kernel log (USB resets, `-71` protocol errors, DP link training failures) | as it happens |

Problems within 0.75 s of each other, or while a lost signal hasn't come back
yet (up to 5 s), count as one hiccup. Each hiccup lists the wire groups that
were involved. A USB 3 dropout points at set 1, a DP lane losing lock points at
that lane's set, and a power or partner drop points at CC/VBUS. The screen
flashes for every hiccup. The report lists each hiccup, its duration and the
count per signal. Enter or W stops it. A second press right after is ignored,
so it can't start a new test over the report.

## Limitations

- **Cable or port.** The tester sees logical lanes after the port's mux, so it
  can't tell a broken wire from a broken port pin. Flip the plug at one end and
  test again: if a fault moves to the other set, that end's port is bad.
- **D+/D- between two PCs**, in a loopback or to a Chromebook can't be
  tested, because both ends are USB hosts. A Chromebook's USB 3 pairs can't
  be tested either unless its port does USB4.
- **Loopback on one controller** runs on one lane, so set 2 isn't tested. Use
  ports on different controllers, or test PC to PC.
- **Throughput** in PC to PC and loopback is limited by the CPUs and the
  `thunderbolt-net` driver (a loop sends and receives on the same PC). It
  stays well below the link rate even on a perfect cable. The link rate is the
  cable's result.
- **Chromebook detection** relies on the Chromebook answering USB PD Discover
  Identity with Google's vendor ID. It hasn't been tried on a real
  Chromebook yet. Press C if one is shown as a PC or a USB-C device.
- **USB 3 has no error counter** that Linux exposes, so its health comes from
  dropouts, speed fallbacks (10 to 5 Gb/s, or USB 3 to USB 2.0) and request
  stalls and failures.
- **USB4 lane margining** (eye measurements) needs debugfs write access, which
  Secure Boot lockdown blocks. Booting with Secure Boot off would allow it, but
  the tester doesn't use it.
- **DP symbol error counters** are kept by the sink. Some docks' MST hubs only
  report their own upstream link, which is still the cable under test.
- **The e-marker** is only readable when the PC's UCSI firmware passes cable
  identity through. Many Dell models don't.
- **Thunderbolt devices are approved automatically.** The stick has no boltd
  or Thunderbolt Control Center to ask, and without approval a Thunderbolt 3
  dock gets no PCIe tunnel, so its USB and Ethernet would be missing. If the
  BIOS disallows PCIe over Thunderbolt, the report says so instead of blaming
  the cable.
- **A dock's Ethernet** errors are reported as information only, because they
  are about the LAN cable, not the USB-C cable.

## Layout

| Path | What it is |
|---|---|
| `app/cabletest/` | The tester (Python 3 standard library only). `__main__.py` holds the command line, `app.py` the state machine, `ui.py` the curses screen, `flows.py` the tests, `monitor.py` the wiggle test, `verdict.py` the wire-group rules, `results.py` saving to the stick. Hardware access lives in `usbc.py` (Type-C, PD, USB), `tbt.py` (Thunderbolt), `dp.py` and `kms.py` (DisplayPort, DRM), `usbio.py` (USB requests), `iperf.py` and `peer.py` (PC to PC). `sim.py` is simulated hardware. |
| `app/tests/` | Unit and end-to-end tests against the simulator. |
| `image/build.py` | Builds the stick without root (user namespace + chroot + fakeroot). |
| `image/vmtest.py` | Boots the built image in QEMU with Secure Boot on and saves screenshots. |
| `image/write-stick.ps1` | Writes the image to a USB stick from Windows (admin), refusing non-USB and system disks, and verifies it by reading it back. |
| `image/packages.txt` | Debian packages on top of the `required` set. |
| `image/overlay/` | Files copied into the live system: the tty1 service, the Alt+F2 root shell, the font picker, the lid switch, kernel log level and module settings. |
| `image/grub.cfg`, `image/STICK-README.txt` | Boot menu and the stick's README. |
| `dist/` | Build output and `build.log` (not in git). |

## Develop

Run the simulator. It needs no hardware or root and works in WSL:

```sh
cd app
python3 -m cabletest --sim wd19                  # full screen; also wd15 tbdock pc2pc loop loop-same chromebook panel empty
python3 -m cabletest --sim wd19 --inject auto    # random cable faults every 8 s (W starts a wiggle test)
python3 -m cabletest --sim panel --text --wiggle 20
python3 -m cabletest --dump                      # what the tester sees on this machine, as JSON
python3 -m unittest discover -s tests -t .       # all tests (about 40 s)
```

Build the stick in WSL or any Linux with `unshare`, `apt-get` and `dpkg-deb`:

```sh
python3 image/build.py                  # fetch, rootfs, squash, image
python3 image/build.py app squash image # after changing app/ or image/overlay/ only
python3 image/vmtest.py --fetch-qemu    # boot test: Secure Boot OVMF, screenshots in dist/vmtest/
```

`vmtest.py` uses the system's QEMU and OVMF if they are installed. Otherwise
`--fetch-qemu` downloads them into the work folder once, with no root or KVM
needed. `--keys 150:w,170:ret` presses keys at those second marks.

Work files go to `~/.cache/cabletest-live-build`. It must be on a Linux
filesystem, not the U: share, and holds about 2.5 GB. `fetch` downloads
packages from deb.debian.org. Re-run it to pick up Debian updates.

On a booted stick, Alt+F2 (or S in the tester) is a root shell. There,
`cabletest --text`, `cabletest --dump` and `cabletest --sim wd19` work like in
the simulator.

## License

MIT, see [LICENSE](LICENSE). That covers the code in this repo. The stick
image also contains Debian packages, each under its own license.
