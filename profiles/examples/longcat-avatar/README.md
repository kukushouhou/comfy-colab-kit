# LongCat-Video-Avatar 1.6 Profile

Audio-driven talking-head and digital-human video generation powered by Meituan's **LongCat-Video-Avatar 1.6** (13.6B DiT, 8-step dual DMD + OPSD distillation LoRAs, Whisper-large-v3 audio conditioning, and optional vocal separation).

## Highlights

- **Single-file Comfy-Org INT8 ConvRot DiT** (`~15.97 GB`) paired with Comfy-Org DMD & OPSD rank-128 LoRAs and Wan 2.1 VAE (`~21.90 GB` total T0 wake download).
- **Automatic GPU Tier Adaptation**:
  - **A100 80G (`--high-mem`) / G4 96G**: Full DiT & VAE residency (`block_num=0`, `offload_device=cuda`) for fast 480p / 720p generation and multi-segment continuation.
  - **L4 24G Fallback**: Automatically switches to `480p`, enables 4-block async streaming prefetch (`block_num=4`), and offloads VAE to CPU (`offload_device=cpu`).
- **First-run Text Encoder**: Uses the official `LongCat-Video` shared UMT5 text encoder (`auto_download_missing_text_encoder=true`, `offload_device=cpu`) on first prompt encoding for official conditioning parity.
- **Built-in Vocal Extraction & Audio Cropping**: Pre-bundles `Kim_Vocal_2.onnx` for music-to-vocal separation and defaults audio cropping to `0:00`–`0:30` (adjustable in App Mode).

## Workflows

| Workflow | Mode | Notes |
| --- | --- | --- |
| `longcat-avatar-16` (default) | Audio + Image / Text to Video (`ai2v` / `at2v`) | 8-step dual-LoRA Avatar 1.6 pipeline with vocal separation, audio crop, Whisper-large-v3 conditioning, and MP4 video muxing |

All workflow files are unmodified MIT-licensed upstream templates from [`rookiestar28/ComfyUI-LongCat-Avatar`](https://github.com/rookiestar28/ComfyUI-LongCat-Avatar); model weights are referenced by URL from [`Comfy-Org/LongCat-Video-Avatar`](https://huggingface.co/Comfy-Org/LongCat-Video-Avatar), [`meituan-longcat/LongCat-Video-Avatar-1.5`](https://huggingface.co/meituan-longcat/LongCat-Video-Avatar-1.5), and [`seanghay/uvr_models`](https://huggingface.co/seanghay/uvr_models).
