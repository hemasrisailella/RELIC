#!/bin/bash
# Score an adapter on a card file, one shard per GPU, then merge.
#   GPUS=3,4,5,6 ADAPTER=$L/out/qwen3-32b-cur/checkpoint-300 CARDS=data/gate/stack/cards_val.jsonl PREFIX=data/gate/stack/qwen_val_ck300 bash experiments/gate/gpu/score_heldout_patterns.sh
L=${RELIC_GPU_WORKDIR:?set RELIC_GPU_WORKDIR (Hugging Face cache, adapters, logs)}
export HF_HOME=$L/hf TMPDIR=$L/.tmp RELIC_PREFIX=mss RELIC_ENGINE=sqlserver TOKENIZERS_PARALLELISM=false
M=$(ls -d $L/hf/hub/models--Qwen--Qwen3-32B/snapshots/*/ | head -1)
cd "$(dirname "$0")/../../.."             # the repository
IFS=, read -ra G <<< "${GPUS:?}"; N=${#G[@]}
: ${ADAPTER:?} ${CARDS:?} ${PREFIX:?}
for k in "${!G[@]}"; do
  CUDA_VISIBLE_DEVICES=${G[$k]} ${PYTHON:-python3} experiments/gate/score_qwen.py --base $M --adapter $ADAPTER \
    --cards $CARDS --shard $k --nshards $N --out-prefix $PREFIX > $PREFIX.shard$k.log 2>&1 &
done
wait
echo "(merge locally: the GPU venv has no xgboost)"
echo "=== SCORING DONE $ADAPTER on $CARDS $(date) ==="
