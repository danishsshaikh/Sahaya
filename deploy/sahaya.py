#!/usr/bin/env python3
"""Set up and operate a single-host Sahaya deployment."""
import argparse
from contextlib import contextmanager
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
VOICE_KEYS = ("ming", "qwen", "enhance")
VOICE_MODES = ("SAHAYA_LOCAL_MING", "SAHAYA_LOCAL_QWEN", "SAHAYA_WITH_ENHANCEMENT")
VOICE_NAMES = ("ming3-tts", "qwen3-tts")
VOICE_PORTS = (8773, 8771)
INSTANCE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


def run(*command, check=True, **options):
    return installer.run(*command, check=check, **options)


def discover_devices():
    devices = inventory.discover(run=lambda command, **options: installer.run(*command, **options))
    diagnostics.event(f"Detected GPU inventory: {list(devices.values())}")
    return devices


def device_list(show=False, required=False):
    diagnostics.step("Detect available GPU devices")
    try:
        devices = discover_devices()
    except inventory.InventoryError as error:
        if required:
            raise
        diagnostics.failure(error)
        print(diagnostics.redact(error))
        return {}
    if show:
        print("\nAvailable GPU devices")
        print("Select only devices assigned to you. Container access is checked at startup.")
        for index, device in enumerate(devices.values(), 1):
            memory = f"{device.free}/{device.total} MiB free/total" if device.free is not None else "VRAM unknown"
            names = ", ".join(device.aliases)
            if not names:
                names = f"parent CDI {device.parent_alias}" if device.parent_alias else "no matching CDI name"
            parent = f" parent={device.parent}" if device.parent else ""
            print(f"  {index:2}. {device.description} {device.uuid}{parent} {names}, {memory}, {device.access}")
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


def authorized_devices(devices, saved_pool, parent_mig=False):
    visible = os.environ.get("NVIDIA_VISIBLE_DEVICES", "all")
    allowed = {selector.strip().lower() for selector in visible.split(",")}
    saved = None if saved_pool is None else {uuid.lower() for uuid in saved_pool}
    return [
        item for item in devices.values()
        if inventory.launch_aliases(item, parent_mig) and item.access != "denied by NVML"
        and (saved is None or item.uuid.lower() in saved)
        and (visible.strip().lower() == "all" or item.uuid.lower() in allowed or item.index in allowed)
    ]


def allocate_llm(groups, previous, count, ranks):
    available = [{item.uuid: item for item in group} for group in groups]
    capacity = sum(len(group) // ranks for group in available)
    if count > capacity:
        raise SetupError(f"Only {capacity} LLM instances can be placed with {ranks} devices per instance. Requested {count}.")
    placements = [[] for _ in range(count)]
    # Keep saved instances on their devices when the complete layout is still eligible.
    for index, member in enumerate(previous[:count]):
        uuids = member["devices"]
        for group in available:
            if len(set(uuids)) == len(uuids) == ranks and all(uuid in group for uuid in uuids):
                placements[index] = [group.pop(uuid) for uuid in uuids]
                break
    for placement in placements:
        if not placement:
            group = next(group for group in available if len(group) >= ranks)
            placement.extend(group.pop(uuid) for uuid in list(group)[:ranks])
    return placements


def choose_device(devices, role, previous, assigned, rank=False, siblings=(), capability_floor=9, pool=None,
                  parent_mig=False):
    eligible = {}
    for index, device in enumerate(devices.values(), 1):
        if (inventory.launch_aliases(device, parent_mig) and device.access != "denied by NVML"
                and (pool is None or device.uuid in pool)):
            eligible[str(index)] = device
    if not eligible:
        raise SetupError("No selectable CDI devices. Inspect NVIDIA driver, access and nvidia-ctk cdi list, or use an independent endpoint.")
    blocked = set(item.uuid for item in siblings)
    options = [index for index, item in eligible.items()
               if item.uuid not in blocked and (not rank or item.uuid not in assigned)
               and (item.aliases or item.uuid not in assigned)
               and not any(other.parent == item.uuid or item.parent == other.uuid for other in assigned.values())
               and (not rank or not siblings or bool(item.parent) == bool(siblings[0].parent))
               and (not rank or not item.capability or float(item.capability) >= capability_floor)]
    if not options:
        raise SetupError(f"No eligible GPU remains in the authorized pool for {role}. Check the allocation or instance counts.")
    free = [index for index in options if eligible[index].uuid not in assigned]
    default = next((index for index in options if eligible[index].uuid == previous), "")
    for index in options:
        item = eligible[index]
        memory = f", {item.free}/{item.total} MiB free/total" if item.free is not None else ""
        alias = inventory.launch_aliases(item, parent_mig)[0]
        print(f"  {index}. {item.description} ({item.uuid}, {alias}{memory})")
    while True:
        remaining = ", ".join(free) if free else "none"
        answer = input(f"{role} device number [{default or 'select'}] (unallocated: {remaining}, q to cancel): ").strip()
        if answer.lower() == "q":
            raise SetupError("Setup cancelled.")
        device = eligible.get(answer or default)
        if not device:
            print("Select a numbered device from the authorized resource pool with a CDI name and user access.")
            continue
        if not device.aliases and device.uuid in assigned:
            print("Each worker using parent CDI needs a separate MIG slice.")
            continue
        if rank and device.capability and float(device.capability) < capability_floor:
            print(f"This profile requires CUDA compute capability {capability_floor} or newer.")
            continue
        if device.uuid in blocked or (rank and device.uuid in assigned):
            print("That device is already assigned to a vLLM rank.")
            continue
        if rank and siblings and bool(device.parent) != bool(siblings[0].parent):
            print("Use only whole GPUs or only MIG slices within one LLM instance.")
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
        rf"{instance}-(?:app|render|qwen3-tts|ming3-tts|llama-gemma|postgres|llm-gateway|vllm-[0-9]+|(?:openmaic|render-service|ming3-tts|qwen3-tts|llama-gemma)-[0-9]+|(?:ming3-tts|qwen3-tts)-[0-9]+-1)",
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


def voice_role(role, index):
    return role if index == 0 else f"{role} {index + 1}"


def voice_service(name, index):
    return name if index == 0 else f"{name}-{index + 1}"


def voice_environment(config, site, devices):
    plan = config["voice_instances"]
    result = {"SAHAYA_VOICE_MANAGED": "true"}
    for index, (key, (role, podman, docker)) in enumerate(zip(VOICE_KEYS, TTS_DEVICES)):
        members = plan[key]
        uuids = [uuid for uuid in members if uuid is not None]
        aliases = [config["cdi_devices"][uuid] for uuid in uuids]
        result.update({podman: next(iter(aliases), ""), docker: next(iter(uuids), ""),
                       podman + "S": ",".join(aliases), docker + "S": ",".join(uuids),
                       f"SAHAYA_{key.upper()}_COUNT": str(len(members))})
        if key == "ming":
            parent_uuids = [uuid for uuid, alias in zip(uuids, aliases) if alias == devices[uuid.lower()].parent_alias]
            if parent_uuids or "PODMAN_MING_PARENT_MIG_UUIDS" in site:
                result["PODMAN_MING_PARENT_MIG_UUIDS"] = ",".join(parent_uuids)
        if index < 2:
            base = VOICE_NAMES[index]
            result[f"SAHAYA_{key.upper()}_ENDPOINTS"] = ",".join(
                f"http://{voice_service(base, member)}:{VOICE_PORTS[index]}"
                for member in range(len(members))
            ) if len(members) > 1 else ""
        if key == "qwen":
            fractions = []
            for member, uuid in enumerate(uuids):
                estimate = config["service_memory_mib"].get(voice_role(role, member))
                fractions.append(f"{estimate / devices[uuid.lower()].total:.4f}" if estimate
                                 else site.get("QWEN3_TTS_GPU_MEMORY_FRACTION") or "unset")
            result["SAHAYA_QWEN_MEMORY_FRACTIONS"] = ",".join(fractions)
        if key == "enhance":
            result["VOICE_ENHANCEMENT_MAX_CONCURRENCY"] = str(max(1, len(members)))
            result["RESEMBLE_ENHANCE_DEVICES"] = ",".join(
                f"cuda:{member}" for member in range(len(uuids))
            )
    return result


def gemma_device_fits(item, utilization, releasing=False, t4=False):
    if t4 and (item.parent or item.capability != "7.5"):
        return False
    if not t4 and item.capability and float(item.capability) < 8:
        return False
    if item.total is None:
        return True
    budget = math.ceil(item.total * utilization)
    return (budget >= math.ceil(stack.GEMMA_WEIGHT_BYTES / 2**20)
            and (releasing or item.free is None or item.free >= budget))


def available_instance(engine, instance, automatic=False):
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
        if automatic:
            networks.append(f"{name}-llm-backend")
            if engine == "docker":
                networks.append(f"{name}-llm")
        return (any(owns_name(existing, name) for existing in occupied)
                or any(installer.output(engine, "network", "inspect", "--format", "{{.Name}}", network)
                       for network in networks))
    if automatic:
        base = instance
        suffix = 2
        while in_use(instance):
            instance = f"{base}-{suffix}"
            suffix += 1
        return instance
    while in_use(instance):
        if proposed == instance:
            proposed = f"{proposed[:27]}-new"
        instance = input(f"That deployment name, network or data directory already exists. Choose another [{proposed}]: ").strip() or proposed
        if not INSTANCE_NAME.fullmatch(instance):
            raise SetupError("Use a lowercase deployment name with letters, numbers and hyphens.")
    return instance


def configure_allocations(config, site, devices, instance, engine, fresh):
    edits = {}
    assigned = {}
    old_replicas = config["replicas"]
    selectable = authorized_devices(devices, config.get("gpu_pool"))
    pool = {item.uuid for item in selectable}
    mig_selectable = authorized_devices(devices, config.get("gpu_pool"), parent_mig=engine == "podman")
    staging = stack.is_staging(config)
    saved_gemma_t4 = stack.is_gemma_t4(config)
    capability_floor = 7.5 if staging else 9
    label = "Tyrone Qwen FP16" if staging else "Production Qwen FP8"
    production_available = any(not item.capability or float(item.capability) >= capability_floor for item in selectable)
    parents = {item.parent for item in devices.values() if item.parent}
    gemma_devices = [item for item in mig_selectable if item.uuid not in parents]
    production_gemma = any(not item.capability or float(item.capability) >= 8 for item in gemma_devices)
    use_t4 = saved_gemma_t4 or (not production_gemma and any(item.capability == "7.5" for item in gemma_devices))
    gemma_utilization = config["gpu_memory_utilization"] if stack.is_gemma(config) and not (
        use_t4 and not saved_gemma_t4
    ) else 0.90
    gemma_candidates = [item for item in gemma_devices if gemma_device_fits(item, gemma_utilization, t4=use_t4)]
    diagnostics.event(f"Gemma device selection: {sum(item.parent is not None for item in devices.values())} MIG slices discovered, "
                      f"{sum(item.parent is not None for item in gemma_devices)} eligible before VRAM checks, "
                      f"{sum(item.parent is not None for item in gemma_candidates)} eligible after VRAM checks.")
    default = {"gemma": "g", stack.GEMMA_PROFILE: "g", "external": "r"}.get(config.get("llm_backend"), "l")
    if site and site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" and config.get("llm_backend") != "gemma":
        default = "r"
    if default == "l" and (saved_gemma_t4 or not production_available):
        default = "g" if gemma_candidates else "r"
    print("\nChoose your AI model")
    print(f"  1. {label} — vLLM" + ("" if production_available else " (compatible assigned GPU required)"))
    print("  2. Gemma 4 12B QAT + MTP — vLLM" + ("" if gemma_candidates else " (compatible assigned GPU required)"))
    print("  3. Connect to an existing AI server")
    choice = input(f"Choose 1, 2 or 3 [{dict(l=1, g=2, r=3)[default]}]: ").strip().lower()
    remote = {"1": "l", "2": "g", "3": "r"}.get(choice, choice or default)
    if remote not in ("l", "g", "r"):
        raise SetupError("Select model option 1, 2 or 3.")
    gemma_t4 = remote == "g" and use_t4
    if fresh:
        automatic = gemma_t4 and instance == "sahaya"
        instance = available_instance(engine, "sahaya-tyrone-gemma-t4" if automatic else instance, automatic)
    if gemma_t4 and instance == "sahaya":
        raise SetupError("Use a fresh checkout for an isolated Tyrone Gemma T4 deployment.")
    if saved_gemma_t4 and not gemma_t4:
        config.update(profile="production", image=stack.PRODUCTION_IMAGE, pipeline_parallel=4)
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
    else:
        if remote == "g":
            if not gemma_candidates:
                if gemma_t4:
                    raise SetupError("Tyrone Gemma needs an authorized whole CDI GPU with compute capability 7.5 and enough free VRAM for both checkpoints.")
                raise SetupError("Gemma QAT + MTP needs an authorized Ampere or newer device with enough free memory for both checkpoints. Parent CDI needs per-slice NVML telemetry and readable capability nodes for a GPU instance with a single compute instance.")
            saved_count = len(old_replicas) if stack.is_gemma(config) else 6
            limit = 1 if gemma_t4 else min(32, len(gemma_candidates))
            count = number("Number of Gemma LLM instances", min(saved_count, limit), 1, limit)
            if gemma_t4:
                print("Using the patched SM75 runtime for Gemma.")
                config.update(profile=stack.GEMMA_T4_PROFILE, image=stack.GEMMA_T4_IMAGE, gateway_bind="127.0.0.1",
                              gpu_memory_utilization=gemma_utilization)
            elif not stack.is_gemma(config):
                config.update(profile=stack.GEMMA_PROFILE, image=stack.PRODUCTION_IMAGE, gpu_memory_utilization=0.90)
            config.pop("tensor_parallel", None)
            ordered = sorted(gemma_candidates, key=lambda item: item.uuid in config.get("reserved_devices", []))
            pp = 1
            placements = allocate_llm((ordered,), old_replicas, count, 1)
        else:
            if not production_available:
                raise SetupError(f"No selectable GPU was found for {label}. Choose a compatible model or check CDI access.")
            if stack.is_gemma(config):
                config.update(profile="production", pipeline_parallel=4)
            count = number("Number of LLM instances", max(1, len(old_replicas)), 1, 32)
            tp = config.get("tensor_parallel", 1)
            if tp > 1:
                print(f"Keeping the configured tensor parallel size of {tp}.")
            compatible = [
                item for item in selectable
                if (not item.capability or float(item.capability) >= capability_floor)
                and (item.free is None or item.total is None
                     or item.free >= math.ceil(item.total * config["gpu_memory_utilization"]))
            ]
            ordered = sorted(compatible, key=lambda item: item.uuid in config.get("reserved_devices", []))
            groups = ([item for item in ordered if not item.parent and item.uuid not in parents],
                      [item for item in ordered if item.parent])
            max_pp = max((size for size in range(1, 65)
                          if sum(len(group) // (size * tp) for group in groups) >= count), default=0)
            if not max_pp:
                raise SetupError("Too few authorized GPUs with sufficient available memory for this LLM instance count and tensor layout.")
            pp = 1 if staging else number("Pipeline parallel size", min(config["pipeline_parallel"], max_pp), 1, max_pp)
            placements = allocate_llm(groups, old_replicas, count, pp * tp)
        port = config["gateway_port"]
        if not site and instance != "sahaya" and port == 8000:
            port = 18000
        reserved_ports = {old["port"] for old in old_replicas}
        replicas = []
        for replica, chosen in enumerate(placements):
            old = old_replicas[replica] if replica < len(old_replicas) else {}
            for device in chosen:
                assigned[device.uuid] = device
                llm_devices.add(device.uuid)
            replica_port = old.get("port") or next(value for value in range(8001, 65536)
                                                   if value != port and value not in reserved_ports)
            reserved_ports.add(replica_port)
            replicas.append({"port": replica_port, "devices": [item.uuid for item in chosen]})
        config.update(replicas=replicas, gateway_port=port, pipeline_parallel=pp)
        edits.update(SAHAYA_JOIN_LLM_NETWORK="true", OPENAI_BASE_URL=f"http://{instance}-llm-gateway:{port}/v1",
                     OPENAI_MODELS=stack.model_name(config), DEFAULT_MODEL=f"openai:{stack.model_name(config)}")
    config["managed_llm"] = remote != "r"
    config["llm_backend"] = {"l": "vllm", "g": stack.GEMMA_PROFILE, "r": "external"}[remote]
    config.pop("gemma_device", None)
    config.pop("gemma_memory_mib", None)
    if remote == "r" and stack.is_gemma(config):
        config["profile"] = "production"
    services, estimates, plan = {}, {}, {}
    for index, (role, podman, docker) in enumerate(TTS_DEVICES):
        role_pool = {item.uuid for item in mig_selectable if item.uuid not in parents} if index == 0 else pool
        local = VOICE_MODES[index]
        key = VOICE_KEYS[index]
        url_key = ("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL", None)[index]
        allow_cpu = index in (0, 2)
        device_key = "MING3_TTS_DEVICE" if index == 0 else "RESEMBLE_ENHANCE_DEVICE"
        default = "g" if role_pool else "c" if allow_cpu else "s"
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
        if choice == "g" and not role_pool:
            raise SetupError(f"{role} needs an authorized GPU. Choose CPU, remote or skip where offered.")
        edits[local] = "true" if choice in ("g", "c") else "false"
        edits[podman] = edits[docker] = ""
        if url_key:
            edits[url_key] = endpoint(f"{role} private URL", site.get(url_key, "")) if choice == "r" else ""
        if allow_cpu:
            edits[device_key] = "cpu" if choice == "c" else "cuda:0" if index == 0 else "cuda"
        plan[key] = []
        if choice not in ("g", "c"):
            continue
        previous = config.get("voice_instances", {}).get(key, [site.get(docker)])
        service_name = "Ming TTS" if index == 0 else role
        count = number(f"Number of {service_name} instances", max(1, len(previous)), 1, 32)
        if choice == "c":
            plan[key] = [None] * count
            continue
        chosen = []
        for member in range(count):
            name = voice_role(role, member)
            device = choose_device(devices, name, previous[member] if member < len(previous) else None,
                                   assigned, siblings=chosen, pool=role_pool, parent_mig=index == 0 and engine == "podman")
            if index < 2 and device.capability and float(device.capability) < 8:
                if index != 1 or float(device.capability) < 7.5 or (instance == "sahaya" and remote != "g"):
                    raise SetupError(f"{role}'s local BF16 runtime requires Ampere-class or newer. Choose CPU where offered or a remote endpoint.")
                if (edits.get("QWEN3_TTS_DTYPE", site.get("QWEN3_TTS_DTYPE")) != "float16"
                        and not confirm("Use explicit FP16 for Qwen TTS in this isolated Turing deployment?")):
                    raise SetupError("Qwen TTS FP16 staging declined.")
                edits["QWEN3_TTS_DTYPE"] = "float16"
            chosen.append(device)
            services[name] = device.uuid
            assigned[device.uuid] = device
        plan[key] = [device.uuid for device in chosen]
        edits[podman], edits[docker] = inventory.launch_aliases(chosen[0], engine == "podman")[0], chosen[0].uuid
    sharing = {uuid for uuid in services.values() if uuid in llm_devices or list(services.values()).count(uuid) > 1}
    for uuid in sorted(sharing):
        roles = [role for role, device in services.items() if device == uuid]
        llm_role = "Gemma vLLM" if remote == "g" else "vLLM"
        if not confirm("Share the selected GPU between " + ", ".join(([llm_role] if uuid in llm_devices else []) + roles) + "?"):
            raise SetupError("Sharing declined. Rerun setup and choose separate devices, a CPU worker, or remote endpoints.")
        item = assigned[uuid]
        if item.total is None or item.free is None:
            raise SetupError("Sharing requires visible total and free VRAM for this exact device.")
        for role in roles:
            suggested = 5200 if remote == "g" and role.startswith("Qwen TTS") else 0
            estimates[role] = number(f"Estimated peak {role} VRAM (MiB)", config.get("service_memory_mib", {}).get(role, suggested),
                                     1, item.total)
    config.update(voice_instances=plan, reserved_devices=list(dict.fromkeys(services.values())), shared_devices=sorted(sharing),
                  service_memory_mib=estimates, cdi_devices={uuid: inventory.launch_aliases(item, engine == "podman")[0]
                                                             for uuid, item in assigned.items()})
    if stack.is_gemma(config) and not gemma_t4:
        config["instance_counts"] = {"gemma": len(config["replicas"]), **{key: len(value) for key, value in plan.items()}}
    else:
        config.pop("instance_counts", None)
    edits.update(voice_environment(config, {**site, **edits}, devices))
    edits.update(SAHAYA_LLM_MODE="gateway", SAHAYA_INSTANCE=instance,
                 SAHAYA_LLM_PROFILE=config.get("profile", "production"),
                 SAHAYA_HTTP_PORT=str(number("Sahaya host port (loopback)", int(site.get("SAHAYA_HTTP_PORT", 13000 if instance != "sahaya" else 3000)), 1024, 65535)),
                 SAHAYA_WITH_VIDEO="false" if gemma_t4 else site.get("SAHAYA_WITH_VIDEO", "true"))
    if remote != "r" and int(edits["SAHAYA_HTTP_PORT"]) == config["gateway_port"]:
        raise SetupError("Sahaya and its gateway require different host ports.")
    ports = [edits["SAHAYA_HTTP_PORT"]]
    if remote != "r":
        ports.append(config["gateway_port"])
    while conflicts := installer.busy_ports(ports):
        print("Port already in use: " + ", ".join(conflicts))
        if remote != "r" and str(config["gateway_port"]) in conflicts:
            reserved = {member["port"] for member in config["replicas"]} | {int(edits["SAHAYA_HTTP_PORT"])}
            default_port = next(port for port in range(8000, 65536)
                                if port not in reserved and port != config["gateway_port"])
            new_port = number("Choose another model gateway port", default_port, 1024, 65535)
            if new_port in reserved:
                print("That port is reserved by another service.")
                continue
            config["gateway_port"] = new_port
            edits["OPENAI_BASE_URL"] = f"http://{instance}-llm-gateway:{new_port}/v1"
        else:
            edits["SAHAYA_HTTP_PORT"] = str(number("Choose another application port", int(edits["SAHAYA_HTTP_PORT"]) + 1, 1024, 65535))
        ports = [edits["SAHAYA_HTTP_PORT"]] + ([config["gateway_port"]] if remote != "r" else [])
        if len(set(map(str, ports))) < len(ports):
            raise SetupError("Choose different application and gateway ports.")
    print("\nInstallation summary")
    print(f"  AI model: {dict(l='Qwen with vLLM', g='Gemma 4 12B QAT + MTP with vLLM', r='Existing AI server')[remote]}")
    print(f"  Container engine: {engine}")
    print(f"  Application port: {edits['SAHAYA_HTTP_PORT']}")
    print("  Storage: persistent")
    print(f"  Video export: {'enabled' if edits['SAHAYA_WITH_VIDEO'] == 'true' else 'disabled'}")
    if remote != "r":
        for index, replica in enumerate(config["replicas"], 1):
            print(f"  LLM instance {index}: {', '.join(replica['devices'])}")
    for index, (role, _, _) in enumerate(TTS_DEVICES):
        members = plan[VOICE_KEYS[index]]
        mode = "remote" if edits.get(("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL", "")[index]) else "skipped"
        print(f"  {role}: {', '.join(member or 'CPU' for member in members) if members else mode}")
    reported_pool = {item.uuid for item in mig_selectable}
    overlapped = {item.uuid for item in mig_selectable if item.uuid not in assigned
                  and any(item.parent == used.uuid or used.parent == item.uuid for used in assigned.values())}
    print(f"  Unallocated pool devices: {', '.join(sorted(reported_pool - assigned.keys() - overlapped)) or 'none'}")
    if overlapped:
        print(f"  Unavailable due to whole-GPU/MIG overlap: {', '.join(sorted(overlapped))}")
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
    value = path.read_bytes().decode(errors="surrogateescape" if path == REPLICAS else "strict")
    if path == TOKEN:
        diagnostics.remember(value.strip())
    return value


def read_replicas(source, path):
    diagnostics.step(f"Validate model configuration {path}")
    if source is None:
        raise SetupError(f"Model configuration is missing at {path}. Run deploy/sahaya setup.")
    if re.search(r"[\udc80-\udcff]", source):
        raise SetupError(f"The model configuration at {path} is not valid UTF-8.")
    try:
        config = json.loads(source)
    except json.JSONDecodeError as error:
        raise SetupError(f"Invalid JSON in {path} at line {error.lineno}, column {error.colno}: {error.msg}. Restore a valid configuration and retry.") from error
    if not isinstance(config, dict) or not isinstance(config.get("replicas"), list):
        raise SetupError(f"{path} must contain a JSON object with a replicas array. Restore a valid configuration and retry.")
    if any(not isinstance(member, dict) or not isinstance(member.get("devices"), list)
           or any(not isinstance(uuid, str) or not inventory.UUID.fullmatch(uuid) for uuid in member["devices"])
           or type(member.get("port")) is not int for member in config["replicas"]):
        raise SetupError(f"{path} contains an invalid LLM instance. Each instance needs a port and GPU UUID array.")
    if "gpu_pool" in config and (not isinstance(config["gpu_pool"], list) or any(
        not isinstance(uuid, str) or not inventory.UUID.fullmatch(uuid) for uuid in config["gpu_pool"]
    ) or len(set(config["gpu_pool"])) != len(config["gpu_pool"])):
        raise SetupError(f"{path} contains an invalid GPU resource pool.")
    for key in ("reserved_devices", "shared_devices"):
        uuids = config.get(key, [])
        if not isinstance(uuids, list) or any(not isinstance(uuid, str) or not inventory.UUID.fullmatch(uuid)
                                               for uuid in uuids):
            raise SetupError(f"{path} contains an invalid {key} list.")
    if "managed_llm" in config and type(config["managed_llm"]) is not bool:
        raise SetupError(f"{path} contains an invalid managed_llm value.")
    for key in ("cdi_devices", "service_memory_mib"):
        if key in config and not isinstance(config[key], dict):
            raise SetupError(f"{path} contains an invalid {key} object.")
    if "voice_instances" in config:
        plan = config["voice_instances"]
        if not isinstance(plan, dict) or set(plan) != set(VOICE_KEYS):
            raise SetupError(f"{path} must specify Ming, Qwen and enhancement instance assignments.")
        for key, members in plan.items():
            if (not isinstance(members, list) or len(members) > 32
                or any(uuid is not None and (not isinstance(uuid, str) or not inventory.UUID.fullmatch(uuid)) for uuid in members)
                or (None in members and (key == "qwen" or any(uuid is not None for uuid in members)))
                or (None not in members and len(set(members)) != len(members))):
                raise SetupError(f"{path} has invalid {key} instance assignments.")
            if any(uuid is not None and uuid not in config.get("cdi_devices", {}) for uuid in members):
                raise SetupError(f"{path} has {key} instances without assigned CDI device names.")
    return config


def configured_devices(config):
    return {uuid for member in config["replicas"] for uuid in member["devices"]
            if config.get("managed_llm", True)} | set(config.get("reserved_devices", [])) | (
        {config["gemma_device"]} if config.get("gemma_device") else set())


def configured_aliases(config, site):
    aliases = {site[docker]: site.get(podman) for _, podman, docker in TTS_DEVICES if site.get(docker)}
    aliases.update(config.get("cdi_devices", {}))
    if config.get("gemma_device") and site.get("PODMAN_GEMMA_GPU_DEVICE"):
        aliases[config["gemma_device"]] = site["PODMAN_GEMMA_GPU_DEVICE"]
    return aliases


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
    parent_mig = stack.parent_mig_scope(config, site.get("SAHAYA_DEPLOY_ENGINE", "podman"))
    gemma = config.get("llm_backend") == "gemma"
    instance = site.get("SAHAYA_INSTANCE", "sahaya")
    if local:
        stack.validate(config)
        if token != site.get("OPENAI_API_KEY") or not stack.TOKEN.fullmatch(token or ""):
            raise SetupError("The gateway credentials differ. Run setup --rotate-credentials.")
        if model != stack.model_name(config) or site.get("OPENAI_BASE_URL") != f"http://{instance}-llm-gateway:{config['gateway_port']}/v1":
            raise SetupError("The app endpoint does not match the configured local production gateway.")
    if stack.is_gemma_t4(config) and site.get("SAHAYA_WITH_VIDEO") != "false":
        raise SetupError("The Tyrone Gemma T4 profile disables the local renderer.")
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
    for index, (role, podman, docker) in enumerate(TTS_DEVICES):
        if "voice_instances" in config:
            members = config["voice_instances"][VOICE_KEYS[index]]
            if (site.get(VOICE_MODES[index]) == "true") != bool(members):
                raise SetupError(f"{role} mode differs from its instance configuration. Run setup --reconfigure.")
            if members and index in (0, 2):
                setting = "MING3_TTS_DEVICE" if index == 0 else "RESEMBLE_ENHANCE_DEVICE"
                if (site.get(setting) == "cpu") != (members[0] is None):
                    raise SetupError(f"{role} CPU/GPU mode differs from its instance configuration. Run setup --reconfigure.")
        else:
            alias = site.get(podman)
            members = [site.get(docker) or alias.removeprefix(inventory.PREFIX)] if alias else []
        for member, uuid in enumerate(members):
            if uuid is None:
                continue
            alias = config.get("cdi_devices", {}).get(uuid, site.get(podman))
            inventory.require_selected(devices, uuid, alias, index == 0 and uuid in parent_mig)
            name = voice_role(role, member)
            budgets.setdefault(uuid, []).append((name, config.get("service_memory_mib", {}).get(name, 0)))
            allocated.add(uuid)
    if allocated != set(config.get("reserved_devices", [])):
        raise SetupError("Voice service assignments differ from the reserved devices. Run setup --reconfigure.")
    combined = llm | allocated
    if "gpu_pool" in config and not combined <= set(config["gpu_pool"]):
        raise SetupError("An instance is assigned outside the selected GPU resource pool. Run setup --reconfigure.")
    inventory.validate_allocations(devices, combined, configured_aliases(config, site), parent_mig)
    if local and check_budget:
        for index, replica in enumerate(config["replicas"], 1):
            cards = [devices.get(uuid.lower()) for uuid in replica["devices"]]
            if all(item and item.total is not None for item in cards):
                planned = sum(item.total * config["gpu_memory_utilization"] for item in cards)
                staging = stack.is_staging(config)
                bytes_on_disk = (stack.GEMMA_WEIGHT_BYTES if stack.is_gemma(config) else
                                 8_061_000_000 if staging else 30_890_041_705)
                min_estimate = (bytes_on_disk if stack.is_gemma(config) else
                                8_000_000_000 if staging else 27_000_000_000)
                print(f"LLM instance {index}: ~{planned / 1024:.1f} GiB configured GPU budget. The pinned snapshot is ~{bytes_on_disk / 2**30:.1f} GiB on disk, before runtime and KV-cache overhead.")
                if planned < min_estimate / 2**20:
                    raise SetupError("The planned GPU budget is below a first-pass checkpoint estimate. Add capacity or use an independent endpoint; precision and offload stay fixed.")
    for uuid in sorted(combined):
        item = devices[uuid.lower()]
        if stack.is_gemma_t4(config) and uuid in llm and (item.parent or item.capability != "7.5"):
            raise SetupError("Tyrone Gemma T4 requires a whole device with compute capability 7.5.")
        minimum = (7.5 if gemma or stack.is_staging(config) or stack.is_gemma_t4(config) else
                   8 if stack.is_gemma(config) else 9)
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
    if "voice_instances" in config:
        for key, value in voice_environment(config, site, devices).items():
            if site.get(key) != value:
                raise SetupError(f"Generated voice configuration differs at {key}. Run setup --reconfigure.")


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


def setup(reconfigure, rotate, engine, instance, runtime, keep_groups, profile=None, verbose=False,
          guide=False, max_model_len=None):
    os.umask(0o077)
    installer.check_utilities("git", "curl", "bash", "grep", "sed", "awk", "tar")
    installer.host_resources()
    installer.node()
    with configuration_lock():
        setup_locked(reconfigure, rotate, engine, instance, runtime, keep_groups, profile, verbose, guide,
                     max_model_len)


@contextmanager
def configuration_lock():
    diagnostics.step(f"Open configuration lock {ROOT / '.env.setup.lock'}")
    with (ROOT / ".env.setup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("A configuration change is already running in this checkout.") from None
        yield


def setup_locked(reconfigure, rotate, engine, instance, runtime, keep_groups, profile, verbose=False,
                 guide=False, max_model_len=None):
    diagnostics.step("Read existing deployment configuration")
    site_text = read_config_file(SITE)
    env_text = read_config_file(ENV)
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
        print("\nStep 2 of 6: Configure Sahaya", flush=True)
    diagnostics.step("Step 2 of 6: Configure Sahaya" if guide else "Configure Sahaya", phase=guide)
    template_path = stack.ROOT / "replicas.example.json"
    template = read_replicas(read_config_file(template_path, private=False), template_path)
    replica_text = read_config_file(REPLICAS)
    backup = False
    migrated = False
    try:
        config = read_replicas(replica_text, REPLICAS) if replica_text is not None else template.copy()
        if replica_text is not None:
            # Only fill missing deployment settings. Existing vLLM overrides
            # are explicit, even if they happen to equal an older default.
            missing = {key: value for key, value in template.items() if key not in config and key != "replicas"}
            if "pipeline_parallel" in missing and config["replicas"] and config["replicas"][0]["devices"]:
                width = len(config["replicas"][0]["devices"])
                tp = config.get("tensor_parallel", 1)
                if type(tp) is int and tp > 0 and width % tp == 0:
                    missing["pipeline_parallel"] = width // tp
            config.update(missing)
            migrated = bool(missing)
            if config.get("managed_llm", True) and (site_text is not None or any(
                member["devices"] for member in config["replicas"]
            )):
                stack.validate(config)
    except (SetupError, ValueError, KeyError, TypeError) as error:
        diagnostics.failure(error)
        if replica_text is None:
            raise
        print(diagnostics.redact(f"Existing model configuration needs recovery. {error}"))
        if not confirm("Back up the existing model configuration and select deployment settings again?"):
            raise SetupError("Configuration recovery declined. The existing files are unchanged.") from error
        config, backup, reconfigure = template.copy(), True, True
    existing_profile = config.get("profile", "production")
    if profile and profile != existing_profile:
        if replica_text is not None and not reconfigure:
            raise SetupError("Use setup --reconfigure to switch serving profiles.")
        if profile == stack.STAGING_PROFILE:
            config.update(profile=profile, image=stack.STAGING_IMAGE, pipeline_parallel=1,
                          gpu_memory_utilization=0.80)
            config.pop("tensor_parallel", None)
        elif profile == stack.GEMMA_T4_PROFILE:
            config.update(profile=profile, image=stack.GEMMA_T4_IMAGE, pipeline_parallel=1,
                          gpu_memory_utilization=0.90, gateway_bind="127.0.0.1")
            config.pop("tensor_parallel", None)
            config.pop("max_concurrent", None)
        else:
            for key in ("image", "pipeline_parallel", "gpu_memory_utilization"):
                config[key] = template[key]
            config["profile"] = "production"
    if stack.is_staging(config) and instance == "sahaya":
        raise SetupError("Use a separate staging instance name with --profile tyrone-t4.")
    if config.get("token_file") != "./gateway-token":
        raise SetupError("The existing token path uses manual configuration. See the administrator guide.")
    configure = reconfigure or replica_text is None or site_text is None
    if max_model_len is not None:
        if not configure:
            raise SetupError("Use setup --reconfigure to change the vLLM context setting.")
        if max_model_len == "model":
            config.pop("max_context", None)
        else:
            config["max_context"] = max_model_len
    diagnostics.step(f"List {engine} containers for deployment {instance}")
    names = active_names(engine)
    previous_engine = site.get("SAHAYA_DEPLOY_ENGINE")
    if previous_engine and previous_engine != engine and (configure or rotate):
        names |= active_names(previous_engine)
    running = any(owns_name(name, instance) for name in names)
    if site_text is None:
        running = False
    if running and (configure or rotate):
        raise SetupError("This deployment has running services. Stop them before setup changes configuration.")
    diagnostics.step("Detect available GPU devices")
    devices = device_list() if configure or verbose else (discover_devices() if
              (config.get("managed_llm", True) or config.get("gemma_device") or config.get("reserved_devices")) else {})
    if not configure:
        try:
            inventory.validate_allocations(devices, configured_devices(config), configured_aliases(config, site),
                                           stack.parent_mig_scope(config, engine))
        except inventory.InventoryError as error:
            diagnostics.failure(error)
            if running:
                raise SetupError("A saved GPU allocation is unavailable. Stop the deployment before reconfiguring.") from error
            print(diagnostics.redact(error))
            if not confirm("Back up the configuration and choose GPU allocations again?"):
                raise SetupError("GPU reconfiguration declined. The existing files are unchanged.") from error
            configure, backup = True, True
            devices = device_list()
    edits = {}
    if configure:
        edits = configure_allocations(config, site, devices, instance, engine, fresh=site_text is None)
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
        refresh_env = False
        if env_text is not None:
            if not (configure or rotate) and ENV.read_bytes() != generated:
                if running:
                    raise SetupError("Stop this deployment before refreshing its generated environment.")
                if not confirm("Back up the existing .env and regenerate it from .env.site and the feature profile?"):
                    raise SetupError("Environment refresh declined. The existing files are unchanged.")
                refresh_env = True
        replica_data = json.dumps(config, indent=2) + "\n" if configure or migrated else replica_text
        outputs = {REPLICAS: replica_data.encode(), SITE: updated.encode(), ENV: generated}
        if backup or refresh_env:
            backup_dir = ROOT / ".models/config-backups"
            backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            stamp = time.time_ns()
        if backup:
            backup_path = backup_dir / f"replicas-{stamp}.json"
            outputs[backup_path] = replica_text.encode(errors="surrogateescape")
            if site_text is not None:
                outputs[backup_dir / f"site-{stamp}.env"] = site_text.encode()
            print(f"Preserving the previous model configuration at {backup_path.relative_to(ROOT)}.")
        if refresh_env:
            backup_path = backup_dir / f"generated-{stamp}.env"
            outputs[backup_path] = env_text.encode()
            print(f"Preserving the previous generated environment at {backup_path.relative_to(ROOT)}.")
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
        if site.get("SAHAYA_VOICE_MANAGED") == "true":
            app += ["-f", write_voice_compose(site, instance)]
            # Compose gives the calling shell priority over .env interpolation.
            # Use only saved assignments for device selection and placement.
            placement_keys = ("MING3_GPU_DEVICE", "QWEN3_TTS_GPU_DEVICE", "ENHANCE_GPU_DEVICE",
                              "GEMMA_GPU_DEVICE", "MING3_TTS_DEVICE", "NEXT_PUBLIC_ENABLE_VIDEO_EXPORT")
            app = ["env", f"SAHAYA_ENV_FILE={ENV}", *(f"{key}={site.get(key, '')}" for key in placement_keys), *app]
    return instance, app, llm


def voice_count(site, key):
    return int(site.get(f"SAHAYA_{key.upper()}_COUNT", 1))


def write_voice_compose(site, instance):
    """Derive a small Compose overlay. Retain the existing worker definitions and images."""
    path = ROOT / ".models/voices.compose.yml"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    services = {"openmaic": {"environment": {
        f"{prefix}_BASE_URL": site.get(f"{prefix}_BASE_URL") or (
            f"http://{base}:{port}" if site.get(mode) == "true" else ""
        )
        for prefix, base, port, mode in zip(("MING3_TTS", "QWEN3_TTS"), VOICE_NAMES, VOICE_PORTS, VOICE_MODES)
    }}}
    for key in ("SAHAYA_MING_ENDPOINTS", "SAHAYA_QWEN_ENDPOINTS", "RESEMBLE_ENHANCE_DEVICES",
                "RESEMBLE_ENHANCE_DEVICE", "VOICE_ENHANCEMENT_MAX_CONCURRENCY"):
        if key in site:
            services["openmaic"]["environment"][key] = site[key]
    if site.get("SAHAYA_WITH_VIDEO") == "false" and not site.get("RENDER_SERVICE_URL"):
        services["openmaic"]["environment"]["RENDER_SERVICE_URL"] = ""
    reservations = {}
    extra = False
    for index, (key, base) in enumerate(zip(VOICE_KEYS, VOICE_NAMES)):
        count = voice_count(site, key)
        if not count:
            continue
        uuids = site.get(TTS_DEVICES[index][2] + "S", "").split(",")
        fractions = site.get("SAHAYA_QWEN_MEMORY_FRACTIONS", "").split(",")
        for member in range(count):
            name = voice_service(base, member)
            values = services.setdefault(name, {"environment": {}})
            if member:
                values.update({"extends": {"file": str(ROOT / "docker-compose.yml"), "service": base},
                               "image": f"{instance}-{base}"})
                reservations[name] = [uuids[member]] if uuids[0] else []
                extra = True
            if key == "ming" and count > 1:
                values["environment"]["MING3_TTS_EMBEDDING_ROOT"] = "/tmp/ming-embeddings"
                values["volumes"] = ["openmaic-data:/app/data:ro"]
                if not uuids[0]:
                    values["environment"]["OMP_NUM_THREADS"] = site.get("SAHAYA_VOICE_CPU_THREADS", "6")
            if key == "qwen" and member < len(fractions):
                values["environment"]["QWEN3_TTS_GPU_MEMORY_FRACTION"] = (
                    "" if fractions[member] == "unset" else fractions[member]
                )
    if voice_count(site, "enhance") > 1 and site.get("RESEMBLE_ENHANCE_DEVICE") != "cpu":
        reservations["openmaic"] = site["ENHANCE_GPU_DEVICES"].split(",")
    if (extra or reservations) and installer.version("docker", "compose", "version", "--short") < (2, 24, 4):
        raise SetupError("These voice instance assignments require Docker Compose 2.24.4 or later for device overrides.")
    lines = ["services:"]
    for name, values in services.items():
        lines.append(f"  {name}:")
        lines.extend(f"    {key}: {json.dumps(value)}" for key, value in values.items())
        if "extends" in values:
            lines.append("    build: !reset null")
        if name in reservations:
            ids = reservations[name]
            devices = [{"driver": "nvidia", "device_ids": ids, "capabilities": ["gpu"]}] if ids else []
            lines.extend(("    deploy:", "      resources:", "        reservations:",
                          f"          devices: !override {json.dumps(devices)}"))
    content = "\n".join(lines) + "\n"
    if not path.is_file() or path.read_text() != content:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            output.write(content)
        os.replace(output.name, path)
    return path


def app_image(engine, instance):
    if engine == "podman":
        return os.environ.get("SAHAYA_APP_IMAGE", f"localhost/{instance}-app:local")
    return f"{instance}-openmaic"


def app_image_current(site, engine, instance):
    if site.get("SAHAYA_VOICE_MANAGED") != "true":
        return True
    result = run(engine, "image", "inspect", "--format", "{{json .Config.Labels}}",
                 app_image(engine, instance), check=False, capture_output=True, private_output=True)
    if result.returncode:
        return False
    labels = json.loads(result.stdout or "null") or {}
    desired_enhancement = site.get("SAHAYA_WITH_ENHANCEMENT", "false")
    has_enhancement = labels.get("org.sahaya.enhancement")
    return (labels.get("org.sahaya.voice-instances") == "1"
            and (has_enhancement == desired_enhancement or
                 (site.get("SAHAYA_LLM_PROFILE") == stack.GEMMA_PROFILE and desired_enhancement == "false"
                  and has_enhancement == "true"))
            and labels.get("org.sahaya.video-export") == site.get("NEXT_PUBLIC_ENABLE_VIDEO_EXPORT", ""))


def images_ready(site, config, engine, instance, app):
    if engine == "podman":
        images = [app_image(engine, instance)]
        for key, name, override in (
            ("SAHAYA_LOCAL_MING", "ming3-tts", "SAHAYA_MING_IMAGE"),
            ("SAHAYA_LOCAL_QWEN", "qwen3-tts", "SAHAYA_QWEN_IMAGE"),
            ("SAHAYA_WITH_VIDEO", "render", "SAHAYA_RENDER_IMAGE"),
        ):
            if site.get(key, "true") == "true":
                images.append(os.environ.get(override, f"localhost/{instance}-{name}:local"))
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
        "Video renderer": ("render" if engine == "podman" else "render-service") if site.get("SAHAYA_WITH_VIDEO") == "true" else None,
        "Application": "app" if engine == "podman" else "openmaic",
    }
    for index, (key, base) in enumerate(zip(VOICE_KEYS, VOICE_NAMES)):
        if site.get(VOICE_MODES[index], "true") == "true":
            for member in range(voice_count(site, key)):
                suffixes[voice_role(TTS_DEVICES[index][0], member)] = voice_service(base, member)
    names = {role: f"{instance}-{suffix}" + ("-1" if engine == "docker" and suffix != "llm-gateway" else "")
             for role, suffix in suffixes.items() if suffix}
    if config.get("managed_llm", True):
        names.update({f"LLM instance {index}": f"{instance}-vllm-{index}"
                      for index, _ in enumerate(config["replicas"], 1)})
    return names


def service_log_name(role, config):
    for start, label in (("LLM instance", "vLLM"), ("Ming TTS", "Ming"), ("Qwen TTS", "Qwen")):
        if role == start or role.startswith(start + " "):
            return f"{label}-{role.removeprefix(start).strip() or '1'}"
    return {"Application": "Sahaya", "AI model": "HAProxy" if config.get("managed_llm", True) else "Gemma",
            "Video renderer": "Renderer"}.get(role, role)


def readiness(site, config, engine, wait=False):
    selected = services(site, config, engine)
    started = time.monotonic()
    deadline = started + 600
    next_update = started + 15
    live = diagnostics.live_install()
    if live and wait:
        diagnostics.live_line("Checking service readiness", prefix="Installer")
    previous = {}
    while True:
        states = {}
        failures = []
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
                if not health and role.startswith("LLM instance "):
                    port = config["replicas"][int(role.rsplit(" ", 1)[1]) - 1]["port"]
                    health = "healthy" if run(
                        engine, "exec", name, "python3", "-c",
                        f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{port}/health', timeout=3)",
                        check=False, capture_output=True, timeout=10,
                    ).returncode == 0 else "starting"
                states[role] = {"healthy": "Ready", "unhealthy": "Unhealthy"}.get(health, "Starting")
            else:
                states[role] = "Stopped" if status in {"exited", "stopped", "created"} else (
                    "Starting" if status == "restarting" else "Unavailable")
            if (live or role.startswith("LLM instance ")) and (info.get("OOMKilled") or status in ("exited", "dead")):
                detail = "out of memory" if info.get("OOMKilled") else f"{status}, exit {info.get('ExitCode', 'unknown')}"
                if info.get("Error"):
                    detail += f" ({info['Error']})"
                failures.append(f"{service_log_name(role, config)}: {detail}")
        if states != previous:
            for role, state in states.items():
                if state != previous.get(role):
                    if live:
                        diagnostics.live_line(state, prefix=service_log_name(role, config))
                    else:
                        print(f"  {role:17} {state}", flush=True)
            previous = states
        if not wait or all(state == "Ready" for state in states.values()):
            return states
        now = time.monotonic()
        if failures or now >= deadline:
            llm_pending = config.get("managed_llm", True) and any(
                role.startswith("LLM instance ") and state != "Ready" for role, state in states.items())
            if live:
                pending = ", ".join(f"{service_log_name(role, config)} ({state})"
                                    for role, state in states.items() if state != "Ready")
                reason = ". ".join(failures) if failures else f"Readiness timed out waiting for {pending}"
                diagnostics.live_line(reason, prefix="Installer", file=sys.stderr)
            if llm_pending:
                _, _, llm = commands(site, engine)
                run(*llm, "status", check=False)
            if live:
                raise SetupError(reason)
            if llm_pending:
                raise SetupError("An LLM instance failed to become ready. Check its startup diagnostic for GPU memory and context fit.")
            raise SetupError("Some services did not become ready. Run deploy/sahaya status --verbose and see the installation log.")
        if live and now >= next_update:
            pending = ", ".join(f"{service_log_name(role, config)} ({state})"
                                for role, state in states.items() if state != "Ready")
            diagnostics.live_line(f"Waiting for {pending} ({int(now - started)}s elapsed)", prefix="Installer")
            next_update = now + 15
        time.sleep(5)


def enhancement_readiness_path():
    return ROOT / ".models/.enhancement-ready"


def app_start_id(site, config, engine):
    return installer.output(engine, "inspect", "--format", "{{.Id}} {{.State.StartedAt}}",
                            services(site, config, engine)["Application"])


def stale_voice_containers(engine, instance, desired, observed):
    suffix = r"(?:-[0-9]+)?-1" if engine == "docker" else r"(?:-[0-9]+)?"
    return {name for name in observed - desired
            if re.fullmatch(rf"{instance}-(?:ming3-tts|qwen3-tts){suffix}", name)}


def remove_stale_voice_containers(engine, instance, desired, running):
    stale = stale_voice_containers(engine, instance, desired, active_names(engine, include_stopped=True))
    if stale & running:
        raise SetupError("Old speech instances are still running. Stop this deployment before starting the new configuration.")
    if stale:
        run(engine, "rm", *sorted(stale))


def start_apps(app, engine, site):
    secret_values = [value for name, value in site.items() if re.search(r"KEY|SECRET|TOKEN|PASSWORD", name)]
    installer.logged("Starting the selected services", *app, *(("start",) if engine == "podman" else (
        "up", "--wait", "--wait-timeout", "600", "--no-build")),
        env={**os.environ, "SAHAYA_RESUME_RUNNING": "true", "SAHAYA_DEPLOY_PYTHON": sys.executable}, secrets=secret_values)


def verify_enhancement(site, config, engine, app):
    container = services(site, config, engine)["Application"]
    worker = ("podman", "exec", container) if engine == "podman" else (*app, "exec", "-T", "openmaic")
    epoch = app_start_id(site, config, engine)
    devices = (site.get("RESEMBLE_ENHANCE_DEVICES") or site.get("RESEMBLE_ENHANCE_DEVICE", "cuda")).split(",")
    for device in devices:
        run(*worker, "/opt/conda/bin/python", "services/resemble-enhance/worker.py", "--device", device, "--health")
    if epoch:
        checked = enhancement_readiness_path()
        checked.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode="w", dir=checked.parent, delete=False) as scratch:
            scratch.write(epoch)
        os.replace(scratch.name, checked)
    print("  Voice enhancement Ready")


def operate(action, engine, site, config):
    diagnostics.step(f"{action.capitalize()} deployment services with {engine}")
    instance, app, llm = commands(site, engine)
    local_llm = config.get("managed_llm", True)
    secrets_to_hide = [value for name, value in site.items() if re.search(r"KEY|SECRET|TOKEN|PASSWORD", name)]
    if action == "build-app":
        build = ["app-build"] if engine == "podman" else ["build", "openmaic"]
        installer.logged("Building the application image", *app, *build, secrets=secrets_to_hide)
    elif action == "build":
        if local_llm:
            installer.logged("Preparing the model gateway images", *llm, "build", secrets=secrets_to_hide)
        installer.logged("Building application and service images", *app, "build", secrets=secrets_to_hide)
        if engine == "docker" and config.get("llm_backend") == "gemma":
            installer.logged("Preparing the Gemma runtime", *app, "pull", "llama-gemma")
    elif action == "start":
        if diagnostics.live_install():
            diagnostics.live_line("Checking running containers and GPU assignments", prefix="Installer")
        names = active_names(engine)
        service_names = set(services(site, config, engine).values())
        remove_stale_voice_containers(engine, instance, service_names, names)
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
            running_roles.update(voice_role("Resemble Enhance", index)
                                 for index in range(voice_count(site, "enhance")))
        validate_setup(config, site, devices, site.get("OPENAI_API_KEY"), running_roles=running_roles)
        if config.get("llm_backend") == "gemma":
            gemma_path(Path(site["GEMMA_GGUF_PATH"]))
        if not {f"{instance}-app", f"{instance}-openmaic-1"} & names:
            installer.check_host_ports([site.get("SAHAYA_HTTP_PORT", "3000")])
        if local_llm and not expected <= names:
            if expected & names:
                raise SetupError("The gateway is partly running. Stop this deployment before restarting it.")
            installer.logged("Starting the model gateway", *llm, "start", "--replace-stopped", secrets=secrets_to_hide)
        start_apps(app, engine, site)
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
        if action == "stop" and engine == "docker" and site.get("SAHAYA_VOICE_MANAGED") == "true":
            stale = stale_voice_containers(engine, instance, set(services(site, config, engine).values()), active_names(engine))
            if stale:
                run(engine, "stop", *sorted(stale))
        app_action = "ps" if engine == "docker" and action == "status" else action
        first = run(*app, app_action, check=False)
        second = run(*llm, action, check=False) if local_llm else None
        return first.returncode or (second.returncode if second else 0)
    elif action == "verify":
        curl = ("curl", "-fsS", "--max-time", "5")
        run(*curl, f"http://127.0.0.1:{site.get('SAHAYA_HTTP_PORT', 3000)}/api/health")
        if any(state != "Ready" for state in readiness(site, config, engine).values()):
            raise SetupError("All configured services must be ready before verification. Check deploy/sahaya status.")
        acceptance = [sys.executable, stack.ROOT / "acceptance.py"]
        if local_llm:
            run(*curl, f"http://127.0.0.1:{config['gateway_port']}/health")
            acceptance += ["--base-url", f"http://127.0.0.1:{config['gateway_port']}/v1", "--token-file", TOKEN,
                           "--model", stack.model_name(config)]
            if stack.is_gemma_t4(config):
                acceptance += ["--concurrency", "1"]
        elif config.get("llm_backend") == "gemma":
            acceptance += ["--base-url", site["OPENAI_BASE_URL"], "--model", site["OPENAI_MODELS"],
                           "--token-file", TOKEN, "--engine", engine,
                           "--container", services(site, config, engine)["Application"]]
        else:
            acceptance += ["--base-url", site.get("SAHAYA_LLM_VERIFY_URL") or site["OPENAI_BASE_URL"],
                           "--model", site["OPENAI_MODELS"]]
        for key, label in (("MING3_TTS_BASE_URL", "Ming"), ("QWEN3_TTS_BASE_URL", "Qwen")):
            url = site.get(key)
            if url:
                if diagnostics.live_install():
                    diagnostics.live_line("Checking remote service readiness", prefix=label)
                health = json.loads(run(*curl, url.rstrip("/") + "/health", capture_output=True, private_output=True).stdout)
                if not health.get("ok") or not health.get("modelLoaded"):
                    raise SetupError(f"Remote endpoint configured by {key} is not ready.")
        if site.get("SAHAYA_WITH_ENHANCEMENT") == "true":
            if diagnostics.live_install():
                diagnostics.live_line("Checking voice enhancement readiness", prefix="Sahaya")
            verify_enhancement(site, config, engine, app)
        env = {**os.environ, "SAHAYA_ACCEPTANCE_TOKEN": site.get("OPENAI_API_KEY", "")}
        if diagnostics.live_install():
            installer.logged("Verifying model inference", *acceptance, env=env)
        else:
            run(*acceptance, env=env)
        print("Inference verification passed.")
    return 0


def scale_plan(config, site, devices):
    """Resolve desired counts against the saved placements and current authorization."""
    counts = config.get("instance_counts")
    limits = {"gemma": 1, **dict.fromkeys(VOICE_KEYS, 0)}
    if (not isinstance(counts, dict) or counts.keys() != limits.keys()
            or any(type(counts[key]) is not int or not minimum <= counts[key] <= 32
                   for key, minimum in limits.items())):
        raise SetupError("Set instance_counts in deploy/llm/replicas.json: gemma (1–32), ming, qwen and enhance (0–32).")
    previous = config["voice_instances"]
    voices = {key: previous[key][:counts[key]] for key in VOICE_KEYS}
    replicas = config["replicas"][:counts["gemma"]]
    occupied = {uuid for member in replicas for uuid in member["devices"]}
    occupied.update(uuid for assignments in voices.values() for uuid in assignments if uuid is not None)
    podman = site.get("SAHAYA_DEPLOY_ENGINE", "podman") == "podman"
    eligible = {item.uuid: item for item in authorized_devices(devices, config.get("gpu_pool"), parent_mig=podman)}
    if not occupied <= eligible.keys():
        raise SetupError("A retained GPU is no longer authorized or visible. Check its CDI allocation before applying counts.")
    parents = {item.parent for item in devices.values() if item.parent}
    released = configured_devices(config) - occupied
    candidates = sorted(eligible.values(), key=lambda item: item.uuid not in released)

    def take(role, fits, parent_mig=False):
        for item in candidates:
            if (item.uuid in occupied or item.uuid in parents or item.parent in occupied
                    or any(eligible[uuid].parent == item.uuid for uuid in occupied)
                    or not inventory.launch_aliases(item, parent_mig) or not fits(item)):
                continue
            occupied.add(item.uuid)
            return item.uuid
        raise SetupError(f"Insufficient authorized GPU resources for {role}. Reduce another local instance count or assign more devices.")

    ports = {config["gateway_port"], *(member["port"] for member in replicas)}
    while len(replicas) < counts["gemma"]:
        uuid = take("Gemma QAT + MTP", lambda item: gemma_device_fits(
            item, config["gpu_memory_utilization"], releasing=item.uuid in released), parent_mig=podman)
        port = next(port for port in range(8001, 65536) if port not in ports)
        ports.add(port)
        replicas.append({"port": port, "devices": [uuid]})
    edits = {}
    for key, mode, placement, remote_url in zip(
        VOICE_KEYS, VOICE_MODES,
        ("MING3_TTS_DEVICE", "", "RESEMBLE_ENHANCE_DEVICE"),
        ("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL", ""),
    ):
        if counts[key] and site.get(remote_url):
            raise SetupError(f"{key} uses a remote endpoint. Change placement through install --reconfigure first.")
        while len(voices[key]) < counts[key]:
            if placement and site.get(placement) == "cpu":
                voices[key].append(None)
            else:
                minimum = 8 if key == "ming" or (key == "qwen" and site.get("QWEN3_TTS_DTYPE") != "float16") else 7.5
                voices[key].append(take(key, lambda item: (
                    (not item.capability or float(item.capability) >= minimum)
                    and (item.free is None or item.free > 0 or item.uuid in released)
                ), parent_mig=podman and key == "ming"))
        edits[mode] = str(bool(voices[key])).lower()
    reserved = [uuid for assignments in voices.values() for uuid in assignments if uuid is not None]
    all_assignments = [member["devices"][0] for member in replicas] + reserved
    sharing = [uuid for uuid in config.get("shared_devices", []) if all_assignments.count(uuid) > 1]
    aliases = configured_aliases(config, site)
    updated = {**config, "replicas": replicas, "voice_instances": voices,
               "reserved_devices": list(dict.fromkeys(reserved)), "shared_devices": sharing,
               "cdi_devices": {uuid: inventory.launch_aliases(eligible[uuid], podman)[0] for uuid in sorted(occupied)}}
    for uuid in occupied:
        if aliases.get(uuid) in inventory.launch_aliases(eligible[uuid], podman):
            updated["cdi_devices"][uuid] = aliases[uuid]
    edits.update(voice_environment(updated, site, devices))
    return updated, edits


def changed_voice_containers(previous, current, old_site, site, engine):
    old_names = services(old_site, previous, engine)
    new_names = services(site, current, engine)
    changed = set()
    for index, key in enumerate(VOICE_KEYS[:2]):
        old = previous["voice_instances"][key]
        new = current["voice_instances"][key]
        old_caps = old_site.get("SAHAYA_QWEN_MEMORY_FRACTIONS", "").split(",")
        new_caps = site.get("SAHAYA_QWEN_MEMORY_FRACTIONS", "").split(",")
        for member in range(max(len(old), len(new))):
            role = voice_role(TTS_DEVICES[index][0], member)
            mounting_changed = key == "ming" and (len(old) > 1) != (len(new) > 1)
            cap_changed = key == "qwen" and old_caps[member:member + 1] != new_caps[member:member + 1]
            if old[member:member + 1] != new[member:member + 1] or mounting_changed or cap_changed:
                changed.update(name for name in (old_names.get(role), new_names.get(role)) if name)
    if previous["voice_instances"] != current["voice_instances"]:
        changed.add(old_names["Application"])
    return changed


def apply_runtime(previous, current, old_site, site, engine, scratch):
    instance, app, llm = commands(site, engine)
    changed = changed_voice_containers(previous, current, old_site, site, engine)
    running = active_names(engine)
    to_stop = sorted(changed & running)
    if to_stop:
        run(engine, "stop", *to_stop)
    to_remove = sorted(changed & active_names(engine, include_stopped=True))
    if to_remove:
        run(engine, "rm", *to_remove)
    before = scratch / "previous-replicas.json"
    before.write_text(json.dumps(previous))
    installer.logged("Applying Gemma instance allocations", *llm, "reconcile", "--previous-config", before)
    if changed:
        remove_stale_voice_containers(engine, instance, set(services(site, current, engine).values()), active_names(engine))
        start_apps(app, engine, site)
    readiness(site, current, engine, wait=True)
    if changed and site.get("SAHAYA_WITH_ENHANCEMENT") == "true":
        verify_enhancement(site, current, engine, app)


def apply_counts(engine_override):
    os.umask(0o077)
    with configuration_lock(), tempfile.TemporaryDirectory(prefix=".env.scale-", dir=ROOT) as directory:
        scratch = Path(directory)
        backup_dir = ROOT / ".models/config-backups"
        pending = backup_dir / "scale-pending.json"
        if pending.exists():
            state = json.loads(read_config_file(pending))
            restore_scale(state, scratch)
            pending.replace(backup_dir / f"scale-recovered-{time.time_ns()}.json")
            print("Restored the previous configuration. Run deploy/sahaya apply again to retry the edited counts.")
            return
        site_text, env_text, replica_text, token = map(read_config_file, (SITE, ENV, REPLICAS, TOKEN))
        if None in (site_text, env_text, replica_text, token):
            raise SetupError("Configure Gemma QAT + MTP with deploy/sahaya install first.")
        site = parse_env(site_text)
        old_env = parse_env(env_text)
        previous = read_replicas(replica_text, REPLICAS)
        engine = engine_override or site.get("SAHAYA_DEPLOY_ENGINE", "podman")
        if (previous.get("profile") != stack.GEMMA_PROFILE or not previous.get("managed_llm")
                or "voice_instances" not in previous):
            raise SetupError("Instance counts apply to the standard guided Gemma QAT + MTP deployment.")
        instance, _, _ = commands(site, engine)
        installer.check_engine(engine, site.get("SAHAYA_PODMAN_RUNTIME", ""))
        devices = discover_devices()
        validate_setup(previous, old_env, devices, token.strip(), check_budget=False)
        current, edits = scale_plan(previous, site, devices)
        site_next = update_env(site_text, edits)
        generated = scratch / "generated.env"
        draft = scratch / "site.env"
        draft.write_text(site_text)
        run(installer.node(), PREPARE_ENV, draft, generated, stdout=subprocess.DEVNULL)
        if generated.read_text() != env_text:
            raise SetupError("The generated environment has diverged. Refresh it with deploy/sahaya setup before applying counts.")
        draft.write_text(site_next)
        run(installer.node(), PREPARE_ENV, draft, generated, stdout=subprocess.DEVNULL)
        next_env_text = generated.read_text()
        next_env = parse_env(next_env_text)
        validate_setup(current, next_env, devices, token.strip(), check_budget=False)
        if current == previous and next_env_text == env_text:
            print("The requested instance counts are already configured.")
            return
        expected = set(services(old_env, previous, engine).values())
        running = active_names(engine)
        live = bool(expected & running)
        if live and not expected <= running:
            raise SetupError("This deployment is partly running. Recover it or stop it before applying counts.")
        if live:
            _, app, _ = commands(next_env, engine)
            if assets.pending(next_env, current) or not images_ready(next_env, current, engine, instance, app):
                raise SetupError("The requested local services need prepared artifacts or images. Stop, apply the counts, then use install to prepare and start them.")
            if not app_image_current(next_env, engine, instance):
                raise SetupError("The requested services need an updated app image. Stop, apply the counts, then use install.")
        print("Applying instances " + ", ".join(f"{key}={count}" for key, count in current["instance_counts"].items()))
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        state = dict(engine=engine, live=live, previous=replica_text, site=site_text, env=env_text,
                     proposed=current, next_env=next_env_text)
        publish_config(scratch, {pending: json.dumps(state).encode()})
        try:
            publish_config(scratch, {SITE: site_next.encode(), ENV: next_env_text.encode(),
                                     REPLICAS: (json.dumps(current, indent=2) + "\n").encode()})
            if live:
                apply_runtime(previous, current, old_env, next_env, engine, scratch)
        except (Exception, KeyboardInterrupt):
            try:
                restore_scale(state, scratch)
            except (Exception, KeyboardInterrupt) as recovery_error:
                diagnostics.failure(recovery_error)
                raise SetupError("Instance update failed and recovery is pending. Run deploy/sahaya apply again to restore the previous deployment.") from recovery_error
            pending.replace(backup_dir / f"scale-rolled-back-{time.time_ns()}.json")
            print("Restored the previous placements and environment after the failed update.", file=sys.stderr)
            raise
        pending.replace(backup_dir / f"scale-{time.time_ns()}.json")
        print("Updated instances are ready." if live else "Updated allocations saved. Use deploy/sahaya start to start the deployment.")


def restore_scale(state, scratch):
    publish_config(scratch, {REPLICAS: state["previous"].encode(), SITE: state["site"].encode(), ENV: state["env"].encode()})
    if state["live"]:
        apply_runtime(state["proposed"], json.loads(state["previous"]), parse_env(state["next_env"]),
                      parse_env(state["env"]), state["engine"], scratch)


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
    parser.add_argument("action", choices=["inspect", "install", "setup", "download", "build", "start", "status", "verify", "restart", "stop", "apply"])
    parser.add_argument("--verbose", action="store_true", help="Show detailed hardware and installer diagnostics")
    parser.add_argument("--engine", choices=["podman", "docker"], help="Container engine, normally selected during setup")
    parser.add_argument("--profile", choices=["production", stack.STAGING_PROFILE, stack.GEMMA_T4_PROFILE],
                        help="Select a pinned local serving profile")
    parser.add_argument("--instance", help="Isolate a new deployment with this container/network name prefix")
    parser.add_argument("--oci-runtime", help="Configure an installed Podman OCI runtime")
    parser.add_argument("--keep-groups", action="store_true", help="Preserve administrator-approved supplementary GPU groups with crun")
    parser.add_argument("--reconfigure", action="store_true", help="Select devices and email domain again, preserving credentials")
    parser.add_argument("--rotate-credentials", action="store_true", help="Replace gateway and session credentials")
    parser.add_argument("--max-model-len", help="vLLM context policy: model, auto, or an explicit token count")
    args = parser.parse_args()
    if args.action == "install":
        os.environ["SAHAYA_INSTALL_LIVE"] = "1"
    installer.VERBOSE = args.verbose
    diagnostics.verbose = args.verbose
    diagnostics.step(f"{args.action.capitalize()} Sahaya", phase=True)
    diagnostics.event(f"Selected options: engine={args.engine or 'configured'}, profile={args.profile or 'configured'}, "
                      f"reconfigure={args.reconfigure}, rotate_credentials={args.rotate_credentials}")
    if args.action not in ("inspect", "setup", "install") and any((
        args.instance, args.oci_runtime, args.keep_groups, args.reconfigure, args.rotate_credentials, args.profile,
        args.max_model_len,
    )):
        parser.error("Instance, runtime and reconfiguration options apply to setup or install.")
    try:
        max_model_len = args.max_model_len
        if max_model_len is not None and max_model_len not in ("model", "auto"):
            if not max_model_len.isdecimal() or not 1 <= int(max_model_len) <= 262144:
                raise SetupError("--max-model-len requires model, auto, or a supported token count.")
            max_model_len = int(max_model_len)
        if args.action == "inspect":
            installer.host_resources()
            installer.host_tools(args.engine or "podman", args.oci_runtime)
            device_list(True, required=True)
            return 0
        if args.action == "apply":
            return apply_counts(args.engine)
        if args.action not in ("status", "verify") and (ROOT / ".models/config-backups/scale-pending.json").exists():
            raise SetupError("An interrupted instance update is pending. Run deploy/sahaya apply to recover.")
        if args.action in ("setup", "install"):
            os.umask(0o077)
            if args.action == "install":
                print("\n========================================\n            SAHAYA INSTALLER\n========================================")
                print("\nStep 1 of 6: Check the server", flush=True)
                diagnostics.step("Step 1 of 6: Check the server", phase=True)
            existing = parse_env(read_config_file(SITE)) if SITE.is_file() else {}
            engine = args.engine or existing.get("SAHAYA_DEPLOY_ENGINE", "podman")
            setup(args.reconfigure, args.rotate_credentials, engine, args.instance, args.oci_runtime,
                  args.keep_groups, args.profile, args.verbose, guide=args.action == "install", max_model_len=max_model_len)
            if args.action == "setup":
                site, config = load_deployment(args)
                if assets.pending(site, config):
                    installer.hf_python()
                return 0
        site, config = load_deployment(args, prepare=args.action in ("download", "build", "start"))
        if args.action == "install":
            diagnostics.remember(*(value for name, value in site.items() if diagnostics.SECRET.search(name)))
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
                print("\nStep 3 of 6: Prepare models", flush=True)
                diagnostics.step("Step 3 of 6: Prepare models", phase=True)
            if not assets.pending(site, config):
                print("Reusing verified model files.")
            ensure_assets(site, config)
        if args.action == "install":
            print("\nStep 4 of 6: Prepare container images", flush=True)
            diagnostics.step("Step 4 of 6: Prepare container images", phase=True)
            diagnostics.live_line("Checking required local images", prefix="Installer")
        if args.action in ("install", "start", "restart"):
            if not images_ready(site, config, engine, instance, app):
                if not confirm("Required images are missing. Build the selected images now?"):
                    raise SetupError("Image build declined. Run deploy/sahaya build when ready.")
                operate("build", engine, site, config)
            elif not app_image_current(site, engine, instance):
                if (args.action != "restart"
                        and services(site, config, engine)["Application"] in active_names(engine)):
                    raise SetupError("Stop the application before replacing its image for the current configuration.")
                if not confirm("The application image needs an update for these settings. Build only the app now?"):
                    raise SetupError("Application image update declined.")
                operate("build-app", engine, site, config)
            elif args.action == "install":
                print("Reusing existing container images.")
        if args.action == "install":
            print("\nStep 5 of 6: Start Sahaya", flush=True)
            diagnostics.step("Step 5 of 6: Start Sahaya", phase=True)
            if not confirm("Start the selected services and any configured GPU workloads now?"):
                print("Installation paused. Resume with deploy/sahaya install or start when approved.")
                return 0
            labels = {name: service_log_name(role, config) for role, name in services(site, config, engine).items()}
            if site.get("SAHAYA_WITH_POSTGRES") == "true":
                labels[f"{instance}-postgres" + ("-1" if engine == "docker" else "")] = "PostgreSQL"
            with installer.follow_startup_logs(engine, labels):
                operate("start", engine, site, config)
                print("\nStep 6 of 6: Verify the deployment", flush=True)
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
