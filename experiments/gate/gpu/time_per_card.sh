#!/bin/bash
# Per-card GPU timing of Stage 4's language model: each fold's adapter on its 1,000 test cards, one card at a time.
#   GPUS=3,4,5,6 bash experiments/gate/gpu/time_per_card.sh        (folds split over the GPUs; resumable: finished folds are skipped)
set -u
L=${RELIC_GPU_WORKDIR:?set RELIC_GPU_WORKDIR (Hugging Face cache, adapters, logs)}
export HF_HOME=$L/hf TMPDIR=$L/.tmp RELIC_PREFIX=mss RELIC_ENGINE=sqlserver PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True TOKENIZERS_PARALLELISM=false
: ${GPUS:?set GPUS, e.g. 3,4,5,6}
M=$(ls -d $L/hf/hub/models--Qwen--Qwen3-32B/snapshots/*/ | head -1)
cd "$(dirname "$0")/../../.."             # the repository
IFS=, read -ra G <<< "$GPUS"; N=${#G[@]}
F=(bird dblp dsb enron imdb prosite tpcds tpch us_acc webpages)
echo "=== timing start $(date) on GPUs $GPUS"
for k in "${!G[@]}"; do
  mine=""; for i in "${!F[@]}"; do [ $((i % N)) -eq $k ] && mine="$mine,${F[$i]}"; done
  CUDA_VISIBLE_DEVICES=${G[$k]} ${PYTHON:-python3} experiments/gate/time_qwen_per_card.py --base $M --folds ${mine#,} --out data/gate/stack/timing > data/gate/stack/timing/gpu${G[$k]}.log 2>&1 &
done
wait
${PYTHON:-python3} experiments/gate/time_qwen_per_card.py --merge --out data/gate/stack/timing
echo "=== TIMING DONE $(date)"
