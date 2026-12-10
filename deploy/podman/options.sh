# Sourced by the native launcher, Quadlet installer and deployment preflight.

env_value() {
  local key=$1 default_value=${2:-} line value
  line=$(grep -E "^[[:space:]]*${key}=" "$ENV_FILE" 2>/dev/null | tail -n 1 || true)
  if [[ -z "$line" ]]; then
    printf '%s' "$default_value"
    return
  fi
  value=${line#*=}
  value=${value%$'\r'}
  if [[ ${#value} -ge 2 ]]; then
    if [[ ${value:0:1} == '"' && ${value: -1} == '"' ]]; then
      value=${value:1:${#value}-2}
    elif [[ ${value:0:1} == "'" && ${value: -1} == "'" ]]; then
      value=${value:1:${#value}-2}
    fi
  fi
  printf '%s' "$value"
}

env_present() {
  [[ -f "$ENV_FILE" ]] && grep -Eq "^[[:space:]]*$1=" "$ENV_FILE"
}

load_podman_options() {
  PODMAN_OCI_RUNTIME=$(env_value SAHAYA_PODMAN_RUNTIME)
  local cpu memory pids
  cpu=$(env_value SAHAYA_CPU_LIMIT)
  memory=$(env_value SAHAYA_MEMORY_LIMIT)
  pids=$(env_value SAHAYA_PIDS_LIMIT)
  PODMAN_APP_LIMITS=()
  PODMAN_APP_CONTROLLERS=()

  if [[ -n "$PODMAN_OCI_RUNTIME" && ! "$PODMAN_OCI_RUNTIME" =~ ^([a-zA-Z0-9][a-zA-Z0-9_.-]*|/[a-zA-Z0-9_./-]+)$ ]]; then
    printf '%s\n' 'SAHAYA_PODMAN_RUNTIME must be a configured runtime name or absolute executable path.' >&2
    return 1
  fi
  if [[ "$PODMAN_OCI_RUNTIME" == /* && ! -x "$PODMAN_OCI_RUNTIME" ]]; then
    printf '%s\n' 'The configured SAHAYA_PODMAN_RUNTIME path is not executable.' >&2
    return 1
  fi
  if [[ -n "$cpu" ]]; then
    if [[ ! "$cpu" =~ ^[0-9]+([.][0-9]{1,3})?$ || "$cpu" != *[1-9]* ]]; then
      printf '%s\n' 'SAHAYA_CPU_LIMIT must be a positive core count with up to three decimal places.' >&2
      return 1
    fi
    PODMAN_APP_LIMITS+=("--cpus=$cpu")
    PODMAN_APP_CONTROLLERS+=(cpu)
  fi
  if [[ -n "$memory" ]]; then
    valid_podman_memory "$memory" SAHAYA_MEMORY_LIMIT || return 1
    PODMAN_APP_LIMITS+=("--memory=$memory")
    PODMAN_APP_CONTROLLERS+=(memory)
  fi
  if [[ -n "$pids" ]]; then
    if [[ ! "$pids" =~ ^[1-9][0-9]*$ ]]; then
      printf '%s\n' 'SAHAYA_PIDS_LIMIT must be a positive integer.' >&2
      return 1
    fi
    PODMAN_APP_LIMITS+=("--pids-limit=$pids")
    PODMAN_APP_CONTROLLERS+=(pids)
  fi
}

valid_podman_memory() {
  if [[ ! "$1" =~ ^[1-9][0-9]*[bkmgBKMG]?$ ]]; then
    printf '%s must be a positive memory size (for example 2g).\n' "$2" >&2
    return 1
  fi
}

podman_with_runtime() {
  local invocation=(podman)
  if [[ -n "$PODMAN_OCI_RUNTIME" ]]; then invocation+=(--runtime "$PODMAN_OCI_RUNTIME"); fi
  if [[ -n ${SAHAYA_DIAGNOSTIC_LOG:-} ]]; then
    local arg value hide=false result=0
    local safe=("${invocation[@]}")
    for arg in "$@"; do
      if [[ "$hide" == true ]]; then
        safe+=("${arg%%=*}")
        hide=false
        continue
      fi
      case "$arg" in
        --env|-e|--build-arg) safe+=("$arg"); hide=true ;;
        --env=*|--build-arg=*)
          value=${arg#*=}
          safe+=("${arg%%=*}" "${value%%=*}")
          ;;
        *) safe+=("$arg") ;;
      esac
    done
    printf 'Podman command:' >&2
    printf ' %q' "${safe[@]}" >&2
    printf '\n' >&2
    "${invocation[@]}" "$@" || result=$?
    printf 'Podman %s exited with status %s\n' "$1" "$result" >&2
    return "$result"
  fi
  "${invocation[@]}" "$@"
}

container_endpoint_defaults() {
  # Let the env file carry explicitly configured remote endpoints. Only supply
  # container DNS defaults for the absent/empty keys.
  local binding
  for binding in MING3_TTS_BASE_URL=http://ming3-tts:8773 \
    QWEN3_TTS_BASE_URL=http://qwen3-tts:8771 RENDER_SERVICE_URL=http://render-service:9000; do
    if [[ $(env_value SAHAYA_VOICE_MANAGED false) == true ]]; then
      case "${binding%%=*}" in
        MING3_TTS_BASE_URL) [[ $(env_value SAHAYA_LOCAL_MING false) == true ]] || continue ;;
        QWEN3_TTS_BASE_URL) [[ $(env_value SAHAYA_LOCAL_QWEN false) == true ]] || continue ;;
        RENDER_SERVICE_URL) [[ $(env_value SAHAYA_WITH_VIDEO true) == true ]] || continue ;;
      esac
    fi
    if [[ -z $(env_value "${binding%%=*}") ]]; then
      printf '%s\n' "$binding"
    fi
  done
}
