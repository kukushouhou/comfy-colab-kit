# LTX-Video Profile (`ltx-video`)

Audio-video generation with Lightricks **LTX-2.3 (22B)** (native synchronized audio + 2x spatial upscaler + distilled LoRA) plus optional lightweight **LTX-Video 2B** workflows.

## Editions (`variants`)

- **`ltx-video` (`2.3 标准版`, FP8)**: LTX-2.3 22B Dev FP8 + Distilled LoRA + 2x Spatial Upscaler + Gemma 3 12B FP4. Default wake download ~40.0 GB. Recommended on A100 / G4 with L4 fallback.
- **`ltx-video-heretic` (`2.3 低审查版`, FP8)**: Swaps the Gemma 3 prompt LoRA to the Heretic abliterated LoRA.
- **`ltx-video-bf16` (`2.3 满血全精度版`, BF16)**: Full-precision BF16 22B checkpoint + BF16 Gemma 3 12B encoder for A100 / G4 / H100.

## Workflows

- `ltx23-t2v` *(default)* — Text-to-Audio-Video (LTX-2.3 22B + distilled LoRA + 2x spatial upscaler)
- `ltx23-i2v` — Image-to-Audio-Video (first frame + synced audio)
- `ltx23-flf2v` *(optional)* — First-Last-Frame-to-Audio-Video (LTX-2.3 22B Distilled)
- `ltx23-ia2v` *(optional)* — Image + Audio-Driven Video (audio-synced lip/motion generation)
- `ltxv-2b-i2v` / `ltxv-2b-t2v` *(optional)* — Lightweight 2B silent video generation
