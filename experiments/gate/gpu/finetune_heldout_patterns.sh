#!/bin/bash
# QLoRA finetune of Qwen3-32B on the CURRENT campaign's cards (modeling/stack_cur_prep.py),
# label = rewrite not slower. Same recipe as train_dp.sh, one 4-bit copy per GPU (torchrun).
#   GPUS=3,4 STEPS=6 OUT=$L/out/smoke_cur bash experiments/gate/gpu/finetune_heldout_patterns.sh   # smoke: 6 optimizer steps
#   GPUS=3,4,5,6 bash experiments/gate/gpu/finetune_heldout_patterns.sh                             # full run (2 epochs)
set -e
L=${RELIC_GPU_WORKDIR:?set RELIC_GPU_WORKDIR (Hugging Face cache, adapters, logs)}
export HF_HOME=$L/hf TMPDIR=$L/.tmp RELIC_PREFIX=mss RELIC_ENGINE=sqlserver
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True TOKENIZERS_PARALLELISM=false
export CUDA_VISIBLE_DEVICES=${GPUS:?set GPUS, e.g. 3,4}
N=$(echo $GPUS | tr ',' '\n' | wc -l)
M=$(ls -d $L/hf/hub/models--Qwen--Qwen3-32B/snapshots/*/ | head -1)
OUT=${OUT:-$L/out/qwen3-32b-cur}
cd "$(dirname "$0")/../../.."             # the repository
echo "=== $N replicas on GPUs $GPUS  steps=${STEPS:--1}  out=$OUT  $(date) ==="
${PYTHON:-python3} -m torch.distributed.run --standalone --nproc_per_node $N \
  experiments/gate/finetune_qwen.py --model $M --out-dir $OUT --cards-file data/gate/stack/cards_train.jsonl \
  --epochs 2 --lr 1e-4 --lora-r 16 --max-len 4096 --effective-batch 16 --max-steps ${STEPS:--1} ${RESUME:+--resume}
echo "=== TRAIN DONE $(date) ==="
