#!/usr/bin/env bash
set -uo pipefail

ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
RUNTIME=auto
MODE=basic
QUADLET=false
MODELS_ONLY=false
ENV_FILE="$ROOT_DIR/.env"
DATA_DIR=
errors=0
warnings=0

usage() {
  printf '%s\n' \
    'Usage: scripts/deployment-preflight.sh [options]' \
    '' \
    '  --runtime auto|docker|podman' \
    '  --mode basic|ming|tts|gemma-ming|full' \
    '  --quadlet             Check rootless Quadlet requirements' \
    '  --env-file PATH' \
    '  --models-only        Check independent model service deployment' \
    '  --data-dir PATH      Check an alternate Podman data root' \
    '' \
    'This command is read-only: it does not pull images, download models, change' \
    'GPU permissions, create containers, or print credential values.'
}

while (($#)); do
  case "$1" in
    --runtime)
      RUNTIME=${2:-}
      shift 2
      ;;
    --mode)
      MODE=${2:-}
      shift 2
      ;;
    --quadlet)
      QUADLET=true
      shift
      ;;
    --env-file)
      ENV_FILE=${2:-}
      shift 2
      ;;
    --models-only)
      MODELS_ONLY=true
      shift
      ;;
    --data-dir)
      DATA_DIR=${2:-}
      shift 2
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      printf 'ERROR: unknown option: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$MODE" in
  basic | ming | tts | gemma-ming | full) ;;
  *)
    printf 'ERROR: unsupported mode %s\n' "$MODE" >&2
    exit 2
    ;;
esac

ok() { printf 'OK: %s\n' "$1"; }
warn() {
  printf 'WARN: %s\n' "$1"
  warnings=$((warnings + 1))
}
fail() {
  printf 'ERROR: %s\n' "$1" >&2
  errors=$((errors + 1))
}

source "$ROOT_DIR/deploy/podman/options.sh"

resolve_path() {
  if [[ "$1" == /* ]]; then printf '%s' "$1"; else printf '%s/%s' "$ROOT_DIR" "${1#./}"; fi
}

require_env() {
  local key=$1
  if [[ -z $(env_value "$key") ]]; then
    fail "$key is required for this configuration."
  else
    ok "$key is configured (value hidden)."
  fi
}

check_remote_key() {
  local key=$1 base_url=$2
  if [[ -n $(env_value "$key") ]]; then
    ok "$key is configured (value hidden)."
  elif [[ "$base_url" == https://integrate.api.nvidia.com/* ]]; then
    fail "$key is required by the configured NVIDIA hosted API endpoint."
  else
    warn "$key is empty; confirm that this non-local endpoint is intentionally keyless."
  fi
}

require_dir() {
  local label=$1 path=$2
  if [[ ! -d "$path" ]]; then
    fail "$label directory does not exist: $path"
  elif [[ ! -r "$path" ]]; then
    fail "$label directory is not readable: $path"
  else
    ok "$label directory is readable: $path"
  fi
}

if [[ ! -f "$ENV_FILE" ]]; then
  fail "environment file not found: $ENV_FILE (copy .env.example to .env first)"
else
  ok "environment file found: $ENV_FILE"
fi

if [[ "$RUNTIME" == auto ]]; then
  if command -v podman >/dev/null 2>&1; then
    RUNTIME=podman
  elif command -v docker >/dev/null 2>&1; then
    RUNTIME=docker
  else
    fail 'neither Podman nor Docker is installed'
  fi
fi

if [[ "$QUADLET" == true && "$RUNTIME" != podman ]]; then
  fail 'Quadlet requires the Podman runtime.'
fi
if [[ "$QUADLET" == true && -n $(env_value PODMAN_MING_PARENT_MIG_UUIDS) ]]; then
  fail 'Ming assignments through a parent CDI entry require the guided Podman launcher and its MIG isolation checks.'
fi

case "$RUNTIME" in
  podman)
    if command -v podman >/dev/null 2>&1; then
      podman_version_text=$(podman --version 2>/dev/null || true)
      podman_version=$(grep -Eo '[0-9]+\.[0-9]+(\.[0-9]+)?' <<<"$podman_version_text" | head -n 1 || true)
      if [[ -z "$podman_version" ]]; then
        fail 'Podman version could not be determined.'
      else
        podman_major=${podman_version%%.*}
        podman_minor=${podman_version#*.}
        podman_minor=${podman_minor%%.*}
        if [[ "$QUADLET" == true ]] && ((podman_major < 5 || (podman_major == 5 && podman_minor < 2))); then
          fail "Podman $podman_version is too old; Sahaya's Quadlet units require 5.2+ for NetworkAlias."
        elif ((podman_major < 4 || (podman_major == 4 && podman_minor < 4))); then
          fail "Podman $podman_version is too old; Sahaya's native launcher requires 4.4+."
        else
          ok "Podman found: $podman_version_text"
        fi
      fi
      if ! load_podman_options; then exit 1; fi
      if ! host_info=$(podman_with_runtime info --format '{{.Host.CgroupsVersion}}|{{.Host.Security.Rootless}}|{{.Host.OCIRuntime.Path}}|{{range .Host.CgroupControllers}}{{.}} {{end}}' 2>/dev/null); then
        printf '%s\n' 'Podman info failed with the selected runtime. Check the rootless host configuration and SAHAYA_PODMAN_RUNTIME.' >&2
        exit 1
      fi
      IFS='|' read -r cgroups rootless oci_runtime controllers <<<"$host_info"
      ok "Podman reports OCI runtime $oci_runtime (rootless: $rootless)."
      if [[ -n $(env_value PODMAN_MING_PARENT_MIG_UUIDS) && ( "$rootless" != true || "$cgroups" != v2 ) ]]; then
        fail 'Ming assignments through a parent CDI entry require rootless Podman with cgroup v2.'
      fi
      if [[ ( "$MODE" != basic || $(env_value SAHAYA_WITH_ENHANCEMENT) == true ) && $(env_value PODMAN_KEEP_GROUPS) == true && "${oci_runtime##*/}" != crun ]]; then
        fail 'PODMAN_KEEP_GROUPS=true requires crun. Confirm the configured runtime and host-approved device access.'
      fi
      if [[ "$QUADLET" == true ]]; then
        [[ "$rootless" == true ]] || fail 'Quadlet requires rootless Podman.'
        if [[ $(env_value SAHAYA_WITH_VIDEO) == true || $(env_value SAHAYA_WITH_POSTGRES) == true ]]; then
          fail 'Quadlet does not manage the bundled renderer or PostgreSQL. Set SAHAYA_WITH_VIDEO and SAHAYA_WITH_POSTGRES to false and configure external endpoints, or use the native launcher.'
        fi
      elif [[ $(env_value SAHAYA_WITH_VIDEO) == true ]]; then
        if ! valid_podman_memory "$(env_value RENDER_SERVICE_MEMORY_LIMIT 8g)" RENDER_SERVICE_MEMORY_LIMIT; then exit 1; fi
        PODMAN_APP_CONTROLLERS+=(memory)
      fi
      for controller in ${PODMAN_APP_CONTROLLERS[@]+"${PODMAN_APP_CONTROLLERS[@]}"}; do
        if [[ "$cgroups" != v2 || " $controllers " != *" $controller "* ]]; then
          fail "A configured resource limit requires cgroup v2 and the '$controller' controller. Check controller delegation before starting."
        else
          ok "cgroup v2 reports the '$controller' controller."
        fi
      done
      if [[ "$cgroups" == v2 ]]; then
        ok 'Podman uses cgroup v2 (required for Quadlet).'
      elif [[ "$QUADLET" == true ]]; then
        fail "Podman cgroup version is '${cgroups:-unknown}'; rootless Quadlet requires cgroup v2."
      else
        warn "Podman cgroup version is '${cgroups:-unknown}'; rootless Quadlet requires cgroup v2."
      fi
      if podman compose version >/dev/null 2>&1; then
        warn 'A Podman Compose provider exists, but Sahaya GPU startup uses native Podman/CDI instead.'
      else
        ok 'Podman Compose is not required by the Sahaya native Podman deployment.'
      fi
    else
      fail 'Podman was selected but is not installed'
    fi
    ;;
  docker)
    if command -v docker >/dev/null 2>&1; then
      ok "Docker found: $(docker --version 2>/dev/null || printf 'version unavailable')"
      compose_version_text=$(docker compose version --short 2>/dev/null || true)
      compose_version=$(grep -Eo '[0-9]+\.[0-9]+(\.[0-9]+)?' <<<"$compose_version_text" | head -n 1 || true)
      if [[ -z "$compose_version" ]]; then
        fail 'Docker Compose 2.24+ is required for the Docker deployment.'
      else
        compose_major=${compose_version%%.*}
        compose_minor=${compose_version#*.}
        compose_minor=${compose_minor%%.*}
        if ((compose_major < 2 || (compose_major == 2 && compose_minor < 24))); then
          fail "Docker Compose $compose_version is too old; optional env files require 2.24+."
        else
          ok "Docker Compose found: $compose_version"
        fi
      fi
      if ! docker buildx version >/dev/null 2>&1; then
        warn 'Docker Buildx is unavailable. Building with Compose requires BuildKit and a working Buildx plugin.'
      fi
    else
      fail 'Docker was selected but is not installed'
    fi
    ;;
  *)
    fail "runtime must be auto, docker, or podman (received: $RUNTIME)"
    ;;
esac

instance=$(env_value SAHAYA_INSTANCE sahaya)
[[ "$instance" =~ ^[a-z][a-z0-9-]{0,31}$ ]] || { fail 'Invalid SAHAYA_INSTANCE'; exit 1; }
data_dir=$(resolve_path "${DATA_DIR:-$(env_value SAHAYA_DATA_DIR "${XDG_DATA_HOME:-$HOME/.local/share}/$instance")}")
if [[ -e "$data_dir" && ! -w "$data_dir" ]]; then
  fail "persistent data directory is not writable: $data_dir"
else
  ok "persistent data directory is writable or can be created: $data_dir"
fi

port=$(env_value SAHAYA_HTTP_PORT 3000)
if ! [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] || ((port > 65535)); then
  fail "SAHAYA_HTTP_PORT must be a TCP port (received: $port)"
elif command -v ss >/dev/null 2>&1 && ss -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "(^|:)$port$"; then
  warn "TCP port $port is already listening; choose another SAHAYA_HTTP_PORT or verify it is Sahaya."
else
  ok "application port $port is not reported as busy."
fi

router_enabled=$(env_value LLM_ROUTER_ENABLED false)
llm_mode=$(env_value SAHAYA_LLM_MODE legacy)
if [[ "$MODELS_ONLY" == true ]]; then
  ok 'Application LLM configuration is checked on the app host.'
elif [[ "$llm_mode" == gateway ]]; then
  require_env OPENAI_BASE_URL
  require_env OPENAI_API_KEY
  if [[ $(env_value OPENAI_BASE_URL) == 'https://api.openai.com/'* ]]; then
    fail 'Configure the private vLLM gateway in OPENAI_BASE_URL.'
  fi
  gateway_model=$(env_value OPENAI_MODELS)
  if [[ -z "$gateway_model" || $(env_value DEFAULT_MODEL) != "openai:$gateway_model" ]]; then
    fail 'Set one gateway model and use the matching DEFAULT_MODEL=openai:<model>.'
  elif [[ $(env_value SAHAYA_JOIN_LLM_NETWORK) == true ]]; then
    # Keep these local gateway model IDs aligned with deploy/llm/stack.py.
    case "$(env_value SAHAYA_LLM_PROFILE production):$gateway_model" in
      production:Qwen/Qwen3.8-27B-FP8) ;;
      gemma-mtp:google/gemma-4-12B-it-qat-w4a16-ct) ;;
      tyrone-t4:Qwen/Qwen3-4B-Instruct-2507 | tyrone-gemma-t4:google/gemma-4-12B-it-qat-w4a16-ct)
        [[ "$instance" != sahaya ]] || fail 'The Tyrone profile requires an isolated deployment instance.' ;;
      *) fail 'The configured local gateway model does not match the pinned serving profile.' ;;
    esac
  fi
elif [[ "$llm_mode" != legacy ]]; then
  fail 'SAHAYA_LLM_MODE must be gateway or legacy.'
elif [[ "$router_enabled" == true ]]; then
  require_env LLM_ROUTER_PRIMARY_MODEL
  require_env LLM_ROUTER_PRIMARY_BASE_URL
  require_env LLM_ROUTER_FALLBACK_MODEL
  require_env LLM_ROUTER_FALLBACK_BASE_URL
  primary_local=$(env_value LLM_ROUTER_PRIMARY_LOCAL false)
  if [[ "$primary_local" != true ]]; then
    check_remote_key LLM_ROUTER_PRIMARY_API_KEY "$(env_value LLM_ROUTER_PRIMARY_BASE_URL)"
  fi
  fallback_local=$(env_value LLM_ROUTER_FALLBACK_LOCAL false)
  if [[ "$fallback_local" != true ]]; then
    check_remote_key LLM_ROUTER_FALLBACK_API_KEY "$(env_value LLM_ROUTER_FALLBACK_BASE_URL)"
  fi
  if [[ -n $(env_value LLM_ROUTER_SECONDARY_MODEL) ]]; then
    secondary_local=$(env_value LLM_ROUTER_SECONDARY_LOCAL false)
    secondary_base=$(env_value LLM_ROUTER_SECONDARY_BASE_URL "$(env_value LLM_ROUTER_PRIMARY_BASE_URL)")
    if [[ "$secondary_local" != true ]]; then
      if ! env_present LLM_ROUTER_SECONDARY_API_KEY; then
        ok 'LLM_ROUTER_SECONDARY_API_KEY is absent and will inherit the primary key.'
      elif [[ -z $(env_value LLM_ROUTER_SECONDARY_API_KEY) ]]; then
        warn 'LLM_ROUTER_SECONDARY_API_KEY is explicitly empty, so the secondary request is keyless.'
      else
        check_remote_key LLM_ROUTER_SECONDARY_API_KEY "$secondary_base"
      fi
    fi
  fi
else
  if [[ -z $(env_value OPENAI_API_KEY) && -z $(env_value ANTHROPIC_API_KEY) && -z $(env_value GOOGLE_API_KEY) ]]; then
    warn 'No common hosted LLM credential is configured and the Sahaya LLM router is disabled.'
  else
    ok 'At least one common hosted LLM credential is configured (value hidden).'
  fi
fi

needs_ming=false
needs_gemma=false
needs_qwen=false
needs_enhance=false
if [[ "$MODELS_ONLY" != true && $(env_value SAHAYA_WITH_ENHANCEMENT) == true ]]; then
  needs_enhance=true
  enhance_dir=$(resolve_path "$(env_value SAHAYA_ENHANCE_MODEL_DIR "$ROOT_DIR/.models/resemble-enhance/enhancer_stage2")")
  for file in hparams.yaml ds/G/latest ds/G/default/mp_rank_00_model_states.pt; do
    [[ -r "$enhance_dir/$file" ]] || fail "Resemble Enhance weights are incomplete: $file"
  done
fi
if [[ "$MODELS_ONLY" != true && "$RUNTIME" == podman ]]; then
  if [[ $(env_value SAHAYA_JOIN_LLM_NETWORK) == true ]]; then
    podman network exists "$instance-llm" || fail 'Start the same-host LLM stack before joining sahaya-llm.'
  fi
  if [[ $(env_value SAHAYA_JOIN_RENDER_NETWORK) == true && $(env_value SAHAYA_WITH_VIDEO) != true ]]; then
    podman network exists "$instance-render" || fail 'Start the separate renderer before joining sahaya-render.'
  fi
fi
case "$MODE" in
  ming) needs_ming=true ;;
  tts) needs_ming=true; needs_qwen=true ;;
  gemma-ming)
    needs_ming=true
    needs_gemma=true
    ;;
  full)
    needs_ming=true
    needs_gemma=true
    needs_qwen=true
    ;;
esac

[[ $(env_value SAHAYA_LOCAL_MING true) == true ]] || needs_ming=false
[[ $(env_value SAHAYA_LOCAL_QWEN true) == true ]] || needs_qwen=false
if [[ $(env_value SAHAYA_LOCAL_GEMMA false) == true ]]; then needs_gemma=true; fi
needs_enhance_gpu=$needs_enhance
needs_ming_gpu=$needs_ming
[[ $(env_value MING3_TTS_DEVICE cuda:0) != cpu ]] || needs_ming_gpu=false
[[ $(env_value RESEMBLE_ENHANCE_DEVICE cuda) != cpu ]] || needs_enhance_gpu=false

if [[ "$needs_ming" == true ]]; then
  ming_source=$(resolve_path "$(env_value MING3_TTS_SOURCE_DIR "$ROOT_DIR/.models/sources/ming3-tts")")
  ming_model=$(resolve_path "$(env_value MING3_TTS_MODEL_DIR "$ROOT_DIR/.models/ming3-tts")")
  require_dir 'Ming source' "$ming_source"
  require_dir 'Ming model' "$ming_model"
fi

if [[ "$needs_qwen" == true ]]; then
  qwen_source=$(resolve_path "$(env_value QWEN3_TTS_SOURCE_DIR "$ROOT_DIR/.models/sources/qwen3-tts")")
  qwen_model=$(resolve_path "$(env_value QWEN3_TTS_MODEL_DIR "$ROOT_DIR/.models/qwen3-tts")")
  require_dir 'Qwen source' "$qwen_source"
  require_dir 'Qwen model' "$qwen_model"
fi

if [[ "$needs_gemma" == true ]]; then
  gemma_dir=$(resolve_path "$(env_value GEMMA_MODEL_DIR "$ROOT_DIR/.models/gemma")")
  gemma_file=$(env_value GEMMA_GGUF_FILE gemma.gguf)
  gemma_path=$(env_value GEMMA_GGUF_PATH "$gemma_dir/$gemma_file")
  if [[ ! -f "$gemma_path" || ! -r "$gemma_path" ]]; then
    fail "Gemma GGUF is missing or unreadable. Run deploy/sahaya download or select an existing checkpoint."
  else
    ok "Gemma checkpoint is readable."
  fi
fi

if [[ "$needs_gemma" == true || "$needs_ming_gpu" == true || "$needs_qwen" == true || "$needs_enhance_gpu" == true ]]; then
  if [[ "$RUNTIME" == podman ]]; then
    if ! command -v nvidia-ctk >/dev/null 2>&1; then
      fail 'nvidia-ctk is required to verify Podman CDI devices; ask university IT to install NVIDIA Container Toolkit'
    else
      cdi_list=$(nvidia-ctk cdi list 2>/dev/null || true)
      if [[ -z "$cdi_list" ]]; then
        fail 'NVIDIA CDI returned no devices; university IT must verify the driver and nvidia-cdi-refresh service'
      else
        ok 'NVIDIA CDI devices are discoverable.'
      fi
      for pair in \
        "Gemma:PODMAN_GEMMA_GPU_DEVICE:$needs_gemma" \
        "Ming:PODMAN_MING_GPU_DEVICE:$needs_ming_gpu" \
        "Qwen:PODMAN_QWEN_GPU_DEVICE:$needs_qwen" \
        "Enhancement:PODMAN_ENHANCE_GPU_DEVICE:$needs_enhance_gpu"; do
        IFS=: read -r label key required <<<"$pair"
        [[ "$required" == true ]] || continue
        device=$(env_value "$key")
        if [[ -z "$device" ]]; then
          fail "$key must name one CDI device allocated to $label (for example nvidia.com/gpu=0)."
        elif [[ "$device" == *'=all' ]]; then
          fail "$key must select an explicit allocated device; '=all' is forbidden on shared servers."
        elif [[ ! "$device" =~ ^nvidia[.]com/gpu=[A-Za-z0-9_.:/-]+$ ]]; then
          fail "$key is not an NVIDIA CDI device name: $device"
        elif [[ -n "${cdi_list:-}" ]] && ! grep -Fxq "$device" <<<"$cdi_list"; then
          fail "$key requests $device, which is absent from nvidia-ctk cdi list."
        else
          ok "$key selects an available explicit CDI device: $device"
        fi
      done
    fi
  elif [[ "$RUNTIME" == docker ]]; then
    for pair in \
      "Gemma:GEMMA_GPU_DEVICE:$needs_gemma" \
      "Ming:MING3_GPU_DEVICE:$needs_ming_gpu" \
      "Qwen:QWEN3_TTS_GPU_DEVICE:$needs_qwen" \
      "Enhancement:ENHANCE_GPU_DEVICE:$needs_enhance_gpu"; do
      IFS=: read -r label key required <<<"$pair"
      [[ "$required" == true ]] || continue
      device=$(env_value "$key")
      if [[ -z "$device" || "$device" == all ]]; then
        fail "$key must select one explicit GPU assigned to $label; do not use all."
      else
        ok "$key explicitly selects GPU $device for $label."
      fi
    done
  fi
fi

printf '\nPreflight summary: %d error(s), %d warning(s).\n' "$errors" "$warnings"
if ((errors > 0)); then exit 1; fi
