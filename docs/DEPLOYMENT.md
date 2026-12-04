# Sahaya production deployment

Use rootless Podman on managed Linux hosts. Docker Compose and native Node.js run the same application. Start with one Sahaya app instance. The account file and several caches and queues are local to an instance.

## Architecture and host requirements

The HTTPS reverse proxy is the only public entry point. It forwards to the app on port 3000 by default. The app can call hosted inference APIs or private services on the same host or separate compute nodes. The bundled Gemma, Ming and Qwen services share an internal inference network, and the optional MP4 renderer uses a separate internal network. The app also has an outbound network. PostgreSQL and object storage are optional.

| Component | Host requirements |
| --- | --- |
| Native app or build tooling | Node.js 22.19+, pnpm 10.28.0 as pinned in the repository, and build tools for native packages. Run the production server under a dedicated non-root account. |
| Docker | Linux Docker Engine with BuildKit/Buildx and Compose 2.24+ for optional `env_file` entries. The CUDA profiles additionally require a compatible NVIDIA driver and Container Toolkit. |
| Native Podman | Local Linux Podman 4.4+, subordinate UIDs and GIDs, `newuidmap`/`newgidmap`, a rootless network backend with container DNS, and user-writable local container storage. Use cgroup v2 with delegation for every configured limit. |
| Rootless Quadlet | Podman 5.2+ for `NetworkAlias`, cgroup v2, an active systemd user manager, and delegation for requested controllers. Before-login startup requires administrator-approved lingering. |
| Local NVIDIA inference | An approved GPU or supported partition, compatible driver and user device access. Podman additionally needs NVIDIA CDI and an explicit device name. Test the actual OCI runtime and CDI combination. |

The reported HPC smoke test ran the app image (about 554 MB) with a 2 GiB memory limit. Use that as a starting point for a CPU-only smoke test. Size production after measuring concurrency, uploads, classroom generation and disk growth. Allow separate disk space for build layers, database backups, model downloads and model caches. The optional renderer defaults to an 8 GiB memory limit and 2 GiB shared memory in the container definitions. Budget GPU VRAM from the approved weights, Gemma's offloaded layers and context/KV cache, model precision and measured peak synthesis concurrency. A successful health check alone cannot establish a viable GPU allocation.

The app is built per target architecture. A Docker CPU image has run on Linux arm64 via the development VM. Verify the exact image digest and native packages on each receiving host. Inspect all CUDA base and model image manifests before using GPU profiles on arm64. The bundled GPU paths target NVIDIA CUDA. AMD, Intel, Apple GPU, multi-architecture GPU builds, and general CPU execution of those GPU profiles have no validation here. [Podman 4.4 options](https://docs.podman.io/en/v4.4/markdown/podman.1.html), [Quadlet 5.2](https://docs.podman.io/en/v5.2.0/markdown/podman-systemd.unit.5.html), [Compose service options](https://docs.docker.com/reference/compose-file/services/#env_file).

## Repository and production configuration

```bash
git clone --branch fix/container-deployment https://github.com/danishsshaikh/Sahaya.git
cd Sahaya
git checkout --detach APPROVED_COMMIT  # replace with the reviewed commit hash
umask 077
cp .env.example .env.site
chmod 600 .env.site
```

An authorized operator must supply the email domain, a strong `OPENMAIC_SESSION_SIGNING_SECRET` (for example from `openssl rand -hex 32`), the externally managed HTTPS origin, at least one approved LLM connection and `DEFAULT_MODEL`, and the endpoints, credentials and data paths for any enabled dependencies. Edit `.env.site` and check `OPENMAIC_BOOTSTRAP_ADMIN_EMAIL` before first signup. Use empty data volumes for an independent installation. The sanitized [environment template](../.env.example) is the configuration reference for provider prefixes, allowed values and defaults.

| Configuration scope | Source and deployment notes |
| --- | --- |
| Browser build and server routes compiled by Next.js | `NEXT_PUBLIC_*` and `ALLOWED_FRAME_ANCESTORS`. Rebuild after changes. Keep the same build and runtime values for flags that gate server routes. `NEXT_PUBLIC_VIDEO_EXPORT_CTA_DESTINATION` is public configuration. `NEXT_PUBLIC_PERSISTENCE=1` selects the browser's server persistence path. Never put production credentials in `NEXT_PUBLIC_PERSISTENCE_TOKEN` or any build argument. |
| Application runtime | `OPENMAIC_*` server switches, auth, storage, route/model settings, URLs and credentials. Keep these in the private environment or provider configuration. Restart or recreate after changes. |
| Container host | `SAHAYA_HTTP_BIND` defaults to loopback, `SAHAYA_HTTP_PORT` to 3000. Podman also reads `SAHAYA_MODE`, `SAHAYA_DATA_DIR`, the optional service toggles and resource settings. The rootless data root defaults to `$XDG_DATA_HOME/sahaya` or `~/.local/share/sahaya`. |
| Compute service process | Container definitions set internal ports and model paths. A separately hosted service reads its own environment and requires its own model files, runtime, cache and health verification. |
| Provider file | Native Node reads `server-providers.yml` from the app working directory. Compose can mount a private file read-only at `/app/server-providers.yml` using an override. Native Podman and Quadlet use the environment in this guide. Use a reviewed custom mount if a deployment requires YAML-only provider settings. |

### Production feature profile and parity gate

[The versioned feature profile](../deploy/production.features.env) is reconciled against the supplied HPC `.env.local`. The live build inputs, service readiness and effective behavior still need verification. Generate the single private environment used by the native build and runtime, Docker Compose, the native Podman launcher and Quadlet. The generator runs on Node.js 22.19+ and can also be run on a trusted provisioning workstation.

```bash
node scripts/prepare-deployment-env.mjs
```

The command reads `.env.site` and writes a mode-0600 `.env`. It applies the 24 recorded switches and leaves the other managed switches absent. Site-owned values include credentials, endpoint URLs, models, GPU assignments, storage, limits, optional container services and renderer chunk execution. Regenerate after a site or profile change. Rebuild for changes to public flags, then recreate the application. The generator replaces its previous output and leaves existing hand-managed files alone. To use custom paths, pass the site file and output file in that order.

Use plain `KEY=value` assignments and whole-line comments. Keep `.env.local`, other Next.js environment overrides and exported feature flags out of the production build and runtime environment so they cannot override the generated values. For Compose with a custom file, set `SAHAYA_ENV_FILE` and pass the same path to `docker compose --env-file`. For Podman and the Quadlet installer, pass `--env-file`. Use `docker compose config --quiet` with real configuration to avoid printing secrets.

Unset feature gates retain the application defaults. Most optional browser features are off unless enabled. Deterministic interactives default on and can run while general interactive scenes are disabled. Provider `*_ENABLED` switches retain normal credential, endpoint and YAML selection rules when unset. Asset collection is enabled by default when the database is configured. Enhancement previews default on under the separate enhancement master gate. The Pro workbench requires its own flag, agent runtime and database. Course narration switching uses both the public and server switches.

A production operator must obtain both the **original build inputs** for the running image or native build and the **effective runtime switches**. Record the commit, image digest or artifact ID, build date, deployment mechanism and verified feature states in the handover. Record provider/model roles and whether each endpoint is hosted or private, the storage backend, and the scope of enabled services. Use aliases for private endpoint names. Collect neither environment dumps nor account, session, signup, course or voice data.

From a checkout containing this guide, pass the actual resolved input files in override order to extract only allowed feature switch values. If the service manager injected values outside those files, check the actual process environment and locally loaded files as well. Linux `/proc` captures the process's initial environment. It can omit values loaded from files by Node after execution, and runtime values cannot prove what Next.js bundled.

```bash
umask 077
node scripts/export-deployment-features.mjs build /path/to/original-build.env > build-features.txt
node scripts/export-deployment-features.mjs runtime /path/to/effective-server.env > runtime-features.txt
# Optional supplementary source, as the owner of the application process.
node scripts/export-deployment-features.mjs runtime --pid "$SAHAYA_PID" > process-features.txt
```

Compare the reports with the reconciled file and complete the acceptance checks before signing off on production behavior.

## Model and service configuration

### Language models and failover

For managed providers use the `<PREFIX>_API_KEY`, optional `_BASE_URL` and comma-separated `_MODELS` settings or equivalent provider YAML. Supported LLM providers include OpenAI, Azure OpenAI, AtlasCloud, Anthropic, Google, DeepSeek, Qwen, Kimi, MiniMax, GLM, SiliconFlow, Doubao, OpenRouter, Grok, Tencent Hunyuan, Xiaomi MiMo, Ollama, Lemonade and Bedrock. The [environment template](../.env.example) gives the exact prefixes and exceptions, including Bedrock's region/authentication. Set model values to the exact advertised ID with the app's `provider:model` prefix where required. Confirm availability, multimodal and tool support with the selected service. [Built-in model identifiers](../lib/ai/providers.ts).

| LLM deployment | Model, connection and health |
| --- | --- |
| NVIDIA hosted Nemotron | The router examples use `openai:nvidia/nemotron-3-ultra-550b-a55b` and optional `openai:nvidia/nemotron-3-super-120b-a12b` at `https://integrate.api.nvidia.com/v1`. Provide the authorized bearer credential. Confirm current account access with the provider's model inventory and an actual synthetic Chat Completions request. No local weights or GPU are needed. |
| Local or separately hosted Gemma | Supply licensed, checksummed Gemma GGUF weights. There is no mandatory checkpoint or quantization. Set `GEMMA_MODEL_DIR`, `GEMMA_GGUF_FILE` (default `gemma.gguf`), `LLAMA_CPP_IMAGE`, `GEMMA_GPU_LAYERS` (99) and `GEMMA_CONTEXT_SIZE` (8192) for the bundled llama.cpp server. Discover the ID from authenticated `GET /v1/models` if auth is enabled. Bundled endpoints are `http://llama-gemma:8080/health` and `/v1/chat/completions`; bundled llama.cpp does not configure API keys. A separately managed llama.cpp endpoint can use TLS and bearer auth. |
| Other local or remote LLMs | Configure the compatible provider and its advertised model IDs. Ollama and Lemonade use their own provider prefixes. An OpenAI-compatible endpoint can use `OPENAI_BASE_URL`, `OPENAI_MODELS` and the provider's authorized credential. A separately hosted service owns its runtime, model installation, external port and health endpoint. |

`MODEL_ROUTES` selects per-stage connections and can override the browser's selected model. The independent `LLM_ROUTER_ENABLED=true` switch installs bounded OpenAI-compatible failover for applicable calls. Set primary and fallback model/base URL pairs, and optionally a secondary. Keep the app's ordinary managed provider and `DEFAULT_MODEL` configured. Role deadlines, the overall deadline, retryable errors, locality flags and stream commitment rules are documented in the [router reference](../configs/llm-routing.md). Test each role using approved synthetic input and an isolated outage scenario. Treat `*_LOCAL=true` as an operator assertion. Keep `ALLOW_LOCAL_NETWORKS` off for public deployments and review who can supply URLs before enabling it in a restricted deployment.

### Voice, media and renderer

| Service | Model, host and endpoints |
| --- | --- |
| Ming 3.0 | `inclusionAI/Ming-3.0-tts-0.5b`, pinned upstream source checkout and local weight snapshot. Provide `MING3_TTS_SOURCE_DIR` and `MING3_TTS_MODEL_DIR` for bundled CUDA. App config uses `MING3_TTS_BASE_URL` and `MING3_TTS_PREVIEW_ENABLED`. The service defaults to 8773 (`MING3_TTS_PORT` outside bundles), exposes `/health`, `/profiles` and `/synthesize`, and can use acoustic references or speaker embeddings. [Ming setup](../services/ming3-tts/README.md). |
| Qwen3-TTS | `Qwen/Qwen3-TTS-12Hz-1.7B-Base`, pinned upstream source and offline weight snapshot. Set `QWEN3_TTS_SOURCE_DIR` and `QWEN3_TTS_MODEL_DIR` for bundled CUDA. App config uses `QWEN3_TTS_BASE_URL` and separate preview/classroom gates. Default 8771 (`QWEN3_TTS_SERVICE_PORT` outside bundles), with `/health`, `/profiles` and `/synthesize`. [Qwen setup](../services/qwen3-tts/README.md). |
| Chatterbox | Self-hosted multilingual Chatterbox with `CHATTERBOX_T3_MODEL=v2\|v3` (v3 default). Install the service requirements and provision the upstream checkpoint cache. Configure `VOICE_CLONING_PROVIDER` and `VOICE_CLONING_BASE_URL`. Default 8765 (`VOICE_CLONING_SERVICE_PORT`), with `/health`, `/profiles` and `/synthesize`. [Chatterbox setup](../services/voice-cloning/README.md). |
| IndicF5 | Self-hosted `ai4bharat/IndicF5` or approved pinned snapshot; review the weights and upstream model code because the loader uses `trust_remote_code`. Configure `INDICF5_VOICE_CLONING_BASE_URL` and its timeout. Default 8772 (`INDICF5_SERVICE_PORT`), with `/health`, `/profiles` and `/synthesize`. [IndicF5 setup](../services/indicf5-voice-cloning/README.md). |
| Resemble Enhance | The optional local Python worker runs under the app process with separately installed Python dependencies and weights. Configure `VOICE_ENHANCEMENT_*` and `RESEMBLE_ENHANCE_*`. No HTTP service or Python inference runtime is included in the app image. [Worker setup and readiness](../services/resemble-enhance/README.md). |
| Cloud voice | Browser-native availability depends on the client. Managed TTS includes OpenAI, Azure, GLM, Qwen, VoxCPM, Doubao, ElevenLabs, MiniMax and Lemonade. Teaching Voice also includes separately gated Sarvam cloning and Bodhan providers. Supply the corresponding provider credentials and supported model and voice IDs. Check consent, processing location and an authorized preview before sending any voice data. [Built-in TTS and ASR models](../lib/audio/constants.ts), [voice comparison](voice-comparison-providers.md). |
| Other capabilities | ASR supports browser-native, OpenAI Whisper, Qwen, Azure, FunASR and Lemonade. PDF extraction includes unpdf, MinerU and AliDocMind. Image generation supports OpenAI, Seedream, Qwen Image, Nano Banana, MiniMax, Grok, Lemonade and ComfyUI. Video generation supports Seedance, Kling, Veo, MiniMax, Grok and HappyHorse. Search supports Tavily, Exa, Bocha, Brave, Baidu, SearXNG, Claude, MiniMax and Doubao. Credential families and overrides are in the environment template. Capability provider prefixes accept `_ENABLED=false` to force providers off. A true value overrides a YAML disable without creating a provider entry. If production uses YAML, collect its enabled/disabled provider IDs separately without collecting connection details. [Image model catalog](../lib/media/image-providers.ts), [video model catalog](../lib/media/video-providers.ts). Where a provider is self-hosted, deploy its runtime separately and verify the selected model and private endpoint. The app health capability flags indicate configuration, not provider readiness. |
| MP4 renderer | Optional private service on port 9000 (`PORT` on independent deployments). The app reads `RENDER_SERVICE_URL`. `GET /health` reports readiness and acceptance, and `POST /render` accepts the project. Docker uses `video-export`; native Podman uses `SAHAYA_WITH_VIDEO=true`. Keep its existing Chromium egress restrictions and isolated network. If disabled or unreachable, the enabled Export Video UI can fall back to a project ZIP. [Renderer setup](../render-service/README.md). |

Before acceptance, verify the dependencies of the enabled features.

- **Video export** requires a healthy renderer for MP4. Enable the Docker `video-export` profile, set the native Podman site's `SAHAYA_WITH_VIDEO=true`, or supply a reachable private `RENDER_SERVICE_URL`. Native Node and Quadlet use an independently deployed renderer. The UI can offer project ZIP export while MP4 is unavailable. Burned-in captions are disabled by the profile.
- **Teaching Voice and course narration** require the intended model workers and storage. Configure the Chatterbox enrollment URL with `VOICE_CLONING_BASE_URL` where used, and bring up Ming and Qwen locally or set their private URLs. Confirm service model health and access to the enrolled reference audio and transcript. Sarvam and Bodhan require their individual API keys. Sarvam also needs user consent and a usable saved clone or eligible original recording. An enabled switch does not establish provider readiness.
- **Voice enhancement** requires Resemble Enhance under the app process, including a compatible Python environment, its dependencies and weights, access to the worker script, and the selected device. Supply `RESEMBLE_ENHANCE_PYTHON`, `RESEMBLE_ENHANCE_WORKER_PATH` and `RESEMBLE_ENHANCE_DEVICE` as appropriate. The stock app container lacks this runtime. Use a compatible app image with those dependencies installed, or use the native app deployment. Run the documented worker `--health` with the same user and runtime before accepting enhanced synthesis. [Worker health command](../services/resemble-enhance/README.md#readiness-check).
- **LLM failover** requires the ordinary managed LLM configuration plus primary and fallback router model IDs and URLs. Supply the necessary credentials on each role and verify generation with each intended transport. [Router configuration](../configs/llm-routing.md#configuration).

The Ming and Qwen images require the supplied upstream checkouts and local model snapshots. See the [model preparation commands](DEPLOY_WITH_PODMAN.md#model-preparation) for staging authorized upstream sources and weights. Review and pin source commits, model versions and image digests before staging files under `.models` or an authorized model directory. Model folders are mounted read-only. A container with one allocated GPU can use `cuda:0` inside its own device namespace. This internal ordinal does not designate host GPU 0. For Docker set the correct explicit `*_GPU_DEVICE` for each enabled service. For Podman set each required `PODMAN_*_GPU_DEVICE` from `nvidia-ctk cdi list`. Run `gpu-check` only with authorization and a previously approved probe image. The optional `PODMAN_KEEP_GROUPS=true` requires a compatible crun runtime.

A model running on another node needs a routable private endpoint, allowlisted network access and TLS where traffic leaves the host. Set the three optional app endpoint overrides in the same deployment environment. Bundled defaults use DNS names `ming3-tts`, `qwen3-tts` and `render-service`. Container localhost refers to the app container itself. Docker provides `host.docker.internal`; rootless Podman host access depends on the host network backend and policy. Verify DNS and service readiness from inside the app. The bundled TTS and render endpoints have no Internet-facing auth configuration. Keep them private. Ming and Qwen submit path-based voice references. Remote workers must see each authorized reference at the same absolute path and have only the required voice storage mounted. Verify reference reads and any Ming embedding writes before allowing traffic.

## Deploy and operate

### Native Node.js

Build the standalone server in a clean source directory. Keep the application secrets in an external file so the build can only bundle public values.

```bash
umask 077
site_env="$PWD/.env"
native_source=$(mktemp -d "$HOME/sahaya-release.XXXXXX")
git archive HEAD | tar -xf - -C "$native_source"
cd "$native_source"

node scripts/export-deployment-features.mjs build "$site_env" > .env
awk -F= '$1 == "ALLOWED_FRAME_ANCESTORS" || $1 == "NEXT_PUBLIC_VIDEO_EXPORT_CTA_DESTINATION"' \
  "$site_env" >> .env
pnpm install --frozen-lockfile
pnpm build

release_dir="$PWD/.next/standalone"
cp -R public "$release_dir/"
cp -R .next/static "$release_dir/.next/"
native_data="$HOME/.local/share/sahaya-native"
mkdir -p "$native_data"
ln -s "$native_data" "$release_dir/data"
cd "$release_dir"
NODE_ENV=production HOSTNAME=127.0.0.1 PORT=3000 node --env-file="$site_env" server.js
```

Have a supervisor run the final command from the release directory as the dedicated app user. Use an operator-managed path for durable data and keep any storage overrides inside that tree. The container bind variables are for the deployment wrappers. Start external model services and confirm readiness before exposing traffic.

### Docker Compose

```bash
scripts/deployment-preflight.sh --runtime docker --mode basic
docker compose config --quiet
docker compose up --build --wait
docker compose ps
docker compose logs --tail 100 openmaic
```

Profiles are `gpu-gemma`, `gpu-ming`, `gpu-qwen`, `server-persistence` and `video-export`. Pass a `--profile` for each desired service in startup and subsequent operations. Use the corresponding preflight mode (`ming`, `gemma-ming` or `full`) when deploying that combination. Independent profiles can be inspected separately. Set explicit devices before enabling any GPU profile. For PostgreSQL set a strong `PERSISTENCE_POSTGRES_PASSWORD` to override the development fallback and a matching `DATABASE_URL` with host `postgres:5432`. Startup does not imply all models have loaded. Check each service's health and run one synthetic workflow. Use `docker compose stop` for a pause or `docker compose down` to remove application containers and networks while retaining volumes. Avoid volume deletion on upgrades. The Docker production app can use a site-managed Compose override for CPU, memory and process limits under the engine's host policy.

### Native rootless Podman

```bash
deploy/podman/sahaya-podman --mode basic preflight
deploy/podman/sahaya-podman --mode basic build
deploy/podman/sahaya-podman --mode basic start
deploy/podman/sahaya-podman --mode basic status
curl --fail --silent --show-error http://127.0.0.1:3000/api/health
```

Modes are `basic` (app only), `ming`, `gemma-ming`, and `full` (Gemma, Ming and Qwen). Use `basic` with remote model services. Optional PostgreSQL and renderer switches default to false. The app bind mount uses Podman's UID mapping and `:U`, which can change host ownership of files in the dedicated data directory. Never target a shared or unrelated data tree. Do not manually chown a provisioned mount back to the login account. Use `podman unshare` for namespace-aware inspection and backup.

Set `SAHAYA_PODMAN_RUNTIME` to a name registered in `containers.conf` or the absolute executable path. An unset value uses the Podman default. The setting applies to builds and container creation, and is embedded in Quadlet units. Configure your Podman registries so the base images resolve to their approved registries or mirrors. App limits are `SAHAYA_CPU_LIMIT` in cores (positive, up to three decimals), `SAHAYA_MEMORY_LIMIT` (positive bytes or b/k/m/g) and `SAHAYA_PIDS_LIMIT` (positive integer). Unset values preserve engine policy. A configured limit requires the relevant cgroup v2 controller. A bundled renderer also requires memory delegation for its configured limit (8g default). If preflight fails, request the correct host delegation or move the workload to a compliant host. Never omit an institutionally required limit to work around a missing controller.

`stop` stops Sahaya containers and preserves data. `restart` restarts existing selected containers; run `start` to apply changed configuration or images. Use `stop` before changing modes to stop any previously selected sidecars. Run `logs sahaya-app` or replace the name with the affected sidecar. `unless-stopped` handles process exits; use Quadlet for managed reboot startup.

### Rootless Quadlet

Build the images as the same account first. Quadlet manages the app and the selected Gemma, Ming and Qwen units. Set `SAHAYA_WITH_POSTGRES=false` and `SAHAYA_WITH_VIDEO=false`; provide external PostgreSQL/renderer endpoints for those features. To switch from the launcher, stop it and explicitly remove only the stopped Sahaya containers that the installer lists as conflicting. Preserve the data directory. Do not simultaneously operate the same app through both launchers.

```bash
scripts/deployment-preflight.sh --runtime podman --mode basic --quadlet
deploy/podman/sahaya-podman --mode basic quadlet-install
systemctl --user status sahaya-app.service
podman healthcheck run sahaya-app
journalctl --user -u sahaya-app.service -n 100 --no-pager
loginctl show-user "$USER" -p Linger --value
```

The app unit signals systemd readiness after its health check passes. The installer writes under `${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd/sahaya`, reloads the user manager and starts the app. Generated units use the local images and restart on failure. Model dependencies are startup ordering, so verify application and model health separately. Quadlet reads `WantedBy=default.target` on generator reload. Ask the host administrator to enable user lingering if before-login startup is approved. For a maintenance window, stop the app unit and any selected `sahaya-gemma.service`, `sahaya-ming.service`, and `sahaya-qwen.service` units. For permanent shutdown, archive the Sahaya definitions outside the Quadlet search path and daemon-reload after stopping. Use journal and container health logs for restarts.

## Reverse proxy, accounts and persistent storage

Bind to loopback when the proxy runs on the host. Use a controlled private bind only when a separate proxy requires one. Publish the app over HTTPS with its intended Host and scheme, set upload limits for the features you enable, and allow streaming with buffering disabled and appropriate request timeouts. Serve the app, its auth cookie and API on the same origin. On public-facing systems block direct app access and any direct access to the database (5432) and inference/renderer ports. Keep reverse-proxy access logs free of credentials and private course contents.

For example, place this location in an existing Nginx HTTPS server block. Configure the certificate and names using the receiving organization's standard TLS process.

```nginx
location / {
    proxy_pass http://127.0.0.1:3000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_buffering off;
    proxy_read_timeout 300s;
}
```

Production sets `openmaic_session` as Secure, HttpOnly and SameSite=Lax. The app restricts signup to the configured exact domain, but the check does not establish mailbox ownership. Restrict enrollment to authorized users through an upstream access control layer, especially during the first-admin bootstrap. Remove the bootstrap email after the admin account is established. Use a stable site-specific signing secret and protect it outside the volume backup. Rotation invalidates existing sessions. Use one app writer and do not share an auth store between replicas.

| Data | Location and retention |
| --- | --- |
| Accounts and sessions | `data/auth/auth-store.json` under the app working directory; containers force `/app/data/auth`. Stores user records, salted scrypt password hashes and hashed session tokens with expiration (seven-day session TTL). The client holds the signed session cookie. Keep this file private, including backups. |
| Generated classrooms and jobs | Server generation writes `data/classrooms` and `data/classroom-jobs`, including ownership and job state. Course narration snapshots use `data/course-narration` unless configured otherwise. Usage records use `data/usage`. Save the full app data tree rather than selecting just the auth file. |
| Voice profiles and audio | `data/voice-cloning/users/<owner>/voice-profiles/<profile>` holds `profile.json`, `reference.wav` and any retained original recording; active-profile state is stored alongside profile directories. The volume also contains job artifacts and bundled Ming embeddings. Reference keys can contain absolute paths. Preserve paths on approved migrations or re-enroll affected profiles after checking references. |
| Browser-local courses, assets and settings | Browser IndexedDB and client storage are scoped to browser/origin and, where applicable, signed-in user. Local classroom state, uploads, generated media and settings can exist only in the browser. Server backup cannot capture that data. Arrange user-approved exports before moving origin or clearing browser data. |
| Optional server persistence | `DATABASE_URL` enables the app's PostgreSQL persistence. `NEXT_PUBLIC_PERSISTENCE=1` opts browser clients into that path; runtime agent features have independent gates. Document ownership maps to the signed-in account. The current asset partition is shared within the deployment and needs a tenant-policy review before use across organizations. Asset bytes use PostgreSQL unless `ASSET_S3_BUCKET` selects an S3-compatible bucket. Direct byte egress is the default. Enable redirects only after verifying client CORS and the signing identity. Back up the DB and bucket together. The production cookie is the standard authenticator. Keep `PERSISTENCE_ALLOW_INSECURE_DEV_AUTH` off and leave both development tokens unset. |
| Scratch and caches | Renderer jobs/cache and inference downloads or caches are operational data. Treat incomplete jobs as restartable. Keep immutable models and source revisions separately. Never rely on any container's writable layer for durable records. |

Docker stores `/app/data` in `openmaic-data` and local PostgreSQL separately in `openmaic-postgres`, both qualified by the Compose project name. Keep the project name stable. Podman uses `$SAHAYA_DATA_DIR/app` and, when bundled, `$SAHAYA_DATA_DIR/postgres`; Quadlet shares the same app bind layout. The native working directory must remain stable between releases or mount the same app data tree under its new working directory.

## Acceptance, backup, upgrade and recovery

Use synthetic accounts, courses, uploads and voice samples authorized for the test. Verify unauthenticated access is rejected where expected, sign up and sign in over HTTPS, confirm the agreed features and hidden options, and generate a classroom with the primary LLM. Where enabled, test failover, Ming/Qwen (including reference permissions and generated audio), and a playable MP4. Check database/object storage write and read paths when enabled, then recreate the app container and verify the same account, server-backed classroom and voice data still work. Confirm recovery after an approved service restart. For Quadlet, have the administrator schedule an authorized reboot or equivalent maintenance verification. Retain commit/digest, test results and checks for applied cgroup limits. Check app logs, engine health logs, the user journal for Quadlet, and each provider's own logs.

For a fresh installation, start from empty volumes and a new signing secret. For an approved migration, pause all writers, record app/image and database versions, and save a private backup outside the active data root. Include the full app tree, a consistent database dump and any asset bucket, tied together at the same backup point. Save the private configuration and signing secret through the institution's secret process. On rootless Podman use `deploy/podman/sahaya-podman backup /private/backup/sahaya.tgz` after stopping writers. On Docker stop the app and archive the named data volume using an approved local utility image or storage-native snapshot, with numeric ownership preserved. For PostgreSQL prefer `pg_dump` in custom format connected to the live DB with app writers stopped. A stopped bundled Podman backup can also contain the cluster files, which require the matching PostgreSQL major version. Never back up private data into the repository.

Restore only to empty or separately staged targets. Use a namespace-aware extraction (such as `podman unshare tar` for rootless binds) or a volume-aware Docker restore. Preserve numeric ownership, verify image UID 1001 can write, restore the database to a compatible version, then confirm account, document and object identities before enabling traffic. For a staged Podman restore, use a new dedicated bind root. Inspect the test restore before repointing the launcher at it.

```bash
restore_dir=$(mktemp -d "$HOME/sahaya-restore.XXXXXX")
backup_file=/private/backup/sahaya.tgz  # replace with the approved archive
podman unshare tar --list --gzip --file "$backup_file" >/dev/null
podman unshare tar --extract --gzip --numeric-owner --file "$backup_file" --directory "$restore_dir"
podman unshare ls -ld "$restore_dir/app"
```

A move from native paths to container paths may require authorized voice re-enrollment. Independently migrate browser-local data by user export/import when applicable.

Before an upgrade, pin the old image digest and configuration. Set `SAHAYA_APP_IMAGE` in the Podman launcher environment to build or start a particular app image tag, and use a versioned tag for each release. Then verify the backup and test the new release against a synthetic or approved staging copy. Deploy by recreation rather than restarting the old container with stale configuration. If the new release fails, stop it, restore the saved image and configuration, and restore the pre-upgrade data snapshot if a schema or data format changed. Keep the failed release data separate for restricted diagnosis. Never restore private data into a public test system.

## Known host constraints

On the existing university HPC the operator verified Podman 6.2.1 and cgroup v2, and reported that the default crun failed with `unknown version specified`. Selecting `SAHAYA_PODMAN_RUNTIME=/usr/bin/runc` matches the successful smoke test. The host reported memory and pids controllers but no CPU controller. An explicit CPU limit should fail on that host until it is delegated. A 2 GiB memory-only smoke test succeeded. The smoke configuration had no production feature profile, inference endpoints or existing user data. Full production parity, durable data through recreation, real model inference, GPU runtime support and Quadlet reboot behavior still require target-host verification.

For `permission denied` on the app data path, verify the data root, subordinate ID mappings and label on the dedicated mount. For missing GPU devices, check CDI inventory, device permissions, `PODMAN_KEEP_GROUPS` compatibility and the chosen runtime. For an unhealthy model, check that weights and source revisions match, that health reports model readiness, and that the app resolves its private endpoint. For login loops, confirm HTTPS, cookie delivery, allowed email domain, signing secret and writable account storage.
