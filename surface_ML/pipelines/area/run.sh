#!/bin/bash
# Area pipeline for every area in surface_ML/areas.txt (or the ones given): DB extract -> download + pack -> predict.
# Each step is lazy and resumable: rerun this script after a stop or a crash and it continues where it was.
# Stop cleanly: Ctrl-C once (twice = now), or `touch $SURFACE_ML_DATA/area/STOP` (delete it before rerunning).
#
#   pipelines/area/run.sh                     # every area
#   pipelines/area/run.sh cyprus leipzig      # some areas
#   DL_THREADS=32 RPS=100 PRED_THREADS=4 pipelines/area/run.sh cyprus   # thread defaults: all CPU threads
#   FOLLOW=1 pipelines/area/run.sh us         # predict while downloading: each tile is scored once it is packed
#   SOURCE=naip FOLLOW=1 pipelines/area/run.sh us   # NAIP imagery + the NAIP model (US only) -> results_naip/
#
# Everything runs under nice/ionice idle, so the prod services on the box come first.
set -e
source "$(dirname "$0")/../env.sh"
A=$S/area
ONLY=${*:+--only $*}
LOW="nice -n 19 ionice -c 3"
$LOW $P $A/extract_roads.py $ONLY ${EXTRACT_THREADS:+--threads $EXTRACT_THREADS}
if [ "${SOURCE:-esri}" = naip ]; then
    DL="$LOW $P $A/download_naip.py $ONLY ${DL_THREADS:+--threads $DL_THREADS}"
else
    DL="$LOW $P $A/download.py $ONLY ${DL_THREADS:+--threads $DL_THREADS} ${RPS:+--rps $RPS} ${PACK_PROCS:+--pack-procs $PACK_PROCS}"
fi
PRED="$LOW $P $A/predict.py --source ${SOURCE:-esri} $ONLY ${PRED_THREADS:+--threads $PRED_THREADS} ${PRED_WORKERS:+--workers $PRED_WORKERS} ${CASCADE:+--cascade $CASCADE}"
if [ -z "$FOLLOW" ]; then
    $DL
    $PRED
    exit
fi
set +e
$DL & dl=$!
trap 'kill -INT $dl 2>/dev/null' INT TERM
while kill -0 $dl 2>/dev/null; do
    $PRED; rc=$?
    [ $rc = 130 ] && { wait $dl; exit 130; }     # stopped (STOP file or signal)
    for i in $(seq 60); do kill -0 $dl 2>/dev/null || break; sleep 10; done     # look for newly packed tiles every 10 min
done
wait $dl; dl_rc=$?
$PRED; exit $(( dl_rc || $? ))
