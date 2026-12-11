# Deploy Sahaya

## 1. Prepare the server

- Use a Linux x86-64 server with Git, curl, tar, SHA-256 tools, and network access to GitHub, the package registries, and Hugging Face.
- Use rootless Podman 4.4+ with cgroup v2 and subordinate UID/GID mappings. Use a dedicated deployment account with persistent storage for app data, model files, and container images.
- For local GPU services, ask your administrator for an NVIDIA allocation, a compatible driver and Container Toolkit, and access to CDI devices. Select only your assigned devices.
- For production Qwen3.8-27B FP8, use Hopper-class or newer GPUs. Multi-rank MIG deployments need distinct CUDA-visible slices, CUDA driver API 13.0+, and the topology checks in the [administrator guide](UNIVERSITY_DEPLOYMENT.md#gpu-topology-and-runtime-options).
- Gemma 4 QAT + MTP uses one Ampere-class or newer GPU or MIG slice per instance. Confirm that the target, assistant and requested context fit during startup. See [Gemma memory and metrics](UNIVERSITY_DEPLOYMENT.md#gemma-memory-and-metrics).
- For MP4 export, allow iptables rules within the renderer's container namespace and delegate the memory controller. The default renderer has an 8 GiB container limit.

The installer can provision Python, Node.js, the Hugging Face client, and supported networking tooling privately. The administrator must configure host drivers, GPU partitions, cgroup delegation, and the container engine.

## 2. Install

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git
cd Sahaya
deploy/sahaya install
```

Choose local Qwen FP8, local Gemma 4 12B QAT + MTP, or an existing AI server. Enter the local instance count and, for Qwen, the pipeline size. Gemma suggests six instances where enough devices are available. The installer assigns LLM GPUs automatically from eligible CDI devices. On a shared host, have your administrator restrict GPU access or provide an explicit UUID list via `NVIDIA_VISIBLE_DEVICES`. Choose the speech-service modes, counts and devices, then review the allocation, confirm any sharing and enter the signup email domain.

Run the same command again to resume an interrupted installation. Every deployment command prints its private diagnostic log path. Logs normally live in `.models/logs`, with per-checkout user-state and temporary-directory fallbacks if needed.

```bash
deploy/sahaya install --verbose
deploy/sahaya logs
```

`logs` prints the latest deployment log for this checkout. Review it before sharing with support.

## 3. Access and operate

Open the address printed at the end of installation. The application binds to loopback by default. Have your administrator configure a trusted HTTPS reverse proxy and institutional access controls before exposing it. The signup domain checks the address suffix. Arrange mailbox verification separately if required.

```bash
deploy/sahaya status
deploy/sahaya verify
deploy/sahaya restart
deploy/sahaya stop
```

Stopping preserves application data and downloaded models. Use `deploy/sahaya install --reconfigure` during a maintenance window to change models or placement modes. If an existing configuration is invalid or references unavailable devices, follow the recovery prompt. Keep generated credentials, deployment logs, and backups in `.models/config-backups` private.

For deployment acceptance, generate and edit a classroom. If enabled, enroll and switch teaching voices, generate narration, and play an exported MP4. Restart and confirm that the classroom and voice selections persist.

### Change Gemma and speech instance counts

Edit only `instance_counts` in `deploy/llm/replicas.json`. For example, move a GPU from the seventh Gemma instance to a second GPU-backed Ming worker by changing `gemma` from 7 to 6 and `ming` from 1 to 2.

```json
"instance_counts": {"gemma": 6, "ming": 2, "qwen": 1, "enhance": 1}
```

```bash
deploy/sahaya apply
```

The command validates resources before stopping services. Schedule live changes during a maintenance window because the gateway or app may restart. Existing workers keep their devices where possible. A failed update attempts rollback. Rerun `apply` after an interruption to recover. For a stopped deployment, the command saves the allocations for the next startup.

## Install one step at a time

```bash
deploy/sahaya setup
deploy/sahaya download
deploy/sahaya build
deploy/sahaya start
deploy/sahaya verify
```

## Docker alternative

Use Docker Engine with NVIDIA Container Toolkit and device access configured, Compose 2.24+, and Buildx. Multiple local Ming or Qwen TTS instances and multiple GPU enhancement workers require Compose 2.24.4+.

```bash
deploy/sahaya install --engine docker
```

Subsequent commands use the saved engine. See the [administrator guide](UNIVERSITY_DEPLOYMENT.md#advanced-deployments) for external model endpoints and additional deployment options, and [backup and restore](UNIVERSITY_DEPLOYMENT.md#backup-and-restore) for persistent data.

| Service | Port | Access |
| --- | ---: | --- |
| Sahaya | 3000 | Loopback, behind the trusted HTTPS proxy |
| Local model gateway | 8000 | Loopback, authenticated |
| vLLM instances | 8001+ | Private container networks |
| Ming / Qwen TTS | 8773 / 8771 | Private container network |
| MP4 renderer | 9000 | Private container network |
| Resemble Enhance | — | Local worker |
