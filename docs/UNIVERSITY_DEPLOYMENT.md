# University administrator guide

For the default installation, use the [deployment guide](DEPLOYMENT.md).

This guide separates host administration from work a normal Sahaya deployment account can perform.
It assumes a shared Linux/NVIDIA server and prefers rootless Podman.

## A. University IT responsibilities

1. Allocate a dedicated unprivileged account and storage quota.
2. Install/maintain the NVIDIA driver, Podman, `crun`, and NVIDIA Container Toolkit.
3. Ensure cgroup v2, subordinate UID/GID ranges, and rootless networking are configured.
4. Verify `nvidia-cdi-refresh.path` and the generated CDI specification.
5. Allocate explicit GPU/CDI devices. Do not grant all GPUs by default.
6. Decide whether supplementary GPU groups or SELinux changes are permitted. Sahaya scripts never
   alter them.
7. Allow only the chosen application/reverse-proxy port. Inference ports remain container-private.
8. Provide HTTPS through the institution's reverse proxy, certificate, firewall, and DNS standards.
9. Decide whether the rootless user may linger for startup before login.
10. Provide backup storage, retention policy, monitoring, and incident-response procedures.

Useful administrator checks:

```bash
nvidia-smi -L
nvidia-ctk cdi list
systemctl status nvidia-cdi-refresh.path
podman info --format '{{.Host.CgroupsVersion}} {{.Host.OCIRuntime.Name}}'
loginctl show-user "$(id -un)" -p Linger
```

Do not restart drivers, regenerate MIG layouts, chmod device nodes, or change SELinux policy while
other users have GPU workloads without following the institution's maintenance process.

## B. Sahaya deployment operator responsibilities

1. Clone the repository and protect `.env` with mode `0600`.
2. Select only allocated CDI device names.
3. Pin upstream model source revisions and record checkpoint versions/licenses.
4. Run the read-only preflight before building or starting.
5. Start only the required mode and verify each model health endpoint.
6. Run one authorized functional test; do not use another person's reference recording.
7. Monitor disk/GPU use and report capacity problems rather than moving other workloads.
8. Stop Sahaya safely before a consistent filesystem backup or update.

## Recommended storage layout

Set `SAHAYA_DATA_DIR` to a dedicated account-owned filesystem, for example:

```text
/srv/sahaya/                 # or ~/.local/share/sahaya for rootless use
├── app/                     # accounts, classrooms, voice profiles/audio, job artifacts
├── postgres/                # optional database cluster
└── cache/huggingface/       # model cache

repository/.models/
├── hf/                      # vLLM checkpoint cache
├── ming3-tts/               # Ming checkpoint
├── qwen3-tts/               # Qwen checkpoint
├── resemble-enhance/       # Resemble Enhance checkpoint
└── sources/                 # pinned upstream source checkouts
```

Model paths can live on a separate read-only shared model filesystem. Do not put API keys in model
directories, images, build arguments, or browser-visible variables.

## Data locations and privacy boundaries

- **Browser IndexedDB:** browser-local courses, playback state, and other client persistence where
  implemented. It is not automatically synchronized and is lost if that browser data is cleared.
- **University disk:** accounts, Teaching Voice recordings/profiles, server classroom media,
  generated narration artifacts, optional PostgreSQL, model files/caches, and engine logs.
- **GPU memory:** loaded weights and temporary inference allocations. GPU memory is not permanent
  user-data storage and clears when processes exit/reset.
- **External LLM providers:** receive prompts and content sent to their configured endpoints.
- **Sarvam:** receives requested synthesis text and the authorized reference/remote clone information
  used by the existing cloned-voice path.
- **Bodhan:** receives synthesis text, language, voice, and style for Indic-Speak.

University administrators with host privileges may access server files and container logs. External
provider requests leave the university boundary. This repository does not promise encryption at
rest, regulatory compliance, external-provider retention, or automatic cross-device synchronization.
Review institutional policy and each provider's current contract separately.

## Backup and restore

For a filesystem-consistent backup, stop the app and its local services first. If you use Quadlet, stop the `sahaya-app.service`, `sahaya-ming.service`, and `sahaya-qwen.service` user units instead of running the launcher stop command below. Keep the backup on access-controlled storage.

```bash
deploy/podman/sahaya-podman stop
mkdir -m 700 -p "$HOME/sahaya-backups"
deploy/podman/sahaya-podman backup "$HOME/sahaya-backups/sahaya-$(date +%F).tgz"
```

Also export important browser-only classrooms from the browser. Include `.env` only in a separately
encrypted administrator secret backup. Model checkpoints may be re-downloaded if licensing permits,
but preserving their hashes and pinned revisions improves reproducibility.

Restore only into an empty, access-controlled `SAHAYA_DATA_DIR`: verify the archive, extract it as
the deployment user with `podman unshare tar`, restore database files while PostgreSQL is stopped,
run preflight, then start
and verify health. Never extract an untrusted archive as root. The repository intentionally does not
offer an overwrite-style automated restore.

Container removal and data deletion are distinct. `podman rm` or `docker compose down` does not
delete bind-mounted data. Conversely, deleting `SAHAYA_DATA_DIR`, a named volume, browser site data,
or a remote provider clone is a separate destructive action with different recovery behavior.

## Updates and monitoring

Before updating, back up server data and keep the previous images, site configuration, and commit.
Fetch and check out the approved release, regenerate `.env`, then follow the build and startup steps
for the services that changed. To roll back, restart the previous images with their matching site
configuration. Restore data if its format changed.

Monitor `podman stats`, `nvidia-smi`, container health, and disk usage. Share only sanitized
diagnostics or redacted logs. If renderer startup fails at iptables, verify the container's
namespace firewall support and keep egress lockdown enabled.

## Advanced deployments

### Isolated staging

Use a fresh checkout, separate persistent storage, and a unique instance name. The guided setup
offers distinct loopback ports for a named instance. Review the host's allocated GPUs and free
memory before approving startup.

```bash
deploy/sahaya inspect
deploy/sahaya setup --instance sahaya-stage
```

Set `--oci-runtime runc` during setup if the host uses runc. Set `--keep-groups` only with crun
and administrator-approved device groups. Use the independent endpoint option on staging hardware
that cannot run the production FP8 configuration. Select the staging model and serving stack
after checking the live GPU, driver and allocation. Quadlet below manages the default instance.

### Tyrone T4 Gemma terminal test

Use a fresh checkout, an authorized whole T4, and a host driver compatible with the pinned
CUDA 12.9 runtime. Use the existing Ming and Qwen URLs that are reachable from both the host
and the app container.

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git Sahaya-gemma-t4
cd Sahaya-gemma-t4
nvidia-smi --query-gpu=index,name,uuid,compute_cap,memory.free --format=csv
printf 'Authorized T4 GPU UUID: '
IFS= read -r t4_uuid
NVIDIA_VISIBLE_DEVICES="$t4_uuid" deploy/sahaya install --engine podman \
  --profile tyrone-gemma-t4 --instance sahaya-tyrone-gemma-t4 --max-model-len 8192
```

Select remote Ming and Qwen and enter their base URLs. Accept skip for Resemble Enhance.
Choose an unused app port, enter the signup domain, and approve provisioning and startup.
The installer selects one SM75 device and verifies inference through the loopback gateway.
The T4 profile is text-only, uses FP16 and `TRITON_ATTN`, and retains the pinned production
Gemma checkpoints with four MTP draft tokens. The command sets an explicit smoke-test context.

The separate T4 image adapts the shared-memory clamp from [vLLM PR #39018](https://github.com/vllm-project/vllm/pull/39018)
after the final tile overrides in vLLM 0.28.0. The build checks the original source hash,
and the GPU probe checks the installed patch. The [published T4 benchmark](https://github.com/cadamcat/dual-radeon-vllm/blob/main/benchmarks/cuda-t4/campaign-2026-08-30/README.md)
establishes the patched attention path for the target model. Use vLLM's counters below to
verify that MTP drafts are actually generated on this deployment.

```bash
deploy/sahaya status
deploy/sahaya verify
replica_port=$(python3 -c 'import json; print(json.load(open("deploy/llm/replicas.json"))["replicas"][0]["port"])')
podman exec sahaya-tyrone-gemma-t4-vllm-1 python3 -c \
  'import sys, urllib.request; print(urllib.request.urlopen("http://127.0.0.1:" + sys.argv[1] + "/metrics", timeout=5).read().decode())' \
  "$replica_port" | grep '^vllm:spec_decode_'
```

Check for a positive draft count after inference. Use `deploy/sahaya logs` for installer
diagnostics and `deploy/sahaya stop` from this checkout when the test is finished.

### Manual configuration

Use `deploy/sahaya setup` for the single-host baseline. To configure services manually, start
with `deploy/llm/replicas.example.json` and the [environment reference](../.env.example).
In `deploy/llm/replicas.json`, use bare UUIDs for each LLM instance's devices and put the same-host
TTS and enhancement UUIDs in `reserved_devices`.

In `.env.site`, set `PODMAN_MING_GPU_DEVICE`, `PODMAN_QWEN_GPU_DEVICE`, and
`PODMAN_ENHANCE_GPU_DEVICE` to their CDI names. Docker uses bare UUIDs in
`MING3_GPU_DEVICE`, `QWEN3_TTS_GPU_DEVICE`, and `ENHANCE_GPU_DEVICE`. For the local gateway,
set `SAHAYA_LLM_MODE=gateway`, `SAHAYA_JOIN_LLM_NETWORK=true`, and
`OPENAI_BASE_URL=http://sahaya-llm-gateway:8000/v1`. Set `OPENAI_API_KEY` from the private
`deploy/llm/gateway-token` file, `OPENAI_MODELS=Qwen/Qwen3.8-27B-FP8`, and
`DEFAULT_MODEL=openai:Qwen/Qwen3.8-27B-FP8`. Set `SAHAYA_WITH_VIDEO=true` and
`SAHAYA_WITH_ENHANCEMENT=true` for the bundled renderer and enhancement worker.

Keep the site file and credentials at mode 0600. Set `OPENMAIC_ALLOWED_EMAIL_DOMAIN`
and a random `OPENMAIC_SESSION_SIGNING_SECRET`. Optional settings include
`SAHAYA_DATA_DIR`, `OPENMAIC_BOOTSTRAP_ADMIN_EMAIL` (set before signup), and provider
credentials. After editing `.env.site`, refresh the generated environment and validate
the model allocation:

```bash
node scripts/prepare-deployment-env.mjs
python3 deploy/llm/stack.py validate
```

For individually managed services, use `python3 deploy/llm/stack.py --help` and
`deploy/podman/sahaya-podman --help`. Keep any `.env.local` overrides out of a standard
deployment checkout.

### Separate service hosts

Use private TLS proxies that restrict ingress to the app host. For a remote LLM gateway,
set `gateway_bind` in its model configuration to a private IPv4 address. On the app host,
set `OPENAI_BASE_URL` to the proxy's `/v1` URL, supply the matching bearer token, and omit
`SAHAYA_JOIN_LLM_NETWORK`. With Docker, also omit `docker-compose.llm.yml`.
If the verification command runs on a host that cannot resolve the app container's gateway name,
set `SAHAYA_LLM_VERIFY_URL` to a trusted host-accessible URL for that same gateway.

To deploy TTS and MP4 rendering on a dedicated service host, configure its GPU allocations,
model files, and `SAHAYA_WITH_VIDEO=true`, then run:

```bash
deploy/podman/sahaya-podman --mode tts models-build
deploy/podman/sahaya-podman --mode tts models-start
```

Start the app with `--mode basic` and set `MING3_TTS_BASE_URL`, `QWEN3_TTS_BASE_URL`, and
`RENDER_SERVICE_URL` in its `.env.site`. Regenerate `.env` before building or starting.
Use `SAHAYA_WITH_VIDEO=false` on the app host when the renderer is managed independently.
For a separate renderer on the same host, set `SAHAYA_JOIN_RENDER_NETWORK=true` and keep the
default renderer URL. On separate TTS hosts, mount shared voice storage at
`$SAHAYA_DATA_DIR/app/voice-cloning` so both workers see `/app/data/voice-cloning`.
Verify worker read access to references and Ming write access to its speaker embeddings.

### GPU topology and runtime options

- For manually configured vLLM instances, give each instance a unique port and separate GPU or MIG UUIDs.
  Run preflight for the full allocation. Check per-rank memory at warm-up and under concurrent
  inference. To verify failover, stop one backend during a staging stream and verify that a new
  request reaches a healthy backend. [NVIDIA MIG requirements](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/latest/deployment-considerations.html).
- To select an OCI runtime, use `stack.py --oci-runtime` with the runtime name for preflight and
  startup, and set `SAHAYA_PODMAN_RUNTIME` in `.env.site`. For supplementary GPU groups, use
  crun with `--keep-groups` and set `PODMAN_KEEP_GROUPS=true` for the app and TTS services.
- For screenshot-only rendering on a smaller host, set `RENDER_RESOURCE_PROFILE=low-memory`
  and `RENDER_SERVICE_MEMORY_LIMIT=4g`.

### vLLM context and concurrency

New local vLLM configurations use vLLM 0.28.0 defaults for tensor parallelism (1), model-derived
context length, and scheduler capacity. Pipeline parallelism and the GPU memory utilization
target remain explicit. Existing `tensor_parallel`, `max_context`, and `max_concurrent`
overrides in `replicas.json` still apply. [vLLM 0.28.0 engine arguments](https://docs.vllm.ai/en/v0.28.0/configuration/engine_args/).

If startup reports that the model's context exceeds available KV cache, assign more memory or
explicitly select vLLM's auto-fit context. During a maintenance window:

```bash
deploy/sahaya stop
deploy/sahaya install --reconfigure --max-model-len auto
```

Pass a supported token count to set a fixed context, or `--max-model-len model` to restore the
model-derived context. When tuning a manual configuration, omitting `max_concurrent` restores
vLLM's native scheduler. HAProxy sends new requests to the healthy instance with the fewest
active connections. It keeps bounded request timeouts and has no configured per-instance
request cap. The app's authoring-job limit, `OPENMAIC_AGENT_RUNTIME_MAX_CONCURRENT` (default 2),
controls jobs in that worker, independent of direct gateway requests and vLLM batching.

When scaling speech services, each Ming and Qwen TTS operation uses one healthy worker for its
reference preparation and synthesis. Enrollment data stays in shared app storage. Each
Resemble Enhance worker uses the assigned GPU inside the app container or a CPU worker slot.

### Gemma memory and metrics

Gemma uses one device per instance. The pinned main and assistant files are mounted from the same
verified cache for every instance. The 90% default memory budget leaves about 1.8 GiB on an
18 GiB slice. Both models, KV cache and runtime buffers must fit. Use the opt-in context setting
above if vLLM reports insufficient KV cache for the native context.

The profile uses eager execution with native MTP and four speculative tokens. The pinned release
still indexes suppressed draft tokens from a Python list during CUDA graph capture. The pinned
Google target revision also contains the corrected vision metadata and quantization exclusions.
[Upstream CUDA graph issue](https://github.com/vllm-project/vllm/issues/48503)
[Pinned Gemma MTP implementation](https://github.com/vllm-project/vllm/blob/v0.28.0/vllm/model_executor/models/gemma4_mtp.py)

After `deploy/sahaya verify`, inspect vLLM's native Prometheus counters per model container.
Substitute the deployment name and the instance's port from `deploy/llm/replicas.json`.
Run the same command with `docker exec` on Docker.

```bash
podman exec sahaya-vllm-1 python3 -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8001/metrics").read().decode())' |
  grep '^vllm:spec_decode_'
```

Gemma count changes use `deploy/sahaya apply`. CPU speech modes remain CPU and remote modes remain
remote. To prepare a previously skipped local worker, stop the deployment, apply the updated counts,
and run `deploy/sahaya install` to prepare its missing assets or images. Private recovery records
are stored under `.models/config-backups`.

## Optional automatic startup with Quadlet

Complete the default Podman deployment first. Use an active systemd user manager and arrange
user lingering with your administrator for startup before login. The existing Quadlet template
supports one instance per speech service. Use `deploy/sahaya start` for multiple speech instances.
Run these commands from the
repository root during a maintenance window:

```bash
deploy/podman/sahaya-podman --mode tts stop
podman rm sahaya-app sahaya-ming3-tts sahaya-qwen3-tts
python3 deploy/llm/stack.py stop
mkdir -p ~/.config/systemd/user/sahaya-app.service.d
umask 077
printf '%s\n' 'SAHAYA_WITH_VIDEO=true' > .env.renderer
cat > ~/.config/systemd/user/sahaya-llm.service <<EOF_UNIT
[Unit]
Description=Sahaya model gateway and instances

[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=10min
ExecStart="$(command -v python3)" "$PWD/deploy/llm/stack.py" start --replace-stopped
ExecStop="$(command -v python3)" "$PWD/deploy/llm/stack.py" stop

[Install]
WantedBy=default.target
EOF_UNIT
cat > ~/.config/systemd/user/sahaya-render.service <<EOF_UNIT
[Unit]
Description=Sahaya MP4 renderer

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart="$PWD/deploy/podman/sahaya-podman" --env-file "$PWD/.env.renderer" --mode basic models-start
ExecStop="$(command -v podman)" stop --ignore sahaya-render

[Install]
WantedBy=default.target
EOF_UNIT
printf '%s\n' '[Unit]' \
  'Requires=sahaya-llm.service sahaya-render.service' \
  'After=sahaya-llm.service sahaya-render.service' \
  > ~/.config/systemd/user/sahaya-app.service.d/models.conf
```

In `.env.site`, set `SAHAYA_WITH_VIDEO=false` and `SAHAYA_JOIN_RENDER_NETWORK=true`.
If the renderer uses a memory profile or a custom OCI runtime, copy those settings to
`.env.renderer`. Apply any custom LLM launcher flags to `sahaya-llm.service`.

```bash
node scripts/prepare-deployment-env.mjs
systemctl --user daemon-reload
systemctl --user enable --now sahaya-llm.service sahaya-render.service
deploy/podman/sahaya-podman --mode tts quadlet-install
systemctl --user status sahaya-app.service
loginctl show-user "$(id -un)" -p Linger
```
