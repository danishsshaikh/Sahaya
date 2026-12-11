"""Checks and account-local tooling used by the deployment launcher."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import hashlib
import diagnostics

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / ".models" / "tools"
HF_VERSION = "1.13.0"
HF_REQUIREMENTS = (f"huggingface_hub=={HF_VERSION}", "click==8.3.1")
NODE_VERSION = "22.22.3"
VERBOSE = False


class SetupError(Exception):
    pass


def run(*command, check=True, **options):
    # Subprocesses do not own the installer's input. Some tools probe or read
    # inherited stdin even when their output is captured.
    if "input" not in options:
        options.setdefault("stdin", subprocess.DEVNULL)
    options.setdefault("cwd", ROOT)
    options.setdefault("text", True)
    return diagnostics.run(command, check=check, **options)


def logged(label, *command, env=None, secrets=(), model_progress=False):
    diagnostics.step(label)
    diagnostics.remember(*secrets)
    live = diagnostics.live_install()
    if live:
        env = {**(os.environ if env is None else env), "SAHAYA_LIVE_RELAY": "1",
               "PYTHONUNBUFFERED": "1", "BUILDKIT_PROGRESS": "plain", "COMPOSE_PROGRESS": "plain"}
    description = diagnostics.command_text(command, env)
    diagnostics.event(f"Run: {description} (cwd {ROOT})", env=env)
    started = time.monotonic()
    print(f"{label}.", flush=True)
    try:
        with subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace") as process:
            logging_errors = []

            def record():
                last_progress = 0.0
                for line in process.stdout:
                    if live:
                        try:
                            diagnostics.live_line(line, env=env, record=not logging_errors)
                        except OSError as error:
                            if not logging_errors:
                                logging_errors.append(error)
                        continue
                    line = diagnostics.redact(line, env)
                    if not logging_errors:
                        try:
                            diagnostics.event(line, env=env)
                        except OSError as error:
                            logging_errors.append(error)
                    transfer = re.search(r"\b\d+(?:\.\d+)?[KMGT]?B/\d+(?:\.\d+)?[KMGT]?B\b", line)
                    if not VERBOSE and (line.startswith("Build stage: ") or (
                        model_progress and line.startswith(("Downloading ", "Reused ", "Verified "))
                    )):
                        print(line.rstrip(), flush=True)
                    elif not VERBOSE and model_progress and transfer and time.monotonic() - last_progress >= 10:
                        print(f"  Model transfer: {transfer[0]}", flush=True)
                        last_progress = time.monotonic()

            reader = threading.Thread(target=record, daemon=True)
            reader.start()
            try:
                while True:
                    try:
                        result = process.wait(timeout=20)
                        break
                    except subprocess.TimeoutExpired:
                        print(f"  {label} ({round(time.monotonic() - started)}s elapsed)", flush=True)
            except KeyboardInterrupt:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise
            finally:
                reader.join(timeout=5)
            if logging_errors:
                raise logging_errors[0]
    except (OSError, subprocess.SubprocessError) as error:
        diagnostics.failure(error)
        raise
    diagnostics.event(f"Exit {result}: {description}", env=env)
    if result:
        raise SetupError(f"{label} failed (exit {result}). Review the diagnostic log for the failing command.")
    print(f"  Done in {round(time.monotonic() - started)}s.", flush=True)


@contextmanager
def follow_startup_logs(engine, services):
    """Follow only this deployment's containers, including ones created during startup."""
    since = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    stop = threading.Event()
    followers = {}
    listing_error = None

    def relay(process, prefix):
        record = True
        with process.stdout:
            for line in process.stdout:
                try:
                    diagnostics.live_line(line, prefix=prefix, record=record)
                except OSError as error:
                    if record:
                        record = False
                        diagnostics.live_line(f"Cannot save startup logs: {error}", prefix=prefix,
                                              record=False, file=sys.stderr)

    def discover(*, final=False):
        nonlocal listing_error
        try:
            result = subprocess.run([engine, "ps", "--all", "--no-trunc", "--format", "{{.ID}} {{.Names}} {{.Status}}"],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=3)
            if result.returncode:
                raise SetupError(result.stderr.strip() or f"{engine} ps exited with status {result.returncode}")
            rows = result.stdout.splitlines()
        except (OSError, subprocess.SubprocessError, SetupError) as error:
            if str(error) != listing_error:
                listing_error = str(error)
                diagnostics.live_line(f"Cannot discover startup logs: {error}", prefix="Installer", file=sys.stderr)
            return
        listing_error = None
        for row in rows:
            fields = row.split(maxsplit=2)
            if len(fields) != 3:
                continue
            identifier, name, status = fields
            if name not in services or identifier in followers or status.startswith(("Created", "Configured")):
                continue
            command = [engine, "logs", "--since", since, *([] if final else ["--follow"]), identifier]
            try:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, text=True, errors="replace")
            except OSError as error:
                diagnostics.live_line(f"Cannot follow startup logs: {error}", prefix=services[name], file=sys.stderr)
                continue
            reader = threading.Thread(target=relay, args=(process, services[name]), daemon=True)
            followers[identifier] = (process, reader, final)
            reader.start()

    def monitor():
        while not stop.is_set():
            discover()
            stop.wait(1)
        discover(final=True)

    diagnostics.live_line("Following service logs through startup and verification", prefix="Installer")
    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stop.set()
        watcher.join()
        # Give a final one-shot log read time to finish if readiness completed
        # before the next discovery poll. Stop only the local log clients.
        for process, reader, final in followers.values():
            if final:
                reader.join(timeout=1)
            diagnostics.stop_process(process)
            reader.join(timeout=2)


def confirm(question):
    while True:
        answer = input(f"{question} [y/N] ").strip().casefold()
        if answer in {"y", "yes"}:
            return True
        if answer in {"", "n", "no"}:
            return False
        print("Please enter yes or no.")


def output(*command, private_output=False):
    try:
        result = run(*command, check=False, capture_output=True, timeout=20, private_output=private_output)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError) as error:
        diagnostics.failure(error)
        return ""


def version(*command):
    match = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?", output(*command))
    return tuple(int(part or 0) for part in match.groups()) if match else (0, 0, 0)


def check_utilities(*names):
    diagnostics.step("Check host utilities")
    packages = {"ss": "iproute2", "openssl": "openssl", "tar": "tar", "curl": "curl", "git": "git",
                "bash": "bash", "awk": "mawk", "sed": "sed", "grep": "grep", "xz": "xz-utils"}
    probes = {"awk": ("BEGIN { print 1 }",), "ss": ("-V",), "openssl": ("version",), "sed": ("-n", "1p", __file__)}
    missing = [name for name in names if not output(name, *probes.get(name, ("--version",)))]
    if missing:
        needed = " ".join(packages[name] for name in missing)
        raise SetupError("Missing host utilities: " + ", ".join(missing) +
                         f". Ask the administrator to run: sudo apt-get install -- {needed}")


def node():
    diagnostics.step("Check Node.js and the environment-file parser")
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
        except (OSError, StopIteration, subprocess.SubprocessError) as error:
            raise SetupError("Could not install Node.js. Check HTTPS access to nodejs.org and the tooling directory quota.") from error
    return managed


def hf_python():
    diagnostics.step("Check the private model download client")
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
    print("Sahaya needs its own verified model download tool.")
    if VERBOSE and system_hf:
        print("The system Hugging Face client will remain available.")
    if not confirm("Install the model download tool privately?"):
        raise SetupError("Hugging Face installation declined.")
    TOOLS.mkdir(parents=True, exist_ok=True)
    if not uv and not python.exists() and not output(sys.executable, "-m", "venv", "--help"):
        raise SetupError("Python venv is unavailable for this interpreter.")
    if uv:
        uv_env = {**os.environ, "UV_CACHE_DIR": str(TOOLS / "uv-cache")}
        logged("Creating a private model download environment", uv, "venv", "--allow-existing",
               "--python", sys.executable, venv, env=uv_env)
        logged("Installing the model download tool", uv, "pip", "install", "--python", python,
               *HF_REQUIREMENTS, env=uv_env)
    else:
        if not output(python, "-m", "pip", "--version"):
            result = run(sys.executable, "-m", "venv", venv, check=False, capture_output=True)
            if result.returncode:
                versioned = f"python{sys.version_info.major}.{sys.version_info.minor}-venv"
                raise SetupError(f"Python could not create a venv with pip. Ask the administrator to run: sudo apt-get install {versioned}.")
        logged("Installing the model download tool", python, "-m", "pip", "install",
               "--disable-pip-version-check", *HF_REQUIREMENTS)
    if output(python, "-c", probe) != HF_VERSION or not output(script, "download", "--help"):
        raise SetupError("The installed Hugging Face client failed its version or CLI check.")
    return python


def check_engine(engine, runtime="", probe=False):
    diagnostics.step(f"Check container engine {engine} and its runtime")
    if engine == "podman":
        if version("podman", "--version") < (4, 4, 0):
            raise SetupError("Rootless Podman 4.4+ is required. Ask the administrator to provision a supported Podman on this distribution.")
        probe_image = (output("podman", "image", "inspect", "--format", "{{.Id}}", "docker.io/library/node:22-alpine")
                       if probe else "")
        # A runtime can appear in podman info while rejecting the OCI bundle
        # version. Test an already cached image without a network or devices.
        candidates = (runtime,) if runtime else (("", "runc", "crun") if probe_image else ("runc", "", "crun"))
        for selected in candidates:
            command = ("podman", "--runtime", selected) if selected else ("podman",)
            fields = output(*command, "info", "--format", "{{.Host.Security.Rootless}} {{.Host.CgroupsVersion}} {{.Host.OCIRuntime.Name}}").split()
            if len(fields) == 3 and fields[:2] == ["true", "v2"]:
                if probe_image and not output(*command, "run", "--rm", "--pull=never", "--network", "none",
                                              "--entrypoint", "/bin/echo", probe_image, "ready"):
                    continue
                return fields[2]
        raise SetupError("Podman could not use rootless cgroup v2 with an available OCI runtime. Ask the administrator to check user namespaces and cgroup delegation.")
    if version("docker", "compose", "version", "--short") < (2, 24, 0):
        raise SetupError("Docker Compose 2.24+ is required. With the configured Docker apt repository, ask the administrator to run: sudo apt-get install docker-compose-plugin docker-buildx-plugin")
    if not output("docker", "buildx", "version") or not output("docker", "version", "--format", "{{.Server.Version}}"):
        raise SetupError("Docker Buildx or the Docker daemon is unavailable to this user. Check docker buildx version and docker version.")
    return ""


def prepare_container_network(engine, runtime=""):
    if engine != "podman":
        return
    diagnostics.step("Check Podman networking dependencies")
    managed = TOOLS / "nft" / "usr" / "sbin" / "nft"
    if output(managed, "--version"):
        os.environ["PATH"] = str(managed.parent) + os.pathsep + os.environ.get("PATH", "")
        return
    if output("nft", "--version"):
        return
    command = ("podman", "--runtime", runtime) if runtime else ("podman",)
    backend = output(*command, "info", "--format", "{{.Host.NetworkBackendInfo.Version}}")
    match = re.search(r"netavark\s+(\d+)\.", backend)
    if not match or int(match[1]) < 2:
        return
    if not shutil.which("apt-get") or not shutil.which("dpkg-deb"):
        raise SetupError("Netavark needs a working nft executable. Ask the host administrator to install nftables.")
    print("Sahaya needs a small networking utility (nftables). It can be installed privately without administrator access.")
    if not confirm("Install the networking utility now?"):
        raise SetupError("Networking utility installation declined. Rerun when ready to install it.")
    destination = managed.parents[2]
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".package-", dir=destination) as tmp:
        result = run("apt-get", "download", "nftables", cwd=tmp, check=False, timeout=120)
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
    try:
        with open("/proc/meminfo") as stream:
            available = next((line for line in stream if line.startswith("MemAvailable:")), None)
        if available:
            memory = f"{int(available.split()[1]) // 2**20} GiB available"
    except OSError as error:
        diagnostics.failure(error)
    diagnostics.event(f"Host: CPUs={os.cpu_count()}, RAM={memory}, checkout={ROOT}, free={free} GiB, Python={platform.python_version()}")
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


def busy_ports(ports):
    listening = output("ss", "-H", "-ltn").splitlines()
    occupied = set()
    for entry in listening:
        fields = entry.split()
        if len(fields) > 3 and ":" in fields[3]:
            occupied.add(fields[3].rsplit(":", 1)[-1])
    return sorted(set(map(str, ports)) & occupied)


def check_host_ports(ports):
    conflicts = busy_ports(ports)
    if conflicts:
        raise SetupError("Listening host ports already in use: " + ", ".join(conflicts) + ". Choose unused ports.")
