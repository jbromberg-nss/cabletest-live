# Shell on the boot stick: same font size as the tester, and a reminder of the way back.
case "$(tty 2>/dev/null)" in
    /dev/tty[0-9]*)
        cabletest-font 2>/dev/null
        if [ -z "${CABLETEST_HINT_SHOWN:-}" ]; then
            export CABLETEST_HINT_SHOWN=1
            echo
            echo "Cable tester shell. Alt+F1 goes back to the tester (it keeps running)."
            echo "  cabletest --dump | less            what the tester sees"
            echo "  dmesg -w                           kernel messages as they happen"
            echo "  lsusb -t                           USB devices as a tree"
            echo "  ls /sys/bus/thunderbolt/devices    Thunderbolt/USB4 devices"
            echo
        fi
        ;;
esac
