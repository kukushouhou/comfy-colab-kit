# Profile: `minimax-h3-video`

MiniMax-H3 **TriPRISM TurboFusion** omni-modal video + native stereo audio generation on Colab **A100-80G** (`high_mem: true`, primary), with automatic resilient fallback to **G4 (96 GB)** and **L4 (24 GB)** (`A100 → G4 → L4`).

The default workflow is **`h3-r2v`** for reference images and stereo audio. Choose **`h3-continue`**
to extend an existing video, **`h3-extend`** to start a new shot from a still frame, or
**`h3-extender-latent`** to use a video as a motion reference.

- **TriPRISM 8-Step Baked Backbone**:
  - Uses `OliviaRossi/Minimax-H3-Sulphur3-10Erosmax-SingularityV2-TriPrism-TurboFusion` (`Sulphur-3` + `10Eros-Max` + `Singularity V2` with LightX2V TurboFusion 8-step & Realism Slider baked in).
  - **A100-80G / G4-96G**: Runs full 50-block `int8_convrot` (`19.61 GB`) alongside `Qwen3-VL-32B NVFP4` (`14.61 GB`), dual selectable video decoders — **`Sol-H3-VAE FP16`** (`3.35 GB`, default fast non-causal ViT decoder) + **`Video VAE FP16`** (`4.85 GB`, stock causal 3D conv decoder, switchable per run in both Easy UI and Pro Graph Mode) — and `Audio VAE FP32` (`0.56 GB`) — **~42.98 GB core wake download**.
  - **L4-24G Fallback (`model_aliases_by_gpu.L4`)**: Automatically swaps the DiT alias to the full 50-block `dit-triprism-w6a8` (`14.97 GB`) and ships both INT8 video decoders (`sol-vae-int8` `1.85 GB` default + `video-vae-int8` `2.62 GB`) so 24 GB L4 instances run zero-OOM (**~34.61 GB core wake download**) while preserving exact 50-block alignment with `MiniMaxH3FunControl` skip blocks `(0, 10, 20, 30, 40)` (the 42-block `dit-triprism-tiny` remains available as an optional model).
  - **Pure 2D Anime / Zero-RealismSlider Options**: Optional non-core 50-block models `dit-official-ref2va-w6a8` (`14.89 GB`, pair with `lora-ref2v-turbo-4step` `1.82 GB`) and uncensored `dit-sulphur3-w4a8` (`10.65 GB`) are declared for on-demand selection without inflating wake downloads.
- **White-Model Video-to-Video (`h3-controlnet`)**:
  - Uses **MiniMax-H3-Fun-Controlnet-Union 2.0** (`4.22 GB`, mapped via `model_aliases` onto the unmodified MIT template) with built-in ComfyUI `SDPose` (`1.79 GB`) + `RT-DETR v4` (`0.12 GB`) pose/skeleton extraction (supports Canny, Depth, Pose, HED, MLSD, and video inpainting in Graph Mode; fetched on demand).
  - **Tip for monochrome/clay white-model videos**: `SDPose` tracks standard standing frames well but can miss extreme close-ups or splits on textureless clay renders; swap or add a built-in Depth or Canny preprocessor in Graph Mode for tighter structural lock.
- [The original templates](workflows/) come from Comfy-Org (MIT) and [MiniMax H3 Extender](https://github.com/tritant/ComfyUI_MiniMax_H3_Extender/tree/b1ddb527eaabfbb315b0e1196f8227222a549e6f/Workflow) (Apache-2.0). The installer adapts a copy of each template. Every video preset installs Extender so that a session started in another mode can also use video continuation.
- **Models are never vendored**: Every checkpoint is streamed from Hugging Face at wake/fetch time and SHA-256 verified.

## Input, resolution and duration

- **Video continuation** uses the end of the source video as context. Choose 5, 22, 39 or 56 frames.
  The default 22 frames cover about 0.92 seconds at 24 fps. The saved result includes the source and
  the continuation. The duration control sets how much new footage to add.
- **Last-frame shooting** takes a still image and uses it as the starting frame of a new shot.
  The workflow includes color matching. It requires no RelayVSR or latent upscaling weights.
- **Motion reference** uses the video's movement to guide a new generation.
- **Resolution** starts at 0.4 MP on L4, 0.8 MP on A100 and 0.9 MP on G4 or H100.
  The actual pixel dimensions depend on the aspect ratio. Image-based modes can follow the source
  image ratio. When the two subject references differ, choose which one to follow.
- **Single clips** offer 3, 5, 8, 10 and 15 seconds plus a custom duration. Start with 5 seconds.
  Eight seconds is one preset. Longer clips, especially beyond 15 seconds, require more memory.
  At 24 fps the frame count rounds up to a supported length of 5 + 17 × n. A 5-second request
  gives 124 frames (about 5.17 seconds) and 8 seconds gives 192 frames.
- **Additional footage** rounds to the nearest multiple of 17 frames. For example, adding 5 seconds
  gives 119 frames (about 4.96 seconds), for a total of about 12.96 seconds with an 8-second source.

## Prompt enhancement

Video presets download the enhancer only when requested. W4A8 and L4 use Qwen3.5 9B.
Other tiers use Qwen3.8 27B. Heretic presets use the matching Heretic edition at either size.
When switching between [H3 image](../minimax-h3-image/README.md) and video on the same instance,
both profiles can reuse a matching file. The four weights and their sources are listed in the image profile.

## Workflows

| id — App menu title | Source | License | Shipped as | Role | Default set |
|---|---|---|---|---|---|
| `h3-r2v` — Ref2Video · MiniMax-H3 TriPRISM 8-Step R2V + Stereo Audio | [Comfy-Org/workflow_templates](https://github.com/Comfy-Org/workflow_templates) | MIT template; MiniMax H3 community license | vendored `workflows/video_minimax_h3_r2v.json` | Multi-ref image/video/voice R2V | ✅ default |
| `h3-i2v` — I2V · MiniMax-H3 TriPRISM 8-Step Image-to-Video | [Comfy-Org/workflow_templates](https://github.com/Comfy-Org/workflow_templates) | MIT template; MiniMax H3 community license | vendored `workflows/video_minimax_h3_i2v.json` | First/last-frame I2V | ✅ |
| `h3-extend` — Last frame (image) | [Comfy-Org/workflow_templates](https://github.com/Comfy-Org/workflow_templates) | MIT template + Apache-2.0 Extender | vendored `workflows/video_minimax_h3_i2v_continuation.json` | Start a shot from a still image | ✅ |
| `h3-continue` — Video continuation | [tritant/ComfyUI_MiniMax_H3_Extender](https://github.com/tritant/ComfyUI_MiniMax_H3_Extender) | Apache-2.0 template & node, MiniMax H3 license | vendored `workflows/minimax_h3_extender_latent.json` | Extend a video from its final frames | ✅ |
| `h3-extender-latent` — Video motion reference | [tritant/ComfyUI_MiniMax_H3_Extender](https://github.com/tritant/ComfyUI_MiniMax_H3_Extender) | Apache-2.0 template & node, MiniMax H3 license | vendored `workflows/minimax_h3_extender_latent.json` | Follow the movement in a reference video | ✅ |
| `h3-controlnet` — V2V · MiniMax-H3 Fun ControlNet-Union Pose/Depth/Canny | [Comfy-Org/workflow_templates](https://github.com/Comfy-Org/workflow_templates) | MIT template; MiniMax H3 + MIT SDPose | vendored `workflows/video_minimax_h3_fun_controlnet_union.json` | Pose/Depth/Canny V2V (on-demand weights) | ✅ |
| `h3-t2v` — T2V · MiniMax-H3 TriPRISM 8-Step Text-to-Video | [Comfy-Org/workflow_templates](https://github.com/Comfy-Org/workflow_templates) | MIT template; MiniMax H3 community license | vendored `workflows/video_minimax_h3_t2v.json` | Pure text-to-video | optional |

## Models

| id | Destination (`models/…`) | Repo | License | GB | Flags |
|---|---|---|---|---|---|
| `dit-triprism-int8` | `diffusion_models/Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot.safetensors` | [OliviaRossi/TriPrism-TurboFusion](https://huggingface.co/OliviaRossi/Minimax-H3-Sulphur3-10Erosmax-SingularityV2-TriPrism-TurboFusion) | minimax-h3-community-license-agreement | 19.61 | core (A100/G4) |
| `dit-triprism-tiny` | `diffusion_models/Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_h3tiny17b_int8_convrot.safetensors` | [OliviaRossi/TriPrism-TurboFusion](https://huggingface.co/OliviaRossi/Minimax-H3-Sulphur3-10Erosmax-SingularityV2-TriPrism-TurboFusion) | minimax-h3-community-license-agreement | 16.00 | optional (42-block) |
| `dit-triprism-w6a8` | `diffusion_models/Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_pruned_w6a8_g32.safetensors` | [OliviaRossi/TriPrism-TurboFusion](https://huggingface.co/OliviaRossi/Minimax-H3-Sulphur3-10Erosmax-SingularityV2-TriPrism-TurboFusion) | minimax-h3-community-license-agreement | 14.97 | L4 fallback alias (50-block) |
| `dit-official-ref2va-w6a8` | `diffusion_models/minimax_h3_ref2va_pruned_w6a8.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 14.89 | optional (50-block, zero RealismSlider) |
| `lora-ref2v-turbo-4step` | `loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 1.82 | optional (4-step Ref2V LoRA) |
| `dit-sulphur3-w4a8` | `diffusion_models/s3_w4a8.safetensors` | [SulphurAI/Sulphur-3](https://huggingface.co/SulphurAI/Sulphur-3) | minimax-h3-community-license-agreement | 10.65 | optional (50-block uncensored, zero RealismSlider) |
| `q3vl-nvfp4` | `text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 14.61 | core |
| `sol-vae-fp16` | `vae/minimax_h3_sol_vae_fp16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 3.35 | core default decoder (A100/G4) |
| `sol-vae-int8` | `vae/minimax_h3_sol_vae_int8_convrot.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 1.85 | L4 fallback / W4A8 default decoder |
| `video-vae-fp16` | `vae/minimax_h3_video_vae_fp16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 4.85 | core selectable decoder (A100/G4) |
| `video-vae-int8` | `vae/minimax_h3_video_vae_int8_convrot.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 2.62 | L4 fallback / W4A8 selectable decoder |
| `audio-vae` | `vae/minimax_h3_audio_vae_fp32.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 0.56 | core |
| `fun-controlnet-union` | `model_patches/minimax_h3_fun_controlnet_union_2.0_pruned_int8_convrot.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 4.22 | on-demand (`h3-controlnet`, 2.0) |
| `sdpose-wholebody` | `checkpoints/sdpose_wholebody_fp16.safetensors` | [Comfy-Org/SDPose](https://huggingface.co/Comfy-Org/SDPose) | mit | 1.79 | on-demand (`h3-controlnet`) |
| `rtdetr-hgnet` | `diffusion_models/rt_detr_v4-x-hgnet_fp16.safetensors` | [Comfy-Org/SDPose](https://huggingface.co/Comfy-Org/SDPose) | apache-2.0 | 0.12 | on-demand (`h3-controlnet`) |
| `relayvsr-x2` | `diffusion_models/relayvsr_x2_lightx2v_int8_convrot.safetensors` | [Comfy-Org/RelayVSR](https://huggingface.co/Comfy-Org/RelayVSR) | apache-2.0 | 4.81 | shelf |
| `relayvsr-vae` | `vae/relayvsr_flash_vae_x2_fp32.safetensors` | [Comfy-Org/RelayVSR](https://huggingface.co/Comfy-Org/RelayVSR) | apache-2.0 | 0.12 | shelf |
| `h3-latent-upscaler` | `latent_upscale_models/minimax_h3_latent_upscaler_3d_conv_v1_bf16.safetensors` | [LBH-123-AI/Minimax_h3_latent_Upscaler](https://huggingface.co/LBH-123-AI/Minimax_h3_latent_Upscaler) | apache-2.0 | 0.64 | shelf |
| `te-heretic-int8` | `text_encoders/qwen3vl_32b_h3_ultra_uncensored_heretic_int8_convrot.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 24.55 | shelf — uncensored encoder (drop-in) |
| `te-heretic-bf16` | `text_encoders/qwen3vl_32b_h3_ultra_uncensored_heretic_bf16.safetensors` | [ethanfel/Ultra-Heretic-H3](https://huggingface.co/ethanfel/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI-INT8-ConvRot) | apache-2.0 | 47.97 | shelf — uncensored encoder BF16 |
| `q3vl-bf16` | `text_encoders/qwen3vl_32b_minimax_h3_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 47.97 | shelf — stock encoder BF16 |
| `dit-fl2va-pruned-fp8` | `diffusion_models/minimax_h3_fl2va_pruned_fp8_scaled.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 19.52 | shelf — official FP8 (H100/G4 native) |
| `dit-ref2va-pruned-fp8` | `diffusion_models/minimax_h3_ref2va_pruned_fp8_scaled.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 19.52 | shelf — official FP8 |
| `dit-fl2va-pruned-int8` | `diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 19.53 | shelf — official INT8 ConvRot |
| `dit-ref2va-pruned-int8` | `diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 19.53 | shelf — official INT8 ConvRot |
| `dit-fl2va-pruned-bf16` | `diffusion_models/minimax_h3_fl2va_pruned_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 37.47 | shelf — official BF16 (80G+ tiers) |
| `dit-ref2va-pruned-bf16` | `diffusion_models/minimax_h3_ref2va_pruned_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 37.47 | shelf — official BF16 |
| `dit-triprism-w4a8` | `diffusion_models/Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_pruned_w4a8_mixed.safetensors` | [OliviaRossi/TriPrism-TurboFusion](https://huggingface.co/OliviaRossi/Minimax-H3-Sulphur3-10Erosmax-SingularityV2-TriPrism-TurboFusion) | minimax-h3-community-license-agreement | 11.76 | shelf — 50-block W4A8, 8-step baked |
| `dit-triprism-h3tiny-w4a8` | `diffusion_models/Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_h3tiny17b_w4a8_mixed.safetensors` | [OliviaRossi/TriPrism-TurboFusion](https://huggingface.co/OliviaRossi/Minimax-H3-Sulphur3-10Erosmax-SingularityV2-TriPrism-TurboFusion) | minimax-h3-community-license-agreement | 10.12 | shelf — 42-block, no ControlNet |
| `lora-fl2v-turbo-8step` | `loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 1.82 | shelf — for official DiT builds |
| `lora-fl2v-turbo-4step-768p` | `loras/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 1.82 | shelf — for official DiT builds |
| `lora-pika-fl2va` | `loras/pika_h3_flex_fl2va_v1_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 1.82 | shelf — Pika H3 Flex |
| `lora-pika-ref2va` | `loras/pika_h3_flex_ref2va_v1_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 1.82 | shelf — Pika H3 Flex |
| `fun-controlnet-union-2-0-bf16` | `model_patches/minimax_h3_fun_controlnet_union_2.0_pruned_bf16.safetensors` | [Comfy-Org/MiniMax-H3](https://huggingface.co/Comfy-Org/MiniMax-H3) | minimax-h3-community-license-agreement | 7.81 | shelf — ControlNet 2.0 BF16 |

## Optional shelf: quant / encoder / variant switching

Everything marked `shelf` above is **declared but never downloaded by a plain wake** — the per-tier
defaults (and this profile's sizes) stay exactly as listed in the core rows. To swap a slot, add alias
lines in a copy of this profile under `profiles/custom/`; they resolve against the allocated GPU on the
next wake.

- **Encoder → Ultra-Heretic uncensored** (Apache-2.0 abliteration of
  `llmfan46/Qwen3-VL-32B-Instruct-ultra-uncensored-heretic` ← `Qwen/Qwen3-VL-32B-Instruct`; refusals
  4/100 vs 99/100 stock, KL 0.0421, MMLU 79.87). Add **both** filenames under a `model_aliases_by_gpu`
  block for **each tier** you may land on. Both `h3-continue` and `h3-extender-latent`
  use the int4 filename. The other templates use nvfp4.

  ```yaml
  model_aliases_by_gpu:
    L4:
      qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors: te-heretic-int8
      qwen3vl_32b_minimax_h3_int4_convrot.safetensors: te-heretic-int8
    A100:
      qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors: te-heretic-int8
      qwen3vl_32b_minimax_h3_int4_convrot.safetensors: te-heretic-int8
  ```

  The same two Heretic files are mirrored at `eraiko/Qwen3-VL-32B-Ultra-Heretic-H3-ComfyUI` (identical
  SHA-256 — do not download twice). GGUF variants of the model are not loadable by the vendored
  templates' `CLIPLoader` and are excluded.
- **Stock encoder BF16** (`q3vl-bf16`, 47.97 GB): max encoder fidelity on 80G+ tiers — alias the same
  nvfp4/int4 filenames to `q3vl-bf16`.
- **Official DiT quants (FP8 / INT8 / BF16)**: these are **not** TriPRISM merges — they have no baked
  8-step acceleration. Swapping them into the TriPRISM-tuned workflows also requires raising the
  template's turbo-LoRA strength override to ~1 and using the stock step counts (20, or the turbo LoRA
  step counts), otherwise output is under-denoised. FP8 is native/fast on H100 and G4 only; INT8
  ConvRot is Comfy-Org's preferred precision on cu130 PyTorch; BF16 fits 80G+ tiers.
- **TriPRISM W4A8 (50-block, 11.76 GB)**: smaller sibling of the L4 w6a8 fallback, keeps 8-step baked
  and ControlNet skip-block alignment — drop-in via the same alias pattern as the existing L4 block.
  The **42-block H3-Tiny (10.12 GB)** must **not** be aliased into `h3-controlnet` (skip blocks
  `(0,10,20,30,40)` assume 50-block alignment).
- **Pika H3 Flex / official turbo LoRAs**: companion LoRAs for the official builds and the upstream
  Pika templates; the kit does not vendor those workflows (declare them in your custom copy if wanted).

## ComfyUI settings in this profile

`--reserve-vram 1.5` plus `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` keep sampling stable
across all four tiers, and `Comfy.LinkRenderMode: 2` renders links as polylines for the App-mode
overlay — see [docs/PROFILES.md](../../../docs/PROFILES.md#comfyui-passthrough).
