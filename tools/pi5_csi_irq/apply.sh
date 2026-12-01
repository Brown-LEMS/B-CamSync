#!/bin/bash
# Route RP1 interrupts once the Pivariety sensors on both CSI ports are bound.
set -euo pipefail

set_affinity() {
    local path=$1 mask=$2 current
    read -r current < "$path" || return 1
    if [[ $current != "$mask" ]]; then
        printf '%s\n' "$mask" > "$path" || return 1
        read -r current < "$path" || return 1
        if [[ $current != "$mask" ]]; then
            echo "$path reports $current after writing $mask" >&2
            return 1
        fi
    fi
}

apply_policy() (
    local proc=$1 sys=$2 model node port0=0 port1=0 cpus irq_list first second old_first old_second
    local receivers
    [[ -r $proc/device-tree/model ]] || return 0
    model=$(tr -d '\000' < "$proc/device-tree/model")
    [[ $model == "Raspberry Pi 5 Model "* ]] || return 0

    shopt -s nullglob
    for node in "$sys"/bus/i2c/drivers/arducam-pivariety/*-000c/of_node; do
        case "$(cd -P "$node" && pwd -P)" in
            */rp1/i2c@80000/*) port1=1 ;;
            */rp1/i2c@88000/*) port0=1 ;;
        esac
    done
    receivers=("$sys"/bus/platform/drivers/rp1-cfe/*.csi)
    (( port0 && port1 && ${#receivers[@]} == 2 )) || return 0

    read -r cpus < "$proc/interrupts"
    if [[ " $cpus " != *" CPU2 "* || " $cpus " != *" CPU3 "* ]]; then
        echo "CSI IRQ routing requires online CPUs 2 and 3" >&2
        return 1
    fi
    irq_list=$(awk '$1 ~ /^[0-9]+:$/ && $NF == "rp1-cfe" && $(NF-3) == "rp1_irq_chip" {
        sub(/:$/, "", $1); print $1
    }' "$proc/interrupts" | sort -n)
    # The only fields printed by awk are numeric Linux IRQs.
    # shellcheck disable=SC2086
    set -- $irq_list
    if (( $# != 2 )); then
        echo "Expected two RP1 CFE interrupts, found $#" >&2
        return 1
    fi
    first="$proc/irq/$1/smp_affinity_list"
    second="$proc/irq/$2/smp_affinity_list"
    # Udev may bind two devices concurrently. The per-shot tool uses the same lock.
    exec 9< "$first"
    flock -w 5 9 || { echo "CSI IRQ routing is busy" >&2; return 1; }
    read -r old_first < "$first"
    read -r old_second < "$second"
    trap 'set_affinity "$second" "$old_second" || echo "Could not restore $second" >&2
          set_affinity "$first" "$old_first" || echo "Could not restore $first" >&2' EXIT
    trap 'exit 1' HUP INT TERM
    set_affinity "$first" 2 || return 1
    set_affinity "$second" 3 || return 1
    trap - EXIT HUP INT TERM
    printf 'Pi 5 CSI IRQ %s on CPU2, IRQ %s on CPU3\n' "$1" "$2"
)

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    apply_policy /proc /sys
fi
