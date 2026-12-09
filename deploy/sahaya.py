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
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

if sys.version_info < (3, 10):
    sys.exit("Sahaya needs Python 3.10+. On Ubuntu 20.04 use an administrator-provided newer interpreter or an account-local uv-managed Python.")
sys.dont_write_bytecode = True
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
    return subprocess.run(command, cwd=ROOT, check=check, text=True, **options)


def device_list():
    try:
        devices = inventory.discover()
    except ValueError as error:
        print(error)
        return {}
    print("Host-visible devices. Select only devices allocated by your administrator or scheduler.")
    print("Container access is checked separately before GPU startup.")
    for index, device in enumerate(devices.values(), 1):
        memory = f"{device.free}/{device.total} MiB free/total" if device.free is not None else "VRAM unknown"
        names = ", ".join(device.aliases) or "no matching CDI name"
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
        rf"{instance}-(?:app|render|qwen3-tts|ming3-tts|llama-gemma|postgres|llm-gateway|vllm-[0-9]+|(?:openmaic|render-service|ming3-tts|qwen3-tts)-[0-9]+)",
        name,
    )


def configure_allocations(config, site, devices, instance, engine):
    edits = {}
    assigned = {}
    old_replicas = config["replicas"]
    staging = stack.is_staging(config)
    capability_floor = 7.5 if staging else 9
    label = "Tyrone FP16" if staging else "production FP8"
    remote = input(f"LLM: [l]ocal {label} or [r]emote OpenAI-compatible endpoint? "
                   + ("[r]: " if site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" else "[l]: ")).strip().lower()
    remote = remote or ("r" if site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" else "l")
    if remote not in ("l", "r"):
        raise SetupError("Select l or r for the LLM.")
    llm_devices = set()
    if remote == "r":
        url = endpoint("Trusted OpenAI-compatible endpoint ending in /v1", site.get("OPENAI_BASE_URL", "") if site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" else "")
        model = input("Served model ID" + (f" [{site['OPENAI_MODELS']}]" if site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" else "") + ": ").strip()
        model = model or (site.get("OPENAI_MODELS", "") if site.get("SAHAYA_JOIN_LLM_NETWORK") == "false" else "")
        if not url.endswith("/v1") or not re.fullmatch(r"[A-Za-z0-9_.:/-]+", model):
            raise SetupError("Provide a /v1 endpoint and its exact served model ID.")
        edits.update(SAHAYA_JOIN_LLM_NETWORK="false", OPENAI_BASE_URL=url, OPENAI_MODELS=model,
                     DEFAULT_MODEL=f"openai:{model}")
    else:
        if not any(item.aliases and item.access != "denied by NVML" and
                   (not item.capability or float(item.capability) >= capability_floor) for item in devices.values()):
            raise SetupError(f"No selectable GPU was found for {label}. Check CDI and GPU permissions or use a remote endpoint.")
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
            if index != 1 or float(device.capability) < 7.5 or instance == "sahaya":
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
        if not confirm(f"Share {uuid} between " + ", ".join((["vLLM"] if uuid in llm_devices else []) + roles) + "?"):
            raise SetupError("Sharing declined. Rerun setup and choose separate devices, a CPU worker, or remote endpoints.")
        item = assigned[uuid]
        if item.total is None or item.free is None:
            raise SetupError("Sharing requires visible total and free VRAM for this exact device.")
        for role in roles:
            estimates[role] = number(f"Estimated peak {role} VRAM (MiB)", config.get("service_memory_mib", {}).get(role, 0),
                                     1, item.total)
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
    installer.check_host_ports(ports)
    print(f"Deployment {instance} ({engine})")
    if remote == "l":
        for index, replica in enumerate(config["replicas"], 1):
            print(f"  LLM replica {index}: {', '.join(replica['devices'])}")
    else:
        print("  LLM: independent OpenAI-compatible endpoint")
    for index, (role, _, _) in enumerate(TTS_DEVICES):
        value = services.get(role)
        if not value:
            value = ("remote" if edits.get(("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL", "")[index])
                     else "CPU" if (index == 0 and edits.get("MING3_TTS_DEVICE") == "cpu") or
                     (index == 2 and edits.get("RESEMBLE_ENHANCE_DEVICE") == "cpu") else "skipped")
        print(f"  {role}: {value}")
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
    return json.loads(run(
        installer.node(), "--input-type=module", "-e",
        "import {readFileSync} from 'node:fs'; import {parseEnv} from 'node:util'; "
        "console.log(JSON.stringify(parseEnv(readFileSync(0, 'utf8'))))",
        input=source, capture_output=True,
    ).stdout)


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


def read_config_file(path):
    if path.is_symlink():
        raise SetupError(f"Use a regular file for {path.relative_to(ROOT)} with the standard setup.")
    if not path.exists():
        return None
    if not path.is_file() or (path != REPLICAS and path.stat().st_mode & 0o077):
        raise SetupError(f"Use a regular file with mode 0600 for {path.relative_to(ROOT)}.")
    return path.read_bytes().decode()


def validate_setup(config, site, devices, token, check_budget=True):
    if not DOMAIN.fullmatch(site.get("OPENMAIC_ALLOWED_EMAIL_DOMAIN", "").lower()):
        raise SetupError("The signup domain is invalid. Run setup --reconfigure.")
    if len(site.get("OPENMAIC_SESSION_SIGNING_SECRET", "")) < 32:
        raise SetupError("The session secret is too short. Run setup --rotate-credentials.")
    model = site.get("OPENAI_MODELS")
    if site.get("SAHAYA_LLM_MODE") != "gateway" or not model or site.get("DEFAULT_MODEL") != f"openai:{model}":
        raise SetupError("The gateway model configuration is invalid.")
    local = config.get("managed_llm", True)
    instance = site.get("SAHAYA_INSTANCE", "sahaya")
    if local:
        stack.validate(config)
        if token != site.get("OPENAI_API_KEY") or not stack.TOKEN.fullmatch(token or ""):
            raise SetupError("The gateway credentials differ. Run setup --rotate-credentials.")
        if model != stack.model_name(config) or site.get("OPENAI_BASE_URL") != f"http://{instance}-llm-gateway:{config['gateway_port']}/v1":
            raise SetupError("The app endpoint does not match the configured local production gateway.")
    llm = {uuid for replica in config["replicas"] for uuid in replica["devices"]} if local else set()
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
        minimum = 7.5 if stack.is_staging(config) else 9
        if uuid in llm and item.capability and float(item.capability) < minimum:
            raise SetupError(f"The selected local serving profile requires CUDA compute capability {minimum}.")
        if uuid in llm and check_budget and item.total is not None and item.free is not None:
            required = math.ceil(item.total * config["gpu_memory_utilization"])
            if item.free < required:
                raise SetupError(f"{uuid} has {item.free} MiB free. The configured vLLM budget requires {required} MiB.")
        workers = budgets.get(uuid, [])
        if len(workers) + (uuid in llm) > 1:
            if uuid not in config.get("shared_devices", []) or any(not isinstance(cost, int) or cost <= 0 for _, cost in workers):
                raise SetupError("GPU sharing requires explicit allocation and per-service VRAM estimates.")
            if item.total is None or (check_budget and item.free is None):
                raise SetupError("No memory telemetry is available for the shared GPU.")
            estimate = sum(cost for _, cost in workers)
            if uuid in llm:
                estimate += math.ceil(item.total * config["gpu_memory_utilization"])
            if estimate > item.total or (check_budget and estimate > item.free):
                raise SetupError(f"Estimated shared demand on {uuid} is {estimate} MiB, exceeding {item.free if check_budget else item.total} MiB. Use separate resources or revise allocations.")
            print(f"{uuid}: estimated shared peak {estimate} MiB. Confirm actual peak usage under concurrent load.")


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


def setup(reconfigure, rotate, engine, instance, runtime, keep_groups, profile=None):
    os.umask(0o077)
    installer.check_utilities("git", "curl", "bash", "grep", "sed", "awk", "tar")
    installer.host_resources()
    installer.node()
    with (ROOT / ".env.setup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("Setup is already running in this checkout.") from None
        setup_locked(reconfigure, rotate, engine, instance, runtime, keep_groups, profile)


def setup_locked(reconfigure, rotate, engine, instance, runtime, keep_groups, profile):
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
    engine_runtime = installer.check_engine(engine, runtime)
    installer.prepare_container_network(engine)
    if keep_groups and engine_runtime != "crun":
        raise SetupError("Supplementary groups require crun. Select a compatible runtime or ask the administrator for direct device access.")
    config = json.loads(replica_text if replica_text is not None else (stack.ROOT / "replicas.example.json").read_text())
    existing_profile = config.get("profile", "production")
    if profile and profile != existing_profile:
        if replica_text is not None and not reconfigure:
            raise SetupError("Use setup --reconfigure to switch serving profiles.")
        if profile == stack.STAGING_PROFILE:
            config.update(profile=profile, image=stack.STAGING_IMAGE, pipeline_parallel=1,
                          tensor_parallel=1, max_context=8192, max_concurrent=2, gpu_memory_utilization=0.80)
        else:
            template = json.loads((stack.ROOT / "replicas.example.json").read_text())
            for key in ("image", "pipeline_parallel", "tensor_parallel", "max_context", "max_concurrent", "gpu_memory_utilization"):
                config[key] = template[key]
            config["profile"] = "production"
    if stack.is_staging(config) and instance == "sahaya":
        raise SetupError("Use a separate staging instance name with --profile tyrone-t4.")
    if config.get("token_file") != "./gateway-token":
        raise SetupError("The existing token path uses manual configuration. See the administrator guide.")
    configure = reconfigure or replica_text is None or site_text is None
    names = active_names(engine)
    previous_engine = site.get("SAHAYA_DEPLOY_ENGINE")
    if previous_engine and previous_engine != engine and (configure or rotate):
        names |= active_names(previous_engine)
    running = any(owns_name(name, instance) for name in names)
    if site_text is None and any(owns_name(name, instance) for name in active_names(engine, include_stopped=True)):
        raise SetupError("This deployment name is already in use. Choose a unique --instance in this checkout.")
    if running and (configure or rotate):
        raise SetupError("This deployment has running services. Stop them before setup changes configuration.")
    devices = device_list()
    edits = {}
    if configure:
        edits = configure_allocations(config, site, devices, instance, engine)
        edits["OPENMAIC_ALLOWED_EMAIL_DOMAIN"] = email_domain(site.get("OPENMAIC_ALLOWED_EMAIL_DOMAIN", ""))
        edits["SAHAYA_DEPLOY_ENGINE"] = engine
        if runtime:
            edits["SAHAYA_PODMAN_RUNTIME"] = runtime
        if keep_groups:
            edits["PODMAN_KEEP_GROUPS"] = "true"
    local = config.get("managed_llm", True)
    token = token_text.strip() if token_text is not None else site.get("OPENAI_API_KEY")
    if local:
        if site.get("SAHAYA_JOIN_LLM_NETWORK") == "false":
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
        site.get("SAHAYA_JOIN_LLM_NETWORK") != "false" or edits["OPENAI_BASE_URL"] != site.get("OPENAI_BASE_URL")
    )):
        api_key = getpass("OpenAI-compatible endpoint bearer token: ").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", api_key):
            raise SetupError("Enter the endpoint's single-line bearer token.")
        edits["OPENAI_API_KEY"] = api_key
    if rotate or "OPENMAIC_SESSION_SIGNING_SECRET" not in site:
        edits["OPENMAIC_SESSION_SIGNING_SECRET"] = secrets.token_hex(32)
    updated = update_env(site_text or "", edits)
    validate_setup(config, parse_env(updated), devices, token, check_budget=not running)
    if (configure or rotate) and not confirm("Save this deployment configuration?"):
        raise SetupError("Setup cancelled.")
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
    if not ENV.is_file() or not REPLICAS.is_file():
        if not prepare or not confirm("Deployment configuration is missing. Run setup now?"):
            raise SetupError("Run deploy/sahaya setup before operating this deployment.")
        setup(False, False, args.engine or "podman", args.instance, args.oci_runtime, args.keep_groups, args.profile)
    return parse_env(read_config_file(ENV)), json.loads(read_config_file(REPLICAS))


def download(site, config):
    os.umask(0o077)
    pending = assets.pending(site, config)
    if not pending:
        print("All selected model artifacts and source revisions are verified.")
        return
    installer.check_utilities("git")
    python = installer.hf_python()
    run(python, ROOT / "deploy/assets.py", *pending)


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
    return instance, app, llm


def images_ready(site, config, engine, instance, app):
    if engine == "podman":
        images = [f"localhost/{instance}-app:local"]
        for key, name in (("SAHAYA_LOCAL_MING", "ming3-tts"), ("SAHAYA_LOCAL_QWEN", "qwen3-tts"), ("SAHAYA_WITH_VIDEO", "render")):
            if site.get(key, "true") == "true":
                images.append(f"localhost/{instance}-{name}:local")
    else:
        images = run(*app, "config", "--images", capture_output=True).stdout.split()
    if config.get("managed_llm", True):
        images.extend([config["image"], stack.HAPROXY])
    return bool(images) and all(
        run(engine, "image", "inspect", image, check=False, capture_output=True).returncode == 0
        for image in images
    )


def operate(action, engine, site, config):
    instance, app, llm = commands(site, engine)
    local_llm = config.get("managed_llm", True)
    if action == "build":
        if local_llm:
            run(*llm, "build")
        run(*app, "build")
    elif action == "start":
        names = active_names(engine)
        app_names = {f"{instance}-app", f"{instance}-openmaic-1"}
        if names & app_names:
            print("Sahaya is already running. Use status or verify.")
            return 0
        devices = inventory.discover() if (local_llm or config.get("reserved_devices")) else {}
        expected = {f"{instance}-llm-gateway", *(f"{instance}-vllm-{index}" for index in range(1, len(config["replicas"]) + 1))}
        validate_setup(config, site, devices, site.get("OPENAI_API_KEY"), check_budget=not expected <= names)
        if local_llm and not expected <= names:
            if expected & names:
                raise SetupError("The gateway is partly running. Stop this deployment before restarting it.")
            run(*llm, "start", "--replace-stopped")
        run(*app, *(("start",) if engine == "podman" else ("up", "--wait", "--no-build")))
    elif action in ("status", "stop"):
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
        else:
            acceptance += ["--base-url", site.get("SAHAYA_LLM_VERIFY_URL") or site["OPENAI_BASE_URL"],
                           "--model", site["OPENAI_MODELS"]]
        if engine == "podman":
            for key, name in (("SAHAYA_LOCAL_MING", "ming3-tts"), ("SAHAYA_LOCAL_QWEN", "qwen3-tts"), ("SAHAYA_WITH_VIDEO", "render")):
                if site.get(key, "true") == "true":
                    run("podman", "healthcheck", "run", f"{instance}-{name}")
            worker = ("podman", "exec", f"{instance}-app")
        else:
            worker = (*app, "exec", "-T", "openmaic")
        for key in ("MING3_TTS_BASE_URL", "QWEN3_TTS_BASE_URL"):
            url = site.get(key)
            if url:
                health = json.loads(run(*curl, url.rstrip("/") + "/health", capture_output=True).stdout)
                if not health.get("ok") or not health.get("modelLoaded"):
                    raise SetupError(f"Remote endpoint configured by {key} is not ready.")
        if site.get("SAHAYA_WITH_ENHANCEMENT") == "true":
            run(*worker, "/opt/conda/bin/python", "services/resemble-enhance/worker.py",
                "--device", site.get("RESEMBLE_ENHANCE_DEVICE", "cuda"), "--health")
        run(*acceptance, env={**os.environ, "SAHAYA_ACCEPTANCE_TOKEN": site.get("OPENAI_API_KEY", "")})
    return 0


def ensure_assets(site, config):
    if assets.pending(site, config):
        if not confirm("Selected models or sources are missing or unverified. Download and verify them now?"):
            raise SetupError("Model provisioning declined. Run deploy/sahaya download when ready.")
        download(site, config)


def main():
    parser = argparse.ArgumentParser(prog="deploy/sahaya", description=__doc__)
    parser.add_argument("action", choices=["inspect", "install", "setup", "download", "build", "start", "status", "verify", "stop"])
    parser.add_argument("--engine", choices=["podman", "docker"], help="Container engine, normally selected during setup")
    parser.add_argument("--profile", choices=["production", stack.STAGING_PROFILE], help="Select a pinned local serving profile")
    parser.add_argument("--instance", help="Isolate a new deployment with this container/network name prefix")
    parser.add_argument("--oci-runtime", help="Configure an installed Podman OCI runtime")
    parser.add_argument("--keep-groups", action="store_true", help="Preserve administrator-approved supplementary GPU groups with crun")
    parser.add_argument("--reconfigure", action="store_true", help="Select devices and email domain again, preserving credentials")
    parser.add_argument("--rotate-credentials", action="store_true", help="Replace gateway and session credentials")
    args = parser.parse_args()
    if args.action not in ("inspect", "setup", "install") and any((
        args.instance, args.oci_runtime, args.keep_groups, args.reconfigure, args.rotate_credentials, args.profile,
    )):
        parser.error("Instance, runtime and reconfiguration options apply to setup or install.")
    try:
        if args.action == "inspect":
            installer.host_resources()
            installer.host_tools(args.engine or "podman", args.oci_runtime)
            device_list()
            return 0
        if args.action in ("setup", "install"):
            os.umask(0o077)
            existing = parse_env(read_config_file(SITE)) if SITE.is_file() else {}
            engine = args.engine or existing.get("SAHAYA_DEPLOY_ENGINE", "podman")
            setup(args.reconfigure, args.rotate_credentials, engine, args.instance, args.oci_runtime, args.keep_groups, args.profile)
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
        installer.prepare_container_network(engine)
        if args.action in ("install", "build", "start"):
            if config.get("managed_llm", True) or config.get("reserved_devices"):
                devices = inventory.discover()
                validate_setup(config, site, devices, site.get("OPENAI_API_KEY"), check_budget=False)
            ensure_assets(site, config)
        if args.action in ("install", "start") and not images_ready(site, config, engine, instance, app):
            if not confirm("Required images are missing. Build the selected images now?"):
                raise SetupError("Image build declined. Run deploy/sahaya build when ready.")
            operate("build", engine, site, config)
        if args.action == "install":
            if not confirm("Start the selected services and any configured GPU workloads now?"):
                print("Installation paused. Resume with deploy/sahaya install or start when approved.")
                return 0
            operate("start", engine, site, config)
            operate("status", engine, site, config)
            if confirm("Have the selected services warmed up and are they ready for inference verification?"):
                operate("verify", engine, site, config)
            return 0
        return operate(args.action, engine, site, config)
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "\nCancelled.\n")
    except (SetupError, inventory.InventoryError) as error:
        parser.exit(1, f"{error}\n")
    except FileNotFoundError as error:
        parser.exit(1, f"Required file or command unavailable: {error.filename}\n")
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"{args.action.capitalize()} failed ({Path(error.cmd[0]).name}, exit {error.returncode}). Review the output above.\n")
    except (OSError, KeyError, TypeError, ValueError):
        parser.exit(1, f"{args.action.capitalize()} failed. Check the local configuration and file permissions.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
