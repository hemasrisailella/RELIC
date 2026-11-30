#!/bin/bash
# Per-card GPU timing of Stage 4's language model on the cards WITHOUT the sampled selectivity
# (experiments/gate/derive_scoring_cards.py): each fold's adapter on its 1,000 test cards, one card at a time (experiments/gate/time_qwen_per_card.py).
#   GPUS=1,2,3,4,5,6 setsid nohup bash experiments/gate/gpu/time_scoring_cards.sh > timing_nosel.log 2>&1 < /dev/null &
set -u
L=${RELIC_GPU_WORKDIR:?set RELIC_GPU_WORKDIR (Hugging Face cache, adapters, logs)}
export HF_HOME=$L/hf TMPDIR=$L/.tmp RELIC_PREFIX=mss RELIC_ENGINE=sqlserver PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True TOKENIZERS_PARALLELISM=false
: ${GPUS:?set GPUS, e.g. 1,2,3,4,5,6}
M=$(ls -d $L/hf/hub/models--Qwen--Qwen3-32B/snapshots/*/ | head -1)
cd "$(dirname "$0")/../../.."             # the repository; mkdir -p data/gate/stack/timing_nosel
IFS=, read -ra G <<< "$GPUS"; N=${#G[@]}
F=(bird dblp dsb enron imdb prosite tpcds tpch us_acc webpages)
echo "=== nosel timing start $(date) on GPUs $GPUS"
for k in "${!G[@]}"; do
  mine=""; for i in "${!F[@]}"; do [ $((i % N)) -eq $k ] && mine="$mine,${F[$i]}"; done
  CUDA_VISIBLE_DEVICES=${G[$k]} ${PYTHON:-python3} experiments/gate/time_qwen_per_card.py --base $M --folds ${mine#,} --cards data/gate/stack/cards_lodo_nosel --out data/gate/stack/timing_nosel > data/gate/stack/timing_nosel/gpu${G[$k]}.log 2>&1 &
done
wait
${PYTHON:-python3} experiments/gate/time_qwen_per_card.py --merge --out data/gate/stack/timing_nosel
echo "=== NOSEL TIMING DONE $(date)"
