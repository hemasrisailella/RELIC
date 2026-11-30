
from __future__ import annotations
import os

BASE_MODEL = "Qwen/Qwen3-32B"
BASE_REVISION = "9216db5781bf21249d130ec9da846c4624c16137"
DEFAULT_ADAPTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "gate", "qwen3-32b-adapter")


def unavailable(adapter: str = DEFAULT_ADAPTER) -> str | None:
    """Why the language model cannot run here, or None if it can: the adapter files (fetched by `git lfs pull`), a
    CUDA GPU, and the GPU libraries are all needed."""
    w = os.path.join(adapter, "adapter_model.safetensors")
    if not os.path.exists(w):
        return f"no adapter at {adapter}"
    if os.path.getsize(w) < 1_000_000:
        return "the adapter is a Git LFS pointer (run `git lfs pull`)"
    try:
        import torch, transformers, peft, bitsandbytes  # noqa: F401
    except ImportError as e:
        return f"{e.name} is not installed (requirements-gpu.txt)"
    if not torch.cuda.is_available():
        return "no CUDA GPU"
    return None


def force_flash_sdpa():
    """Make SDPA eligible for its flash/mem-efficient kernels, as in the evaluation (verbatim from
    experiments/gate/finetune_qwen.py).

    transformers sets `is_causal` only when `attention_mask is None`, but Qwen3Model
    builds a 4D causal mask internally whatever we pass in. An explicit mask makes the
    flash kernel ineligible, so SDPA falls back to the math backend and materialises
    seq^2 x 64 heads -- a 40.9 GiB single allocation at 32k tokens.

    At batch 1 there is no padding and use_cache is False, so q_len == k_len and the
    internal mask is exactly the causal mask. Passing is_causal=True with no bias is
    therefore numerically identical and lets flash run. We fall back to the stock
    implementation whenever that equivalence does not hold.
    """
    import torch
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


class QwenCardScorer:
    def __init__(self, adapter: str = DEFAULT_ADAPTER, base_model: str = BASE_MODEL,
                 revision: str | None = BASE_REVISION, device: str = "cuda:0"):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
        from peft import PeftModel
        self.torch, self.device = torch, device
        self.tok = AutoTokenizer.from_pretrained(base_model, revision=revision)
        force_flash_sdpa()
        base = AutoModelForCausalLM.from_pretrained(
            base_model, revision=revision, dtype=torch.bfloat16, device_map={"": 0}, attn_implementation="sdpa",
            quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.bfloat16,
                                                   bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True))
        self.model = PeftModel.from_pretrained(base, adapter); self.model.eval()
        ft = self.tok.encode('{"beneficial": true}', add_special_tokens=False)
        ff = self.tok.encode('{"beneficial": false}', add_special_tokens=False)
        k = next(i for i in range(min(len(ft), len(ff))) if ft[i] != ff[i])
        self.prefix, self.tid, self.fid = ft[:k], ft[k], ff[k]

    def __call__(self, card: str) -> float:
        """P(the rewrite is not slower) for one rendered card (relic.gate_card.render)."""
        ids = self.tok.apply_chat_template([{"role": "user", "content": card}], tokenize=True,
                                           add_generation_prompt=True, enable_thinking=False) + self.prefix
        with self.torch.no_grad():
            lg = self.model(input_ids=self.torch.tensor([ids], device=self.device), logits_to_keep=1,
                            use_cache=False).logits[0, -1].float()
        return float(self.torch.sigmoid(lg[self.tid] - lg[self.fid]))
