#!/usr/bin/env python3
"""Manage private vLLM replicas and an HAProxy gateway with Podman or Docker."""
import argparse
import ipaddress
import json
import os
from pathlib import Path

if __package__:
    from . import inventory
else:
    import inventory
import re
import secrets
import subprocess
import sys
import tempfile

diagnostics = None
if os.environ.get("SAHAYA_DIAGNOSTIC_LOG"):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import diagnostics

ROOT = Path(__file__).resolve().parent
MODEL = "Qwen/Qwen3.8-27B-FP8"
REVISION = "c3a462cc3d38cf351f3b26cbd763469eeb74ef81"
SNAPSHOT = f"models--Qwen--Qwen3.8-27B-FP8/snapshots/{REVISION}"
GEMMA_PROFILE = "gemma-mtp"
GEMMA_T4_PROFILE = "tyrone-gemma-t4"
GEMMA_T4_IMAGE = "localhost/sahaya-vllm-gemma-t4:0.28.0-cu129"
GEMMA_MODEL = "google/gemma-4-12B-it-qat-w4a16-ct"
GEMMA_REVISION = "1d2c2d7f2466070e69d6fb3fd5ce9a7d75f2f6ee"
GEMMA_ASSISTANT = "google/gemma-4-12B-it-qat-q4_0-unquantized-assistant"
GEMMA_ASSISTANT_REVISION = "18934064dd4c5c6cc3621f6381e7d377fc8cb7bd"
GEMMA_WEIGHT_BYTES = 11_100_000_000  # Approximate combined snapshot weights, before KV and runtime costs.
PRODUCTION_IMAGE = "localhost/sahaya-vllm:0.28.0-nccl2.32.3"
STAGING_PROFILE = "tyrone-t4"
STAGING_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
STAGING_REVISION = "cdbee75f17c01a7cc42f958dc650907174af0554"
STAGING_IMAGE = (
    "docker.io/vllm/vllm-openai:v0.28.0-cu129"
    "@sha256:50509e700235cea487715cedeb501d20a1cd15fa6a54ce93688284bd0d96995d"
)
HAPROXY = "docker.io/library/haproxy:3.2.13-alpine@sha256:5314c30b9908c0edc608eb9ae99bb1c1a4fcb9e52cebbea8f5ec3df128fc7f04"
REPLICA_LABEL = "org.sahaya.llm=replica"
GATEWAY_LABEL = "org.sahaya.llm=gateway"
UUID = inventory.UUID
TOKEN = re.compile(r"[A-Za-z0-9_.-]{32,}")


def is_staging(config):
    return config.get("profile") == STAGING_PROFILE


def is_gemma(config):
    return config.get("profile") in (GEMMA_PROFILE, GEMMA_T4_PROFILE)


def is_gemma_t4(config):
    return config.get("profile") == GEMMA_T4_PROFILE


def parent_mig_scope(config, engine):
    if engine != "podman":
        return set()
    ming = {uuid for uuid in config.get("voice_instances", {}).get("ming", []) if uuid}
    llm = {uuid for replica in config["replicas"] for uuid in replica["devices"]} if config.get("managed_llm", True) else set()
    return ming ^ llm if config.get("profile") == GEMMA_PROFILE else ming - llm


def model_name(config):
    return GEMMA_MODEL if is_gemma(config) else STAGING_MODEL if is_staging(config) else MODEL


def snapshot_path(config):
    if is_gemma(config):
        return f"models--{GEMMA_MODEL.replace('/', '--')}/snapshots/{GEMMA_REVISION}"
    if is_staging(config):
        return f"models--{STAGING_MODEL.replace('/', '--')}/snapshots/{STAGING_REVISION}"
    return SNAPSHOT


def assistant_path():
    return f"models--{GEMMA_ASSISTANT.replace('/', '--')}/snapshots/{GEMMA_ASSISTANT_REVISION}"


def validate(config):
    for key, minimum, maximum in [
        ("pipeline_parallel", 1, 64), ("tensor_parallel", 1, 64),
        ("max_concurrent", 1, 1024), ("gateway_port", 1024, 65535),
    ]:
        if key == "max_concurrent" and key not in config:
            continue
        value = config.get(key, 1 if key == "tensor_parallel" else None)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{key} must be an integer from {minimum} to {maximum}")
    staging = is_staging(config)
    gemma = is_gemma(config)
    gemma_t4 = is_gemma_t4(config)
    if config.get("profile", "production") not in ("production", STAGING_PROFILE, GEMMA_PROFILE, GEMMA_T4_PROFILE):
        raise ValueError("Unsupported serving profile")
    tp = config.get("tensor_parallel", 1)
    context = config.get("max_context")
    if "max_context" in config and context != "auto" and (
        type(context) is not int or not (1 <= context <= (8192 if staging else 262144) or context == -1)
    ):
        raise ValueError('max_context must be a supported token count, "auto", or -1')
    if staging and (config["image"] != STAGING_IMAGE or config["pipeline_parallel"] != 1 or tp != 1):
        raise ValueError("Tyrone staging uses the pinned CUDA 12.9 image and one GPU per instance")
    if gemma and (config["image"] != (GEMMA_T4_IMAGE if gemma_t4 else PRODUCTION_IMAGE)
                  or config["pipeline_parallel"] != 1 or tp != 1):
        raise ValueError("Gemma QAT + MTP requires the pinned vLLM image and exactly one device per instance")
    # Attention head counts below apply to the pinned production checkpoint.
    if not staging and (24 % tp or (4 % tp and tp % 4)):
        raise ValueError("Tensor parallelism must partition 24 attention heads and 4 KV heads")
    utilization = config["gpu_memory_utilization"]
    if type(utilization) not in (int, float) or not 0 < utilization <= 1:
        raise ValueError("gpu_memory_utilization must be in (0, 1]")
    address = ipaddress.IPv4Address(config["gateway_bind"])
    if not address.is_loopback:
        if not any(address in ipaddress.ip_network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            raise ValueError("The gateway must bind to loopback or an explicit private IPv4 address")
    local_image = GEMMA_T4_IMAGE if gemma_t4 else PRODUCTION_IMAGE
    if config["image"] != local_image and not re.fullmatch(
        r"[A-Za-z0-9_./:-]+@sha256:[a-f0-9]{64}", config["image"]
    ):
        raise ValueError("Use the local image built by this stack or a digest-pinned vLLM image")
    replicas = config["replicas"]
    if not isinstance(replicas, list) or not 1 <= len(replicas) <= 32:
        raise ValueError("Configure between 1 and 32 LLM instances")
    if gemma_t4 and (len(replicas) != 1 or not address.is_loopback):
        raise ValueError("Tyrone Gemma T4 requires one instance and a loopback gateway")
    expected = config["pipeline_parallel"] * tp
    reserved = config.get("reserved_devices", [])
    if not isinstance(reserved, list) or any(not isinstance(d, str) or not UUID.fullmatch(d) for d in reserved):
        raise ValueError("reserved_devices must contain GPU/MIG UUIDs assigned to other services")
    cdi = config.get("cdi_devices", {})
    if not isinstance(cdi, dict) or any(
        not UUID.fullmatch(uuid) or not isinstance(alias, str) or not re.fullmatch(
            r"(?:GPU|MIG)-[0-9a-fA-F-]{36}|(?:gpu)?[0-9]+|(?:mig)?[0-9]+:[0-9]+", alias.removeprefix(inventory.PREFIX)
        ) or not alias.startswith(inventory.PREFIX)
        for uuid, alias in cdi.items()
    ):
        raise ValueError("Invalid explicit CDI aliases")
    sharing = config.get("shared_devices", [])
    if not isinstance(sharing, list) or any(device not in reserved for device in sharing):
        raise ValueError("Only explicitly reserved voice devices can be shared")
    seen = {device.lower() for device in reserved if device not in sharing}
    if len({device.lower() for device in reserved}) != len(reserved):
        raise ValueError("Duplicate device assignment in reserved_devices")
    ports = {config["gateway_port"]}
    for index, replica in enumerate(replicas, 1):
        port, devices = replica["port"], replica["devices"]
        if type(port) is not int or not 1024 <= port <= 65535 or port in ports:
            raise ValueError(f"LLM instance {index} requires a unique port between 1024 and 65535")
        ports.add(port)
        if not isinstance(devices, list) or len(devices) != expected:
            raise ValueError(f"LLM instance {index} requires exactly {expected} explicitly allocated GPU UUIDs")
        kinds = set()
        for device in devices:
            if not isinstance(device, str) or not UUID.fullmatch(device):
                raise ValueError("Use GPU- or MIG- UUIDs from the approved CDI allocation, never indices or all")
            if gemma_t4 and not device.startswith("GPU-"):
                raise ValueError("Tyrone Gemma T4 requires one whole NVIDIA GPU")
            if device.lower() in seen:
                raise ValueError(f"Overlapping device assignment on LLM instance {index}: {device}")
            seen.add(device.lower())
            kinds.add(device.split("-")[0])
        if len(kinds) > 1:
            raise ValueError("Mixing whole GPUs and MIG slices in one LLM instance is unsupported")
    return replicas


def proxy_config(replicas, port, instance="sahaya"):
    servers = "\n".join(
        f"  server replica{i} {instance}-vllm-{i}:{replica['port']} check resolvers engine init-addr none"
        for i, replica in enumerate(replicas, 1)
    )
    return f"""defaults
  mode http
  timeout connect 3s
  timeout check 2s
  timeout client 10m
  timeout server 10m
  timeout http-request 30s
  timeout queue 30s
  retries 0

resolvers engine
  parse-resolv-conf
  hold valid 5s

frontend llm
  bind :{port}
  http-request return status 503 if {{ path /health }} {{ nbsrv(qwen) lt 1 }}
  http-request return status 200 content-type text/plain string ok if {{ path /health }}
  http-request deny deny_status 404 unless {{ path /v1/models /v1/chat/completions }}
  default_backend qwen

backend qwen
  balance leastconn
  option httpchk GET /health
  http-check expect status 200
  default-server inter 3s fall 2 rise 2 init-state fully-down
{servers}
"""


def replica_args(config, replica):
    args = [
        f"/weights/{snapshot_path(config)}", "--served-model-name", model_name(config),
        "--host", "0.0.0.0", "--port", str(replica["port"]),
        "--model-impl", "vllm",
        "--cpu-offload-gb", "0",
        "--gpu-memory-utilization", str(config["gpu_memory_utilization"]),
        "--enable-auto-tool-choice",
    ]
    if not is_gemma(config):
        args += ["--pipeline-parallel-size", str(config["pipeline_parallel"]),
                 "--distributed-executor-backend", "mp", "--disable-custom-all-reduce"]
    for key, option in (("tensor_parallel", "--tensor-parallel-size"), ("max_context", "--max-model-len"),
                        ("max_concurrent", "--max-num-seqs")):
        if key in config and (key != "tensor_parallel" or not is_gemma(config)):
            args.extend((option, str(config[key])))
    if is_gemma(config):
        if is_gemma_t4(config):
            args += ["--dtype", "float16", "--attention-backend", "TRITON_ATTN",
                     "--language-model-only", "--max-num-batched-tokens", "2048"]
            if "max_concurrent" not in config:
                args += ["--max-num-seqs", "1"]
        return args + [
            "--quantization", "compressed-tensors", "--reasoning-parser", "gemma4",
            "--tool-call-parser", "gemma4", "--enforce-eager",
            "--chat-template", f"/weights/{snapshot_path(config)}/chat_template.jinja",
            "--speculative-config", json.dumps({
                "method": "mtp", "model": f"/weights/{assistant_path()}", "num_speculative_tokens": 4,
            }),
        ]
    if is_staging(config):
        return args + ["--dtype", "float16", "--attention-backend", "TRITON_ATTN",
                       "--enforce-eager", "--tool-call-parser", "hermes"]
    return args + ["--quantization", "fp8", "--reasoning-parser", "qwen3", "--tool-call-parser", "qwen3_coder",
                   "--default-chat-template-kwargs", '{"enable_thinking":false}']


# Reports intentionally contain fixed messages and structured runtime facts.
# Startup logs can include site paths or request data and stay local.
REMEDIES = {
    "turing_attention": "Check the SM75 backport and TRITON_ATTN startup log. The patched T4 image is required for Gemma's 512-wide attention.",
    "context": "The requested context exceeds the available KV cache. Add memory or explicitly select vLLM --max-model-len auto or a supported token count.",
    "vram": 'Check free memory on each selected device. If the model context does not fit, add resources or explicitly select vLLM --max-model-len auto or a supported token count.',
    "visibility": "Compare allocated UUIDs with nvidia-ctk cdi list and CUDA visibility. Check OCI access, CDI spec and MIG layout.",
    "nccl": "Check the loaded NCCL library, CUDA driver and distinct MIG ranks. Run the probe with the same runtime and devices.",
    "driver": "Check NVIDIA driver and CUDA userspace compatibility, including CUDA driver API 13+ for multi-rank MIG.",
    "architecture": "Check both pinned checkpoints for Gemma MTP or the model registration for the selected Qwen profile.",
    "mtp": "The pinned Gemma target and assistant must both load using native MTP. Review the private vLLM logs for the incompatibility.",
    "weights": "Verify the pinned model snapshot and read access to every shard in the container.",
    "timeout": "Check the local probe or startup logs for the stage that stalled, then verify GPU allocation and process limits.",
    "unknown": "Review the container logs locally for the startup exception. Share only redacted excerpts.",
}


def classify_failure(output):
    payload = output.lower()
    for category, terms in (
        ("turing_attention", ("out of resource: shared memory", "out of resources: shared memory", "sm75 attention backport")),
        ("context", ("max seq len", "larger than the available kv cache memory")),
        ("vram", ("out of memory", "insufficient free vram", "free memory", "kv cache", "outofmemory")),
        ("mtp", ("gemma4_mtp", "gemma mtp", "gemma4_unified_assistant", "vision_embedder.patch_dense")),
        ("visibility", ("cuda enumerated", "cannot identify cuda device", "unresolvable cdi", "no cuda gpus", "invalid device ordinal")),
        ("nccl", ("nccl error", "nccl warn", "nccl version", "nccl 2.31", "nccl backend", "nccl failure",
                  "nccl library", "libnccl.so", "point-to-point transfer", "all-reduce returned")),
        ("driver", ("cuda driver", "libcuda.so", "hopper fp8")),
        ("architecture", ("pipeline-parallel", "checkpoint architecture", "fp8 quantization metadata")),
        ("weights", ("safetensors", "pinned fp8 checkpoint")),
    ):
        if any(term in payload for term in terms):
            return category
    return "unknown"


def probe_report(output):
    for line in output.splitlines():
        if not line.startswith("SAHAYA_GPU_REPORT "):
            continue
        try:
            record = json.loads(line.removeprefix("SAHAYA_GPU_REPORT "))
            info = {}
            for key in ("rank", "free_mib", "total_mib", "driver_cuda", "nccl"):
                value = record[key]
                if type(value) is not int or not 0 <= value < 2**31:
                    raise ValueError("invalid numeric field")
                info[key] = value
            for key in ("torch", "torch_cuda"):
                value = record.get(key)
                if isinstance(value, str) and re.fullmatch(r"\d[0-9.]{0,20}(?:\+cu[0-9]{1,5})?", value):
                    info[key] = value
        except (ValueError, KeyError, TypeError):
            continue
        print(json.dumps(info), flush=True)


def allocation_args(devices, keep_groups, aliases=None, inventory_devices=None):
    aliases = aliases or {}
    options = []
    for device in devices:
        alias = aliases.get(device, inventory.PREFIX + device)
        options.append(f"--device={alias}")
        if inventory_devices is not None:
            # The isolated slice is the only CUDA device. Keep vLLM's default
            # ordinal handling because its NVML path resolves masks to GPU indices.
            options.extend(inventory.parent_mig_args(inventory_devices[device.lower()], alias, mask=False))
    if keep_groups:
        options += ["--group-add", "keep-groups"]
    return options


def probe_replicas(run, engine, image, replicas, config, weights, keep_groups, inventory_devices=None):
    for index, replica in enumerate(replicas, 1):
        if replica is None:
            continue
        ranks = len(replica["devices"])
        gpu_args = allocation_args(replica["devices"], keep_groups, config.get("cdi_devices"), inventory_devices)
        probe = "sahaya-vllm-probe-" + secrets.token_hex(6)
        print(json.dumps({"replica": index, "check": "cuda_nccl_pp", "ranks": ranks}), flush=True)
        try:
            result = run(
                "run", "--rm", "--name", probe, "--pull=never", "--network=none",
                "--shm-size=4g", *gpu_args, *weights, "-e", "NCCL_SOCKET_IFNAME=lo",
                "--volume", f"{ROOT / 'gpu-probe.py'}:/gpu-probe.py:ro,z",
                "--entrypoint", "python3", image,
                "-m", "torch.distributed.run", "--standalone", f"--nproc-per-node={ranks}",
                "/gpu-probe.py", ",".join(replica["devices"]), f"/weights/{snapshot_path(config)}",
                str(config["pipeline_parallel"]), str(config.get("max_context", "model")),
                str(config["gpu_memory_utilization"]), config.get("profile", "production"),
                *([f"/weights/{assistant_path()}"] if is_gemma(config) else []), timeout=150, capture_output=True,
                live_output=True, prefix=f"vLLM-{index} GPU preflight",
            )
            probe_report(result.stdout)
            print(json.dumps({"replica": index, "check": "cuda_nccl_pp", "result": "pass"}))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            stdout = error.stdout or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode(errors="replace")
            probe_report(stdout)
            if any(arg.startswith("--env=SAHAYA_MIG_BINDING=") for arg in gpu_args):
                raise ValueError(f"LLM instance {index} parent CDI preflight failed for {replica['devices'][0]}. Check that the runtime grants CUDA access to that slice alone. See the deployment log.") from None
            category = "timeout" if isinstance(error, subprocess.TimeoutExpired) else classify_failure(
                stdout + (error.stderr or "")
            )
            raise ValueError(f"LLM instance {index} GPU preflight failed [{category}]. {REMEDIES[category]}") from None
        finally:
            subprocess.run([*engine, "rm", "-f", probe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def print_status(run, ids, instance="sahaya"):
    gateway = instance + "-llm-gateway"
    for identifier in ids:
        name, state = run("inspect", "--format", "{{.Name}} {{json .State}}", identifier,
                          capture_output=True, timeout=10).stdout.strip().split(" ", 1)
        name = name.lstrip("/")
        if name != gateway and not re.fullmatch(rf"{instance}-vllm-[0-9]{{1,2}}", name):
            continue
        state = json.loads(state)
        status = state.get("Status")
        if status not in ("created", "configured", "running", "paused", "restarting", "exited", "dead", "stopped", "removing"):
            status = "unknown"
        report = {"container": name, "status": status}
        if type(state.get("ExitCode")) is int:
            report["exit_code"] = state["ExitCode"]
        if name != gateway and (status != "running" or state.get("OOMKilled")
                                or (state.get("Health") or {}).get("Status") != "healthy"):
            result = run("logs", "--tail", "80", identifier, capture_output=True, timeout=10, private_output=True)
            output = result.stdout + result.stderr
            code = "vram" if state.get("OOMKilled") else classify_failure(output)
            report.update(failure=code, action=REMEDIES[code])
            if code == "context":
                details = re.search(
                    r"max seq len\s*\((\d{1,9})\),\s*\((\d{1,8}(?:\.\d{1,4})?) GiB KV cache is needed, "
                    r"which is larger than the available KV cache memory\s*\((\d{1,8}(?:\.\d{1,4})?) GiB\)", output)
                if details:
                    report.update(context_tokens=int(details[1]), kv_required_gib=float(details[2]),
                                  kv_available_gib=float(details[3]))
        print(json.dumps(report))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "validate", "preflight", "start", "stop", "status", "config", "reconcile"])
    parser.add_argument("--config", type=Path, default=ROOT / "replicas.json")
    parser.add_argument("--engine", choices=["podman", "docker"], default="podman")
    parser.add_argument("--instance", default="sahaya")
    parser.add_argument("--oci-runtime", help="Optional configured Podman OCI runtime")
    parser.add_argument("--keep-groups", action="store_true", help="Use crun supplementary device groups")
    parser.add_argument("--replace-stopped", action="store_true", help="Recreate stopped containers owned by this stack")
    parser.add_argument("--previous-config", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", args.instance):
        parser.error("Use a lowercase deployment name with up to 32 letters, digits and hyphens.")
    namespace = args.instance
    replica_label, gateway_label = REPLICA_LABEL, GATEWAY_LABEL
    if namespace != "sahaya":
        replica_label += "-" + namespace
        gateway_label += "-" + namespace
    gateway_name = namespace + "-llm-gateway"
    client_network = namespace + "-llm"
    backend_network = namespace + "-llm-backend"
    engine = [args.engine]
    if args.oci_runtime:
        if args.engine != "podman":
            parser.error("--oci-runtime is for Podman")
        engine += ["--runtime", args.oci_runtime]

    if args.keep_groups and args.engine != "podman":
        parser.error("--keep-groups is a Podman/crun option")

    def run(*command, **kwargs):
        launch = diagnostics.run if diagnostics else subprocess.run
        if diagnostics:
            kwargs.setdefault("stdin", subprocess.DEVNULL)
        else:
            kwargs.pop("private_output", None)
            kwargs.pop("live_output", None)
            kwargs.pop("prefix", None)
        return launch([*engine, *command], check=True, text=True, **kwargs)

    def names(label, all_containers=True):
        return run("ps", "-aq" if all_containers else "-q", "--filter", f"label={label}", capture_output=True).stdout.split()

    def remove(ids):
        if ids:
            run("rm", "-f", *ids)

    try:
        if args.action == "build":
            config = json.loads(args.config.read_text()) if args.config.is_file() else {}
            if is_gemma_t4(config):
                if namespace == "sahaya":
                    raise ValueError("Tyrone Gemma T4 requires an isolated instance name")
                run("build", "-f", str(ROOT / "Dockerfile.gemma-t4"), "-t", GEMMA_T4_IMAGE, str(ROOT))
            elif is_staging(config):
                if namespace == "sahaya":
                    raise ValueError("Tyrone staging requires an isolated instance name")
                run("pull", STAGING_IMAGE)
            else:
                run("build", "-t", PRODUCTION_IMAGE, str(ROOT))
            run("pull", HAPROXY)
            return
        if args.action == "stop":
            remove(names(gateway_label))
            remove(names(replica_label))
            return
        if args.action == "status":
            ids = names(replica_label) + names(gateway_label)
            if not ids:
                print("No Sahaya LLM containers. Run the launcher start command first.")
            print_status(run, ids, namespace)
            return
        config = json.loads(args.config.read_text())
        replicas = validate(config)
        reconciling = args.action == "reconcile"
        if reconciling:
            if config.get("profile") != GEMMA_PROFILE or args.previous_config is None:
                raise ValueError("Gemma reconciliation requires the previous configuration")
            previous = json.loads(args.previous_config.read_text())
            if previous.get("profile") != GEMMA_PROFILE:
                raise ValueError("Gemma reconciliation cannot change serving profiles")
        if (is_staging(config) or is_gemma_t4(config)) and namespace == "sahaya":
            raise ValueError("Tyrone staging requires an isolated instance name")
        gateway = proxy_config(replicas, config["gateway_port"], namespace)
        if args.action == "config":
            print(gateway, end="")
            return
        if args.action == "validate":
            print(f"Validated {len(replicas)} allocations. GPU compatibility requires preflight.")
            return

        if args.engine == "podman":
            host = run("info", "--format", "{{.Host.Security.Rootless}} {{.Host.CgroupsVersion}} {{.Host.OCIRuntime.Name}}",
                       capture_output=True).stdout.split()
            if host[:2] != ["true", "v2"]:
                raise ValueError("The LLM launcher expects rootless Podman with cgroup v2")
            if args.keep_groups and host[2:] != ["crun"]:
                raise ValueError("--keep-groups requires crun")
        try:
            run("image", "inspect", config["image"], capture_output=True)
        except subprocess.CalledProcessError:
            raise ValueError("The configured vLLM image is missing. Run stack.py build or load the pinned image before preflight.") from None
        cache = (args.config.parent / config["cache_dir"]).resolve()
        required = ([cache / directory / "model.safetensors" for directory in (snapshot_path(config), assistant_path())]
                    if is_gemma(config) else [cache / snapshot_path(config) / "model.safetensors.index.json"])
        if not all(path.is_file() for path in required):
            raise ValueError("Download the selected pinned checkpoint before preflight")
        weights = [
            "--volume", f"{cache}:/weights:ro,z",
            "-e", "HF_HUB_OFFLINE=1", "-e", "TRANSFORMERS_OFFLINE=1",
            "-e", "NCCL_MNNVL_ENABLE=0", "-e", "NCCL_IB_DISABLE=1",
            "-e", "VLLM_NO_USAGE_STATS=1", "-e", "NVIDIA_VISIBLE_DEVICES=void",
        ]
        # Stop this stack before probing or changing allocations. Probes must see
        # the free memory available to the new replica, not a live worker.
        if args.action == "start" and args.replace_stopped:
            for label in (replica_label, gateway_label):
                if names(label, all_containers=False):
                    raise ValueError("Stop the running LLM stack first")
            for label in (gateway_label, replica_label):
                ids = names(label)
                if ids:
                    run("rm", *ids)
        if not reconciling and (names(replica_label) or names(gateway_label)):
            raise ValueError("Stop the existing LLM stack before running preflight or start")
        token = None
        if args.action in ("start", "reconcile"):
            token_file = (args.config.parent / config["token_file"]).resolve()
            if token_file.stat().st_mode & 0o077:
                raise ValueError("The gateway token file must be private (chmod 600)")
            token = token_file.read_text().strip()
            if diagnostics:
                diagnostics.remember(token)
            if not TOKEN.fullmatch(token):
                raise ValueError("The token file must contain a strong, single-line bearer token")
        devices = inventory.discover(run=diagnostics.run) if diagnostics else inventory.discover()
        allocated = [device for replica in replicas for device in replica["devices"]]
        allocated.extend(config.get("reserved_devices", []))
        inventory.validate_allocations(devices, set(allocated), config.get("cdi_devices", {}),
                                       parent_mig_scope(config, args.engine))
        starting = replicas
        replace_gateway = True
        if reconciling:
            def labelled(label, running=False):
                return set(run("ps", *([] if running else ["--all"]), "--filter", f"label={label}",
                               "--format", "{{.Names}}", capture_output=True).stdout.split())

            prior_replicas = previous["replicas"]
            keep = {f"{namespace}-vllm-{index}" for index, (old, new) in enumerate(zip(prior_replicas, replicas), 1)
                    if old == new} & labelled(replica_label, running=True)
            remove(sorted(labelled(replica_label) - keep))
            starting = [None if f"{namespace}-vllm-{index}" in keep else member
                        for index, member in enumerate(replicas, 1)]
            replace_gateway = (prior_replicas != replicas or gateway_name not in labelled(gateway_label, running=True))
        probe_replicas(run, engine, config["image"], starting, config, weights, args.keep_groups, devices)
        if args.action == "preflight":
            return

        # A successful listing distinguishes an absent network from an engine error.
        networks = set(run("network", "ls", "--format", "{{.Name}}", capture_output=True).stdout.splitlines())
        for name, internal in [(client_network, False), (backend_network, True)]:
            if name not in networks:
                if diagnostics and diagnostics.live_install():
                    print(f"[HAProxy] Creating network {name}", flush=True)
                run("network", "create", *(["--internal"] if internal else []), name)
            else:
                inspection = run("network", "inspect", name, capture_output=True)
                settings = json.loads(inspection.stdout)[0]
                if bool(settings.get("internal", settings.get("Internal"))) != internal:
                    raise ValueError(f"Network {name} has the wrong isolation setting")
        try:
            for index, replica in enumerate(starting, 1):
                if replica is None:
                    continue
                if diagnostics and diagnostics.live_install():
                    print(f"[vLLM-{index}] Creating inference container", flush=True)
                health = ("python3 -c \"import urllib.request; "
                          f"urllib.request.urlopen('http://127.0.0.1:{replica['port']}/health', timeout=3)\"")
                run("run", "-d", "--pull=never", "--restart=unless-stopped",
                    "--name", f"{namespace}-vllm-{index}", "--label", replica_label,
                    "--health-cmd", health,
                    "--health-interval", "10s", "--health-timeout", "5s", "--health-start-period", "360s",
                    "--network", backend_network, "--shm-size=4g",
                    *allocation_args(replica["devices"], args.keep_groups, config.get("cdi_devices"), devices), *weights,
                    "--volume", f"{namespace}-vllm-cache-{index}:/root/.cache/vllm",
                    "-e", "VLLM_CACHE_ROOT=/root/.cache/vllm",
                    "-e", "VLLM_API_KEY", config["image"], *replica_args(config, replica),
                    env={**os.environ, "VLLM_API_KEY": token}, prefix=f"vLLM-{index}")
            # The generated gateway configuration contains no credentials.
            if not replace_gateway:
                return
            config_path = args.config.resolve().with_suffix(".haproxy.cfg")
            with tempfile.NamedTemporaryFile(mode="w", dir=config_path.parent, delete=False) as file:
                file.write(gateway)
            os.chmod(file.name, 0o644)  # no secrets; HAProxy's non-root UID must read it
            os.replace(file.name, config_path)
            if diagnostics and diagnostics.live_install():
                print("[HAProxy] Checking gateway configuration and starting the gateway", flush=True)
            run("run", "--rm", "--pull=never", "--network", backend_network,
                "--volume", f"{config_path}:/usr/local/etc/haproxy/haproxy.cfg:ro,z",
                "--entrypoint", "haproxy", HAPROXY, "-c", "-f", "/usr/local/etc/haproxy/haproxy.cfg", prefix="HAProxy")
            publish = f"{config['gateway_bind']}:{config['gateway_port']}:{config['gateway_port']}"
            if reconciling:
                remove(names(gateway_label))
            run("run", "-d", "--pull=never", "--restart=unless-stopped",
                "--name", gateway_name, "--label", gateway_label,
                "--network", client_network, "--network", backend_network, "-p", publish,
                "--volume", f"{config_path}:/usr/local/etc/haproxy/haproxy.cfg:ro,z", HAPROXY, prefix="HAProxy")
        except (subprocess.SubprocessError, OSError):
            if not reconciling:
                remove(names(gateway_label))
                remove(names(replica_label))
            raise
    except subprocess.SubprocessError as error:
        if diagnostics:
            diagnostics.failure(error)
        parser.exit(1, "LLM deployment failed during a container or NVIDIA command. Check the selected engine, CDI inventory and container logs locally.\n")
    except (ValueError, KeyError, TypeError, OSError) as error:
        if diagnostics:
            diagnostics.failure(error)
        detail = diagnostics.redact(error) if diagnostics else str(error)
        parser.exit(1, f"LLM deployment failed: {detail}\n")


if __name__ == "__main__":
    main()
