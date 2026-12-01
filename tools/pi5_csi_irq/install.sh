#!/bin/sh
set -eu

usage() {
    echo "Usage: sudo $0 [--remove]"
}

case "$#:${1-}" in
    0:|1:--remove) ;;
    1:--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac

if [ "$(id -u)" != 0 ]; then
    echo "Run the Pi 5 CSI IRQ policy installer as root." >&2
    exit 1
fi

rule=80-bcamsync-pi5-csi-irq.rules
rule_dir=/etc/udev/rules.d
helper_dir=/usr/local/libexec
rule_path="$rule_dir/$rule"
helper="$helper_dir/bcamsync-pi5-csi-irq"

if [ "${1-}" = --remove ]; then
    rm -f "$rule_path"
    udevadm control --reload
    udevadm settle
    rm -f "$helper"
    echo "Removed the CSI IRQ policy. The kernel chooses its default routing on the next boot."
else
    source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
    mkdir -p "$helper_dir" "$rule_dir"
    install -m 0755 "$source_dir/apply.sh" "$helper"
    install -m 0644 "$source_dir/$rule" "$rule_path"
    udevadm control --reload
    "$helper"
    echo "Installed the dual-board Pi 5 CSI IRQ policy."
fi
