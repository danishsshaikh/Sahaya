# Deploy Sahaya

## 1. Prerequisites

- Target GPU images use Linux x86-64. Install rootless Podman 5.2+ with local image storage, subordinate UID/GID mappings, cgroup v2 and a working NVIDIA Container Toolkit CDI inventory. Quadlet also needs a systemd user manager. The renderer needs iptables inside its network namespace and at least 8 GiB of effective memory. A smaller renderer host can use `RENDER_RESOURCE_PROFILE=low-memory` and `RENDER_SERVICE_MEMORY_LIMIT=4g`, with screenshot-only capture.
- Git, curl, OpenSSL, Node.js 22.19+, Python 3.10+, and the Hugging Face CLI with the `hf` command. Allow pulls from the pinned package and model registries, including Debian Snapshot for the renderer. Reserve disk for checkpoints, GPU images and caches.
- One explicit GPU UUID per vLLM rank. Start with one replica at PP4, TP1, a 16,384-token context, two concurrent sequences, and 0.90 memory utilization. Allocate separate devices for Ming, Qwen TTS and Resemble Enhance where they share a host.
- For multi-rank MIG, NVIDIA requires CUDA driver API 13.0+, loaded NCCL 2.31+, distinct instances and `NCCL_MNNVL_ENABLE=0`. The custom image pins vLLM 0.28.0, its CUDA 13.0.3/PyTorch 2.13 stack, and an explicit NCCL 2.32.3 override. Source declares PP support for the checkpoint architecture. The actual topology, library combination and memory fit require the target checks below. [vLLM recipe](https://recipes.vllm.ai/Qwen/Qwen3.8-27B), [parallelism](https://docs.vllm.ai/en/stable/serving/parallelism_scaling/), [NVIDIA MIG requirements](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/latest/deployment-considerations.html).

## 2. Clone and configure

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git
cd Sahaya
umask 077
cp deploy/llm/replicas.example.json deploy/llm/replicas.json
openssl rand -hex 32 > deploy/llm/gateway-token
nvidia-ctk cdi list
nvidia-smi -L
```

Fill in `replicas[0].devices` with the four allocated bare `MIG-…` or `GPU-…` UUIDs. Add same-host TTS and enhancement UUIDs under `reserved_devices`. To scale, add a replica with its own port and distinct slices. A private compute node can publish the gateway to its explicitly configured private address. Use a trusted HTTPS proxy for cross-host access.

Create `.env.site` from the example below. Use `openssl rand -hex 32` for the app session secret and the contents of `gateway-token` for `OPENAI_API_KEY`. Keep both files private. The app stores accounts, classrooms and voice enrollments under `SAHAYA_DATA_DIR`, which defaults to `$XDG_DATA_HOME/sahaya` or `~/.local/share/sahaya`. Choose a durable directory if that default is unsuitable.

```dotenv
OPENMAIC_ALLOWED_EMAIL_DOMAIN=example.org
OPENMAIC_SESSION_SIGNING_SECRET=replace-with-openssl-rand-hex-32
SAHAYA_LLM_MODE=gateway
SAHAYA_JOIN_LLM_NETWORK=true
OPENAI_BASE_URL=http://sahaya-llm-gateway:8000/v1
OPENAI_API_KEY=replace-with-gateway-token
OPENAI_MODELS=Qwen/Qwen3.8-27B-FP8
DEFAULT_MODEL=openai:Qwen/Qwen3.8-27B-FP8
SAHAYA_WITH_VIDEO=true
SAHAYA_WITH_ENHANCEMENT=true
PODMAN_MING_GPU_DEVICE=nvidia.com/gpu=MIG-replace-with-ming-allocation
PODMAN_QWEN_GPU_DEVICE=nvidia.com/gpu=MIG-replace-with-qwen-allocation
PODMAN_ENHANCE_GPU_DEVICE=nvidia.com/gpu=MIG-replace-with-enhancement-allocation
```

```bash
node scripts/prepare-deployment-env.mjs
python3 deploy/llm/stack.py validate
```

The generated `.env` applies the profile reconciled against the HPC environment file. Gateway mode selects the existing OpenAI-compatible provider and its single endpoint. Set `SAHAYA_LLM_MODE=legacy` for the existing tiered router. Keep legacy `.env.local` and exported feature flags out of this checkout. For remote compute, omit `SAHAYA_JOIN_LLM_NETWORK` and set the private gateway URL. [Feature profile](../deploy/production.features.env), [site variables](../.env.example).

## 3. Download models

```bash
mkdir -p .models/hf .models/sources
hf download Qwen/Qwen3.8-27B-FP8 --revision c3a462cc3d38cf351f3b26cbd763469eeb74ef81 --cache-dir .models/hf
hf download inclusionAI/Ming-3.0-tts-0.5b --revision ffd36ab5764c39c7e5565dfed66a3aeeced58ab9 --local-dir .models/ming3-tts
hf download Qwen/Qwen3-TTS-12Hz-1.7B-Base --revision fd4b254389122332181a7c3db7f27e918eec64e3 --local-dir .models/qwen3-tts
hf download ResembleAI/resemble-enhance --revision 4e3510ce4a8391159f665903544c5150bee7b2cb --include 'enhancer_stage2/**' --local-dir .models/resemble-enhance
chmod -R a+rX .models/resemble-enhance/enhancer_stage2
git clone https://github.com/inclusionAI/Ming-3.0-tts.git .models/sources/ming3-tts
git -C .models/sources/ming3-tts checkout --detach c88c023ea6ccc08fd1e7a1d289cb6246c21deff1
git clone https://github.com/QwenLM/Qwen3-TTS.git .models/sources/qwen3-tts
git -C .models/sources/qwen3-tts checkout --detach 022e286b98fbec7e1e916cb940cdf532cd9f488e
```

The enhancement checkpoint needs read access from the non-root app UID. Keep the checkpoint directories outside ephemeral container storage. vLLM separately persists its compilation cache in named volumes. [Ming](../services/ming3-tts/README.md), [Qwen TTS](../services/qwen3-tts/README.md), [Resemble worker](../services/resemble-enhance/README.md).

## 4. Build and start model containers with Podman

```bash
python3 deploy/llm/stack.py build
python3 deploy/llm/stack.py preflight
python3 deploy/llm/stack.py start
```

The LLM preflight checks exact CDI/CUDA visibility, per-rank VRAM, driver and NCCL versions, collective and point-to-point communication, and model PP registration. Startup repeats it before loading weights. Each slice has its own memory budget. For alternate Podman runtimes, pass `--oci-runtime` consistently to the launcher and set `SAHAYA_PODMAN_RUNTIME` for the app. If allocated device access requires supplementary groups, use crun with `--keep-groups` and set `PODMAN_KEEP_GROUPS=true` for the app. [vLLM container guidance](https://docs.vllm.ai/en/stable/deployment/docker/).

For independently managed TTS and renderer containers, run these commands on their service host.

```bash
deploy/podman/sahaya-podman --mode tts models-build
deploy/podman/sahaya-podman --mode tts models-start
```

For separate compute hosts, use a private proxy attached to their service networks. Set `MING3_TTS_BASE_URL`, `QWEN3_TTS_BASE_URL` and `RENDER_SERVICE_URL` on the app host. Mount the site's shared voice storage at `/app/data/voice-cloning` on each TTS worker and verify read access to the app's reference files. The requests carry container paths and transcripts, so a shared hostname alone cannot make the files accessible. Resemble runs inside the app container as an isolated child process with pinned weights mounted read-only. Use Ming enrollment and Qwen Enhanced without a Chatterbox service. Sarvam and Bodhan remain optional and require their own credentials.

## 5. Deploy Sahaya with Podman

```bash
deploy/podman/sahaya-podman --mode tts preflight
deploy/podman/sahaya-podman --mode tts build
deploy/podman/sahaya-podman --mode tts start
curl -fsS --retry 12 --retry-connrefused http://127.0.0.1:3000/api/health
deploy/podman/sahaya-podman status
# Run the service checks once their health status is healthy.
podman healthcheck run sahaya-ming3-tts
podman healthcheck run sahaya-qwen3-tts
podman healthcheck run sahaya-render
podman exec sahaya-app /opt/conda/bin/python services/resemble-enhance/worker.py --device cuda --health
```

Use `--mode basic` for an app with independently managed TTS endpoints. If starting model services separately on the same host, stop their old launcher-managed instances before switching management modes. For same-host renderer access under independent management, set `SAHAYA_JOIN_RENDER_NETWORK=true` and leave `SAHAYA_WITH_VIDEO=false` in the app environment. Terminate HTTPS at a reverse proxy and expose only the app port to it. Sahaya self-signup checks the email domain string. Require institution-managed access at the proxy or on the private network to restrict signup to authorized users. If you need an app administrator, set `OPENMAIC_BOOTSTRAP_ADMIN_EMAIL` before creating the first account with that address.

## 6. Quadlet and automatic recovery

Run the LLM stack independently of the app. The following optional user service starts it on boot and rechecks CUDA topology before launching. Install it on the model host after stopping any manually launched instance.

```bash
python3 deploy/llm/stack.py stop
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/sahaya-llm.service <<EOF_UNIT
[Unit]
Description=Sahaya vLLM replicas and gateway

[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=10min
WorkingDirectory=$PWD
ExecStart="$(command -v python3)" "$PWD/deploy/llm/stack.py" start --replace-stopped
ExecStop="$(command -v python3)" "$PWD/deploy/llm/stack.py" stop

[Install]
WantedBy=default.target
EOF_UNIT
systemctl --user daemon-reload
systemctl --user enable --now sahaya-llm.service
```

Build the app and service images in section 5 before installing Quadlet. For a same-host renderer, transition the manual stack to user services as follows. Use a fresh install without the stop/remove commands if there are no existing app containers. Keep their data directories.

```bash
deploy/podman/sahaya-podman --mode tts stop
podman rm sahaya-app sahaya-ming3-tts sahaya-qwen3-tts
mkdir -p ~/.config/systemd/user
umask 077
printf '%s\n' 'SAHAYA_WITH_VIDEO=true' > .env.renderer
cat > ~/.config/systemd/user/sahaya-render.service <<EOF_UNIT
[Unit]
Description=Sahaya MP4 renderer

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart="$PWD/deploy/podman/sahaya-podman" --env-file "$PWD/.env.renderer" --mode basic models-start
ExecStop=$(command -v podman) stop --ignore sahaya-render

[Install]
WantedBy=default.target
EOF_UNIT
systemctl --user daemon-reload
systemctl --user enable --now sahaya-render.service
mkdir -p ~/.config/systemd/user/sahaya-app.service.d
printf '%s\n' '[Unit]' \
  'Requires=sahaya-llm.service sahaya-render.service' \
  'After=sahaya-llm.service sahaya-render.service' \
  > ~/.config/systemd/user/sahaya-app.service.d/models.conf
```

Add any renderer-specific OCI runtime or memory override to `.env.renderer` before starting the unit. In `.env.site`, set `SAHAYA_WITH_VIDEO=false` and `SAHAYA_JOIN_RENDER_NETWORK=true`, then run the commands below. For remotely managed services, use their private URLs and omit their dependencies from `models.conf`. On a model host using a custom OCI runtime, mirror its launcher options in `sahaya-llm.service`.

```bash
node scripts/prepare-deployment-env.mjs
deploy/podman/sahaya-podman --mode tts quadlet-install
systemctl --user status sahaya-app.service
loginctl show-user "$(id -un)" -p Linger
```

Arrange user lingering with the host administrator for boot recovery. Quadlet restarts the app and TTS workers on failure, and Podman restarts individual model and renderer containers.

## 7. Docker Compose alternative

Use Docker Engine with CDI enabled and a working Compose/Buildx installation. For the same-host layout, set `MING3_GPU_DEVICE`, `QWEN3_TTS_GPU_DEVICE` and `ENHANCE_GPU_DEVICE` to allocated device IDs in `.env.site`, then regenerate `.env`.

```bash
python3 deploy/llm/stack.py build --engine docker
python3 deploy/llm/stack.py start --engine docker
docker compose -f docker-compose.yml -f docker-compose.llm.yml -f docker-compose.enhance.yml \
  --profile gpu-ming --profile gpu-qwen --profile video-export up --build --wait
```

Omit the LLM network override for a remote gateway. Omit the enhancement override when using a standard app image. [Docker image guidance](https://docs.vllm.ai/en/stable/deployment/docker/).

## 8. Health checks, updates and troubleshooting

| Service | Default port | Check |
| --- | ---: | --- |
| Sahaya | 3000 | `GET /api/health` |
| HAProxy LLM gateway | 8000 | `GET /health`, authenticated `GET /v1/models` |
| vLLM replicas | 8001, 8002, … | Private `GET /health` |
| Ming / Qwen TTS | 8773 / 8771 | Private `GET /health` with model loaded |
| MP4 renderer | 9000 | Private `GET /health` with acceptance enabled |
| Resemble Enhance | Local subprocess | Worker `--health` |

```bash
curl -fsS --max-time 5 http://127.0.0.1:8000/health
python3 deploy/llm/acceptance.py --token-file deploy/llm/gateway-token --concurrency 2
python3 deploy/llm/stack.py status
podman exec sahaya-vllm-1 nvidia-smi
```

Share the preflight, acceptance and `stack.py status` output when reporting failures. They report checks, exit states and prescribed actions without printing bearer tokens, request bodies or raw model logs. Keep raw container and journal logs local or redact them before sharing. A 503 while the model is warming up means no replica has passed its health check. Persistent 503s need replica diagnostics. If renderer startup fails at iptables, verify namespace firewall support and keep egress lockdown enabled.

Record per-slice VRAM during warm-up and concurrent inference, TTFT and tokens per second. Generate a staging course outline and classroom. Verify the editor, Ming narration, Qwen Enhanced and MP4 export. If you added a second replica, check that a backend failure interrupts its current stream and a new request uses a healthy replica. Full production verification follows these checks.

For an update, stop the app, Ming and any local PostgreSQL service before backing up their data. Keep the prior image and site configuration. The independent LLM can stay running while you back up the app.

```bash
mkdir -m 700 -p "$HOME/sahaya-backups"
deploy/podman/sahaya-podman backup "$HOME/sahaya-backups/sahaya-$(date +%Y%m%d).tgz"
```

Fetch and check out the approved release, regenerate `.env`, then repeat the build and startup commands for the services that changed. Start the prior image with its matching configuration to roll back. Restore data from the backup only if the new release changed its format. [Backups and recovery](UNIVERSITY_DEPLOYMENT.md).
