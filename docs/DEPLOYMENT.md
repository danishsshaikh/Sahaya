# Deploy Sahaya

Use a dedicated account and checkout on a Linux x86-64 host.

## 1. Host requirements

- Rootless Podman 4.4+ with cgroup v2 and subordinate UID/GID mappings. Quadlet requires Podman 5.2+ and a systemd user manager. For Docker, see section 7.
- Git, a supported Python 3.10+ interpreter, and registry access. Setup checks host tools and can install a compatible Node.js runtime and Hugging Face client into the checkout. An existing `uv` can bootstrap a private Python. Container builds install their own package managers.
- For local GPU services, arrange explicit NVIDIA device allocations and an administrator-managed CDI configuration. Production Qwen3.8-27B FP8 requires Hopper-class or newer hardware. Multi-rank MIG additionally requires CUDA driver API 13.0+, distinct CUDA-visible instances, and NCCL 2.31+ with MNNVL disabled. The supplied image and launcher provide the NCCL settings.
- Persistent application, model and container storage. The default renderer needs iptables inside its container network namespace and 8 GiB effective memory. See the [administrator guide](UNIVERSITY_DEPLOYMENT.md#gpu-topology-and-runtime-options) for its smaller profile.

## 2. Clone and configure

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git
cd Sahaya
deploy/sahaya inspect
deploy/sahaya install
```

Choose only devices allocated to you. The installer lists host GPU and MIG inventory, known CDI names, and memory when available. It asks for the model topology, local or remote voice services, and signup email domain before generating private configuration and credentials. It asks before downloading models, building images, or starting GPU workloads. Rerun it after an interruption to resume.

PP4, TP1, 16,384 tokens, two concurrent sequences and 90% vLLM memory utilization are starting values. Choose parallelism and replica count for your allocation. Shared GPU estimates are a capacity screen. Startup checks visibility and communication, and acceptance testing must establish actual memory fit under load. The production model and FP8 precision stay fixed.

Stop this deployment before `deploy/sahaya setup --reconfigure` or `deploy/sahaya setup --rotate-credentials`. For staging, use a separate checkout and a unique `--instance`. When local production FP8 is incompatible, configure an approved independent OpenAI-compatible endpoint. The included Ming and Qwen TTS images use BF16 on GPU. Remote TTS endpoints require private connectivity and shared voice storage. Resemble Enhance also supports CPU.

## 3. Download models

To run individual stages, use:

```bash
deploy/sahaya setup
deploy/sahaya download
```

The downloader provisions only selected local artifacts, verifies the pinned checkpoint and source revisions, and reuses completed downloads.

## 4. Build images

```bash
deploy/sahaya build
```

## 5. Deploy Sahaya with Podman

```bash
deploy/sahaya start
deploy/sahaya status
```

Expose only the app behind a trusted HTTPS proxy. Restrict access at the proxy or private network. Signup checks the email domain string without verifying mailbox ownership.

## 6. Verify and operate

```bash
deploy/sahaya verify
deploy/sahaya stop
```

Run verification after warm-up. Before stopping staging, generate and edit a classroom, exercise available narration and voice features, and play an exported MP4. Record peak resource use, inference latency, and throughput. Verify persistence across recreation. Share only sanitized diagnostics.

| Service | Default port | Access |
| --- | ---: | --- |
| Sahaya | 3000 | Loopback, behind HTTPS proxy |
| Model gateway | 8000 | Loopback, bearer token for inference |
| vLLM replica | 8001 | Private container network |
| Ming / Qwen TTS | 8773 / 8771 | Private container network |
| MP4 renderer | 9000 | Private container network |
| Resemble Enhance | — | Local worker |

## 7. Docker Compose alternative

Use Docker Engine with CDI enabled, NVIDIA Container Toolkit configured for Docker GPU reservations, and Compose 2.24+ with Buildx.

```bash
deploy/sahaya install --engine docker
```

Subsequent commands use the saved engine. Back up the Compose application data volume. See [advanced configuration](UNIVERSITY_DEPLOYMENT.md#advanced-deployments), [optional startup](UNIVERSITY_DEPLOYMENT.md#optional-automatic-startup-with-quadlet), and [backup and restore](UNIVERSITY_DEPLOYMENT.md#backup-and-restore).
