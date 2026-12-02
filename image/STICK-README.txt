USB-C / THUNDERBOLT CABLE TESTER STICK
======================================

Boot a PC from this stick to test a USB-C or Thunderbolt cable, a Dell
WD19/WD15/Thunderbolt dock, the cable to a Promethean board, or a Chromebook's
USB-C port. The tester starts on its own and runs a test whenever it sees
something plugged in.
Nothing on the PC's own drive is touched.

STARTING IT
  1. Plug in the stick and turn the PC on. On a Dell, tap F12 and pick the
     USB stick under "UEFI BOOT". Secure Boot can stay on.
  2. The tester copies itself into memory, so after it starts you can unplug
     the stick and use that port. Plug the stick back in to save results.

WHAT TO PLUG IN
  Dock (WD19, WD15, WD19TB, WD22TB4): dock cable into the PC's USB-C or
      Thunderbolt port, with the dock's power brick connected. Plug in a
      monitor and a USB device to the dock to test more of the cable.
  Promethean board: USB-C cable from the PC to the board, with the board on
      and set to that USB-C input.
  PC to PC (Thunderbolt/USB4 cable): boot this stick (or a copy) on both
      PCs, then plug the cable into both. The PCs find each other and agree
      which one runs the test; both show the result. You get the link speed,
      the most the cable could do, the e-marker and the real transfer speed
      in both directions. It doesn't matter which PC boots first.
  Loopback (one PC, Thunderbolt/USB4 cable): plug both ends into two
      Thunderbolt/USB4 ports of the same PC. Ports on different controllers
      test every wire; the waiting screen shows which ports are on which
      controller. On one controller, set 2 can't be tested.
  Chromebook: USB-C cable from the Chromebook to this PC. The Chromebook
      can't run the tester, so this checks the plug-in (CC wire), power and
      the e-marker, plus the USB4 link on Chromebooks that have one. Use the
      wiggle test to find a loose Chromebook port. If it shows up as a PC or
      a "USB-C device", press C.

KEYS
  Enter   test again              W   wiggle test (see below)
  C       test what's plugged in as a Chromebook
  D       details (everything the tester can see)
  A       automatic testing on/off
  S       shell on Alt+F2 (Alt+F1 comes back)
  P       power off               R   restart
  The power button also shuts the PC down.

WIGGLE TEST
  Press W, then flex the cable along its length and at both plugs. The tester
  checks the connection hundreds of times a second and flashes the screen
  (and beeps, if the PC has a speaker beep) for every dropout or error, with a
  hint at which wires were involved.
  Press Enter or W to stop and get the report.

WHAT THE RESULT MEANS
  PASS   every wire that could be tested worked at full speed.
  CHECK  it works, but something is slower or missing; read the notes.
  FAIL   a wire or link is broken or dropping out.
  The report lists each group of wires (high-speed sets 1 and 2, USB 2.0
  pair, SBU, CC, power) as OK, FAIL, or not testable with this setup.

  Cable or port? Flip the plug over at one end and test again. If the fault
  moves to the other high-speed set, that end's port is bad. If it stays on
  the same set, the cable (or the port at the other end) is bad.

RESULTS
  Saved in the cabletest-results folder on this stick: results.csv (one line
  per test, opens in Excel) and a .txt report for every test. If the stick
  was unplugged, results wait in memory and are saved when it comes back.

MAKING ANOTHER STICK
  Write cabletest-live-YYYYMMDD.img to a stick with Rufus (DD mode),
  balenaEtcher or Raspberry Pi Imager. Or format a stick FAT32, name it
  CABLETEST, and copy every file from the -files.zip onto it.
