# Deploy Sahaya

Run these commands as a dedicated deployment user on one Linux x86-64 host.

## 1. Prerequisites

- Rootless Podman 5.2+, cgroup v2, subordinate UID/GID mappings, and NVIDIA Container Toolkit with CDI. For Docker, see section 7.
- Seven allocated GPU or MIG devices. Four serve the LLM. Ming, Qwen TTS, and Resemble Enhance each use a separate device. Use FP8-capable Hopper-class or newer hardware. Multi-rank MIG requires CUDA driver API 13.0+, distinct CUDA-visible instances, and NCCL 2.31+ with MNNVL disabled. The supplied image and launcher provide the NCCL settings.
- Git, curl, Node.js 22.19+, Python 3.10+, and the Hugging Face `hf` CLI. Allow access to source, image, package, and model registries, including Debian Snapshot.
- Durable storage for application data, checkpoints, and container images. The MP4 renderer requires 8 GiB of effective RAM and iptables support in its container network namespace.

## 2. Clone and configure

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git
cd Sahaya
deploy/sahaya setup
```

Select the seven devices assigned to you from the numbered list, then enter the allowed signup email domain. Setup generates private credentials and validates the configuration. Run setup again to check existing assignments. Use `setup --reconfigure` to change devices or the domain, or `setup --rotate-credentials` to replace the credentials and invalidate existing sessions. Stop services before changing a live configuration.

Keep the checkout private. Application data defaults to `$XDG_DATA_HOME/sahaya` or `~/.local/share/sahaya`. Expose only Sahaya behind a trusted HTTPS reverse proxy. Restrict access through the proxy or a private network. Signup checks the email domain string without verifying mailbox ownership.

## 3. Download models

```bash
deploy/sahaya download
```

The command downloads the pinned Qwen LLM, Ming and Qwen TTS models, and Resemble Enhance checkpoint. It can be rerun to resume setup.

## 4. Build images

```bash
deploy/sahaya build
```

## 5. Deploy Sahaya with Podman

```bash
deploy/sahaya start
deploy/sahaya status
```

Startup checks GPU compatibility before loading the LLM. If startup fails partway, fix the reported issue and run `deploy/sahaya stop` before retrying.

## 6. Verify and operate

Once the services are ready, run:

```bash
deploy/sahaya verify
```

With an authorized account, generate a staging classroom, verify Ming and Qwen Enhanced narration, and play an exported MP4. If verification fails, share the sanitized GPU preflight and inference output. Redact raw container logs before sharing.

| Service | Default port | Access |
| --- | ---: | --- |
| Sahaya | 3000 | Loopback, behind the HTTPS proxy |
| Model gateway | 8000 | Loopback, bearer token for inference |
| vLLM replica | 8001 | Private container network |
| Ming / Qwen TTS | 8773 / 8771 | Private container network |
| MP4 renderer | 9000 | Private container network |
| Resemble Enhance | — | Local worker |

Stop services when needed. Persistent data stays on disk.

```bash
deploy/sahaya stop
```

## 7. Docker Compose alternative

Use Docker Engine with CDI enabled, NVIDIA Container Toolkit configured for Docker GPU reservations, and Docker Compose 2.24+ with Buildx. Complete sections 2–3, then run:

```bash
deploy/sahaya build --engine docker
deploy/sahaya start --engine docker
deploy/sahaya status --engine docker
deploy/sahaya verify --engine docker
```

Use `deploy/sahaya stop --engine docker` to stop services. Back up the Compose `openmaic-data` volume for recovery.

## Optional operations

See the administrator guide for [manual configuration and split-host deployment](UNIVERSITY_DEPLOYMENT.md#advanced-deployments), [automatic startup with Quadlet](UNIVERSITY_DEPLOYMENT.md#optional-automatic-startup-with-quadlet), and [backup and restore](UNIVERSITY_DEPLOYMENT.md#backup-and-restore).
