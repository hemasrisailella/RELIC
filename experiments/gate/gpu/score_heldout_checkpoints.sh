#!/bin/bash
# Score checkpoints 900 and 934 (final) on the validation cards, then on the test cards;
# the two checkpoints run side by side on two GPUs each.
L=${RELIC_GPU_WORKDIR:?set RELIC_GPU_WORKDIR (Hugging Face cache, adapters, logs)}; cd $L
for SPLIT in val test; do
  GPUS=3,4 ADAPTER=$L/out/qwen3-32b-cur/checkpoint-900 CARDS=data/gate/stack/cards_$SPLIT.jsonl PREFIX=data/gate/stack/qwen_${SPLIT}_ck900 bash experiments/gate/gpu/score_heldout_patterns.sh &
  GPUS=5,6 ADAPTER=$L/out/qwen3-32b-cur/checkpoint-934 CARDS=data/gate/stack/cards_$SPLIT.jsonl PREFIX=data/gate/stack/qwen_${SPLIT}_ck934 bash experiments/gate/gpu/score_heldout_patterns.sh &
  wait
  echo "=== $SPLIT scored $(date) ==="
done
echo "=== ALL SCORING DONE $(date) ==="
