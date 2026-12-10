#!/usr/bin/env python3
"""Set up and operate a single-host Sahaya deployment."""
import argparse
import fcntl
from getpass import getpass
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

if sys.version_info < (3, 10):
    sys.exit("Sahaya needs Python 3.10+. On Ubuntu 20.04 use an administrator-provided newer interpreter or an account-local uv-managed Python.")
sys.dont_write_bytecode = True
import diagnostics
if __name__ == "__main__":
    sys.excepthook = diagnostics.unhandled
from llm import inventory, stack
import installer
import assets
from installer import SetupError, confirm

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / ".env.site"
ENV = ROOT / ".env"
REPLICAS = stack.ROOT / "replicas.json"
TOKEN = stack.ROOT / "gateway-token"
PREPARE_ENV = ROOT / "scripts/prepare-deployment-env.mjs"
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
TTS_DEVICES = (
    ("Ming", "PODMAN_MING_GPU_DEVICE", "MING3_GPU_DEVICE"),
    ("Qwen TTS", "PODMAN_QWEN_GPU_DEVICE", "QWEN3_TTS_GPU_DEVICE"),
    ("Resemble Enhance", "PODMAN_ENHANCE_GPU_DEVICE", "ENHANCE_GPU_DEVICE"),
)
INSTANCE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


def run(*command, check=True, **options):
    return installer.run(*command, check=check, **options)


def discover_devices():
    devices = inventory.discover(run=lambda command, **options: installer.run(*command, **options))
    diagnostics.event(f"Detected GPU inventory: {list(devices.values())}")
    return devices


def device_list(verbose=False, required=False):
    diagnostics.step("Detect available GPU devices")
    try:
        devices = discover_devices()
    except inventory.InventoryError as error:
        if required:
            raise
        diagnostics.failure(error)
        print(diagnostics.redact(error))
        return {}
    print("\nAvailable GPU devices")
    print("Select only devices assigned to you. Container access is checked at startup.")
    if devices and not verbose:
        print(f'{"No.":>4}  {"Device":28} {"Total":>10} {"Free":>10}  Access')
    for index, device in enumerate(devices.values(), 1):
        memory = f"{device.free}/{device.total} MiB free/total" if device.free is not None else "VRAM unknown"
        names = ", ".join(device.aliases) or "no matching CDI name"
        parent = f" parent={device.parent}" if device.parent else ""
        if verbose:
            print(f"  {index:2}. {device.description} {device.uuid}{parent} {names}, {memory}, {device.access}")
        else:
            description = f"GPU slice {device.description}" if device.parent else device.description
            total = f"{device.total / 1024:.1f} GiB" if device.total is not None else "unknown"
            free = f"{device.free / 1024:.1f} GiB" if device.free is not None else "unknown"
            access = "not selectable" if not device.aliases or device.access == "denied by NVML" else "unverified"
            print(f"{index:4}  {description:28} {total:>10} {free:>10}  {access}")
    return devices


def number(prompt, default, low, high, cast=int):
    while True:
        try:
            value = cast(input(f"{prompt} [{default}]: ").strip() or default)
            if low <= value <= high:
                return value
        except ValueError:
            pass
        print(f"Enter a value from {low} to {high}.")


def choose_device(devices, role, previous, assigned, rank=False, siblings=(), capability_floor=9):
    eligible = {}
    for index, device in enumerate(devices.values(), 1):
        if device.aliases and device.access != "denied by NVML":
            eligible[str(index)] = device
    if not eligible:
        raise SetupError("No selectable CDI devices. Inspect NVIDIA driver, access and nvidia-ctk cdi list, or use an independent endpoint.")
    default = next((index for index, item in eligible.items() if item.uuid == previous), "")
    while True:
        answer = input(f"{role} device number [{default or 'select'}] (q to cancel): ").strip()
        if answer.lower() == "q":
            raise SetupError("Setup cancelled.")
        device = eligible.get(answer or default)
        if not device:
            print("Select a numbered device with a CDI name and user access.")
            continue
        if rank and device.capability and float(device.capability) < capability_floor:
            print(f"This profile requires CUDA compute capability {capability_floor} or newer.")
            continue
        if rank and device.uuid in assigned:
            print("That device is already assigned to a vLLM rank.")
            continue
        if rank and siblings and bool(device.parent) != bool(siblings[0].parent):
            print("Use only whole GPUs or only MIG instances within one replica.")
            continue
        if any(item.parent == device.uuid or device.parent == item.uuid for item in assigned.values()):
            print("That device overlaps an allocated whole GPU or MIG instance.")
            continue
        return device


def endpoint(prompt, default=""):
    value = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip().rstrip("/") or default
    address = urlsplit(value)
    if address.scheme not in ("http", "https") or not address.hostname or address.username or address.password or address.query or address.fragment or re.search(r"[\s#'\"$]", value):
        raise SetupError("Provide a trusted HTTP(S) endpoint without embedded credentials or query parameters.")
    return value


def active_names(engine, include_stopped=False):
    options = ("--all",) if include_stopped else ()
    result = run(engine, "ps", *options, "--format", "{{.Names}}", capture_output=True)
    return set(result.stdout.split())


def owns_name(name, instance):
    return re.fullmatch(
        rf"{instance}-(?:app|render|qwen3-tts|ming3-tts|llama-gemma|postgres|llm-gateway|vllm-[0-9]+|(?:openmaic|render-service|ming3-tts|qwen3-tts|llama-gemma)-[0-9]+)",
        name,
    )


def gemma_path(path):
    path = path.resolve()
    if not path.is_absolute() or re.search(r"[\r\n\t#:,'\"$]", str(path)):
        raise SetupError("Use an absolute GGUF path without quotes, colons, commas or shell syntax.")
    try:
        with path.open("rb") as model:
            header = model.read(24)
        if (not path.is_file() or len(header) != 24 or header[:4] != b"GGUF"
                or int.from_bytes(header[4:8], "little") not in (2, 3)
                or not int.from_bytes(header[8:16], "little")):
            raise ValueError()
    except (OSError, ValueError) as error:
        raise SetupError(f"The selected file {path} is not a readable Gemma-compatible GGUF checkpoint.") from error
    return path


def gemma_memory(path):
    return max(8192, math.ceil(path.stat().st_size / 2**20) + 1536) if path.is_file() else 8192


def gemma_checkpoint_name(path):
    return not re.search(r"(?:^|[-_.])(?:mmproj|mtp)(?:[-_.]|$)", path.name, re.IGNORECASE)


def select_gemma(previous):
    roots = (ROOT / ".models/gemma", Path.home() / "models",
             Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface")) / "hub")
    candidates = sorted({path.resolve() for root in roots if root.is_dir()
                         for pattern in ("*gemma*/*.gguf", "*gemma*/snapshots/*/*.gguf", "gemma*.gguf")
                         for path in root.glob(pattern) if path.is_file() and gemma_checkpoint_name(path)})
    if previous:
        candidates = [Path(previous)] + [path for path in candidates if str(path) != previous]
    print("Gemma checkpoint")
    for index, path in enumerate(candidates, 1):
        print(f"  {index}. Reuse {path.name}")
    while True:
        choice = input("Choose a listed file, enter its absolute path, or type download: ").strip()
        if choice.casefold() == "download":
            return assets.MODELS["gemma"].location / assets.GEMMA_FILE, True
        if choice.isdecimal() and 1 <= int(choice) <= len(candidates):
            return gemma_path(candidates[int(choice) - 1]), False
        if choice.startswith(("/", "~/")):
            return gemma_path(Path(choice).expanduser()), False
        print("Enter a listed number, an absolute path, or download.")


def model_cache(site, config, edits):
    if site.get("SAHAYA_REUSE_CACHE"):
        return
    enabled = [assets.MODELS[name] for name in assets.selected({**site, **edits}, config)]
    roots = sorted({path.resolve() for parent in {Path.home(), ROOT.parent}
                    for path in parent.glob("*/.models") if path.is_dir() and path.resolve() != ROOT / ".models"})
    caches = [(sum(assets.verify_manifest(model, path) is not None for model in enabled), path) for path in roots]
    caches = sorted(((count, path) for count, path in caches if count), reverse=True)
    if caches:
        print("\nReusable verified model caches")
        for index, (count, path) in enumerate(caches, 1):
            print(f"  {index}. {path.parent.name} ({count} selected models)")
        selection = number("Reuse cache number (0 to skip)", 1, 0, len(caches))
        if selection:
            edits["SAHAYA_REUSE_CACHE"] = str(caches[selection - 1][1])


def configure_allocations(config, site, devices, instance, engine):
    edits = {}
    assigned = {}
    old_replicas = config["replicas"]
    staging = stack.is_staging(config)
    capability_floor = 7.5 if staging else 9
    label = "Tyrone FP16" if staging else "production FP8"
    selectable = [item for item in devices.values() if item.aliases and item.access != "denied by NVML"]
    production_available = any(not item.capability or float(item.capability) >= capability_floor for item in selectable)
    gemma_available = any((not item.capability or float(item.capability) >= 7.5)
                          and (item.total is None or item.total >= 8000) for item in selectable)
    default = {"gemma": "g", "external": "r"}.get(config.get("llm_backend"), "l")
    if site and site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" and config.get("llm_backend") != "gemma":
        default = "r"
    if default == "l" and not production_available:
        default = "g" if gemma_available else "r"
    print("\nChoose your AI model")
    print(f"  1. {label} Qwen with vLLM" + ("" if production_available else " (compatible assigned GPU required)"))
    print("  2. Lightweight Gemma with llama.cpp" + ("" if gemma_available else " (Turing or newer GPU with at least 8 GiB required)"))
    print("  3. Connect to an existing AI server")
    choice = input(f"Choose 1, 2 or 3 [{dict(l=1, g=2, r=3)[default]}]: ").strip().lower()
    remote = {"1": "l", "2": "g", "3": "r"}.get(choice, choice or default)
    if remote not in ("l", "g", "r"):
        raise SetupError("Select model option 1, 2 or 3.")
    llm_devices = set()
    edits.update(SAHAYA_LOCAL_GEMMA="false", PODMAN_GEMMA_GPU_DEVICE="", GEMMA_GPU_DEVICE="")
    if remote == "r":
        existing_external = site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" and site.get("SAHAYA_LOCAL_GEMMA") != "true"
        url = endpoint("Trusted OpenAI-compatible endpoint ending in /v1", site.get("OPENAI_BASE_URL", "") if existing_external else "")
        model = input("Served model ID" + (f" [{site['OPENAI_MODELS']}]" if existing_external else "") + ": ").strip()
        model = model or (site.get("OPENAI_MODELS", "") if existing_external else "")
        if not url.endswith("/v1") or not re.fullmatch(r"[A-Za-z0-9_.:/-]+", model):
            raise SetupError("Provide a /v1 endpoint and its exact served model ID.")
        edits.update(SAHAYA_JOIN_LLM_NETWORK="false", OPENAI_BASE_URL=url, OPENAI_MODELS=model,
                     DEFAULT_MODEL=f"openai:{model}")
    elif remote == "g":
        if not gemma_available:
            raise SetupError("Gemma needs an assigned CDI GPU with at least 8 GiB and compute capability 7.5 or newer.")
        device = choose_device(devices, "Gemma", site.get("GEMMA_GPU_DEVICE"), assigned, True, capability_floor=7.5)
        if device.total is not None and device.total < 8000:
            raise SetupError("Select a Gemma device with at least 8 GiB.")
        path, download = select_gemma(site.get("GEMMA_GGUF_PATH"))
        assigned[device.uuid] = device
        llm_devices.add(device.uuid)
        config.update(gemma_device=device.uuid, gemma_memory_mib=gemma_memory(path))
        edits.update(SAHAYA_JOIN_LLM_NETWORK="false", SAHAYA_LOCAL_GEMMA="true",
                     GEMMA_GGUF_PATH=str(path), GEMMA_DOWNLOAD=str(download).lower(),
                     GEMMA_GPU_DEVICE=device.uuid, PODMAN_GEMMA_GPU_DEVICE=device.aliases[0], GEMMA_SERVED_MODEL=assets.GEMMA_MODEL,
                     GEMMA_CONTEXT_SIZE="16384", LLAMA_CPP_IMAGE=assets.GEMMA_IMAGE,
                     OPENAI_BASE_URL="http://llama-gemma:8080/v1", OPENAI_MODELS=assets.GEMMA_MODEL,
                     DEFAULT_MODEL=f"openai:{assets.GEMMA_MODEL}")
    else:
        if not production_available:
            raise SetupError(f"No selectable GPU was found for {label}. Choose a compatible model or check CDI access.")
        count = number("LLM replicas", len(old_replicas), 1, 32)
        pp = 1 if staging else number("Pipeline parallel size", config["pipeline_parallel"], 1, 64)
        tp = 1 if staging else number("Tensor parallel size", config["tensor_parallel"], 1, 64)
        context = number("Context length", config["max_context"], 1, 8192 if staging else 262144)
        concurrency = number("Concurrent sequences per replica", config["max_concurrent"], 1, 1024)
        utilization = number("vLLM GPU memory utilization per device", config["gpu_memory_utilization"], 0.01, 1, float)
        if pp * tp * count > sum(bool(item.aliases) and item.access != "denied by NVML" for item in devices.values()):
            raise SetupError("The selected parallelism and replica count need more distinct CDI devices. Reduce the topology or request more assigned resources.")
        port = number("Gateway host port (loopback)", 18000 if instance != "sahaya" and config["gateway_port"] == 8000 else config["gateway_port"], 1024, 65535)
        replicas = []
        for replica in range(count):
            old = old_replicas[replica] if replica < len(old_replicas) else {}
            previous = old.get("devices", [])
            chosen = []
            for rank in range(pp * tp):
                device = choose_device(devices, f"Replica {replica + 1}, LLM rank {rank + 1}",
                                       previous[rank] if rank < len(previous) else None, assigned, True, chosen, capability_floor)
                chosen.append(device)
                assigned[device.uuid] = device
                llm_devices.add(device.uuid)
            replica_port = old.get("port", 8001 + replica)
            if replica_port == port:
                raise SetupError("Choose a gateway port different from the replica ports.")
            replicas.append({"port": replica_port, "devices": [item.uuid for item in chosen]})
        config.update(replicas=replicas, gateway_port=port, pipeline_parallel=pp, tensor_parallel=tp,
                      max_context=context, max_concurrent=concurrency, gpu_memory_utilization=utilization)
        edits.update(SAHAYA_JOIN_LLM_NETWORK="true", OPENAI_BASE_URL=f"http://{instance}-llm-gateway:{port}/v1",
                     OPENAI_MODELS=stack.model_name(config), DEFAULT_MODEL=f"openai:{stack.model_name(config)}")
    config["managed_llm"] = remote == "l"
    config["llm_backend"] = {"l": "vllm", "g": "gemma", "r": "external"}[remote]
    if remote != "g":
        config.pop("gemma_device", None)
        config.pop("gemma_memory_mib", None)
    services, estimates = {}, {}
    for index, (role, podman, docker) in enumerate(TTS_DEVICES):
        local = ("SAHAYA_LOCAL_MING", "SAHAYA_LOCAL_QWEN", "SAHAYA_WITH_ENHANCEMENT")[index]
        url_key = ("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL", None)[index]
        allow_cpu = index in (0, 2)
        device_key = "MING3_TTS_DEVICE" if index == 0 else "RESEMBLE_ENHANCE_DEVICE"
        default = "g"
        if site.get(local) == "false":
            default = "r" if url_key and site.get(url_key) else "s"
        elif allow_cpu and site.get(device_key) == "cpu":
            default = "c"
        choices = {"g": "[g]pu", "s": "[s]kip"}
        if url_key:
            choices["r"] = "[r]emote"
        if allow_cpu:
            choices["c"] = "[c]pu"
        choice = input(f"{role}: " + ", ".join(choices.values()) + f" [{default}]: ").strip().lower() or default
        if choice not in choices:
            raise SetupError(f"Invalid {role} deployment option.")
        edits[local] = "true" if choice in ("g", "c") else "false"
        edits[podman] = edits[docker] = ""
        if url_key:
            edits[url_key] = endpoint(f"{role} private URL", site.get(url_key, "")) if choice == "r" else ""
        if allow_cpu:
            edits[device_key] = "cpu" if choice == "c" else "cuda:0" if index == 0 else "cuda"
        if choice != "g":
            continue
        device = choose_device(devices, role, site.get(docker), assigned)
        if index < 2 and device.capability and float(device.capability) < 8:
            if index != 1 or float(device.capability) < 7.5 or (instance == "sahaya" and remote != "g"):
                raise SetupError(f"{role}'s local BF16 runtime requires Ampere-class or newer. Choose CPU where offered or a remote endpoint.")
            if site.get("QWEN3_TTS_DTYPE") != "float16" and not confirm("Use explicit FP16 for Qwen TTS in this isolated Turing deployment?"):
                raise SetupError("Qwen TTS FP16 staging declined.")
            edits["QWEN3_TTS_DTYPE"] = "float16"
        edits[podman], edits[docker] = device.aliases[0], device.uuid
        services[role] = device.uuid
        assigned[device.uuid] = device
    sharing = {uuid for uuid in services.values() if uuid in llm_devices or list(services.values()).count(uuid) > 1}
    for uuid in sorted(sharing):
        roles = [role for role, device in services.items() if device == uuid]
        llm_role = "Gemma" if remote == "g" else "vLLM"
        if not confirm(f"Share the selected GPU between " + ", ".join(([llm_role] if uuid in llm_devices else []) + roles) + "?"):
            raise SetupError("Sharing declined. Rerun setup and choose separate devices, a CPU worker, or remote endpoints.")
        item = assigned[uuid]
        if item.total is None or item.free is None:
            raise SetupError("Sharing requires visible total and free VRAM for this exact device.")
        for role in roles:
            suggested = 5200 if remote == "g" and role == "Qwen TTS" else 0
            estimates[role] = number(f"Estimated peak {role} VRAM (MiB)", config.get("service_memory_mib", {}).get(role, suggested),
                                     1, item.total)
            if role == "Qwen TTS":
                edits["QWEN3_TTS_GPU_MEMORY_FRACTION"] = f"{estimates[role] / item.total:.4f}"
    config.update(reserved_devices=list(dict.fromkeys(services.values())), shared_devices=sorted(sharing),
                  service_memory_mib=estimates, cdi_devices={uuid: item.aliases[0] for uuid, item in assigned.items()})
    edits.update(SAHAYA_LLM_MODE="gateway", SAHAYA_INSTANCE=instance,
                 SAHAYA_LLM_PROFILE=config.get("profile", "production"),
                 SAHAYA_HTTP_PORT=str(number("Sahaya host port (loopback)", int(site.get("SAHAYA_HTTP_PORT", 13000 if instance != "sahaya" else 3000)), 1024, 65535)),
                 SAHAYA_WITH_VIDEO=site.get("SAHAYA_WITH_VIDEO", "true"))
    if remote == "l" and int(edits["SAHAYA_HTTP_PORT"]) == config["gateway_port"]:
        raise SetupError("Sahaya and its gateway require different host ports.")
    ports = [edits["SAHAYA_HTTP_PORT"]]
    if remote == "l":
        ports.append(config["gateway_port"])
    while conflicts := installer.busy_ports(ports):
        print("Port already in use: " + ", ".join(conflicts))
        if remote == "l" and str(config["gateway_port"]) in conflicts:
            new_port = number("Choose another model gateway port", config["gateway_port"] + 1, 1024, 65535)
            if new_port in {replica["port"] for replica in config["replicas"]}:
                print("That port is reserved for a model replica.")
                continue
            config["gateway_port"] = new_port
            edits["OPENAI_BASE_URL"] = f"http://{instance}-llm-gateway:{new_port}/v1"
        else:
            edits["SAHAYA_HTTP_PORT"] = str(number("Choose another application port", int(edits["SAHAYA_HTTP_PORT"]) + 1, 1024, 65535))
        ports = [edits["SAHAYA_HTTP_PORT"]] + ([config["gateway_port"]] if remote == "l" else [])
        if len(set(map(str, ports))) < len(ports):
            raise SetupError("Choose different application and gateway ports.")
    print("\nInstallation summary")
    print(f"  AI model: {dict(l='Qwen with vLLM', g='Gemma with llama.cpp', r='Existing AI server')[remote]}")
    print(f"  Container engine: {engine}")
    print(f"  Application port: {edits['SAHAYA_HTTP_PORT']}")
    print("  Storage: persistent")
    print(f"  Video export: {'enabled' if edits['SAHAYA_WITH_VIDEO'] == 'true' else 'disabled'}")
    for index, (role, _, _) in enumerate(TTS_DEVICES):
        value = services.get(role)
        if not value:
            value = ("remote" if edits.get(("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL", "")[index])
                     else "CPU" if (index == 0 and edits.get("MING3_TTS_DEVICE") == "cpu") or
                     (index == 2 and edits.get("RESEMBLE_ENHANCE_DEVICE") == "cpu") else "skipped")
        print(f"  {role}: {'GPU' if value in services.values() else value}")
    print("GPU capacity estimates do not guarantee model or concurrent workload fit.")
    return edits


def email_domain(previous):
    hint = f" [{previous}]" if previous and DOMAIN.fullmatch(previous) else ""
    while True:
        domain = input(f"Allowed signup email domain{hint} (e.g. example.edu): ").strip().lower()
        if domain == "q":
            raise SetupError("Setup cancelled.")
        if not domain and hint:
            domain = previous
        if DOMAIN.fullmatch(domain):
            return domain
        print("Enter a domain such as example.edu, without an address, URL or @ prefix.")


def parse_env(source):
    values = json.loads(run(
        installer.node(), "--input-type=module", "-e",
        "import {readFileSync} from 'node:fs'; import {parseEnv} from 'node:util'; "
        "console.log(JSON.stringify(parseEnv(readFileSync(0, 'utf8'))))",
        input=source, capture_output=True, private_output=True,
    ).stdout)
    diagnostics.remember(*(value for key, value in values.items() if diagnostics.SECRET.search(key)))
    diagnostics.event(f"Parsed environment with {len(values)} settings.")
    return values


def update_env(source, changes):
    if not changes:
        return source
    lines = []
    for line in source.splitlines(keepends=True):
        assignment = re.match(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=", line)
        if not assignment or assignment[1] not in changes:
            lines.append(line)
    original = "".join(lines)
    return original + ("\n" if original and not original.endswith("\n") else "") + "".join(
        f"{key}={value}\n" for key, value in changes.items()
    )


def read_config_file(path, private=True):
    diagnostics.event(f"Read configuration file {path}")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        raise SetupError(f"Use a regular file for {path.relative_to(ROOT)} with the standard setup.")
    if not stat.S_ISREG(mode) or (private and path != REPLICAS and mode & 0o077):
        raise SetupError(f"Use a regular file with mode 0600 for {path.relative_to(ROOT)}.")
    value = path.read_bytes().decode()
    if path == TOKEN:
        diagnostics.remember(value.strip())
    return value


def read_replicas(source, path):
    diagnostics.step(f"Validate replica configuration {path}")
    if source is None:
        raise SetupError(f"Replica configuration is missing at {path}. Restore it and retry.")
    try:
        config = json.loads(source)
    except json.JSONDecodeError as error:
        raise SetupError(f"Invalid JSON in {path} at line {error.lineno}, column {error.colno}: {error.msg}. Restore a valid configuration and retry.") from error
    if not isinstance(config, dict) or not isinstance(config.get("replicas"), list):
        raise SetupError(f"{path} must contain a JSON object with a replicas array. Restore a valid configuration and retry.")
    return config


def validate_setup(config, site, devices, token, check_budget=True, running_roles=()):
    diagnostics.step("Validate configuration and GPU allocations")
    if not DOMAIN.fullmatch(site.get("OPENMAIC_ALLOWED_EMAIL_DOMAIN", "").lower()):
        raise SetupError("The signup domain is invalid. Run setup --reconfigure.")
    if len(site.get("OPENMAIC_SESSION_SIGNING_SECRET", "")) < 32:
        raise SetupError("The session secret is too short. Run setup --rotate-credentials.")
    model = site.get("OPENAI_MODELS")
    if site.get("SAHAYA_LLM_MODE") != "gateway" or not model or site.get("DEFAULT_MODEL") != f"openai:{model}":
        raise SetupError("The gateway model configuration is invalid.")
    local = config.get("managed_llm", True)
    gemma = config.get("llm_backend") == "gemma"
    instance = site.get("SAHAYA_INSTANCE", "sahaya")
    if local:
        stack.validate(config)
        if token != site.get("OPENAI_API_KEY") or not stack.TOKEN.fullmatch(token or ""):
            raise SetupError("The gateway credentials differ. Run setup --rotate-credentials.")
        if model != stack.model_name(config) or site.get("OPENAI_BASE_URL") != f"http://{instance}-llm-gateway:{config['gateway_port']}/v1":
            raise SetupError("The app endpoint does not match the configured local production gateway.")
    if gemma:
        if (token != site.get("OPENAI_API_KEY") or not stack.TOKEN.fullmatch(token or "")
                or model != assets.GEMMA_MODEL or site.get("OPENAI_BASE_URL") != "http://llama-gemma:8080/v1"
                or site.get("SAHAYA_LOCAL_GEMMA") != "true"
                or config["gemma_device"] != site.get("GEMMA_GPU_DEVICE")
                or site.get("LLAMA_CPP_IMAGE") != assets.GEMMA_IMAGE):
            raise SetupError("The local Gemma configuration is inconsistent. Run setup --reconfigure.")
        if site.get("GEMMA_DOWNLOAD") != "true":
            gemma_path(Path(site["GEMMA_GGUF_PATH"]))
    gemma_estimate = gemma_memory(Path(site["GEMMA_GGUF_PATH"])) if gemma else 0
    llm = ({uuid for replica in config["replicas"] for uuid in replica["devices"]} if local
           else {config["gemma_device"]} if gemma else set())
    budgets = {}
    allocated = set()
    for role, podman, docker in TTS_DEVICES:
        alias = site.get(podman)
        if not alias:
            continue
        uuid = site.get(docker) or alias.removeprefix(inventory.PREFIX)
        item = inventory.require_selected(devices, uuid, alias)
        if not item.aliases:
            raise SetupError(f"{role} cannot resolve its CDI device.")
        budgets.setdefault(uuid, []).append((role, config.get("service_memory_mib", {}).get(role, 0)))
        allocated.add(uuid)
    if allocated != set(config.get("reserved_devices", [])):
        raise SetupError("Voice service assignments differ from the reserved devices. Run setup --reconfigure.")
    combined = llm | allocated
    aliases = {site[docker]: site[podman] for _, podman, docker in TTS_DEVICES if site.get(docker)}
    aliases.update(config.get("cdi_devices", {}))
    if gemma:
        aliases[config["gemma_device"]] = site["PODMAN_GEMMA_GPU_DEVICE"]
    inventory.validate_allocations(devices, combined, aliases)
    if local and check_budget:
        for index, replica in enumerate(config["replicas"], 1):
            cards = [devices.get(uuid.lower()) for uuid in replica["devices"]]
            if all(item and item.total is not None for item in cards):
                planned = sum(item.total * config["gpu_memory_utilization"] for item in cards)
                staging = stack.is_staging(config)
                bytes_on_disk = 8_061_000_000 if staging else 30_890_041_705
                min_estimate = 8_000_000_000 if staging else 27_000_000_000
                print(f"Replica {index}: ~{planned / 1024:.1f} GiB configured GPU budget. The pinned snapshot is ~{bytes_on_disk / 2**30:.1f} GiB on disk, before runtime and KV-cache overhead.")
                if planned < min_estimate / 2**20:
                    raise SetupError("The planned GPU budget is below a first-pass checkpoint estimate. Add capacity or use an independent endpoint; precision and offload stay fixed.")
    for uuid in sorted(combined):
        item = devices[uuid.lower()]
        minimum = 7.5 if gemma or stack.is_staging(config) else 9
        if uuid in llm and item.capability and float(item.capability) < minimum:
            raise SetupError(f"The selected local serving profile requires CUDA compute capability {minimum}.")
        if (uuid in llm and check_budget and "AI model" not in running_roles
                and item.free is not None and (gemma or item.total is not None)):
            required = gemma_estimate if gemma else math.ceil(item.total * config["gpu_memory_utilization"])
            if item.free < required:
                raise SetupError(f"The selected AI GPU has {item.free} MiB free and needs an estimated {required} MiB. Free your own allocation or select a different device.")
        workers = budgets.get(uuid, [])
        if len(workers) + (uuid in llm) > 1:
            if uuid not in config.get("shared_devices", []) or any(not isinstance(cost, int) or cost <= 0 for _, cost in workers):
                raise SetupError("GPU sharing requires explicit allocation and per-service VRAM estimates.")
            if item.total is None or (check_budget and item.free is None):
                raise SetupError("No memory telemetry is available for the shared GPU.")
            estimate = sum(cost for _, cost in workers)
            additional = sum(cost for role, cost in workers if role not in running_roles)
            if uuid in llm:
                model_budget = gemma_estimate if gemma else math.ceil(item.total * config["gpu_memory_utilization"])
                estimate += model_budget
                if "AI model" not in running_roles:
                    additional += model_budget
            if estimate > item.total:
                raise SetupError(f"Estimated shared demand is {estimate} MiB, exceeding {item.total} MiB total. Use separate resources or revise allocations.")
            if check_budget and additional > item.free:
                raise SetupError(f"Starting the remaining services needs an estimated {additional} MiB, exceeding {item.free} MiB free. Release capacity or revise allocations.")
            print(f"Estimated shared peak: {estimate} MiB. Confirm actual peak under concurrent load.")


def publish_config(directory, outputs):
    # Stage and validate everything before changing installed files. Retain the
    # old files until all replacements succeed so an interrupted update can roll back.
    changes = []
    for path, content in outputs.items():
        if path.exists() and path.read_bytes() == content:
            continue
        staged = directory / f"new-{path.name}"
        backup = directory / f"old-{path.name}"
        staged.write_bytes(content)
        staged.chmod(0o600)
        if path.exists():
            shutil.copy2(path, backup)
        changes.append((path, staged, backup))
    applied = []
    try:
        for path, staged, backup in changes:
            diagnostics.event(f"Publish configuration file {path}")
            applied.append((path, staged, backup))
            os.replace(staged, path)
    except (OSError, KeyboardInterrupt):
        for path, staged, backup in reversed(applied):
            if staged.exists():
                continue
            if backup.exists():
                os.replace(backup, path)
            else:
                path.unlink()
        raise


def setup(reconfigure, rotate, engine, instance, runtime, keep_groups, profile=None, verbose=False, guide=False):
    os.umask(0o077)
    installer.check_utilities("git", "curl", "bash", "grep", "sed", "awk", "tar")
    installer.host_resources()
    installer.node()
    diagnostics.step(f"Open configuration lock {ROOT / '.env.setup.lock'}")
    with (ROOT / ".env.setup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("Setup is already running in this checkout.") from None
        setup_locked(reconfigure, rotate, engine, instance, runtime, keep_groups, profile, verbose, guide)


def setup_locked(reconfigure, rotate, engine, instance, runtime, keep_groups, profile, verbose=False, guide=False):
    diagnostics.step("Read existing deployment configuration")
    site_text = read_config_file(SITE)
    env_text = read_config_file(ENV)
    replica_text = read_config_file(REPLICAS)
    token_text = read_config_file(TOKEN)
    if site_text is None and env_text is not None:
        raise SetupError("Restore .env.site before setup can update an existing .env.")
    if env_text is not None and not env_text.startswith("# Generated by scripts/prepare-deployment-env.mjs\n"):
        raise SetupError("An operator-managed .env exists. Back it up and see the administrator guide.")
    site = parse_env(site_text) if site_text is not None else {}
    configured_instance = site.get("SAHAYA_INSTANCE", "sahaya")
    instance = instance or configured_instance
    if not INSTANCE_NAME.fullmatch(instance) or (site_text and instance != configured_instance):
        raise SetupError("Use a lowercase deployment name in a separate checkout. Renaming an existing deployment is unsupported.")
    if site_text and not reconfigure and (
        (runtime and runtime != site.get("SAHAYA_PODMAN_RUNTIME")) or
        (keep_groups and site.get("PODMAN_KEEP_GROUPS") != "true")
    ):
        raise SetupError("Use setup --reconfigure to change runtime or group options.")
    runtime = runtime or site.get("SAHAYA_PODMAN_RUNTIME", "")
    keep_groups = keep_groups or site.get("PODMAN_KEEP_GROUPS") == "true"
    if engine == "docker" and (runtime or keep_groups):
        raise SetupError("Custom Podman runtime/group options require --engine podman.")
    engine_runtime = installer.check_engine(engine, runtime or ("crun" if keep_groups else ""), probe=True)
    runtime = runtime or engine_runtime
    installer.prepare_container_network(engine, runtime)
    if keep_groups and engine_runtime != "crun":
        raise SetupError("Supplementary groups require crun. Select a compatible runtime or ask the administrator for direct device access.")
    if guide:
        print("[OK] Container runtime and networking checks passed.")
        print("\nStep 2 of 6: Configure Sahaya")
    diagnostics.step("Step 2 of 6: Configure Sahaya" if guide else "Configure Sahaya", phase=guide)
    template_path = stack.ROOT / "replicas.example.json"
    config = read_replicas(replica_text, REPLICAS) if replica_text is not None else read_replicas(
        read_config_file(template_path, private=False), template_path)
    existing_profile = config.get("profile", "production")
    if profile and profile != existing_profile:
        if replica_text is not None and not reconfigure:
            raise SetupError("Use setup --reconfigure to switch serving profiles.")
        if profile == stack.STAGING_PROFILE:
            config.update(profile=profile, image=stack.STAGING_IMAGE, pipeline_parallel=1,
                          tensor_parallel=1, max_context=8192, max_concurrent=2, gpu_memory_utilization=0.80)
        else:
            template = read_replicas(read_config_file(template_path, private=False), template_path)
            for key in ("image", "pipeline_parallel", "tensor_parallel", "max_context", "max_concurrent", "gpu_memory_utilization"):
                config[key] = template[key]
            config["profile"] = "production"
    if stack.is_staging(config) and instance == "sahaya":
        raise SetupError("Use a separate staging instance name with --profile tyrone-t4.")
    if config.get("token_file") != "./gateway-token":
        raise SetupError("The existing token path uses manual configuration. See the administrator guide.")
    configure = reconfigure or replica_text is None or site_text is None
    diagnostics.step(f"List {engine} containers for deployment {instance}")
    names = active_names(engine)
    previous_engine = site.get("SAHAYA_DEPLOY_ENGINE")
    if previous_engine and previous_engine != engine and (configure or rotate):
        names |= active_names(previous_engine)
    running = any(owns_name(name, instance) for name in names)
    if site_text is None:
        diagnostics.step(f"Check for container, network and data directory conflicts for {instance}")
        occupied = active_names(engine, include_stopped=True)
        proposed = f"sahaya-{re.sub(r'[^a-z0-9-]', '-', ROOT.name.lower())[:24].strip('-') or 'app'}"
        def in_use(name):
            # Resolving a home directory is unnecessary for Docker, and must
            # not fail when the operator already supplied XDG_DATA_HOME.
            if engine == "podman":
                data_home = os.environ.get("XDG_DATA_HOME")
                try:
                    data = (Path(data_home) if data_home else Path.home() / ".local/share") / name
                except RuntimeError as error:
                    raise SetupError("Cannot determine the deployment account's home directory. Set XDG_DATA_HOME to a writable data directory and retry.") from error
                diagnostics.event(f"Check data directory {data}")
                try:
                    data.stat()
                except FileNotFoundError:
                    pass
                else:
                    return True
            networks = ([f"{name}-{suffix}" for suffix in ("app", "inference", "render", "llm")] if engine == "podman"
                        else [f"{name}_{suffix}" for suffix in ("default", "inference", "render")])
            return (any(owns_name(existing, name) for existing in occupied)
                    or any(installer.output(engine, "network", "inspect", "--format", "{{.Name}}", network)
                           for network in networks))
        while in_use(instance):
            if proposed == instance:
                proposed = f"{proposed[:27]}-new"
            instance = input(f"That deployment name, network or data directory already exists. Choose another [{proposed}]: ").strip() or proposed
            if not INSTANCE_NAME.fullmatch(instance):
                raise SetupError("Use a lowercase deployment name with letters, numbers and hyphens.")
        running = False
    if running and (configure or rotate):
        raise SetupError("This deployment has running services. Stop them before setup changes configuration.")
    diagnostics.step("Detect available GPU devices")
    devices = device_list(verbose) if configure or verbose else (discover_devices() if
              (config.get("managed_llm", True) or config.get("gemma_device") or config.get("reserved_devices")) else {})
    edits = {}
    if configure:
        edits = configure_allocations(config, site, devices, instance, engine)
        model_cache(site, config, edits)
        edits["OPENMAIC_ALLOWED_EMAIL_DOMAIN"] = email_domain(site.get("OPENMAIC_ALLOWED_EMAIL_DOMAIN", ""))
        edits["SAHAYA_DEPLOY_ENGINE"] = engine
        if runtime:
            edits["SAHAYA_PODMAN_RUNTIME"] = runtime
        if keep_groups:
            edits["PODMAN_KEEP_GROUPS"] = "true"
    local = config.get("managed_llm", True) or config.get("llm_backend") == "gemma"
    token = token_text.strip() if token_text is not None else site.get("OPENAI_API_KEY")
    if local:
        if site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" and site.get("SAHAYA_LOCAL_GEMMA") != "true":
            token = None
        if rotate or not token:
            token = secrets.token_hex(32)
            edits["OPENAI_API_KEY"] = token
        else:
            if "OPENAI_API_KEY" in site and site["OPENAI_API_KEY"] != token:
                raise SetupError("The gateway credentials differ. Run setup --rotate-credentials.")
            if "OPENAI_API_KEY" not in site:
                edits["OPENAI_API_KEY"] = token
    elif rotate or (configure and (
        site.get("SAHAYA_JOIN_LLM_NETWORK") != "false" or site.get("SAHAYA_LOCAL_GEMMA") == "true"
        or edits["OPENAI_BASE_URL"] != site.get("OPENAI_BASE_URL")
    )):
        api_key = getpass("OpenAI-compatible endpoint bearer token: ").strip()
        diagnostics.remember(api_key)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", api_key):
            raise SetupError("Enter the endpoint's single-line bearer token.")
        edits["OPENAI_API_KEY"] = api_key
    if rotate or "OPENMAIC_SESSION_SIGNING_SECRET" not in site:
        edits["OPENMAIC_SESSION_SIGNING_SECRET"] = secrets.token_hex(32)
    diagnostics.remember(*(value for key, value in edits.items() if diagnostics.SECRET.search(key)))
    updated = update_env(site_text or "", edits)
    validate_setup(config, parse_env(updated), devices, token, check_budget=not running)
    if (configure or rotate) and not confirm("Save this deployment configuration?"):
        raise SetupError("Setup cancelled.")
    diagnostics.step(f"Generate and save deployment configuration in {ROOT}")
    with tempfile.TemporaryDirectory(prefix=".env.setup-", dir=ROOT) as scratch:
        directory = Path(scratch)
        draft_site = directory / "site"
        draft_env = directory / "environment"
        draft_site.write_text(updated)
        run(installer.node(), PREPARE_ENV, draft_site, draft_env, stdout=subprocess.DEVNULL)
        generated = draft_env.read_bytes()
        if env_text is not None:
            if not env_text.startswith("# Generated by scripts/prepare-deployment-env.mjs\n"):
                raise SetupError("An operator-managed .env exists. Back it up and see the administrator guide.")
            if not (reconfigure or rotate) and ENV.read_bytes() != generated:
                raise SetupError("Existing .env differs from .env.site. See the administrator guide to refresh it explicitly.")
        replica_data = json.dumps(config, indent=2) + "\n" if configure else replica_text
        outputs = {REPLICAS: replica_data.encode(), SITE: updated.encode(), ENV: generated}
        if local:
            outputs[TOKEN] = (token + "\n").encode()
        publish_config(directory, outputs)
    if (ROOT / ".env.local").exists():
        print("Warning: .env.local can override Docker settings. Keep it outside the deployment checkout.", file=sys.stderr)
    print("Configuration validated. For a new deployment, run deploy/sahaya download, then deploy/sahaya build.")


def load_deployment(args, prepare=False):
    diagnostics.step("Load the generated deployment configuration")
    env_text, replica_text = read_config_file(ENV), read_config_file(REPLICAS)
    if env_text is None or replica_text is None:
        if not prepare or not confirm("Deployment configuration is missing. Run setup now?"):
            raise SetupError("Run deploy/sahaya setup before operating this deployment.")
        setup(False, False, args.engine or "podman", args.instance, args.oci_runtime, args.keep_groups, args.profile)
        env_text, replica_text = read_config_file(ENV), read_config_file(REPLICAS)
    return parse_env(env_text), read_replicas(replica_text, REPLICAS)


def download(site, config):
    os.umask(0o077)
    pending = assets.pending(site, config)
    if not pending:
        print("All selected model artifacts and source revisions are verified.")
        return
    installer.check_utilities("git")
    python = installer.hf_python()
    installer.logged("Preparing selected models", python, ROOT / "deploy/assets.py", *pending,
                     env={**os.environ, "SAHAYA_REUSE_CACHE": site.get("SAHAYA_REUSE_CACHE", "")},
                     model_progress=True)


def commands(site, engine):
    instance = site.get("SAHAYA_INSTANCE", "sahaya")
    if not INSTANCE_NAME.fullmatch(instance):
        raise SetupError("Invalid deployment instance name.")
    if site.get("SAHAYA_DEPLOY_ENGINE", engine) != engine:
        raise SetupError(f"This instance is configured for {site['SAHAYA_DEPLOY_ENGINE']}. Stop it on that engine before reconfiguring.")
    llm = [sys.executable, stack.ROOT / "stack.py", "--engine", engine, "--instance", instance]
    if engine == "podman":
        runtime = site.get("SAHAYA_PODMAN_RUNTIME")
        if runtime:
            llm += ["--oci-runtime", runtime]
        if site.get("PODMAN_KEEP_GROUPS") == "true":
            llm.append("--keep-groups")
        app = [ROOT / "deploy/podman/sahaya-podman", "--env-file", ENV, "--mode", "tts"]
    else:
        app = ["docker", "compose", "-p", instance, "-f", "docker-compose.yml"]
        if site.get("SAHAYA_JOIN_LLM_NETWORK") == "true":
            app += ["-f", "docker-compose.llm.yml"]
        if site.get("SAHAYA_WITH_ENHANCEMENT") == "true":
            app += ["-f", "docker-compose.enhance.yml"]
            if site.get("RESEMBLE_ENHANCE_DEVICE") == "cpu":
                app += ["-f", "docker-compose.enhance-cpu.yml"]
        if site.get("MING3_TTS_DEVICE") == "cpu" and site.get("SAHAYA_LOCAL_MING", "true") == "true":
            app += ["-f", "docker-compose.ming-cpu.yml"]
        for key, profile in (("SAHAYA_LOCAL_MING", "gpu-ming"), ("SAHAYA_LOCAL_QWEN", "gpu-qwen"), ("SAHAYA_WITH_VIDEO", "video-export")):
            if site.get(key, "true") == "true":
                app += ["--profile", profile]
        if site.get("SAHAYA_LOCAL_GEMMA") == "true":
            app += ["--profile", "gpu-gemma"]
    return instance, app, llm


def images_ready(site, config, engine, instance, app):
    if engine == "podman":
        images = [f"localhost/{instance}-app:local"]
        for key, name in (("SAHAYA_LOCAL_MING", "ming3-tts"), ("SAHAYA_LOCAL_QWEN", "qwen3-tts"), ("SAHAYA_WITH_VIDEO", "render")):
            if site.get(key, "true") == "true":
                images.append(f"localhost/{instance}-{name}:local")
    else:
        images = run(*app, "config", "--images", capture_output=True).stdout.split()
    if config.get("llm_backend") == "gemma" and site["LLAMA_CPP_IMAGE"] not in images:
        images.append(site["LLAMA_CPP_IMAGE"])
    if config.get("managed_llm", True):
        images.extend([config["image"], stack.HAPROXY])
    return bool(images) and all(
        run(engine, "image", "inspect", "--format", "{{.Id}}", image, check=False, capture_output=True).returncode == 0
        for image in images
    )


def services(site, config, engine):
    instance = site.get("SAHAYA_INSTANCE", "sahaya")
    model = "llm-gateway" if config.get("managed_llm", True) else (
        "llama-gemma" if config.get("llm_backend") == "gemma" else None)
    suffixes = {
        "AI model": model,
        "Ming": "ming3-tts" if site.get("SAHAYA_LOCAL_MING", "true") == "true" else None,
        "Qwen TTS": "qwen3-tts" if site.get("SAHAYA_LOCAL_QWEN", "true") == "true" else None,
        "Video renderer": ("render" if engine == "podman" else "render-service") if site.get("SAHAYA_WITH_VIDEO") == "true" else None,
        "Application": "app" if engine == "podman" else "openmaic",
    }
    return {role: f"{instance}-{suffix}" + ("-1" if engine == "docker" and suffix != "llm-gateway" else "")
            for role, suffix in suffixes.items() if suffix}


def readiness(site, config, engine, wait=False):
    selected = services(site, config, engine)
    deadline = time.monotonic() + 600
    previous = {}
    while True:
        states = {}
        for role, name in selected.items():
            state = installer.output(engine, "inspect", "--format", "{{json .State}}", name, private_output=True)
            info = json.loads(state) if state else {}
            status = info.get("Status")
            health = (info.get("Health") or {}).get("Status")
            if status == "running":
                if engine == "podman" and health != "healthy" and wait and (
                    role != "AI model" or config.get("llm_backend") == "gemma"
                ):
                    if run(engine, "healthcheck", "run", name, check=False, capture_output=True).returncode == 0:
                        health = "healthy"
                if not health and role == "AI model" and config.get("managed_llm", True):
                    health = "healthy" if installer.output("curl", "-fsS", "--max-time", "3",
                        f"http://127.0.0.1:{config['gateway_port']}/health") else "starting"
                states[role] = {"healthy": "Ready", "unhealthy": "Unhealthy"}.get(health, "Starting")
            else:
                states[role] = "Stopped" if status in {"exited", "stopped", "created"} else (
                    "Starting" if status == "restarting" else "Unavailable")
        if states != previous:
            for role, state in states.items():
                if state != previous.get(role):
                    print(f"  {role:17} {state}", flush=True)
            previous = states
        if not wait or all(state == "Ready" for state in states.values()):
            return states
        if time.monotonic() >= deadline:
            raise SetupError("Some services did not become ready. Run deploy/sahaya status --verbose and see the installation log.")
        time.sleep(5)


def enhancement_readiness_path():
    return ROOT / ".models/.enhancement-ready"


def app_start_id(site, config, engine):
    return installer.output(engine, "inspect", "--format", "{{.Id}} {{.State.StartedAt}}",
                            services(site, config, engine)["Application"])


def operate(action, engine, site, config):
    diagnostics.step(f"{action.capitalize()} deployment services with {engine}")
    instance, app, llm = commands(site, engine)
    local_llm = config.get("managed_llm", True)
    secrets_to_hide = [value for name, value in site.items() if re.search(r"KEY|SECRET|TOKEN|PASSWORD", name)]
    if action == "build":
        if local_llm:
            installer.logged("Preparing the model gateway images", *llm, "build", secrets=secrets_to_hide)
        installer.logged("Building application and service images", *app, "build", secrets=secrets_to_hide)
        if engine == "docker" and config.get("llm_backend") == "gemma":
            installer.logged("Preparing the Gemma runtime", *app, "pull", "llama-gemma")
    elif action == "start":
        names = active_names(engine)
        service_names = set(services(site, config, engine).values())
        if service_names <= names:
            print("Sahaya containers are already running.")
            readiness(site, config, engine, wait=True)
            return 0
        devices = discover_devices() if (local_llm or config.get("gemma_device") or config.get("reserved_devices")) else {}
        expected = {f"{instance}-llm-gateway", *(f"{instance}-vllm-{index}" for index in range(1, len(config["replicas"]) + 1))}
        running_roles = {role for role, name in services(site, config, engine).items() if name in names}
        if local_llm and not expected <= names:
            running_roles.discard("AI model")
        if "Application" in running_roles:
            running_roles.add("Resemble Enhance")
        validate_setup(config, site, devices, site.get("OPENAI_API_KEY"), running_roles=running_roles)
        if config.get("llm_backend") == "gemma":
            gemma_path(Path(site["GEMMA_GGUF_PATH"]))
        if not {f"{instance}-app", f"{instance}-openmaic-1"} & names:
            installer.check_host_ports([site.get("SAHAYA_HTTP_PORT", "3000")])
        if local_llm and not expected <= names:
            if expected & names:
                raise SetupError("The gateway is partly running. Stop this deployment before restarting it.")
            installer.logged("Starting the model gateway", *llm, "start", "--replace-stopped", secrets=secrets_to_hide)
        installer.logged("Starting the selected services", *app, *(("start",) if engine == "podman" else (
            "up", "--wait", "--wait-timeout", "600", "--no-build")),
            env={**os.environ, "SAHAYA_RESUME_RUNNING": "true"}, secrets=secrets_to_hide)
        readiness(site, config, engine, wait=True)
    elif action == "status":
        print("Sahaya deployment status")
        states = readiness(site, config, engine)
        if config.get("llm_backend") == "external" or (not local_llm and config.get("llm_backend") != "gemma"):
            print("  AI model          External (use verify to test)")
        if site.get("SAHAYA_WITH_ENHANCEMENT") == "true":
            checked = enhancement_readiness_path()
            state = states["Application"]
            if state == "Ready":
                epoch = app_start_id(site, config, engine)
                state = "Ready" if epoch and checked.is_file() and checked.read_text() == epoch else "Use verify to check"
            print(f"  Voice enhancement {state}")
        if not installer.VERBOSE:
            return 0
    if action in ("status", "stop"):
        app_action = "ps" if engine == "docker" and action == "status" else action
        first = run(*app, app_action, check=False)
        second = run(*llm, action, check=False) if local_llm else None
        return first.returncode or (second.returncode if second else 0)
    elif action == "verify":
        curl = ("curl", "-fsS", "--max-time", "5")
        run(*curl, f"http://127.0.0.1:{site.get('SAHAYA_HTTP_PORT', 3000)}/api/health")
        acceptance = [sys.executable, stack.ROOT / "acceptance.py"]
        if local_llm:
            run(*curl, f"http://127.0.0.1:{config['gateway_port']}/health")
            acceptance += ["--base-url", f"http://127.0.0.1:{config['gateway_port']}/v1", "--token-file", TOKEN,
                           "--model", stack.model_name(config)]
        elif config.get("llm_backend") == "gemma":
            acceptance += ["--base-url", site["OPENAI_BASE_URL"], "--model", site["OPENAI_MODELS"],
                           "--token-file", TOKEN, "--engine", engine,
                           "--container", services(site, config, engine)["Application"]]
        else:
            acceptance += ["--base-url", site.get("SAHAYA_LLM_VERIFY_URL") or site["OPENAI_BASE_URL"],
                           "--model", site["OPENAI_MODELS"]]
        if engine == "podman":
            for key, name in (("SAHAYA_LOCAL_MING", "ming3-tts"), ("SAHAYA_LOCAL_QWEN", "qwen3-tts"),
                              ("SAHAYA_WITH_VIDEO", "render"), ("SAHAYA_LOCAL_GEMMA", "llama-gemma")):
                if site.get(key, "false" if key == "SAHAYA_LOCAL_GEMMA" else "true") == "true":
                    run("podman", "healthcheck", "run", f"{instance}-{name}")
            worker = ("podman", "exec", f"{instance}-app")
        else:
            worker = (*app, "exec", "-T", "openmaic")
        for key in ("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL"):
            url = site.get(key)
            if url:
                health = json.loads(run(*curl, url.rstrip("/") + "/health", capture_output=True, private_output=True).stdout)
                if not health.get("ok") or not health.get("modelLoaded"):
                    raise SetupError(f"Remote endpoint configured by {key} is not ready.")
        if site.get("SAHAYA_WITH_ENHANCEMENT") == "true":
            epoch = app_start_id(site, config, engine)
            run(*worker, "/opt/conda/bin/python", "services/resemble-enhance/worker.py",
                "--device", site.get("RESEMBLE_ENHANCE_DEVICE", "cuda"), "--health")
            if epoch:
                checked = enhancement_readiness_path()
                checked.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with tempfile.NamedTemporaryFile(mode="w", dir=checked.parent, delete=False) as scratch:
                    scratch.write(epoch)
                os.replace(scratch.name, checked)
            print("  Voice enhancement Ready")
        run(*acceptance, env={**os.environ, "SAHAYA_ACCEPTANCE_TOKEN": site.get("OPENAI_API_KEY", "")})
        print("Inference verification passed.")
    return 0


def ensure_assets(site, config):
    if assets.pending(site, config):
        if not confirm("Selected models or sources are missing or unverified. Download and verify them now?"):
            raise SetupError("Model provisioning declined. Run deploy/sahaya download when ready.")
        download(site, config)


def report_failure(error, reason=None, code=1):
    try:
        diagnostics.failure(error)
    except OSError as logging_error:
        print(f"Cannot write to the diagnostic log: {logging_error.strerror or type(logging_error).__name__}.",
              file=sys.stderr)
    if reason is None:
        if isinstance(error, OSError):
            location = f" at {error.filename}" if error.filename else ""
            reason = f"{error.strerror or error}{location}. Check that path and the deployment account's access."
            if error.errno == 28:
                reason = f"Storage is full{location}. Free space or check the deployment quota and retry."
        elif isinstance(error, subprocess.CalledProcessError):
            command = error.cmd if isinstance(error.cmd, str) else diagnostics.command_text(error.cmd)
            reason = f"Command exited with status {error.returncode}: {command}. Review its stderr in the diagnostic log."
        else:
            reason = f"{type(error).__name__}: {error}"
    heading = diagnostics.stage or diagnostics.operation or "Deployment"
    print(f"\n[FAILED] {heading}\nOperation: {diagnostics.operation or heading}\nReason: {diagnostics.redact(reason)}",
          file=sys.stderr)
    path = os.environ.get("SAHAYA_DIAGNOSTIC_LOG")
    if path:
        print(f"Diagnostic log: {path}\nView details: deploy/sahaya logs", file=sys.stderr)
    return code


class DeploymentParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(report_failure(SetupError(message), message, 2))


def main():
    parser = DeploymentParser(prog="deploy/sahaya", description=__doc__)
    parser.add_argument("action", choices=["inspect", "install", "setup", "download", "build", "start", "status", "verify", "restart", "stop"])
    parser.add_argument("--verbose", action="store_true", help="Show detailed hardware and installer diagnostics")
    parser.add_argument("--engine", choices=["podman", "docker"], help="Container engine, normally selected during setup")
    parser.add_argument("--profile", choices=["production", stack.STAGING_PROFILE], help="Select a pinned local serving profile")
    parser.add_argument("--instance", help="Isolate a new deployment with this container/network name prefix")
    parser.add_argument("--oci-runtime", help="Configure an installed Podman OCI runtime")
    parser.add_argument("--keep-groups", action="store_true", help="Preserve administrator-approved supplementary GPU groups with crun")
    parser.add_argument("--reconfigure", action="store_true", help="Select devices and email domain again, preserving credentials")
    parser.add_argument("--rotate-credentials", action="store_true", help="Replace gateway and session credentials")
    args = parser.parse_args()
    installer.VERBOSE = args.verbose
    diagnostics.verbose = args.verbose
    diagnostics.step(f"{args.action.capitalize()} Sahaya", phase=True)
    diagnostics.event(f"Selected options: engine={args.engine or 'configured'}, profile={args.profile or 'configured'}, "
                      f"reconfigure={args.reconfigure}, rotate_credentials={args.rotate_credentials}")
    if args.action not in ("inspect", "setup", "install") and any((
        args.instance, args.oci_runtime, args.keep_groups, args.reconfigure, args.rotate_credentials, args.profile,
    )):
        parser.error("Instance, runtime and reconfiguration options apply to setup or install.")
    try:
        if args.action == "inspect":
            installer.host_resources()
            installer.host_tools(args.engine or "podman", args.oci_runtime)
            device_list(True, required=True)
            return 0
        if args.action in ("setup", "install"):
            os.umask(0o077)
            if args.action == "install":
                print("\n========================================\n            SAHAYA INSTALLER\n========================================")
                print("\nStep 1 of 6: Check the server")
                diagnostics.step("Step 1 of 6: Check the server", phase=True)
            existing = parse_env(read_config_file(SITE)) if SITE.is_file() else {}
            engine = args.engine or existing.get("SAHAYA_DEPLOY_ENGINE", "podman")
            setup(args.reconfigure, args.rotate_credentials, engine, args.instance, args.oci_runtime,
                  args.keep_groups, args.profile, args.verbose, guide=args.action == "install")
            if args.action == "setup":
                site, config = load_deployment(args)
                if assets.pending(site, config):
                    installer.hf_python()
                return 0
        site, config = load_deployment(args, prepare=args.action in ("download", "build", "start"))
        engine = args.engine or site.get("SAHAYA_DEPLOY_ENGINE", "podman")
        if args.action == "download":
            download(site, config)
            return 0
        instance, app, _ = commands(site, engine)
        installer.check_engine(engine, site.get("SAHAYA_PODMAN_RUNTIME", ""))
        if args.action != "status":
            installer.prepare_container_network(engine, site.get("SAHAYA_PODMAN_RUNTIME", ""))
        if args.action in ("install", "build", "start", "restart"):
            if config.get("managed_llm", True) or config.get("gemma_device") or config.get("reserved_devices"):
                diagnostics.step("Detect assigned GPU devices")
                devices = discover_devices()
                validate_setup(config, site, devices, site.get("OPENAI_API_KEY"), check_budget=False)
            if args.action == "install":
                print("\nStep 3 of 6: Prepare models")
                diagnostics.step("Step 3 of 6: Prepare models", phase=True)
            if not assets.pending(site, config):
                print("Reusing verified model files.")
            ensure_assets(site, config)
        if args.action == "install":
            print("\nStep 4 of 6: Prepare container images")
            diagnostics.step("Step 4 of 6: Prepare container images", phase=True)
        if args.action in ("install", "start", "restart"):
            if not images_ready(site, config, engine, instance, app):
                if not confirm("Required images are missing. Build the selected images now?"):
                    raise SetupError("Image build declined. Run deploy/sahaya build when ready.")
                operate("build", engine, site, config)
            elif args.action == "install":
                print("Reusing existing container images.")
        if args.action == "install":
            print("\nStep 5 of 6: Start Sahaya")
            diagnostics.step("Step 5 of 6: Start Sahaya", phase=True)
            if not confirm("Start the selected services and any configured GPU workloads now?"):
                print("Installation paused. Resume with deploy/sahaya install or start when approved.")
                return 0
            operate("start", engine, site, config)
            print("\nStep 6 of 6: Verify the deployment")
            diagnostics.step("Step 6 of 6: Verify the deployment", phase=True)
            operate("verify", engine, site, config)
            print(f"\nInstallation completed successfully. Application: http://localhost:{site.get('SAHAYA_HTTP_PORT', '3000')}")
            print("Check services: deploy/sahaya status\nStop services:  deploy/sahaya stop")
            return 0
        if args.action == "restart":
            if operate("stop", engine, site, config):
                raise SetupError("Could not stop the deployment. Run deploy/sahaya status before restarting.")
            return operate("start", engine, site, config)
        result = operate(args.action, engine, site, config)
        if result:
            return report_failure(SetupError(f"{args.action.capitalize()} exited with status {result}. Review the diagnostic log."), code=result)
        return result
    except EOFError as error:
        return report_failure(error, "Input ended before a choice was made. Rerun to continue.")
    except KeyboardInterrupt as error:
        return report_failure(error, "Interrupted. Rerun to resume.", 130)
    except (SetupError, inventory.InventoryError) as error:
        return report_failure(error, str(error))
    except Exception as error:
        return report_failure(error)
    return 0


if __name__ == "__main__":
    sys.exit(main())
