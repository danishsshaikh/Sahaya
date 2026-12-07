# Deploy Sahaya

Use the single-host Podman deployment below. Run the commands in Bash as the dedicated deployment user.

## 1. Prerequisites

- Linux x86-64 with rootless Podman 5.2+, cgroup v2, subordinate UID/GID mappings, and NVIDIA Container Toolkit with CDI. For Docker, see section 7.
- Hopper-class or newer GPUs with FP8 support and a driver compatible with the serving image. Multi-rank MIG requires CUDA driver API 13.0+, distinct CUDA-visible instances, NCCL 2.31+, and `NCCL_MNNVL_ENABLE=0`. The supplied image and launcher provide the NCCL settings.
- Four allocated GPU or MIG UUIDs for one vLLM replica (PP4, TP1, 16,384-token context, two concurrent sequences, 90% GPU memory utilization). Allocate three further devices for Ming, Qwen TTS, and Resemble Enhance.
- Git, curl, OpenSSL, Node.js 22.19+, Python 3.10+, and the Hugging Face `hf` CLI. Allow access to source, image, package, and model registries, including Debian Snapshot.
- Durable storage for application data, model files, and container storage. The MP4 renderer needs 8 GiB of effective RAM and iptables support inside its container network namespace.

## 2. Clone and configure

Initialize the checkout and credentials once.

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git
cd Sahaya
umask 077
cp deploy/llm/replicas.example.json deploy/llm/replicas.json
openssl rand -hex 32 > deploy/llm/gateway-token
nvidia-ctk cdi list
nvidia-smi -L
cat > .env.site <<EOF
OPENMAIC_ALLOWED_EMAIL_DOMAIN=example.org
OPENMAIC_SESSION_SIGNING_SECRET=$(openssl rand -hex 32)
SAHAYA_LLM_MODE=gateway
SAHAYA_JOIN_LLM_NETWORK=true
OPENAI_BASE_URL=http://sahaya-llm-gateway:8000/v1
OPENAI_API_KEY=$(cat deploy/llm/gateway-token)
OPENAI_MODELS=Qwen/Qwen3.8-27B-FP8
DEFAULT_MODEL=openai:Qwen/Qwen3.8-27B-FP8
SAHAYA_WITH_VIDEO=true
SAHAYA_WITH_ENHANCEMENT=true
PODMAN_MING_GPU_DEVICE=nvidia.com/gpu=MIG-replace-with-ming-allocation
PODMAN_QWEN_GPU_DEVICE=nvidia.com/gpu=MIG-replace-with-qwen-allocation
PODMAN_ENHANCE_GPU_DEVICE=nvidia.com/gpu=MIG-replace-with-enhancement-allocation
EOF
```

In `deploy/llm/replicas.json`, set `replicas[0].devices` to the four LLM UUIDs and add the other three UUIDs in a top-level `reserved_devices` array. Use bare `GPU-…` or `MIG-…` UUIDs.

In `.env.site`, set your email domain and the CDI names for the three reserved devices. Set `SAHAYA_DATA_DIR` to a private, durable directory if `${XDG_DATA_HOME:-$HOME/.local/share}/sahaya` is unsuitable. Set `OPENMAIC_BOOTSTRAP_ADMIN_EMAIL` before signup if you need an administrator account. Keep `.env.site`, `.env`, and `gateway-token` at mode 0600. Optional provider credentials are listed in the [environment reference](../.env.example).

```bash
node scripts/prepare-deployment-env.mjs
python3 deploy/llm/stack.py validate
```

Keep the app and gateway bound to loopback. Terminate HTTPS at a trusted reverse proxy and expose only the app through it. Restrict access through the proxy or a private network. The email-domain check at signup verifies the address string only.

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

## 4. Start the model gateway with Podman

```bash
python3 deploy/llm/stack.py build
python3 deploy/llm/stack.py preflight
python3 deploy/llm/stack.py start
```

## 5. Deploy Sahaya with Podman

```bash
deploy/podman/sahaya-podman --mode tts preflight
deploy/podman/sahaya-podman --mode tts build
deploy/podman/sahaya-podman --mode tts start
deploy/podman/sahaya-podman status
```

Once the services are healthy, verify the local workers.

```bash
podman healthcheck run sahaya-ming3-tts
podman healthcheck run sahaya-qwen3-tts
podman healthcheck run sahaya-render
podman exec sahaya-app /opt/conda/bin/python services/resemble-enhance/worker.py --device cuda --health
```

## 6. Verify the deployment

```bash
curl -fsS --max-time 5 http://127.0.0.1:3000/api/health
curl -fsS --max-time 5 http://127.0.0.1:8000/health
python3 deploy/llm/acceptance.py --token-file deploy/llm/gateway-token --concurrency 2
```

With an authorized staging account, generate a course and classroom, open the editor, verify Ming and Qwen Enhanced narration, and play an exported MP4. If the gateway still returns 503 after warm-up, run `python3 deploy/llm/stack.py status` (add `--engine docker` with Docker). Share sanitized preflight, acceptance, and status output. Redact raw logs before sharing.

| Service | Default port | Access |
| --- | ---: | --- |
| Sahaya | 3000 | Loopback, behind HTTPS proxy |
| Model gateway | 8000 | Loopback health check, bearer token for inference |
| vLLM replica | 8001 | Container network only |
| Ming / Qwen TTS | 8773 / 8771 | Container network only |
| MP4 renderer | 9000 | Container network only |
| Resemble Enhance | — | Local worker, no TCP port |

## 7. Docker Compose alternative

Use Docker Engine with CDI enabled, NVIDIA Container Toolkit configured for Docker GPU reservations, and Compose with Buildx. Complete sections 2–3, then add `MING3_GPU_DEVICE`, `QWEN3_TTS_GPU_DEVICE`, and `ENHANCE_GPU_DEVICE` to `.env.site` using the corresponding bare UUIDs.

```bash
node scripts/prepare-deployment-env.mjs
python3 deploy/llm/stack.py build --engine docker
python3 deploy/llm/stack.py preflight --engine docker
python3 deploy/llm/stack.py start --engine docker
docker compose -f docker-compose.yml -f docker-compose.llm.yml -f docker-compose.enhance.yml \
  --profile gpu-ming --profile gpu-qwen --profile video-export up --build --wait
```

Apply section 6 after startup. Back up the Compose `openmaic-data` volume for recovery.

## Optional operations

See the administrator guide for [automatic startup with Quadlet](UNIVERSITY_DEPLOYMENT.md#optional-automatic-startup-with-quadlet), [backup and restore](UNIVERSITY_DEPLOYMENT.md#backup-and-restore), and [advanced deployments](UNIVERSITY_DEPLOYMENT.md#advanced-deployments).
