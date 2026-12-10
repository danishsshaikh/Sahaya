# Deploy Sahaya

## 1. Prepare the server

- Use a Linux x86-64 server with Git, curl, tar, SHA-256 tools, and network access to GitHub, the package registries, and Hugging Face.
- Use rootless Podman 4.4+ with cgroup v2 and subordinate UID/GID mappings. Use a dedicated deployment account with persistent storage for app data, model files, and container images.
- For local GPU services, ask your administrator for an NVIDIA allocation, a compatible driver and Container Toolkit, and access to CDI devices. Select only your assigned devices.
- For production Qwen3.8-27B FP8, use Hopper-class or newer GPUs. Multi-rank MIG deployments need distinct CUDA-visible slices, CUDA driver API 13.0+, and the topology checks in the [administrator guide](UNIVERSITY_DEPLOYMENT.md#gpu-topology-and-runtime-options).
- For MP4 export, allow iptables rules within the renderer's container namespace and delegate the memory controller. The default renderer has an 8 GiB container limit.

The installer can provision Python, Node.js, the Hugging Face client, and supported networking tooling privately. The administrator must configure host drivers, GPU partitions, cgroup delegation, and the container engine.

## 2. Install

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git
cd Sahaya
deploy/sahaya install
```

Choose the AI model. For local Qwen, enter the instance count and pipeline size. The installer assigns GPUs automatically from the deployment account's eligible CDI devices and respects saved GPU restrictions and `NVIDIA_VISIBLE_DEVICES`. On a shared host, have your administrator restrict GPU access or provide an explicit GPU UUID list through `NVIDIA_VISIBLE_DEVICES`. For Gemma, choose a device and select an existing GGUF checkpoint or the offered download. Choose the speech-service modes, counts and devices, then enter the signup email domain. Review the allocation summary and explicitly confirm any shared GPUs.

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

Stopping preserves application data and downloaded models. To change allocations or instance counts, stop first and run `deploy/sahaya install --reconfigure`. Existing credentials and verified model files are reused. If an existing model configuration is invalid or references unavailable devices, follow the recovery prompt. Keep generated credentials, deployment logs, and any backups in `.models/config-backups` private.

For deployment acceptance, generate and edit a classroom. If enabled, enroll and switch teaching voices, generate narration, and play an exported MP4. Restart and confirm that the classroom and voice selections persist.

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
| Qwen model gateway | 8000 | Loopback, authenticated |
| vLLM / Gemma | 8001+ / 8080 | Private container networks |
| Ming / Qwen TTS | 8773 / 8771 | Private container network |
| MP4 renderer | 9000 | Private container network |
| Resemble Enhance | — | Local worker |
