#!/bin/bash
# Score the cards without the sampled selectivity with the existing adapters (experiments/gate/score_qwen_scoring_cards.py): the ten
# leave-one-database-out folds and the held-out-pattern model, jobs split over the GPUs. Resumable:
# finished files are skipped.  On the GPU box, from ${RELIC_GPU_WORKDIR:-$PWD}:
#   GPUS=5,6 setsid nohup bash experiments/gate/gpu/score_scoring_cards.sh > nosel_cur.log 2>&1 < /dev/null &   # full run, detached from the login session
#   GPUS=5 SMOKE=1 bash experiments/gate/gpu/score_scoring_cards.sh       # 4 cards of one fold, to check the setup
set -u
L=${RELIC_GPU_WORKDIR:?set RELIC_GPU_WORKDIR (Hugging Face cache, adapters, logs)}
export HF_HOME=$L/hf TMPDIR=$L/.tmp RELIC_PREFIX=mss RELIC_ENGINE=sqlserver PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True TOKENIZERS_PARALLELISM=false
: ${GPUS:?set GPUS, e.g. 5,6}
M=$(ls -d $L/hf/hub/models--Qwen--Qwen3-32B/snapshots/*/ | head -1)
cd "$(dirname "$0")/../../.."             # the repository; mkdir -p data/gate/stack/lodo_nosel
IFS=, read -ra G <<< "$GPUS"; N=${#G[@]}
if [ "${SMOKE:-0}" = 1 ]; then
  CUDA_VISIBLE_DEVICES=${G[0]} ${PYTHON:-python3} experiments/gate/score_qwen_scoring_cards.py --base $M --jobs bird --limit 4
  exit $?
fi
J=(heldout bird dblp dsb enron prosite imdb tpcds tpch us_acc webpages)   # heldout and prosite, the two largest, on different GPUs when there are six
echo "=== nosel scoring start $(date) on GPUs $GPUS"
for k in "${!G[@]}"; do
  mine=""; for i in "${!J[@]}"; do [ $((i % N)) -eq $k ] && mine="$mine,${J[$i]}"; done
  CUDA_VISIBLE_DEVICES=${G[$k]} ${PYTHON:-python3} experiments/gate/score_qwen_scoring_cards.py --base $M --jobs ${mine#,} > data/gate/stack/lodo_nosel/gpu${G[$k]}.log 2>&1 &
done
wait
ls data/gate/stack/lodo_nosel/*.json | wc -l
echo "=== NOSEL DONE $(date)"
