#!/bin/sh
# Bad-link profiles with tc netem (Linux / WSL / a Linux box routing between camera and PC), S7 N0. Root needed.
#
#   sudo sh tools/sim/netem_profile.sh eth0 field-starlink           # until Ctrl+C
#   sudo sh tools/sim/netem_profile.sh eth0 lte-bad 600              # 600 s
#   sudo sh tools/sim/netem_profile.sh eth0 off                      # remove
#   sudo MTU=1280 sh tools/sim/netem_profile.sh eth0 field-starlink  # also a small path MTU on eth0
#
# netem shapes what LEAVES the interface: on a box routing camera <-> PC, run it on both interfaces (one per
# direction), or on the PC's interface for traffic towards the camera plus an ifb for the incoming side.
# Loss phases, outages (100 % loss) and delay spikes follow tools/link_impairment.py PROFILES; the values
# change with `tc qdisc change`, so nothing is dropped by the change itself. The Python proxy
# (pixi run rtsp_impair_proxy) is the reproducible reference; this script is for real devices.
set -eu
IF=${1:?interface}
PROFILE=${2:-field-starlink}
SECONDS_TOTAL=${3:-0}

rnd() {  # rnd MIN MAX -> a uniform value, 1 decimal
    awk -v a="$1" -v b="$2" -v s="$(od -An -N4 -tu4 /dev/urandom)" 'BEGIN { srand(s); printf "%.1f", a + (b - a) * rand() }'
}

if [ "$PROFILE" = off ]; then
    tc qdisc del dev "$IF" root 2>/dev/null || true
    echo "netem removed from $IF"
    exit 0
fi

case "$PROFILE" in
    field-starlink) DELAY=65; JITTER=75; P1="5 20 40"; P2="18 20 40"; OUT_EVERY="60 120"; OUT_LEN="0.7 1.7";
                    SPIKE_EVERY=15; SPIKE_LEN=0.5; SPIKE="100 300" ;;
    lte-bad)        DELAY=110; JITTER=90; P1="1 10 20"; P2="8 3 8"; OUT_EVERY="30 60"; OUT_LEN="0.5 3.0";
                    SPIKE_EVERY=20; SPIKE_LEN=1.0; SPIKE="200 600" ;;
    relay-tcp-like) DELAY=60; JITTER=20; P1="0 30 30"; P2="0 30 30"; OUT_EVERY="0 0"; OUT_LEN="0 0";
                    SPIKE_EVERY=8; SPIKE_LEN=1.0; SPIKE="300 1500" ;;
    *) echo "unknown profile $PROFILE (field-starlink, lte-bad, relay-tcp-like, off)"; exit 2 ;;
esac

if [ -n "${MTU:-}" ]; then
    ip link set dev "$IF" mtu "$MTU"
    echo "MTU of $IF set to $MTU (restore with: ip link set dev $IF mtu 1500)"
fi

set_link() {  # set_link LOSS_PERCENT EXTRA_DELAY_MS
    tc qdisc replace dev "$IF" root netem delay "$((DELAY + $2))ms" "${JITTER}ms" 25% distribution normal loss "$1%"
}
trap 'tc qdisc del dev "$IF" root 2>/dev/null; exit 0' INT TERM

start=$(date +%s)
phase=0
next_out=$(set -- $OUT_EVERY; [ "$2" = 0 ] && echo 999999 || rnd "$1" "$2")
next_spike=$(rnd 0 $(awk -v e="$SPIKE_EVERY" -v l="$SPIKE_LEN" 'BEGIN{print e-l}'))
echo "netem $PROFILE on $IF (Ctrl+C removes it)"
while :; do
    if [ $((phase % 2)) = 0 ]; then set -- $P1; else set -- $P2; fi
    LOSS=$1; LEN=$(rnd "$2" "$3")
    now=$(( $(date +%s) - start ))
    end=$(awk -v n="$now" -v l="$LEN" 'BEGIN{print n+l}')
    set_link "$LOSS" 0
    echo "$now s  loss $LOSS %"
    while awk -v n="$(( $(date +%s) - start ))" -v e="$end" 'BEGIN{exit !(n < e)}'; do
        t=$(( $(date +%s) - start ))
        if [ "$SECONDS_TOTAL" != 0 ] && [ "$t" -ge "$SECONDS_TOTAL" ]; then tc qdisc del dev "$IF" root; exit 0; fi
        if awk -v t="$t" -v n="$next_out" 'BEGIN{exit !(t >= n)}'; then
            set -- $OUT_LEN; ol=$(rnd "$1" "$2")
            set_link 100 0; echo "$t s  outage $ol s"; sleep "$ol"; set_link "$LOSS" 0
            set -- $OUT_EVERY; next_out=$(awk -v t="$t" -v l="$ol" -v r="$(rnd "$1" "$2")" 'BEGIN{print t+l+r}')
        elif awk -v t="$t" -v n="$next_spike" 'BEGIN{exit !(t >= n)}'; then
            set -- $SPIKE; extra=$(rnd "$1" "$2"); extra=${extra%.*}
            set_link "$LOSS" "$extra"; echo "$t s  spike +$extra ms"; sleep "$SPIKE_LEN"; set_link "$LOSS" 0
            next_spike=$(awk -v t="$t" -v e="$SPIKE_EVERY" -v l="$SPIKE_LEN" -v r="$(rnd 0 1)" \
                'BEGIN{w=int(t/e)+1; print w*e + r*(e-l)}')
        else
            sleep 0.1
        fi
    done
    phase=$((phase + 1))
done
