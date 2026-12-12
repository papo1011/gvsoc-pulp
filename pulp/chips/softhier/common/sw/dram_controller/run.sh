#!/bin/bash
# Run the controller benchmark: the layout and matmul sweeps and this folder's own
# firmware (main.cpp: the clusters, swizzle and rows tests), each with every DRAMSys
# controller config in configs/. From the SDK root, in a shell set up for SoftHier,
# after building the layout and matmul firmware into build/sh_runs/layout and
# build/sh_runs/matmul (see their READMEs).
#   RUNS="controller.frfcfs layout.shared64"  runs only these (default: all)
#   JOBS=8                                    simulations at a time
#   OUT=build/sh_runs/controller              where the runs go
#   KEEP_TRACES=0                             delete the DRAMSys traces once read
#                                             (kept by default: up to 14 GB per run)
set -uo pipefail
ROOT=$(pwd)
HERE=$(cd "$(dirname "$0")" && pwd)
SW=$(dirname "$HERE")
OUT=${OUT:-$ROOT/build/sh_runs/controller}
JOBS=${JOBS:-8}
DRAMSYS=$ROOT/pulp/pulp/chips/softhier/dramsys/dramsys_configs

if [[ -z ${RUNS:-} ]]; then
    RUNS=""
    for json in "$HERE"/configs/*.json; do
        cfg=$(basename "$json" .json)
        for app in layout matmul controller; do
            # Strictly in order is a lower bound for one stream only.
            [[ $app == controller && $cfg == inorder ]] || RUNS+=" $app.$cfg"
        done
    done
fi

run() {
    app=${1%%.*}; cfg=${1#*.}; run=$OUT/$1
    if [[ $app == controller ]]; then
        elf=$OUT/firmware/softhier.elf; scripts=$HERE
    else
        elf=$ROOT/build/sh_runs/$app/softhier.elf; scripts=$SW/app_dram_bandwidth_$app
    fi
    rm -rf -- "$run"; mkdir -p "$run"
    cp "$elf" "$run/softhier.elf"
    echo "$1 start $(date +%T)"
    DRAMSYS_PATH=$OUT/configs/$cfg ./install/bin/gvsoc \
        --target=pulp.chips.softhier.topologies.softhier_2d_mesh_target \
        --binary "$run/softhier.elf" --work-dir="$run" run > "$run/simulation.log" 2>&1
    echo "$1 exit $? $(date +%T)"
    python3 "$scripts/summarize.py" "$run/simulation.log" > "$run/bandwidth.csv"
    python3 "$scripts/query_dram.py" "$run/simulation.log" "$run" > "$run/dram.csv"
    [[ ${KEEP_TRACES:-1} == 1 ]] || rm -f "$run"/*.tdb
    rm -f "$run/gvsoc_config.json"
    grep -aE "errors=|: OK|FAILED" "$run/simulation.log" | tail -2
}

# This folder's firmware, in its own build directory: make sh-sw would replace the
# shared sw_build.
if [[ " $RUNS " == *" controller."* ]]; then
    cmake -S "$SW" -B "$OUT/firmware" -DSRC_DIR="$HERE" -DRISCV_ARCH=rv32imafdv_zfh_zvfh \
        > /dev/null && make -C "$OUT/firmware" > /dev/null || exit 1
fi
for cfg in $(for r in $RUNS; do echo "${r#*.}"; done | sort -u); do
    rm -rf -- "$OUT/configs/$cfg"; mkdir -p "$OUT/configs/$cfg"
    cp -rL "$DRAMSYS" "$OUT/configs/$cfg/"
    cp "$HERE/configs/$cfg.json" "$OUT/configs/$cfg/dramsys_configs/mcconfig/fr_fcfs_hbm4.json"
done
for r in $RUNS; do
    while (( $(jobs -rp | wc -l) >= JOBS )); do sleep 10; done
    run "$r" &
    sleep 20 # the simulator writes its topology files in the SDK root at start-up
done
wait
python3 "$HERE/collect.py" "$OUT"
