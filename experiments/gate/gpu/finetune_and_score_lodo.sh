#!/bin/bash
# Leave-one-database-out Qwen3-32B (stack_cur cards): for each database d, finetune on
# cards_lodo/d_train.jsonl (same recipe as experiments/gate/gpu/finetune_heldout_patterns.sh), then score d_val and d_test with the
# final adapter, one scoring shard per GPU. Re-running skips finished folds and resumes an
# interrupted training from its last checkpoint.
#   GPUS=4,5,6 bash experiments/gate/gpu/finetune_and_score_lodo.sh            # all 10 folds in turn (~3 h each on 3 GPUs)
#   GPUS=4,5,6 SMOKE=1 bash experiments/gate/gpu/finetune_and_score_lodo.sh    # 2 training steps on the first fold, score 8 cards
set -u
L=${RELIC_GPU_WORKDIR:?set RELIC_GPU_WORKDIR (Hugging Face cache, adapters, logs)}
export HF_HOME=$L/hf TMPDIR=$L/.tmp RELIC_PREFIX=mss RELIC_ENGINE=sqlserver
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True TOKENIZERS_PARALLELISM=false
: ${GPUS:?set GPUS, e.g. 4,5,6}
N=$(echo $GPUS | tr ',' '\n' | wc -l)
M=$(ls -d $L/hf/hub/models--Qwen--Qwen3-32B/snapshots/*/ | head -1)
C=data/gate/stack/cards_lodo
cd "$(dirname "$0")/../../.."             # the repository; mkdir -p data/gate/stack/lodo
SMOKE=${SMOKE:-0}
DATASETS="bird dblp dsb enron imdb prosite tpcds tpch us_acc webpages"; [ $SMOKE = 1 ] && DATASETS="bird"
for d in $DATASETS; do
  OUT=$L/out/qwen3-32b-lodo-$d; PFX=data/gate/stack/lodo/$d
  [ $SMOKE = 1 ] && { OUT=$L/out/smoke_lodo; PFX=data/gate/stack/lodo/smoke_$d; }
  if [ -f $PFX.test.done ]; then echo "=== fold $d already done, skipping"; continue; fi
  echo "=== fold $d: $(wc -l < $C/${d}_train.jsonl) training cards on GPUs $GPUS  $(date) ==="
  if [ ! -f $OUT/adapter_model.safetensors ]; then
    RES=""; ls -d $OUT/checkpoint-* >/dev/null 2>&1 && RES="--resume"
    CUDA_VISIBLE_DEVICES=$GPUS ${PYTHON:-python3} -m torch.distributed.run --standalone --nproc_per_node $N \
      experiments/gate/finetune_qwen.py --model $M --out-dir $OUT --cards-file $C/${d}_train.jsonl \
      --epochs 2 --lr 1e-4 --lora-r 16 --max-len 4096 --effective-batch 16 \
      --max-steps $([ $SMOKE = 1 ] && echo 2 || echo -1) $RES || { echo "=== TRAIN FAILED $d $(date)"; exit 1; }
  fi
  echo "=== fold $d trained $(date) ==="
  IFS=, read -ra G <<< "$GPUS"
  for S in val test; do
    CARDS=$C/${d}_$S.jsonl
    [ $SMOKE = 1 ] && { head -8 $CARDS > $C/smoke_$S.jsonl; CARDS=$C/smoke_$S.jsonl; }
    for k in "${!G[@]}"; do
      CUDA_VISIBLE_DEVICES=${G[$k]} ${PYTHON:-python3} experiments/gate/score_qwen.py --base $M --adapter $OUT --cards $CARDS \
        --shard $k --nshards ${#G[@]} --out-prefix $PFX.$S > $PFX.$S.shard$k.log 2>&1 &
    done
    wait
    for k in "${!G[@]}"; do [ -f $PFX.$S.part$k.json ] || { echo "=== SCORING FAILED $d $S $(date)"; exit 1; }; done
    echo ${#G[@]} > $PFX.$S.nshards; touch $PFX.$S.done
  done
  echo "=== fold $d scored $(date) ==="
done
echo "=== LODO DONE $(date) ==="
