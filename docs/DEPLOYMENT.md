# Deploy Sahaya

## 1. Prerequisites

- Linux with rootless Podman 5.2+, cgroup v2, a systemd user manager for Quadlet, and NVIDIA Container Toolkit/CDI on GPU hosts.
- Node.js 22.19+ for environment preparation, Python 3.10+ for the LLM launcher, and the Hugging Face CLI for staging weights.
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

Create `.env.site` with these site-specific values. Use the contents of `gateway-token` for `OPENAI_API_KEY`; keep both files private.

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
git clone https://github.com/inclusionAI/Ming-3.0-tts.git .models/sources/ming3-tts
git -C .models/sources/ming3-tts checkout --detach c88c023ea6ccc08fd1e7a1d289cb6246c21deff1
git clone https://github.com/QwenLM/Qwen3-TTS.git .models/sources/qwen3-tts
git -C .models/sources/qwen3-tts checkout --detach 022e286b98fbec7e1e916cb940cdf532cd9f488e
```

Keep these directories outside ephemeral container storage. vLLM separately persists its compilation cache in named volumes. [Ming](../services/ming3-tts/README.md), [Qwen TTS](../services/qwen3-tts/README.md), [Resemble worker](../services/resemble-enhance/README.md).

## 4. Build and start model containers with Podman

```bash
python3 deploy/llm/stack.py build
python3 deploy/llm/stack.py preflight
python3 deploy/llm/stack.py start
```

The LLM preflight checks exact CDI/CUDA UUID visibility, free VRAM per rank, driver and NCCL versions, a small collective and point-to-point transfer, and model PP registration. Startup repeats the probe before loading weights. Four slices have separate memory budgets. If the probe or model startup fails, correct the allocation or adjust the explicit context, concurrency or parallelism settings. [vLLM container guidance](https://docs.vllm.ai/en/stable/deployment/docker/).

For independently managed TTS and renderer containers, run these commands on their service host.

```bash
deploy/podman/sahaya-podman --mode tts models-build
deploy/podman/sahaya-podman --mode tts models-start
```

For separate compute hosts, expose them only through a private interface or proxy attached to their service networks. Set `MING3_TTS_BASE_URL`, `QWEN3_TTS_BASE_URL` and `RENDER_SERVICE_URL` on the app host. TTS workers need the recorded reference path and transcript at the same absolute path in their container. Resemble runs inside the app container as an isolated child process with pinned weights mounted read-only. Use Ming enrollment and Qwen Enhanced without a Chatterbox service. Sarvam and Bodhan remain optional and require their own credentials.

## 5. Deploy Sahaya with Podman

```bash
deploy/podman/sahaya-podman --mode tts preflight
deploy/podman/sahaya-podman --mode tts build
deploy/podman/sahaya-podman --mode tts start
curl -fsS http://127.0.0.1:3000/api/health
podman exec sahaya-app /opt/conda/bin/python services/resemble-enhance/worker.py --device cuda --health
```

Use `--mode basic` for an app with independently managed TTS endpoints. If starting model services separately on the same host, stop their old launcher-managed instances before switching management modes. For same-host renderer access under independent management, set `SAHAYA_JOIN_RENDER_NETWORK=true` and leave `SAHAYA_WITH_VIDEO=false` in the app environment. Terminate HTTPS at a reverse proxy and expose only the app port to that proxy.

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
ExecStart=/usr/bin/python3 "$PWD/deploy/llm/stack.py" start --replace-stopped
ExecStop=/usr/bin/python3 "$PWD/deploy/llm/stack.py" stop

[Install]
WantedBy=default.target
EOF_UNIT
systemctl --user daemon-reload
systemctl --user enable --now sahaya-llm.service
```

For same-host startup ordering, install this drop-in on the app host. For a remote gateway, leave the app independent.

```bash
mkdir -p ~/.config/systemd/user/sahaya-app.service.d
printf '[Unit]\nRequires=sahaya-llm.service\nAfter=sahaya-llm.service\n' > ~/.config/systemd/user/sahaya-app.service.d/llm.conf
```

Start the renderer independently before switching the app to Quadlet. Regenerate the app environment with `SAHAYA_WITH_VIDEO=false` and `SAHAYA_JOIN_RENDER_NETWORK=true` for a same-host renderer, or supply a remote `RENDER_SERVICE_URL`. Stop and remove only the old app and TTS containers that conflict with the installer. Keep their data volumes.

```bash
deploy/podman/sahaya-podman --mode tts quadlet-install
systemctl --user status sahaya-app.service
loginctl show-user "$(id -un)" -p Linger
```

Arrange user lingering with the host administrator for boot recovery. Quadlet restarts the app and selected TTS workers on failure; Podman restarts individual vLLM containers and HAProxy. For independent renderer boot recovery use the existing [renderer service instructions](../render-service/README.md) in the site’s service manager.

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
curl -fsS http://127.0.0.1:8000/health
python3 deploy/llm/acceptance.py --token-file deploy/llm/gateway-token --concurrency 2
podman exec sahaya-vllm-1 nvidia-smi
podman logs --tail 100 sahaya-vllm-1
journalctl --user -u sahaya-app.service -n 100 --no-pager
```

Record rank VRAM free/total from preflight, observed memory during warm-up and concurrent inference, TTFT and tokens per second. Through staging Sahaya, generate a course outline and classroom and verify the editor, Ming narration, Qwen Enhanced, and MP4 export. With a second replica, stop one backend during a staged stream. That stream ends on failure and a new request routes to a healthy replica. All backends down should yield HTTP 503. Preserve the effective-profile verification pending these checks.

Before an update, stop the old application, back up its dedicated data directory and any database, retain the prior app image and site configuration, and rebuild from the approved commit. Use `deploy/podman/sahaya-podman backup /private/sahaya.tgz` for stopped Podman storage. For rollback, restore the prior image/configuration and restore data only when the release changed its format. [Backups and recovery](UNIVERSITY_DEPLOYMENT.md).

If CUDA lists fewer ranks than assigned, confirm the MIG topology and CDI inventory. If the gateway returns 503, inspect replica health and startup logs for memory or compatibility errors. An unavailable renderer leaves ZIP export available. Enhanced voice requires the worker health check and a ready Qwen service.
