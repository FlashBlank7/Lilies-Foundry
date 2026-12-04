"""Serialize dense attention LoRA matrices without opening base model weights."""
from __future__ import annotations

import hashlib
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from lilies.model_host import _json_value, load_adapter_weights, verify_gguf


_PROJECTIONS = {"q_proj": "q", "k_proj": "k", "v_proj": "v", "o_proj": "output"}
_KEY = re.compile(r"(?:base_model\.model\.)?model\.layers\.(\d+)\.self_attn\.(\w+)\.lora_([AB])\.weight")


def _string(text):
    data = text.encode("utf-8")
    return struct.pack("<Q", len(data)) + data


def _positive(config, name):
    value = config[name]
    if type(value) is not int or value < 1:
        raise ValueError("expected a positive integer for " + name)
    return value


def convert_peft_to_gguf_lora(adapter_dir: Path, base_config_dir: Path, out_path: Path) -> str:
    with tempfile.TemporaryDirectory(dir=out_path.parent) as directory:
        staged = Path(directory) / "adapter.gguf"
        _write_adapter(adapter_dir, base_config_dir, staged)
        verify_gguf(staged)
        digest = hashlib.sha256(staged.read_bytes()).hexdigest()
        staged.replace(out_path)
    return digest


def _require_no_bias(config):
    if config.get("bias", "none") != "none":
        raise ValueError("standard LoRA requires bias='none'")


def _write_adapter(adapter_dir, base_config_dir, out_path):
    import torch
    cfg = _json_value((adapter_dir / "adapter_config.json").read_bytes())
    _require_no_bias(cfg)
    if cfg.get("use_bdlora") is not None:
        raise ValueError("dense LoRA requires use_bdlora to be null")
    base = _json_value((base_config_dir / "config.json").read_bytes())
    arch = base["model_type"]
    modules = cfg.get("target_modules")
    for field in ("fan_in_fan_out", "use_dora", "use_rslora"):
        if field in cfg and type(cfg[field]) is not bool:
            raise ValueError("expected a boolean for " + field)
    supported = (arch in ("qwen2", "qwen3") and base.get("architectures", [arch.title() + "ForCausalLM"])
                 == [arch.title() + "ForCausalLM"] and isinstance(modules, list) and bool(modules)
                 and set(modules) <= _PROJECTIONS.keys() and cfg.get("peft_type") == "LORA"
                 and cfg.get("layers_to_transform") is None and cfg.get("exclude_modules") is None
                 and not any(cfg.get(k) for k in (
                     "fan_in_fan_out", "use_dora", "use_rslora", "rank_pattern", "alpha_pattern",
                     "modules_to_save", "lora_bias", "layer_replication", "alora_invocation_tokens")))
    if not supported:
        converter = os.getenv("LILIES_LLAMA_CPP_CONVERTER")
        if not converter:
            raise ValueError(f"LILIES_LLAMA_CPP_CONVERTER required for architecture {arch} and adapter configuration")
        subprocess.run([sys.executable, converter, "--base", str(base_config_dir), "--outtype", "f16",
                        "--outfile", str(out_path), str(adapter_dir)], check=True)
        return

    weights = load_adapter_weights(adapter_dir / "adapter_model.safetensors", cfg)
    hidden, heads, kv_heads, layers = (_positive(base, field) for field in
                                      ("hidden_size", "num_attention_heads", "num_key_value_heads", "num_hidden_layers"))
    if heads % kv_heads or (not base.get("head_dim") and hidden % heads):
        raise ValueError("invalid grouped attention dimensions")
    dim = _positive(base, "head_dim") if base.get("head_dim") else hidden // heads
    tensors = {}
    for key, tensor in weights.items():
        match = _KEY.fullmatch(key)
        if not match or int(match[1]) >= layers or match[2] not in _PROJECTIONS:
            raise ValueError("unexpected attention adapter tensor " + key)
        layer, proj, side = match.groups()
        width = heads * dim if proj == "o_proj" else hidden
        height = hidden if proj == "o_proj" else (heads if proj == "q_proj" else kv_heads) * dim
        shape = (cfg["r"], width) if side == "A" else (height, cfg["r"])
        if tuple(tensor.shape) != shape or tensor.dtype not in (torch.float32, torch.float16, torch.bfloat16):
            raise ValueError("invalid attention tensor shape or dtype: " + key)
        if tensor.dtype == torch.bfloat16:
            tensor = tensor.float()
        dtype = 1 if tensor.dtype == torch.float16 else 0
        data = tensor.contiguous().numpy().astype("<f2" if dtype else "<f4", copy=False).tobytes()
        name = f"blk.{int(layer)}.attn_{_PROJECTIONS[proj]}.weight.lora_{side.lower()}"
        if name in tensors:
            raise ValueError("duplicate GGUF tensor name")
        tensors[name] = (shape, dtype, data)

    # Names are unique and already restricted to the declared layers, modules and A/B sides.
    if len(tensors) != 2 * layers * len(set(modules)):
        raise ValueError("incomplete dense LoRA tensor set across layers and target modules")

    metadata = [("general.architecture", 8, _string(arch)), ("general.type", 8, _string("adapter")),
                ("adapter.type", 8, _string("lora")), ("adapter.lora.alpha", 6, struct.pack("<f", cfg["lora_alpha"])),
                ("general.alignment", 4, struct.pack("<I", 32))]
    header = bytearray(struct.pack("<4sIQQ", b"GGUF", 3, len(tensors), len(metadata)))
    for key, kind, value in metadata:
        header.extend(_string(key) + struct.pack("<I", kind) + value)
    payload = bytearray()
    for name, (shape, dtype, data) in sorted(tensors.items()):
        header.extend(_string(name) + struct.pack("<IQQIQ", 2, *reversed(shape), dtype, len(payload)))
        payload.extend(data)
        payload.extend(bytes(-len(payload) % 32))
    header.extend(bytes(-len(header) % 32))
    out_path.write_bytes(header + payload)
