# LTX-2.5 Audio-Video Profile (`ltx25-video`)

Next-generation 22B audio-video generation with Lightricks **LTX-2.5** + **Gemma 4 12B** text encoder + 2x spatial upscaler, sharing one unified weight set across T2V, I2V, and FLF2V workflows.

## Editions (`variants`)

- **`ltx25-video` (`2.5 蒸馏版`, INT8)**: Distilled INT8 transformer + Gemma 4 12B INT8 (~41.83 GB wake download). Minimum 40 GB VRAM.
- **`ltx25-video-heretic` (`2.5 低审查版`, INT8)**: Community uncensored v1.1 INT8 transformer + uncensored Gemma 4 12B INT8 (~39.73 GB wake download). Minimum 40 GB VRAM.
- **`ltx25-video-nvfp4` (`2.5 G4 极速版`, NVFP4)**: Native G4 NVFP4 distilled transformer (~39.24 GB wake download, G4 only). Minimum 96 GB VRAM.
- **`ltx25-video-bf16` (`2.5 满血全精度版`, BF16)**: Full-precision BF16 transformer + BF16 Gemma 4 12B (~71.07 GB wake download). Minimum 80 GB VRAM.
