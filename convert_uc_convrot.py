"""Конвертація uncensored GGUF-дифузки Qwen Image 2.1 у нативний
int8_convrot-формат comfy_kitchen (як офіційна qwen_image_2.1_int8_convrot).
Результат грузиться штатним UNETLoader → kitchen-ядра → швидкість int8.

Пайплайн валідовано байт-в-байт проти офіційного файла (2026-11-14):
quantize_int8_convrot_weight(w, 256) після ротації дає точний збіг
q і scale з qwen_image_2.1_int8_convrot.safetensors (EXACT match).

Запуск: python convert_uc_convrot.py <вхід.gguf> <вихід.safetensors>
"""
import io
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import gguf
import numpy as np
import torch
from safetensors.torch import save_file

from comfy_kitchen.backends.eager.quantization import (  # noqa: E402
    quantize_int8_convrot_weight)

OFFICIAL = r"D:\AI\ComfyUI\models\diffusion_models\qwen_image_2.1_int8_convrot.safetensors"
GROUP_SIZE = 256  # convrot_groupsize з comfy_quant-конфігу офіційного файла
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"


def tensor_to_torch(t) -> torch.Tensor:
    """GGUF-тензор → float32 torch (обхід city96-лоадера)."""
    dims = [int(x) for x in reversed(t.shape)]  # GGUF зберігає порядок навпаки
    try:
        d = gguf.dequantize(t.data, t.tensor_type)
    except Exception:
        # BF16 у gguf-пакеті не деквантується — зсув у float32
        raw = t.data.astype(np.uint32) << 16
        d = raw.view(np.float32) if raw.dtype == np.uint32 else raw.astype(np.float32)
    return torch.from_numpy(np.ascontiguousarray(d.reshape(dims))).float()


def main():
    src, dst = sys.argv[1], sys.argv[2]

    # ключі, які в офіційному файлі сквантизовані (мають .comfy_quant)
    from safetensors import safe_open
    with safe_open(OFFICIAL, framework="pt") as f:
        official_keys = set(f.keys())
        cfg_blob = f.get_tensor(
            next(k for k in official_keys if k.endswith(".comfy_quant"))
        ).numpy().tobytes()
    quant_targets = {k[:-len(".comfy_quant")]
                     for k in official_keys if k.endswith(".comfy_quant")}

    print(f"джерело: {src}")
    reader = gguf.GGUFReader(src)
    print("тензорів:", len(reader.tensors))

    out = {}
    n_conv, n_bf16 = 0, 0
    pending_gate = {}  # X.gate_layer чекає на X.proj — разом дають X.gate_up
    for t in reader.tensors:
        w = tensor_to_torch(t).to(DEVICE)
        name = t.name
        if name.endswith(".gate_layer.weight"):
            pending_gate[name[:-len("gate_layer.weight")]] = (
                quantize_int8_convrot_weight(w, GROUP_SIZE))
            del w
            continue
        if name.endswith(".proj.weight") and name[:-len("proj.weight")] in pending_gate:
            prefix = name[:-len("proj.weight")]
            (q_g, s_g), (q_p, s_p) = pending_gate.pop(prefix), quantize_int8_convrot_weight(w, GROUP_SIZE)
            out[prefix + "gate_up.weight"] = torch.cat(
                [q_g.cpu().to(torch.int8), q_p.cpu().to(torch.int8)], dim=0)
            out[prefix + "gate_up.weight_scale"] = torch.cat(
                [s_g.cpu().float(), s_p.cpu().float()], dim=0)
            out[prefix + "gate_up.comfy_quant"] = torch.frombuffer(
                bytearray(cfg_blob), dtype=torch.uint8).clone()
            n_conv += 2
            del w
            continue
        base = name[:-len(".weight")] if name.endswith(".weight") else name
        if base in quant_targets and w.dim() == 2:
            q, scale = quantize_int8_convrot_weight(w, GROUP_SIZE)
            out[base + ".weight"] = q.cpu().to(torch.int8)
            out[base + ".weight_scale"] = scale.cpu().float()
            out[base + ".comfy_quant"] = torch.frombuffer(
                bytearray(cfg_blob), dtype=torch.uint8).clone()
            n_conv += 1
        else:
            out[name] = w.cpu().to(torch.bfloat16)
            n_bf16 += 1
        del w
        if (n_conv + n_bf16) % 40 == 0:
            print(f"  {n_conv + n_bf16}/{len(reader.tensors)}")

    print(f"сквантизовано {n_conv}, bf16 {n_bf16}; зберігаю {dst}")
    save_file(out, dst, metadata={"format": "pt"})
    print("Готово.")


if __name__ == "__main__":
    main()
