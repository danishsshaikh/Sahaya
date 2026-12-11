#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
TEST_DIR=$(mktemp -d "${TMPDIR:-/tmp}/sahaya-preflight.XXXXXX")
trap 'rm -rf "$TEST_DIR"' EXIT
mkdir -p "$TEST_DIR/bin" "$TEST_DIR/models/gemma" "$TEST_DIR/models/ming-source" \
  "$TEST_DIR/models/ming" "$TEST_DIR/models/qwen-source" "$TEST_DIR/models/qwen" "$TEST_DIR/data"
touch "$TEST_DIR/models/gemma/gemma.gguf"

cat >"$TEST_DIR/bin/podman" <<'EOF'
#!/usr/bin/env bash
if [[ -n "${SAHAYA_TEST_TRACE:-}" ]]; then printf '%s\n' "$*" >> "$SAHAYA_TEST_TRACE"; fi
if [[ ${1:-} == --runtime ]]; then
  [[ $2 != missing-runtime ]] || exit 1
  shift 2
fi
case "${1:-}" in
  --version) echo "podman version ${SAHAYA_TEST_PODMAN_VERSION:-5.4.0}" ;;
  info) echo "${SAHAYA_TEST_CGROUPS:-v2}|true|/usr/bin/runc|${SAHAYA_TEST_CONTROLLERS-memory pids}" ;;
  compose) exit 1 ;;
  network) [[ ${2:-} != exists || ${SAHAYA_TEST_NETWORK_EXISTS:-${SAHAYA_TEST_EXISTING:-false}} == true ]] ;;
  container) [[ ${2:-} != exists || ${SAHAYA_TEST_EXISTING:-false} == true ]] ;;
  run)
    if [[ "$*" == *'--entrypoint nvidia-smi'* ]]; then printf '%s\n' "${SAHAYA_TEST_GPU_OUTPUT:-}"; fi
    if [[ "$*" == *'--verify-ming-mig'* && ${SAHAYA_TEST_MIG_UNSAFE:-false} == true ]]; then exit 125; fi
    ;;
  ps) printf '%s\n' "${SAHAYA_TEST_RUNNING_NAMES:-}" ;;
  unshare) shift; exec "$@" ;;
  *) exit 0 ;;
esac
EOF

cat >"$TEST_DIR/bin/nvidia-ctk" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-} ${2:-}" == 'cdi list' ]]; then
  printf '%s\n' nvidia.com/gpu=0 nvidia.com/gpu=1 nvidia.com/gpu=2
fi
EOF

cat >"$TEST_DIR/bin/ss" <<'EOF'
#!/usr/bin/env bash
printf 'State Recv-Q Send-Q Local Address:Port Peer Address:Port\n'
EOF
chmod +x "$TEST_DIR/bin/podman" "$TEST_DIR/bin/nvidia-ctk" "$TEST_DIR/bin/ss"

cat >"$TEST_DIR/basic.env" <<EOF
SAHAYA_DATA_DIR=$TEST_DIR/data
SAHAYA_HTTP_PORT=3099
LLM_ROUTER_ENABLED=true
LLM_ROUTER_PRIMARY_MODEL=openai:nvidia/nemotron-3-ultra-550b-a55b
LLM_ROUTER_PRIMARY_BASE_URL=https://integrate.api.nvidia.com/v1
LLM_ROUTER_PRIMARY_API_KEY=test-only
LLM_ROUTER_PRIMARY_LOCAL=false
LLM_ROUTER_FALLBACK_MODEL=openai:nvidia/nemotron-3-super-120b-a12b
LLM_ROUTER_FALLBACK_BASE_URL=https://integrate.api.nvidia.com/v1
LLM_ROUTER_FALLBACK_API_KEY=test-only
LLM_ROUTER_FALLBACK_LOCAL=false
EOF

PATH="$TEST_DIR/bin:$PATH" "$ROOT_DIR/scripts/deployment-preflight.sh" \
  --runtime podman --mode basic --env-file "$TEST_DIR/basic.env" >/dev/null

cat "$TEST_DIR/basic.env" >"$TEST_DIR/full.env"
cat >>"$TEST_DIR/full.env" <<EOF
GEMMA_MODEL_DIR=$TEST_DIR/models/gemma
GEMMA_GGUF_FILE=gemma.gguf
MING3_TTS_SOURCE_DIR=$TEST_DIR/models/ming-source
MING3_TTS_MODEL_DIR=$TEST_DIR/models/ming
QWEN3_TTS_SOURCE_DIR=$TEST_DIR/models/qwen-source
QWEN3_TTS_MODEL_DIR=$TEST_DIR/models/qwen
PODMAN_GEMMA_GPU_DEVICE=nvidia.com/gpu=0
PODMAN_MING_GPU_DEVICE=nvidia.com/gpu=1
PODMAN_QWEN_GPU_DEVICE=nvidia.com/gpu=2
EOF

PATH="$TEST_DIR/bin:$PATH" "$ROOT_DIR/scripts/deployment-preflight.sh" \
  --runtime podman --mode full --env-file "$TEST_DIR/full.env" >/dev/null

sed 's#PODMAN_MING_GPU_DEVICE=nvidia.com/gpu=1#PODMAN_MING_GPU_DEVICE=nvidia.com/gpu=all#' \
  "$TEST_DIR/full.env" >"$TEST_DIR/invalid.env"
if PATH="$TEST_DIR/bin:$PATH" "$ROOT_DIR/scripts/deployment-preflight.sh" \
  --runtime podman --mode full --env-file "$TEST_DIR/invalid.env" >/dev/null 2>&1; then
  printf 'Expected explicit-GPU validation to reject nvidia.com/gpu=all.\n' >&2
  exit 1
fi

printf 'Deployment preflight tests passed (basic, full CDI, and all-GPU rejection).\n'

preflight() {
  PATH="$TEST_DIR/bin:$PATH" "$ROOT_DIR/scripts/deployment-preflight.sh" \
    --runtime podman --mode basic --env-file "$TEST_DIR/basic.env" "$@"
}

SAHAYA_TEST_PODMAN_VERSION=4.4.0 preflight >/dev/null
if SAHAYA_TEST_PODMAN_VERSION=4.3.1 preflight >"$TEST_DIR/error" 2>&1; then
  printf 'Expected the native launcher to reject Podman 4.3.\n' >&2
  exit 1
fi
grep -Fq 'native launcher requires 4.4+' "$TEST_DIR/error"
SAHAYA_TEST_PODMAN_VERSION=5.2.0 preflight --quadlet >/dev/null
if SAHAYA_TEST_PODMAN_VERSION=5.1.2 preflight --quadlet >"$TEST_DIR/error" 2>&1; then
  printf 'Expected Quadlet to reject Podman 5.1.\n' >&2
  exit 1
fi
grep -Fq 'Quadlet units require 5.2+' "$TEST_DIR/error"
if SAHAYA_TEST_CGROUPS=v1 preflight --quadlet >"$TEST_DIR/error" 2>&1; then
  printf 'Expected Quadlet to reject cgroup v1.\n' >&2
  exit 1
fi
grep -Fq 'rootless Quadlet requires cgroup v2' "$TEST_DIR/error"

export SAHAYA_TEST_TRACE="$TEST_DIR/podman.log"
export SAHAYA_TEST_DATA="$TEST_DIR/data"
export SAHAYA_TEST_CHMOD=$(command -v chmod)
cat >"$TEST_DIR/bin/chmod" <<'EOF'
#!/usr/bin/env bash
for arg in "$@"; do
  case "$arg" in
    "$SAHAYA_TEST_DATA/app"|"$SAHAYA_TEST_DATA/postgres") exit 1 ;;
  esac
done
exec "$SAHAYA_TEST_CHMOD" "$@"
EOF
chmod +x "$TEST_DIR/bin/chmod"

launcher() {
  PATH="$TEST_DIR/bin:$PATH" "$ROOT_DIR/deploy/podman/sahaya-podman" \
    --mode "$1" --env-file "$TEST_DIR/$2.env" "${@:3}"
}

launcher basic basic start >/dev/null
grep -q '^run .*--name sahaya-app .*--replace ' "$SAHAYA_TEST_TRACE"
grep -Fq -- '--health-cmd wget -q -O /dev/null http://127.0.0.1:3000/api/health --health-interval 15s' "$SAHAYA_TEST_TRACE"
cat >"$TEST_DIR/bin/timeout" <<'EOF'
#!/bin/sh
shift
exec "$@"
EOF
chmod +x "$TEST_DIR/bin/timeout"
cp "$TEST_DIR/basic.env" "$TEST_DIR/guided.env"
cat >>"$TEST_DIR/guided.env" <<EOF
SAHAYA_LOCAL_GEMMA=true
GEMMA_GGUF_PATH=$TEST_DIR/models/gemma/gemma.gguf
GEMMA_GPU_DEVICE=GPU-12345678-0000-0000-0000-000000000001
PODMAN_GEMMA_GPU_DEVICE=nvidia.com/gpu=0
LLAMA_CPP_IMAGE=local-test-image
OPENAI_API_KEY=do-not-log-this
OPENAI_MODELS=gemma-test
EOF
: >"$SAHAYA_TEST_TRACE"
if SAHAYA_RESUME_RUNNING=true SAHAYA_TEST_GPU_OUTPUT='GPU 0: fixture (UUID: GPU-12345678-0000-0000-0000-000000000002)' \
  launcher basic guided start >"$TEST_DIR/error" 2>&1; then
  printf 'Expected startup to refuse a container with the wrong GPU.\n' >&2
  exit 1
fi
grep -Fq 'different allocation' "$TEST_DIR/error"
! grep -q -- ' --detach ' "$SAHAYA_TEST_TRACE"
SAHAYA_RESUME_RUNNING=true SAHAYA_TEST_GPU_OUTPUT='GPU 0: fixture (UUID: GPU-12345678-0000-0000-0000-000000000001)' \
  launcher basic guided start >/dev/null
grep -Fq -- '--network none --device nvidia.com/gpu=0 --env NVIDIA_VISIBLE_DEVICES=void' "$SAHAYA_TEST_TRACE"
grep -Fq -- '--name sahaya-llama-gemma' "$SAHAYA_TEST_TRACE"
! grep -Fq -- 'do-not-log-this' "$SAHAYA_TEST_TRACE"

cat "$TEST_DIR/full.env" >"$TEST_DIR/multi.env"
cat >>"$TEST_DIR/multi.env" <<'EOF'
SAHAYA_VOICE_MANAGED=true
MING3_TTS_DEVICE=cpu
SAHAYA_MING_COUNT=2
SAHAYA_QWEN_COUNT=2
PODMAN_QWEN_GPU_DEVICES=nvidia.com/gpu=2,nvidia.com/gpu=0
SAHAYA_QWEN_MEMORY_FRACTIONS=0.24,unset
EOF
: >"$SAHAYA_TEST_TRACE"
launcher tts multi start >/dev/null
grep -Eq -- '--name sahaya-ming3-tts-2 .*--network-alias ming3-tts-2 .*--env MING3_TTS_EMBEDDING_ROOT=/tmp/ming-embeddings .*:/app/data:ro,z' "$SAHAYA_TEST_TRACE"
grep -Eq -- '--name sahaya-qwen3-tts .*--device nvidia.com/gpu=2 .*--env QWEN3_TTS_GPU_MEMORY_FRACTION=0.24' "$SAHAYA_TEST_TRACE"
grep -Eq -- '--name sahaya-qwen3-tts-2 .*--device nvidia.com/gpu=0 .*--env QWEN3_TTS_GPU_MEMORY_FRACTION= ' "$SAHAYA_TEST_TRACE"
SAHAYA_TEST_RUNNING_NAMES=$'sahaya-ming3-tts-2\nsahaya-qwen3-tts-2\nother-qwen3-tts-2' launcher tts multi stop >/dev/null
grep -Fxq 'stop --ignore sahaya-ming3-tts-2' "$SAHAYA_TEST_TRACE"
grep -Fxq 'stop --ignore sahaya-qwen3-tts-2' "$SAHAYA_TEST_TRACE"
! grep -Fq 'stop --ignore other-qwen3-tts-2' "$SAHAYA_TEST_TRACE"

ming_a=MIG-12345678-0000-0000-0000-000000000001
ming_b=MIG-12345678-0000-0000-0000-000000000002
cp "$TEST_DIR/full.env" "$TEST_DIR/parent-ming.env"
cat >>"$TEST_DIR/parent-ming.env" <<ENV
SAHAYA_LOCAL_QWEN=false
SAHAYA_MING_COUNT=2
MING3_GPU_DEVICES=$ming_a,$ming_b
PODMAN_MING_GPU_DEVICE=nvidia.com/gpu=0
PODMAN_MING_GPU_DEVICES=nvidia.com/gpu=0,nvidia.com/gpu=0
PODMAN_MING_PARENT_MIG_UUIDS=$ming_a,$ming_b
ENV
cat >"$TEST_DIR/bin/mig-binding" <<'EOF'
#!/usr/bin/env bash
case "$3:$4" in
  *0001:nvidia.com/gpu=0) minors=42:43 ;;
  *0002:nvidia.com/gpu=0) minors=44:45 ;;
  *) exit 1 ;;
esac
printf '%s\n' "--device=/dev/nvidia-caps/nvidia-cap${minors%:*}" "--device=/dev/nvidia-caps/nvidia-cap${minors#*:}" \
  "--cap-drop=MKNOD" "--env=CUDA_VISIBLE_DEVICES=$3" "--env=SAHAYA_MIG_BINDING=8:$minors"
EOF
chmod +x "$TEST_DIR/bin/mig-binding"
: >"$SAHAYA_TEST_TRACE"
if SAHAYA_DEPLOY_PYTHON="$TEST_DIR/bin/mig-binding" SAHAYA_TEST_MIG_UNSAFE=true \
  launcher tts parent-ming start >"$TEST_DIR/error" 2>&1; then
  printf '%s\n' 'Expected parent CDI isolation failure to stop Ming startup.' >&2
  exit 1
fi
grep -Fq 'Ming 1 parent CDI preflight failed' "$TEST_DIR/error"
if grep -q '^run --detach ' "$SAHAYA_TEST_TRACE"; then exit 1; fi
: >"$SAHAYA_TEST_TRACE"
SAHAYA_DEPLOY_PYTHON="$TEST_DIR/bin/mig-binding" launcher tts parent-ming start >/dev/null
grep -Eq "^run --rm .*--env=CUDA_VISIBLE_DEVICES=$ming_a .*--verify-ming-mig $ming_a$" "$SAHAYA_TEST_TRACE"
grep -Eq "^run --rm .*--env=CUDA_VISIBLE_DEVICES=$ming_b .*--verify-ming-mig $ming_b$" "$SAHAYA_TEST_TRACE"
grep -Eq "^run --detach .*--name sahaya-ming3-tts .*--device nvidia.com/gpu=0 .*--env=CUDA_VISIBLE_DEVICES=$ming_a " "$SAHAYA_TEST_TRACE"
grep -Eq "^run --detach .*--name sahaya-ming3-tts-2 .*--device nvidia.com/gpu=0 .*--env=CUDA_VISIBLE_DEVICES=$ming_b " "$SAHAYA_TEST_TRACE"

: >"$SAHAYA_TEST_TRACE"
launcher basic basic start >/dev/null
touch "$TEST_DIR/data/app/existing-classroom"
SAHAYA_TEST_EXISTING=true launcher basic basic start >/dev/null
test -f "$TEST_DIR/data/app/existing-classroom"
test "$(grep -c '^run .*--name sahaya-app ' "$SAHAYA_TEST_TRACE")" -eq 2

: >"$SAHAYA_TEST_TRACE"
SAHAYA_TEST_EXISTING=true launcher basic basic restart
test "$(grep '^restart ' "$SAHAYA_TEST_TRACE")" = 'restart sahaya-app'

printf '%s\n' 'SAHAYA_WITH_POSTGRES=true' 'SAHAYA_WITH_VIDEO=true' >>"$TEST_DIR/full.env"
: >"$SAHAYA_TEST_TRACE"
SAHAYA_TEST_EXISTING=true launcher full full restart
test "$(grep '^restart ' "$SAHAYA_TEST_TRACE")" = "$(printf '%s\n' \
  'restart sahaya-postgres' 'restart sahaya-llama-gemma' 'restart sahaya-ming3-tts' \
  'restart sahaya-qwen3-tts' 'restart sahaya-render' 'restart sahaya-app')"

cat >"$TEST_DIR/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
printf 'systemctl %s\n' "$*" >> "$SAHAYA_TEST_TRACE"
EOF
printf '%s\n' '#!/bin/sh' 'printf "yes\n"' >"$TEST_DIR/bin/loginctl"
chmod +x "$TEST_DIR/bin/systemctl" "$TEST_DIR/bin/loginctl"
XDG_CONFIG_HOME="$TEST_DIR/config" launcher basic basic quadlet-install >/dev/null
test -f "$TEST_DIR/config/containers/systemd/sahaya/sahaya-app.container"
test -f "$TEST_DIR/data/app/existing-classroom"
grep -Fxq 'systemctl --user start sahaya-app.service' "$SAHAYA_TEST_TRACE"

printf 'Podman minimum versions and mocked start, restart and Quadlet installation passed.\n'

cat "$TEST_DIR/basic.env" >"$TEST_DIR/limited.env"
cat >>"$TEST_DIR/limited.env" <<'EOF'
SAHAYA_PODMAN_RUNTIME=runc
SAHAYA_MEMORY_LIMIT=2g
SAHAYA_PIDS_LIMIT=512
MING3_TTS_BASE_URL=https://ming.example.test
QWEN3_TTS_BASE_URL=
RENDER_SERVICE_URL=https://render.example.test
NEXT_PUBLIC_ENABLE_VIDEO_EXPORT=true
NEXT_PUBLIC_FEATURE_DETERMINISTIC_INTERACTIVES=
EOF

: >"$SAHAYA_TEST_TRACE"
launcher basic limited start >/dev/null
app_run=$(grep '^--runtime runc run ' "$SAHAYA_TEST_TRACE")
[[ "$app_run" == *'--memory=2g --pids-limit=512 '* ]]
[[ "$app_run" == *'--env QWEN3_TTS_BASE_URL=http://qwen3-tts:8771 '* ]]
[[ "$app_run" != *'--env MING3_TTS_BASE_URL='* && "$app_run" != *'--env RENDER_SERVICE_URL='* ]]
launcher basic limited build
grep -Eq '^--runtime runc build .*--build-arg NEXT_PUBLIC_ENABLE_VIDEO_EXPORT=true --build-arg NEXT_PUBLIC_FEATURE_DETERMINISTIC_INTERACTIVES= ' "$SAHAYA_TEST_TRACE"
launcher basic basic build
grep -Eq '^build --tag localhost/sahaya-app:local ' "$SAHAYA_TEST_TRACE"

XDG_CONFIG_HOME="$TEST_DIR/config" launcher basic limited quadlet-install >/dev/null
unit="$TEST_DIR/config/containers/systemd/sahaya/sahaya-app.container"
grep -Fxq 'GlobalArgs=--runtime=runc' "$unit"
grep -Fxq "Volume=$TEST_DIR/data/app:/app/data:U,z" "$unit"
grep -Fxq 'Notify=healthy' "$unit"
grep -Fxq 'PodmanArgs=--memory=2g --pids-limit=512' "$unit"
grep -Fxq 'Environment=QWEN3_TTS_BASE_URL=http://qwen3-tts:8771' "$unit"
! grep -q '^Environment=\(MING3_TTS_BASE_URL\|RENDER_SERVICE_URL\)=' "$unit"

printf '%s\n' 'SAHAYA_CPU_LIMIT=1.5' >>"$TEST_DIR/limited.env"
: >"$SAHAYA_TEST_TRACE"
if launcher basic limited start >"$TEST_DIR/error" 2>&1; then
  printf '%s\n' 'Expected startup to fail when the CPU controller was not delegated.' >&2
  exit 1
fi
grep -Fq "requires cgroup v2 and the 'cpu' controller" "$TEST_DIR/error"
! grep -q ' run ' "$SAHAYA_TEST_TRACE"

SAHAYA_TEST_CONTROLLERS='cpu memory pids' launcher basic limited start >/dev/null
grep -q -- '--cpus=1.5 --memory=2g --pids-limit=512' "$SAHAYA_TEST_TRACE"
if SAHAYA_TEST_CGROUPS=v1 launcher basic limited preflight >"$TEST_DIR/error" 2>&1; then exit 1; fi
grep -Fq "requires cgroup v2 and the 'memory' controller" "$TEST_DIR/error"

printf '%s\n' 'SAHAYA_CPU_LIMIT=0' >>"$TEST_DIR/limited.env"
if launcher basic limited preflight >"$TEST_DIR/error" 2>&1; then exit 1; fi
grep -Fq 'SAHAYA_CPU_LIMIT must be a positive core count' "$TEST_DIR/error"

printf '%s\n' 'SAHAYA_CPU_LIMIT=' 'SAHAYA_PODMAN_RUNTIME=missing-runtime' >>"$TEST_DIR/limited.env"
if launcher basic limited preflight >"$TEST_DIR/error" 2>&1; then exit 1; fi
grep -Fq 'Podman info failed with the selected runtime' "$TEST_DIR/error"

printf '%s\n' 'SAHAYA_WITH_VIDEO=true' >>"$TEST_DIR/basic.env"
if SAHAYA_TEST_CONTROLLERS=pids launcher basic basic preflight >"$TEST_DIR/error" 2>&1; then exit 1; fi
grep -Fq "requires cgroup v2 and the 'memory' controller" "$TEST_DIR/error"
if XDG_CONFIG_HOME="$TEST_DIR/config" launcher basic basic quadlet-install >"$TEST_DIR/error" 2>&1; then exit 1; fi
grep -Fq 'Quadlet does not manage the bundled renderer or PostgreSQL' "$TEST_DIR/error"

printf '%s\n' 'Runtime override, delegation checks, public build and endpoint propagation passed.'

printf '%s\n' 'RENDER_CHUNK_EXECUTION=true' 'RENDER_CHUNK_WORKERS=2' >>"$TEST_DIR/basic.env"
launcher basic basic start >/dev/null
renderer_run=$(grep '^run .*--name sahaya-render ' "$SAHAYA_TEST_TRACE")
[[ "$renderer_run" == *'--cap-add NET_ADMIN --memory 8g'* ]]
[[ "$renderer_run" == *'--env RENDER_CHUNK_EXECUTION=true --env RENDER_CHUNK_WORKERS=2 '* ]]
[[ "$renderer_run" != *'--env-file '* ]]
printf '%s\n' 'Native renderer receives its supported configuration without app credentials.'

cat >"$TEST_DIR/profile-site.env" <<ENV
SAHAYA_DATA_DIR=$TEST_DIR/data
SAHAYA_HTTP_PORT=3099
SAHAYA_WITH_POSTGRES=false
SAHAYA_WITH_VIDEO=false
SAHAYA_MEMORY_LIMIT=2g
RENDER_CHUNK_EXECUTION=true
MING3_TTS_BASE_URL=https://ming.example.test
LLM_ROUTER_PRIMARY_MODEL=openai:primary
LLM_ROUTER_PRIMARY_BASE_URL=https://primary.example.test/v1
LLM_ROUTER_PRIMARY_API_KEY=test-only
LLM_ROUTER_FALLBACK_MODEL=openai:fallback
LLM_ROUTER_FALLBACK_BASE_URL=http://fallback.example.test/v1
LLM_ROUTER_FALLBACK_LOCAL=true
NEXT_PUBLIC_FEATURE_VOICE_CLONING=false
NEXT_PUBLIC_PRO_WORKBENCH_ENABLED=true
TTS_OPENAI_ENABLED=false
ENV
profile_config="$TEST_DIR/profile.env"
prepare_profile() {
  node "$ROOT_DIR/scripts/prepare-deployment-env.mjs" "$TEST_DIR/profile-site.env" "$1"
}
if prepare_profile "$TEST_DIR/profile-site.env" >/dev/null 2>&1; then exit 1; fi
cp "$TEST_DIR/profile-site.env" "$TEST_DIR/hand-maintained.env"
if prepare_profile "$TEST_DIR/hand-maintained.env" >/dev/null 2>&1; then exit 1; fi
cmp "$TEST_DIR/hand-maintained.env" "$TEST_DIR/profile-site.env"
prepare_profile "$profile_config" >/dev/null
prepare_profile "$profile_config" >/dev/null

node --env-file="$profile_config" --input-type=module - "$profile_config" <<'JS'
import assert from 'node:assert/strict';
import { statSync } from 'node:fs';
assert.equal(statSync(process.argv[2]).mode & 0o777, 0o600);
assert.equal(process.env.NEXT_PUBLIC_FEATURE_VOICE_CLONING, 'true');
assert.equal(process.env.NEXT_PUBLIC_FEATURE_CLASSROOM_CHAT, 'false');
assert.equal(process.env.OPENMAIC_ENABLE_COURSE_NARRATION_SWITCHING, 'true');
assert.equal(process.env.LLM_ROUTER_ENABLED, 'true');
assert.equal(process.env.NEXT_PUBLIC_PRO_WORKBENCH_ENABLED, undefined);
assert.equal(process.env.TTS_OPENAI_ENABLED, undefined);
assert.equal(process.env.ASSET_COLLECTION_ENABLED, undefined);
assert.equal(process.env.SAHAYA_WITH_VIDEO, 'false');
assert.equal(process.env.RENDER_CHUNK_EXECUTION, 'true');
assert.equal(process.env.MING3_TTS_BASE_URL, 'https://ming.example.test');
assert.equal(process.env.LLM_ROUTER_PRIMARY_API_KEY, 'test-only');
JS
native_flags=$(node "$ROOT_DIR/scripts/export-deployment-features.mjs" build "$profile_config")
grep -Fxq 'NEXT_PUBLIC_ENABLE_VIDEO_EXPORT=true' <<<"$native_flags"
grep -Fxq '# NEXT_PUBLIC_PRO_WORKBENCH_ENABLED= (unset)' <<<"$native_flags"
[[ "$native_flags" != *test-only* && "$native_flags" != *MING3_TTS_BASE_URL* ]]

: >"$SAHAYA_TEST_TRACE"
launcher basic profile build
launcher basic profile start >/dev/null
grep -E '^build ' "$SAHAYA_TEST_TRACE" | grep -Fq -- '--build-arg NEXT_PUBLIC_FEATURE_VOICE_CLONING=true'
if grep -Eq '^build .*NEXT_PUBLIC_PRO_WORKBENCH_ENABLED=' "$SAHAYA_TEST_TRACE"; then exit 1; fi
grep -Eq "^run .*--env-file $profile_config .*--memory=2g " "$SAHAYA_TEST_TRACE"
XDG_CONFIG_HOME="$TEST_DIR/config" launcher basic profile quadlet-install >/dev/null
quadlet_env="$(cd "$(dirname "$profile_config")" && pwd)/$(basename "$profile_config")"
grep -Fxq "EnvironmentFile=\"$quadlet_env\"" "$unit"
if grep -q 'test-only' "$unit"; then exit 1; fi

printf '%s\n' 'The reconciled environment reaches native, Podman build and runtime, and Quadlet paths.'

cat >"$TEST_DIR/gateway-site.env" <<ENV
SAHAYA_DATA_DIR=$TEST_DIR/data
SAHAYA_LLM_MODE=gateway
SAHAYA_JOIN_LLM_NETWORK=true
OPENAI_BASE_URL=http://sahaya-llm-gateway:8000/v1
OPENAI_MODELS=Qwen/Qwen3.8-27B-FP8
DEFAULT_MODEL=openai:Qwen/Qwen3.8-27B-FP8
OPENAI_API_KEY=synthetic-test-value
ENV
node "$ROOT_DIR/scripts/prepare-deployment-env.mjs" "$TEST_DIR/gateway-site.env" "$TEST_DIR/gateway.env" >/dev/null
: >"$SAHAYA_TEST_TRACE"
SAHAYA_TEST_EXISTING=true launcher basic gateway start >/dev/null
grep -Eq '^run .*--network sahaya-llm ' "$SAHAYA_TEST_TRACE"
grep -Fxq 'LLM_ROUTER_ENABLED=true' "$TEST_DIR/gateway.env"
if grep -Eq '^LLM_ROUTER_(PRIMARY|SECONDARY|FALLBACK)_MODEL=' "$TEST_DIR/gateway.env"; then exit 1; fi

startup_gateway_env() {
  local profile=$1 model=$2 instance=$3 join_network=$4
  local url="http://$instance-llm-gateway:18000/v1"
  if [[ "$join_network" == false ]]; then url=https://inference.example.test/v1; fi
  cat >"$TEST_DIR/startup-gateway.env" <<ENV
SAHAYA_DATA_DIR=$TEST_DIR/data
SAHAYA_INSTANCE=$instance
SAHAYA_LLM_MODE=gateway
SAHAYA_LLM_PROFILE=$profile
SAHAYA_JOIN_LLM_NETWORK=$join_network
SAHAYA_LOCAL_MING=false
SAHAYA_LOCAL_QWEN=false
OPENAI_BASE_URL=$url
OPENAI_MODELS=$model
DEFAULT_MODEL=openai:$model
OPENAI_API_KEY=synthetic-test-value
ENV
  : >"$SAHAYA_TEST_TRACE"
}

while read -r profile model instance; do
  startup_gateway_env "$profile" "$model" "$instance" true
  SAHAYA_TEST_NETWORK_EXISTS=true launcher tts startup-gateway start >/dev/null
  grep -Eq "^run .*--name $instance-app .*--network $instance-llm " "$SAHAYA_TEST_TRACE"
done <<'PROFILES'
production Qwen/Qwen3.8-27B-FP8 sahaya
tyrone-t4 Qwen/Qwen3-4B-Instruct-2507 tyrone-qwen
gemma-mtp google/gemma-4-12B-it-qat-w4a16-ct sahaya
tyrone-gemma-t4 google/gemma-4-12B-it-qat-w4a16-ct tyrone-gemma
PROFILES

startup_gateway_env production example/external-model sahaya false
SAHAYA_TEST_NETWORK_EXISTS=false launcher tts startup-gateway start >/dev/null
grep -Eq '^run .*--name sahaya-app ' "$SAHAYA_TEST_TRACE"
if grep -Eq '^run .*--network sahaya-llm ' "$SAHAYA_TEST_TRACE"; then exit 1; fi

reject_gateway_start() {
  if SAHAYA_TEST_NETWORK_EXISTS=true launcher tts startup-gateway start >"$TEST_DIR/error" 2>&1; then
    printf 'Expected application startup to reject this gateway configuration.\n' >&2
    exit 1
  fi
  grep -Fq "$1" "$TEST_DIR/error"
  if grep -q '^run ' "$SAHAYA_TEST_TRACE"; then exit 1; fi
}

startup_gateway_env gemma-mtp Qwen/Qwen3.8-27B-FP8 sahaya true
reject_gateway_start 'does not match the pinned serving profile'
startup_gateway_env tyrone-t4 Qwen/Qwen3-4B-Instruct-2507 sahaya true
reject_gateway_start 'requires an isolated deployment instance'
startup_gateway_env tyrone-gemma-t4 google/gemma-4-12B-it-qat-w4a16-ct sahaya true
reject_gateway_start 'requires an isolated deployment instance'
printf '%s\n' 'Application startup validates all managed gateway profiles and accepts external model IDs.'

: >"$SAHAYA_TEST_TRACE"
launcher tts full models-build
if grep -Eq '^pull .*llama|^build .*sahaya-app' "$SAHAYA_TEST_TRACE"; then exit 1; fi
grep -Eq '^build .*sahaya-ming3-tts' "$SAHAYA_TEST_TRACE"
grep -Eq '^build .*sahaya-qwen3-tts' "$SAHAYA_TEST_TRACE"
printf '%s\n' 'The gateway preserves the HPC profile without legacy model tiers, and the TTS mode omits Gemma.'

enhance_dir="$TEST_DIR/models/resemble"
mkdir -p "$enhance_dir/ds/G/default"
touch "$enhance_dir/hparams.yaml" "$enhance_dir/ds/G/latest" "$enhance_dir/ds/G/default/mp_rank_00_model_states.pt"
cp "$TEST_DIR/gateway.env" "$TEST_DIR/enhance.env"
cat >>"$TEST_DIR/enhance.env" <<ENV
SAHAYA_WITH_ENHANCEMENT=true
SAHAYA_ENHANCE_MODEL_DIR=$enhance_dir
PODMAN_ENHANCE_GPU_DEVICE=nvidia.com/gpu=2
ENV
: >"$SAHAYA_TEST_TRACE"
launcher basic enhance build
SAHAYA_TEST_EXISTING=true launcher basic enhance start >/dev/null
grep -Eq '^build .*--target runner-enhance --build-arg APP_BASE_IMAGE=node:22.22.3-bookworm-slim ' "$SAHAYA_TEST_TRACE"
grep -Eq '^run .*--device nvidia.com/gpu=2 .*:/models/resemble-enhance:ro,z ' "$SAHAYA_TEST_TRACE"
SAHAYA_TEST_NETWORK_EXISTS=true XDG_CONFIG_HOME="$TEST_DIR/config" launcher basic enhance quadlet-install >/dev/null
grep -Fxq 'AddDevice=nvidia.com/gpu=2' "$unit"
grep -Fxq 'Network=sahaya-llm' "$unit"
if grep -q 'SecurityLabelDisable=true' "$unit"; then exit 1; fi
printf '%s\n' 'Podman and Quadlet select the dedicated enhancement runtime and read-only checkpoint.'

PATH="$TEST_DIR/bin:$PATH" SAHAYA_TEST_RUNNING_NAMES=sahaya-vllm-1 \
  "$ROOT_DIR/deploy/podman/sahaya-podman" --env-file "$TEST_DIR/basic.env" \
  backup "$TEST_DIR/backup.tgz" >/dev/null
tar -tzf "$TEST_DIR/backup.tgz" >/dev/null
if PATH="$TEST_DIR/bin:$PATH" SAHAYA_TEST_RUNNING_NAMES=sahaya-ming3-tts \
  "$ROOT_DIR/deploy/podman/sahaya-podman" --env-file "$TEST_DIR/basic.env" \
  backup "$TEST_DIR/unsafe-backup.tgz" 2>"$TEST_DIR/backup-error"; then
  printf 'Expected backup to reject a running data writer.\n' >&2
  exit 1
fi
grep -q 'Stop the app, Ming and PostgreSQL' "$TEST_DIR/backup-error"
printf 'App backup permits the independent LLM stack and rejects running data writers.\n'
