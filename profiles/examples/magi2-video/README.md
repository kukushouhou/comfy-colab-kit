# Sand AI MAGI-2 (482B MoE Audio-Video) Profile

Runs Sand AI's 482B MoE native audio-video model in ComfyUI via the pinned community node [`alisson-anjos/MAGI-2-ComfyUI`](https://github.com/alisson-anjos/MAGI-2-ComfyUI) with single-file QTIP quantizations from [`Alissonerdx/MAGI-2-ComfyUI`](https://huggingface.co/Alissonerdx/MAGI-2-ComfyUI).

- **`magi2-video` (QTIP 1.5-bit 省空间版)**: `magi2_qtip_15_mix.safetensors` (~105.34 GB) + Qwen3.5-27B W4A8 + TurboVAED + EAR_VAE + DMD2 6-step LoRA (~123.5 GB total wake download).
- **`magi2-video-qtip2` (QTIP 2-bit 标准版)**: `magi2_qtip_2bit.safetensors` (~127.84 GB) for higher visual fidelity on A100 / G4 / H100 (~146.0 GB total wake download).

Workflows are fetched at setup time from pinned commit `a92c0639ae37c652f9bc5b9f0ce36981a2070bf6` (link-only per MAGI Model Community License Agreement v1.0).
