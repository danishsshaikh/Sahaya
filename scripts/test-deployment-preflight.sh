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
case "${1:-}" in
  --version) echo "podman version ${SAHAYA_TEST_PODMAN_VERSION:-5.4.0}" ;;
  info) echo "${SAHAYA_TEST_CGROUPS:-v2}" ;;
  compose) exit 1 ;;
  container|network) [[ ${2:-} != exists || ${SAHAYA_TEST_EXISTING:-false} == true ]] ;;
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
