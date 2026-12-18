# Proposer cover images with ComfyUI

Proposer uses ComfyUI to render cover candidates after the Hermes art director writes the scene. The Docker Compose default is Qwen-Image 2.1 on `192.168.0.30:8288` through the WSL relay at `host.docker.internal:18888`. Comfy Cloud uses the existing Nano Banana Pro workflow.

## Switch the cover renderer

Set these variables in the Proposer checkout used to launch the backend. Docker Compose reads the project-root `.env` and passes the values to the backend. For a backend launched directly, export them in its process environment. Let queued and submitted cover jobs finish before switching endpoints because Proposer polls each saved job ID against the configured server. Rebuild and recreate the backend from this revision on the first rollout. For later configuration changes, recreate it with `docker compose up -d --no-deps --force-recreate backend`.

### Local ComfyUI

```dotenv
COMFYUI_SERVER=host.docker.internal:18888
COMFYUI_API_KEY=
COMFYUI_MODEL=qwen_image_2.1_bf16.safetensors
COMFYUI_TEXT_ENCODER=qwen3vl_8b_w4a8.safetensors
COMFYUI_VAE=qwen_image_2.1_vae_bf16.safetensors
```

Leave `COMFYUI_API_KEY_FILE` unset as well. Any legacy `COMFY_CLOUD_API_KEY` or Infisical-delivered `COMFY_CLOUD_API_KEY_FILE` is unused by the local renderer. A bare host and port uses HTTP. Start ComfyUI on an interface reachable from the Proposer backend and install the three model files below. To check reachability and the Qwen node from the backend's network, request `http://spartacus:8288/system_stats` and `http://spartacus:8288/object_info/TextEncodeQwenImage21`. Local submissions use `POST /prompt`, polling uses `GET /history/{prompt_id}`, and images come from `GET /view`. [ComfyUI server routes](https://docs.comfy.org/development/comfyui-server/comms_routes)

On the December 3 Docker Desktop UAT stack, the backend could reach the WSL host but could not resolve the LAN name directly. A relay bound to WSL loopback on port 18888 forwarded to `spartacus:8288`. Both backend containers returned Comfy device information from `http://host.docker.internal:18888/system_stats`. For that arrangement set `COMFYUI_SERVER=host.docker.internal:18888` and use the same local model settings above. This address depends on the relay running on the host.

### Comfy Cloud

```dotenv
COMFYUI_SERVER=https://cloud.comfy.org
COMFYUI_MODEL=gemini-3-pro-image-preview
```

Supply the Cloud key through `COMFYUI_API_KEY` in the backend environment or `COMFYUI_API_KEY_FILE` pointing to a secret mounted inside the backend container. Keep the value out of Git. The existing Infisical delivery through `COMFY_CLOUD_API_KEY_FILE` and the older `COMFY_CLOUD_API_KEY` still work when no new key is set. An explicit Cloud URL can end in `/api`. A custom server with a new ComfyUI key uses the Cloud workflow and must expose the same Cloud API routes. Setting `COMFYUI_SERVER=` explicitly restores the legacy `COMFY_CLOUD_BASE_URL` behavior.

The existing Cloud v1 API uses `POST /api/prompt`, `GET /api/job/{prompt_id}/status`, `GET /api/jobs/{prompt_id}`, and `GET /api/view`. Proposer sends the key in `X-API-Key` and in the workflow's partner-node credentials. [Comfy Cloud API reference](https://docs.comfy.org/development/cloud/api-reference)

| Parameter | Local ComfyUI | Comfy Cloud |
|---|---|---|
| Image model | `COMFYUI_MODEL` is the diffusion checkpoint filename. If blank, Proposer uses `qwen_image_2.1_bf16.safetensors`. | `COMFYUI_MODEL` overrides the Visual Art Director's `image_model`, whose default is `gemini-3-pro-image-preview`. Use a model supported by `GeminiImage2Node`. |
| Text encoder and VAE | `COMFYUI_TEXT_ENCODER` and `COMFYUI_VAE` are filenames on the ComfyUI host and default to the values shown above. | Managed by the Cloud workflow. |
| Input canvas | Fixed at 2048 × 880, batch size 1. | 21:9 for the cover. The Visual Art Director's `resolution` accepts `1K`, `2K`, or `4K` and defaults to `2K`. |
| Sampling | Random seed per candidate, 25 steps, CFG 3, Euler, simple scheduler, denoise 1. | Random seed per candidate, with sampling managed by the Gemini node. |
| Prompt | Three positive paragraphs plus separate negative conditioning. | Existing prompt with text and people exclusions appended. |

Smoke-check the switch from a proposal that supports cover generation. Open **Proposal materials → Visuals**, enable inclusion in exported documents, and choose **Generate visuals**. With automatic covers enabled, the cover judge selects a ready candidate without operator review; generate a fresh PDF or DOCX after the pick. A Cloud smoke render can consume credits. Proposal writing still uses Hermes.

## Local banner recipe

This is the recipe that produced the approved banners (`out/banner_qwen21adapt_*`, `out/banner_qwen21neg_*`).
Flux 3 Klein (photoreal) and Z-Image (grey 3D, fake glyphs) were rejected. Don't use them for this.

The workflow is defined in [Proposer's Comfy client](../backend/app/services/visuals/comfy.py). The approved recipe and example prompts are below.

## 1. Models (ComfyUI/models/...)
| Role | File | Folder | Size |
|---|---|---|---|
| Diffusion model | `qwen_image_2.1_bf16.safetensors` | `diffusion_models/` | 14.2 GB |
| Text encoder | `qwen3vl_8b_w4a8.safetensors` (CLIPLoader type `qwen_image`) | `text_encoders/` | 6.3 GB |
| VAE | `qwen_image_2.1_vae_bf16.safetensors` | `vae/` | 0.7 GB |

The source is the `Comfy-Org/Qwen-Image-2.1` repo on Hugging Face. These are core ComfyUI nodes (v0.47+), so no custom nodes are needed.

## 2. Graph
```
UNETLoader(qwen_image_2.1_bf16, weight_dtype=default)
  -> QwenImage21Cache(device=auto, dtype=default)          # model
CLIPLoader(qwen3vl_8b_w4a8, type=qwen_image)
  -> TextEncodeQwenImage21(prompt, negative_prompt, resolution=1024, images={})
       out 0 = positive, out 1 = negative
EmptyLatentImage(2048 x 880, batch 1)                       # ~21:9, like the 2K 21:9 Gemini output
KSampler(seed=random, steps=25, cfg=3, sampler=euler, scheduler=simple, denoise=1)
VAEDecode(qwen_image_2.1_vae_bf16) -> SaveImage(prefix "proposer_visual")
```

| Setting | Value | Why |
|---|---|---|
| Size | 2048x880 | Close to 21:9. Leaves room for the 3:1 centre crop. |
| Steps | 25 | Fewer steps lost detail. More gave no visible gain. |
| CFG | **3** | Needed so the negative prompt works. At cfg 1 the negative prompt is ignored, and the "no text" wording in the positive prompt made it draw € and $ glyphs. |
| Sampler / scheduler | euler / simple | Default for Qwen-Image. |
| Seed | Random per image | Same as the app. A fixed seed reproduces an image exactly. |

## 3. Prompt
This is the main change from the Nano Banana prompt. Diffusion text encoders don't handle "no X" well: mentioning text, logos or currency signs makes them more likely to appear. So the 4th paragraph ("Strictly no text… No people…") moves into the **negative prompt**, and the positive prompt only describes what you want.

**Positive** (3 paragraphs; only the Scene line changes):
```
Minimal editorial illustration in a premium consulting-report style: soft gradients, clean geometric shapes, gentle depth, crisp edges, subtle glow. Limited palette: deep navy (#0B1B3F) background, electric blue (#4463F4), white, and a touch of warm amber (#F5A524). Calm, confident, uncluttered.

Scene: {SCENE}

Very wide panoramic composition. Full-bleed artwork that runs edge to edge. Keep the main subject near the vertical centre. Clean unmarked surfaces.
```

**Negative** (fixed):
```
text, letters, words, numbers, digits, labels, signage, signs, logos, brand marks, watermark, screens, displays, user interface, currency signs, symbols, icons, characters, people, person, face, hands, human silhouette, border, frame, letterbox, black bars, photograph, photorealistic, cluttered, noisy
```

Scene rules (same as the app's): use concrete objects only, use blue for flow or connection and amber for the single highlight, and never mention cropping or aspect ratio. Never put "no …" phrases in the scene; add the unwanted thing to the negative prompt instead.

The two approved scenes:
- **energy**: "A polished panoramic renewable energy campus at sunrise with solar panels, small wind turbines, battery storage, and a modern control center. Two luminous data paths merge through a clear central hub and continue as one reliable stream across the facility."
- **logistics**: "A calm modern port and logistics hub at dusk with stacked shipping containers, gantry cranes, and a rail line curving into the distance. Electric blue routes connect each crane and train into a single glowing network, with one amber node highlighting the busiest berth."

The approved seeds were 101, 102 and 103 (energy) and 101 and 102 (logistics).

## 4. Post-processing

Both renderers go through Proposer's existing post-processing. It trims flat edges up to 12% per side, centre-crops the cover to 3:1, and uses Lanczos to produce a 1950 × 650 print JPEG and a 900 × 300 preview JPEG.

The original banner experiment exported PNGs and used an additional hard-edge check to preserve flat navy skies. It looked for a row or column median jump of at least 14, with tolerance 6, at least 97% of the line flat, and trimming capped at a quarter of the side.

## 5. Performance and known gaps
- About 120 s per image on the RTX 3080 Ti 12 GB (`--lowvram`). The model streams from system RAM. Should be much faster at 24 GB; re-check with `bench.py`.
- The images lean slightly towards a 3D render compared with flat editorial art. Tiny unreadable marks sometimes appear on panels. Re-roll the seed if one shows up.
- This has not been compared side by side with a real Nano Banana output yet.

## Automatic covers and rollback

Set `VISUALS_AUTO_COVER_SINCE` to an ISO 8601 UTC timestamp to turn on automatic covers for standard proposals created at or after that time. Leave it empty to keep cover generation manual. Automatic covers require a running visuals worker and an enabled cover judge. A PDF or DOCX export waits until a cover is applied or an operator explicitly skips the slot. Existing proposals before the cutoff keep their current behavior.

Run one visuals worker per database. Set `VISUALS_WORKER_ENABLED=false` on other deployments connected to the same database and verify their workers are stopped before enabling the new one. Art-direction calls have a 900-second timeout under batch load and one automatic retry; the second terminal failure remains visible instead of silently exporting without artwork. Local cover judging has a 900-second budget, and submitted image jobs have a 90-minute ceiling so a large batch does not time out while queued behind earlier renders.

To switch from Qwen Image to Cloud Gemini (Nano Banana), let active visual requests and image jobs settle, then set `COMFYUI_SERVER=https://cloud.comfy.org` with a Cloud credential and clear `COMFYUI_MODEL`. The art director's `image_model` defaults to `gemini-3-pro-image-preview`. Recreate the backend so it reads the environment changes. To switch back, drain visual jobs, restore `COMFYUI_SERVER=host.docker.internal:18888` and clear `COMFYUI_API_KEY` and `COMFYUI_API_KEY_FILE`. Keep the Cloud credential available through `COMFY_CLOUD_API_KEY_FILE` so switching renderers does not require replacing it. The automatic cover setting works with either renderer.
