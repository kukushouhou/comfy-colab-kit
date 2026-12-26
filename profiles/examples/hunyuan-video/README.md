# HunyuanVideo 1.5 Profile (`hunyuan-video`)

Mid-size 8.3B video generation with Tencent **HunyuanVideo 1.5** (`Qwen2.5-VL 7B` + `ByT5` dual text encoders) using official native ComfyUI 720p T2V and I2V templates.

## Editions (`variants`)

- **`hunyuan-video` (`720p 标准版`, FP16)**: Native FP16 720p T2V/I2V checkpoints (~27.0 GB wake download). Recommended on A100 / G4, automatically falling back to FP8 CFG-distilled weights on L4 24GB via `model_aliases_by_gpu`.
- **`hunyuan-video-fp8` (`省显存加速版`, FP8)**: FP8 scaled CFG-distilled weights (~19.3 GB wake download), optimized for fast boot on L4 24GB.

## Workflows

- `hy15-720p-t2v` *(default)* — 720p Text-to-Video (official Comfy-Org template)
- `hy15-720p-i2v` — 720p First-Frame Image-to-Video (official Comfy-Org template with SigCLIP Vision)
