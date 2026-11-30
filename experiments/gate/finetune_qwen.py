#!/usr/bin/env python3
"""QLoRA finetune of Qwen3-32B for SQL Server rewrite-benefit prediction.

Replaces oss_finetune.py's trl SFTTrainer with transformers' Trainer. Reason: trl 1.14.2's
chunked cross-entropy is not safe for models sharded by accelerate's device_map, and it is
not optional -- compute_loss requires the fields that patch installs. Three separate
failures came from it:
  1. _patch_chunked_ce_lm_head: original_forward.__func__ on a functools.partial
  2. _chunked_cross_entropy_loss: hidden[order] indexing across cuda:0 / cuda:1
  3. compute_loss: outputs.num_valid_tokens missing once the patch is skipped
Sharding is what buys the memory to show the model the actual query plans, so the trainer
had to go rather than the sharding.

Completion-only loss is reproduced by masking the prompt tokens to -100, which is what
trl's completion_only_loss does.

  python3 experiments/gate/finetune_qwen.py --build-cards-only --out-dir X        # once
  torchrun --nproc_per_node 4 finetune_mss.py --out-dir X      # 4 copies, one per GPU
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))  # experiments/
import _layout  # noqa: E402  (puts src/ and every experiments/ folder on sys.path)
from _layout import loc as _loc  # noqa: E402  (old project locations -> this repository)
_OLD_HERE = "modeling"  # where HERE pointed in the working tree
import os, sys, csv, json, math, argparse, random
import numpy as np, pandas as pd, torch
from torch.utils.data import Dataset as TorchDataset

HERE = os.path.dirname(os.path.abspath(__file__))
pass
csv.field_size_limit(2 ** 31 - 1)


class CardDataset(TorchDataset):
    """Tokenizes lazily: a 28k-char cap over 16k examples is too big to hold pre-tokenized."""
    def __init__(self, rows, tok, max_len):
        self.rows, self.tok, self.max_len = rows, tok, max_len

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        prompt, answer = self.rows[i]
        # enable_thinking=False: the prompt ends in an empty <think></think> block, which is
        # how the original finetune rendered the answer turn and what the scorer
        # (oss_logprob.py / logprob_serve.py --no-thinking) feeds at inference. Without it,
        # training and scoring would see different prompts.
        p = self.tok.apply_chat_template([{"role": "user", "content": prompt}],
                                         tokenize=True, add_generation_prompt=True,
                                         enable_thinking=False)
        a = self.tok(answer, add_special_tokens=False).input_ids + [self.tok.eos_token_id]
        ids = (p + a)[: self.max_len]
        # loss only on the completion, as trl's completion_only_loss does
        labels = ([-100] * min(len(p), len(ids))) + ids[len(p):]
        labels = labels[: len(ids)]
        return {"input_ids": ids, "labels": labels}


def collate(batch, pad_id):
    n = max(len(b["input_ids"]) for b in batch)
    out = {"input_ids": [], "labels": [], "attention_mask": []}
    for b in batch:
        k = n - len(b["input_ids"])
        out["input_ids"].append(b["input_ids"] + [pad_id] * k)
        out["labels"].append(b["labels"] + [-100] * k)
        out["attention_mask"].append([1] * len(b["input_ids"]) + [0] * k)
    return {k: torch.tensor(v, dtype=torch.long) for k, v in out.items()}


def force_flash_sdpa():
    """Make SDPA eligible for its flash/mem-efficient kernels.

    transformers sets `is_causal` only when `attention_mask is None`, but Qwen3Model
    builds a 4D causal mask internally whatever we pass in. An explicit mask makes the
    flash kernel ineligible, so SDPA falls back to the math backend and materialises
    seq^2 x 64 heads -- a 40.9 GiB single allocation at 32k tokens.

    At batch 1 there is no padding and use_cache is False, so q_len == k_len and the
    internal mask is exactly the causal mask. Passing is_causal=True with no bias is
    therefore numerically identical and lets flash run. We fall back to the stock
    implementation whenever that equivalence does not hold.
    """
    import torch.nn.functional as F
    from torch.nn.attention import sdpa_kernel, SDPBackend
    import transformers.integrations.sdpa_attention as _s
    from transformers.modeling_utils import ALL_ATTENTION_FUNCTIONS
    _orig = _s.sdpa_attention_forward

    def _fwd(module, query, key, value, attention_mask=None, dropout=0.0,
             scaling=None, is_causal=None, **kw):
        # Only safe when every query attends to a causal prefix of the same length.
        if query.shape[2] != key.shape[2] or query.shape[2] <= 1:
            return _orig(module, query, key, value, attention_mask,
                         dropout=dropout, scaling=scaling, is_causal=is_causal, **kw)
        if attention_mask is not None and not bool(
                (attention_mask.bool() if attention_mask.dtype == torch.bool
                 else attention_mask == 0).all()):
            # A real padding/custom mask -- do not silently drop it.
            return _orig(module, query, key, value, attention_mask,
                         dropout=dropout, scaling=scaling, is_causal=is_causal, **kw)
        k, v = key, value
        if hasattr(module, "num_key_value_groups"):
            k = _s.repeat_kv(key, module.num_key_value_groups)
            v = _s.repeat_kv(value, module.num_key_value_groups)
        with sdpa_kernel([SDPBackend.FLASH_ATTENTION, SDPBackend.EFFICIENT_ATTENTION]):
            out = F.scaled_dot_product_attention(
                query, k, v, attn_mask=None, dropout_p=dropout,
                scale=scaling, is_causal=True)
        return out.transpose(1, 2).contiguous(), None

    _s.sdpa_attention_forward = _fwd
    ALL_ATTENTION_FUNCTIONS["sdpa"] = _fwd
    print("[attn] forced flash/mem-efficient SDPA via is_causal=True", flush=True)


def completion_loss(model, inputs):
    """Cross entropy over the completion only, computing logits for those positions alone.

    Training is completion-only: every prompt token is labelled -100 and only the ~8 answer
    tokens ({"beneficial": true} + EOS) carry loss. The prediction for token t+1 comes from
    position t, so the loss needs logits at the last n_completion+1 positions and nowhere
    else. `logits_to_keep` makes the model apply its LM head to exactly those positions,
    so a 152k-vocabulary logits tensor is never built for the prompt (2.5k x 152k x 4 bytes
    per card, plus its gradient).

    It goes through the model's own forward, which matters under DistributedDataParallel:
    DDP prepares its gradient all-reduce in forward, so a loss that bypassed forward (as
    the earlier chunked-LM-head loss did) would not synchronise correctly.

    No attention mask is passed. At batch 1 there is no padding, and an explicit mask makes
    SDPA leave its flash kernel (see force_flash_sdpa).
    """
    import torch.nn.functional as F
    ids, labels = inputs["input_ids"], inputs["labels"]
    if ids.size(0) != 1:
        raise ValueError("completion_loss assumes batch size 1 (completion at the end)")
    n_c = int((labels != -100).sum())
    if n_c == 0:                                   # prompt filled max_len: nothing to learn
        raise ValueError("example has no completion tokens; raise --max-len")
    out = model(input_ids=ids, logits_to_keep=n_c + 1, use_cache=False)
    lg = out.logits[:, :-1, :].float()             # positions len-n_c-1 .. len-2
    tgt = labels[:, -n_c:].to(lg.device)           # the completion tokens they predict
    return F.cross_entropy(lg.reshape(-1, lg.size(-1)), tgt.reshape(-1), ignore_index=-100)


def make_completion_trainer(Trainer):
    """Trainer whose loss is `completion_loss` (see there for why)."""
    class _T(Trainer):
        def compute_loss(self, model, inputs, return_outputs=False, **kw):
            loss = completion_loss(model, inputs)
            # Under pipeline sharding the LM head sits on the last shard, so the loss is
            # computed on cuda:N while Trainer asserts it lives on args.device (cuda:0).
            # .to() is differentiable, so backward still flows back to the right shard.
            loss = loss.to(self.args.device)
            return (loss, None) if return_outputs else loss

    return _T


def build_cards(a, split_name="train"):
    """(prompt, answer) for every training example, written once to a.cards_file.

    Building needs raw_mss.json (1.3 GB); under data parallelism every rank would load it,
    so it is done once, single-process, and every rank reads the small cards file. The
    file is also the exact training input, so the leak test runs on it.
    """
    from llm_common import SYSTEM_PROMPT, build_card, load_raw_lookup, load_split, data_path
    from relic.plan_digest import LEAK_TOKENS
    df = pd.read_parquet(data_path())
    feat_file = ("data_features_mss.csv" if os.environ.get("RELIC_PREFIX") == "mss"
                 else "data_features.csv")
    dfeat = {(r["dataset"], r["qid"]): r
             for r in csv.DictReader(open(_loc(_OLD_HERE, feat_file)))}
    raw, split = load_raw_lookup(), load_split()
    sp = pd.to_numeric(df["cold_speedup"], errors="coerce").values
    lab = (sp >= a.threshold).astype(int)
    sel = list(split[f"{split_name}_idx"])
    if split_name == "train" and a.max_train and a.max_train < len(sel):
        random.Random(0).shuffle(sel); sel = sel[: a.max_train]
    rows, leaks, meta = [], 0, []
    # The matrix's own label (prep_v3: speedup >= tau), so the LLM is scored on exactly
    # the labels the tree model is; llm_common.labels_at uses '>' and differs on ties.
    mlab = df["label"].astype(int).values if "label" in df.columns else lab
    for i in sel:
        r = df.iloc[i]
        card = build_card(r, raw.get((r["dataset"], r["index_state"], r["qid"]), {}),
                          dfeat.get((r["dataset"], r["qid"]), {}), cap=a.card_cap)
        leaks += any(t in card for t in LEAK_TOKENS)
        rows.append((SYSTEM_PROMPT + "\n\n" + card, json.dumps({"beneficial": bool(mlab[i])})))
        meta.append(dict(idx=int(i), dataset=r["dataset"], index_state=r["index_state"],
                         qid=r["qid"], label=int(mlab[i])))
    if leaks:
        raise SystemExit(f"LEAK: {leaks} cards contain runtime plan fields; not writing")
    with open(a.cards_file, "w") as fh:
        for (p_, ans), m in zip(rows, meta):
            fh.write(json.dumps({"prompt": p_, "answer": ans, **m}) + "\n")
    print(f"wrote {len(rows)} {split_name} cards -> {a.cards_file}  "
          f"pos_frac={np.mean([m['label'] for m in meta]):.3f}  leak hits 0", flush=True)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="Qwen/Qwen3-32B")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--cards-file", default=_loc(_OLD_HERE, "cards_mss_train.jsonl"))
    ap.add_argument("--build-cards-only", action="store_true")
    ap.add_argument("--split", default="train", choices=["train", "test"],
                    help="which split --build-cards-only writes (test: for scoring)")
    ap.add_argument("--threshold", type=float, default=1.5)
    ap.add_argument("--max-train", type=int, default=0, help="0 = all")
    ap.add_argument("--max-steps", type=int, default=-1, help="for calibration runs")
    ap.add_argument("--epochs", type=float, default=2.0)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--max-len", type=int, default=4096)
    ap.add_argument("--card-cap", type=int, default=24000,
                    help="PostgreSQL path only; SQL Server cards use the plan digest")
    ap.add_argument("--effective-batch", type=int, default=16)
    ap.add_argument("--gpu-mem", default="37GiB", help="per GPU, pipeline mode only")
    ap.add_argument("--resume", action="store_true",
                    help="continue from the newest checkpoint in --out-dir (e.g. after "
                         "relaunching with more GPUs; the effective batch is kept)")
    a = ap.parse_args()

    # Data parallel when launched by torchrun (one full model copy per GPU); otherwise the
    # model is split across the visible GPUs (pipeline sharding), as before.
    world = int(os.environ.get("WORLD_SIZE", "1"))
    rank = int(os.environ.get("LOCAL_RANK", "0"))
    main_proc = rank == 0
    say = (lambda *x: print(*x, flush=True)) if main_proc else (lambda *x: None)

    if a.build_cards_only:
        build_cards(a, a.split); return
    if not os.path.exists(a.cards_file):
        if world > 1:
            raise SystemExit("build the cards first: --build-cards-only (single process)")
        build_cards(a)
    rows = [(j["prompt"], j["answer"]) for j in map(json.loads, open(a.cards_file))]
    say(f"train examples {len(rows)} from {a.cards_file}  max_len={a.max_len}  world={world}")

    from transformers import (AutoTokenizer, AutoModelForCausalLM, BitsAndBytesConfig,
                              Trainer, TrainingArguments)
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    tok = AutoTokenizer.from_pretrained(a.model)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    # An example longer than max_len would lose its answer to truncation: refuse instead.
    n_long = sum(len(tok(p_, add_special_tokens=False).input_ids) + 64 > a.max_len
                 for p_, _ in rows)
    if n_long:
        raise SystemExit(f"{n_long} cards exceed max_len={a.max_len}; raise --max-len")

    force_flash_sdpa()
    q = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.bfloat16,
                           bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True)
    if world > 1:
        torch.cuda.set_device(rank)
        model = AutoModelForCausalLM.from_pretrained(
            a.model, dtype=torch.bfloat16, device_map={"": rank},
            attn_implementation="sdpa", quantization_config=q)
    else:
        n_gpu = torch.cuda.device_count()
        model = AutoModelForCausalLM.from_pretrained(
            a.model, dtype=torch.bfloat16, device_map="auto", attn_implementation="sdpa",
            max_memory={i: a.gpu_mem for i in range(n_gpu)},  # GPUs only: no CPU offload
            quantization_config=q)
        say(f"sharded over {n_gpu} GPUs: {sorted(set(map(str, model.hf_device_map.values())))}")
    # Non-reentrant checkpointing: the reentrant form breaks DDP with LoRA
    # ("Expected to mark a variable ready only once").
    gc_kw = {"use_reentrant": False}
    model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True,
                                            gradient_checkpointing_kwargs=gc_kw)
    model = get_peft_model(model, LoraConfig(
        r=a.lora_r, lora_alpha=2 * a.lora_r, lora_dropout=0.05, bias="none",
        task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"]))
    if main_proc:
        model.print_trainable_parameters()
    model.config.use_cache = False

    accum = max(1, a.effective_batch // world)
    say(f"per-device batch 1 x grad_accum {accum} x {world} GPU(s) = "
        f"effective batch {accum * world}")
    args = TrainingArguments(
        output_dir=a.out_dir, num_train_epochs=a.epochs, max_steps=a.max_steps,
        per_device_train_batch_size=1, gradient_accumulation_steps=accum,
        learning_rate=a.lr, logging_steps=10, save_strategy="steps", save_steps=150,
        save_total_limit=2, bf16=True, gradient_checkpointing=True,
        gradient_checkpointing_kwargs=gc_kw, ddp_find_unused_parameters=False,
        report_to="none", remove_unused_columns=False, dataloader_num_workers=2)
    make_completion_trainer(Trainer)(
        model=model, args=args, train_dataset=CardDataset(rows, tok, a.max_len),
        data_collator=lambda b: collate(b, tok.pad_token_id)).train(
            resume_from_checkpoint=True if a.resume else None)
    if main_proc:
        model.save_pretrained(a.out_dir); tok.save_pretrained(a.out_dir)
        print("saved ->", a.out_dir, flush=True)


if __name__ == "__main__":
    main()
