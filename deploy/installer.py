"""Checks and account-local tooling used by the deployment launcher."""
from __future__ import annotations

import contextlib
import importlib.util
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import hashlib

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / ".models" / "tools"
HF_VERSION = "1.13.0"
HF_REQUIREMENTS = (f"huggingface_hub=={HF_VERSION}", "click==8.3.1")
NODE_VERSION = "22.22.3"


class SetupError(Exception):
    pass


def run(*command, check=True, **options):
    return subprocess.run(command, cwd=ROOT, check=check, text=True, **options)


def confirm(question):
    return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}


def output(*command):
    try:
        result = run(*command, check=False, capture_output=True, timeout=20)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def version(*command):
    match = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?", output(*command))
    return tuple(int(part or 0) for part in match.groups()) if match else (0, 0, 0)


def check_utilities(*names):
    packages = {"ss": "iproute2", "openssl": "openssl", "tar": "tar", "curl": "curl", "git": "git",
                "bash": "bash", "awk": "mawk", "sed": "sed", "grep": "grep", "xz": "xz-utils"}
    probes = {"awk": ("BEGIN { print 1 }",), "ss": ("-V",), "openssl": ("version",), "sed": ("-n", "1p", __file__)}
    missing = [name for name in names if not output(name, *probes.get(name, ("--version",)))]
    if missing:
        needed = " ".join(packages[name] for name in missing)
        raise SetupError("Missing host utilities: " + ", ".join(missing) +
                         f". Ask the administrator to run: sudo apt-get install -- {needed}")


def node():
    managed = TOOLS / "node" / "bin" / "node"
    for candidate in (managed, "node"):
        if version(candidate, "--version") >= (22, 19, 0) and output(candidate, "-p", "typeof require('node:util').parseEnv") == "function":
            return candidate
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "aarch64"):
        raise SetupError("Node.js 22.19+ with util.parseEnv is required. Install it for this account and rerun setup.")
    if not confirm(f"Install Node.js {NODE_VERSION} in this deployment's private tooling directory?"):
        raise SetupError("Node.js installation declined.")
    check_utilities("tar", "xz")
    TOOLS.mkdir(parents=True, exist_ok=True)
    arch = {"x86_64": "x64", "aarch64": "arm64"}[platform.machine()]
    archive = f"node-v{NODE_VERSION}-linux-{arch}.tar.xz"
    base = f"https://nodejs.org/dist/v{NODE_VERSION}/"
    with tempfile.TemporaryDirectory(dir=TOOLS) as temp:
        stage = Path(temp)
        try:
            checksum = {
                "x64": "2e5d13569282d016861fae7c8f935e741693c269101a5bebcf761a5376d1f99f",
                "arm64": "1c4a9933a5e45bc88f54f70b5f91232c127ec49f1a5989d23fb85824c7adf9b7",
            }[arch]
            target = stage / archive
            with urllib.request.urlopen(base + archive, timeout=45) as response, target.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            digest = hashlib.sha256()
            with target.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != checksum:
                raise SetupError("Node.js archive failed SHA-256 verification.")
            run("tar", "-xJf", target, "-C", stage)
            extracted = stage / archive.removesuffix(".tar.xz")
            if version(extracted / "bin" / "node", "--version") != tuple(map(int, NODE_VERSION.split("."))):
                raise SetupError("The local Node.js executable failed its version check.")
            if managed.parent.parent.exists():
                raise SetupError("A broken managed Node installation exists. Move .models/tools/node aside and retry.")
            extracted.rename(managed.parent.parent)
        except (OSError, StopIteration, subprocess.SubprocessError):
            raise SetupError("Could not install Node.js. Check HTTPS access to nodejs.org and the tooling directory quota.") from None
    return managed


def hf_python():
    venv = TOOLS / "hf"
    python = venv / "bin" / "python"
    script = venv / "bin" / "hf"
    probe = "import huggingface_hub as h; print(h.__version__)"
    if output(python, "-c", probe) == HF_VERSION and output(script, "download", "--help"):
        return python
    local_uv = TOOLS / "uv"
    uv = str(local_uv) if os.access(local_uv, os.X_OK) else shutil.which("uv")
    if not importlib.util.find_spec("venv") and not uv:
        versioned = f"python{sys.version_info.major}.{sys.version_info.minor}-venv"
        raise SetupError(f"Python venv support is missing. Ask the administrator to run: sudo apt-get install {versioned}, or make an account-local uv available.")
    system_hf = output("hf", "version")
    print("System Hugging Face CLI found; Sahaya uses an isolated pinned client." if system_hf else
          "A compatible deployment-managed Hugging Face client is missing.")
    if not confirm(f"Install huggingface_hub {HF_VERSION} in .models/tools/hf?"):
        raise SetupError("Hugging Face installation declined.")
    TOOLS.mkdir(parents=True, exist_ok=True)
    if not uv and not python.exists() and not output(sys.executable, "-m", "venv", "--help"):
        raise SetupError("Python venv is unavailable for this interpreter.")
    if uv:
        uv_env = {**os.environ, "UV_CACHE_DIR": str(TOOLS / "uv-cache")}
        run(uv, "venv", "--allow-existing", "--python", sys.executable, venv, env=uv_env)
        run(uv, "pip", "install", "--python", python, *HF_REQUIREMENTS, env=uv_env)
    else:
        if not output(python, "-m", "pip", "--version"):
            result = run(sys.executable, "-m", "venv", venv, check=False, capture_output=True)
            if result.returncode:
                versioned = f"python{sys.version_info.major}.{sys.version_info.minor}-venv"
                raise SetupError(f"Python could not create a venv with pip. Ask the administrator to run: sudo apt-get install {versioned}.")
        run(python, "-m", "pip", "install", "--disable-pip-version-check", *HF_REQUIREMENTS)
    if output(python, "-c", probe) != HF_VERSION or not output(script, "download", "--help"):
        raise SetupError("The installed Hugging Face client failed its version or CLI check.")
    return python


def check_engine(engine, runtime=""):
    if engine == "podman":
        if version("podman", "--version") < (4, 4, 0):
            raise SetupError("Rootless Podman 4.4+ is required. Ask the administrator to provision a supported Podman on this distribution.")
        command = ("podman", "--runtime", runtime) if runtime else ("podman",)
        info = output(*command, "info", "--format", "{{.Host.Security.Rootless}} {{.Host.CgroupsVersion}} {{.Host.OCIRuntime.Name}}")
        if info.split()[:2] != ["true", "v2"]:
            raise SetupError("Podman must report rootless cgroup v2. Check podman info, the selected runtime, and the user namespace setup.")
        return info.split()[2]
    if version("docker", "compose", "version", "--short") < (2, 24, 0):
        raise SetupError("Docker Compose 2.24+ is required. With the configured Docker apt repository, ask the administrator to run: sudo apt-get install docker-compose-plugin docker-buildx-plugin")
    if not output("docker", "buildx", "version") or not output("docker", "version", "--format", "{{.Server.Version}}"):
        raise SetupError("Docker Buildx or the Docker daemon is unavailable to this user. Check docker buildx version and docker version.")
    return ""


def prepare_container_network(engine):
    if engine != "podman":
        return
    managed = TOOLS / "nft" / "usr" / "sbin" / "nft"
    if output(managed, "--version"):
        os.environ["PATH"] = str(managed.parent) + os.pathsep + os.environ.get("PATH", "")
        return
    if output("nft", "--version"):
        return
    backend = output("podman", "info", "--format", "{{.Host.NetworkBackendInfo.Version}}")
    match = re.search(r"netavark\s+(\d+)\.", backend)
    if not match or int(match[1]) < 2:
        return
    if not shutil.which("apt-get") or not shutil.which("dpkg-deb"):
        raise SetupError("Netavark needs a working nft executable. Ask the host administrator to install nftables.")
    if not confirm("Netavark cannot find nft. Extract the distribution package into this checkout without sudo?"):
        raise SetupError("Private nftables installation declined.")
    destination = managed.parents[2]
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".package-", dir=destination) as tmp:
        result = subprocess.run(
            ["apt-get", "download", "nftables"], cwd=tmp, check=False, timeout=120,
        )
        packages = list(Path(tmp).glob("nftables_*.deb"))
        if result.returncode or len(packages) != 1:
            raise SetupError("Could not download nftables from the host's configured apt repository.")
        run("dpkg-deb", "-x", packages[0], destination)
    if not output(managed, "--version"):
        raise SetupError("The private nft executable cannot run. Ask the administrator to install nftables and its system dependencies.")
    os.environ["PATH"] = str(managed.parent) + os.pathsep + os.environ.get("PATH", "")


def host_resources():
    free = shutil.disk_usage(ROOT).free // 2**30
    memory = "unknown"
    with contextlib.suppress(OSError):
        with open("/proc/meminfo") as stream:
            available = next(line for line in stream if line.startswith("MemAvailable:"))
        memory = f"{int(available.split()[1]) // 2**20} GiB available"
    print(f"Host: {os.cpu_count() or 'unknown'} logical CPUs, RAM {memory}, {free} GiB free on the checkout filesystem.")
    if not os.access(ROOT, os.W_OK | os.X_OK):
        raise SetupError("The deployment checkout must be writable by this account.")


def host_tools(engine, runtime=""):
    print(f"Python {platform.python_version()} ({sys.executable})")
    probes = [
        ("git", "--version"), ("curl", "--version"), ("node", "--version"),
        ("nvidia-ctk", "--version"), (engine, "--version"),
    ]
    for command in probes:
        result = output(*command)
        print(result.splitlines()[0] if result else f"{command[0]}: unavailable")
    if engine == "podman":
        command = ("podman", "--runtime", runtime) if runtime else ("podman",)
        result = output(*command, "info", "--format",
                        "rootless={{.Host.Security.Rootless}} cgroups={{.Host.CgroupsVersion}} controllers={{.Host.CgroupControllers}} runtime={{.Host.OCIRuntime.Name}} storage={{.Store.GraphRoot}}")
        print(result or "Podman host details unavailable.")


def check_host_ports(ports):
    listening = output("ss", "-H", "-ltn").splitlines()
    occupied = set()
    for entry in listening:
        fields = entry.split()
        if len(fields) > 3 and ":" in fields[3]:
            occupied.add(fields[3].rsplit(":", 1)[-1])
    conflicts = sorted(set(map(str, ports)) & occupied)
    if conflicts:
        raise SetupError("Listening host ports already in use: " + ", ".join(conflicts) + ". Choose unused ports.")
