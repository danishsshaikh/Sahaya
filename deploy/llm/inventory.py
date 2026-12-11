"""Read NVIDIA inventory without creating CUDA contexts or editing CDI specs."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

PREFIX = "nvidia.com/gpu="
UUID = re.compile(r"(?:MIG|GPU)-[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
class InventoryError(ValueError):
    pass


GPU_LINE = re.compile(r"^GPU (\d+): (.+?) \(UUID: ([^)]+)\)")
MIG_LINE = re.compile(r"^\s+MIG\s+(.+?)\s+Device\s+(\d+):\s+\(UUID:\s+([^)]+)\)")
MIG_MINORS = Path("/proc/driver/nvidia-caps/mig-minors")
MIG_CAPABILITIES = Path("/proc/driver/nvidia/capabilities")
CAPS = Path("/dev/nvidia-caps")


@dataclass
class Device:
    uuid: str
    description: str
    index: str
    parent: str | None = None
    aliases: list[str] = field(default_factory=list)
    total: int | None = None
    free: int | None = None
    capability: str | None = None
    access: str = "unverified"
    parent_alias: str | None = None
    mig_binding: tuple[int, int, int] | None = None


def parse(smi, cdi):
    devices = {}
    parent = None
    for line in smi.splitlines():
        gpu = GPU_LINE.match(line)
        mig = MIG_LINE.match(line)
        if gpu:
            index, name, uuid = gpu.groups()
            parent = Device(uuid, name, index) if UUID.fullmatch(uuid) else None
            if parent:
                devices[uuid.lower()] = parent
        elif mig and parent:
            name, index, uuid = mig.groups()
            if UUID.fullmatch(uuid):
                devices[uuid.lower()] = Device(uuid, "MIG " + name, parent.index + ":" + index, parent.uuid)
    names = set(cdi.split())
    for device in devices.values():
        typed = ("mig" if device.parent else "gpu") + device.index
        device.aliases = [PREFIX + item for item in (device.uuid, device.index, typed) if PREFIX + item in names]
        if device.parent and not device.aliases:
            parent = devices[device.parent.lower()]
            if parent.aliases:
                device.parent_alias = parent.aliases[0]
    return devices


class Memory(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("total", "free", "used")]


def mig_minors():
    try:
        lines = MIG_MINORS.read_text().splitlines()
    except OSError:
        return {}
    return {fields[0]: int(fields[1]) for fields in map(str.split, lines)
            if len(fields) == 2 and fields[0].startswith("gpu") and fields[1].isdecimal()}


def mig_binding(nvml, handle, parent_uuid, minors):
    parent = ctypes.c_void_p()
    gpu, gi, ci = (ctypes.c_uint() for _ in range(3))
    if (nvml.nvmlDeviceGetHandleByUUID(parent_uuid.encode(), ctypes.byref(parent))
            or nvml.nvmlDeviceGetMinorNumber(parent, ctypes.byref(gpu))
            or nvml.nvmlDeviceGetGpuInstanceId(handle, ctypes.byref(gi))
            or nvml.nvmlDeviceGetComputeInstanceId(handle, ctypes.byref(ci))):
        return None
    prefix = f"gpu{gpu.value}/gi{gi.value}"
    selected = (minors.get(f"{prefix}/access"), minors.get(f"{prefix}/ci{ci.value}/access"))
    if None in selected or selected[0] == selected[1]:
        return None
    # mig-minors lists possible minors. The live GI directory lists active CIs.
    # Multiple CIs in one GI share memory, even with separate capability nodes.
    try:
        members = os.listdir(MIG_CAPABILITIES / f"gpu{gpu.value}/mig/gi{gi.value}")
    except OSError:
        return None
    if {name for name in members if re.fullmatch(r"ci\d+", name)} != {f"ci{ci.value}"}:
        return None
    for minor in selected:
        node = CAPS / f"nvidia-cap{minor}"
        try:
            info = node.lstat()
        except OSError:
            return None
        if not stat.S_ISCHR(info.st_mode) or os.minor(info.st_rdev) != minor or not os.access(node, os.R_OK):
            return None
    return (gpu.value, *selected)


def annotate_nvml(devices):
    try:
        nvml = ctypes.CDLL("libnvidia-ml.so.1")
    except OSError:
        return
    if nvml.nvmlInit_v2():
        return
    try:
        minors = mig_minors() if any(item.parent_alias for item in devices.values()) else {}
        for item in devices.values():
            handle = ctypes.c_void_p()
            result = nvml.nvmlDeviceGetHandleByUUID(item.uuid.encode(), ctypes.byref(handle))
            if result == 4:  # NVML_ERROR_NO_PERMISSION
                item.access = "denied by NVML"
            if result != 0:
                continue
            memory = Memory()
            result = nvml.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(memory))
            if result == 0:
                item.total, item.free = memory.total >> 20, memory.free >> 20
                item.access = "NVML readable; container access unverified"
                if item.parent_alias and minors:
                    item.mig_binding = mig_binding(nvml, handle, item.parent, minors)
            elif result == 4:
                item.access = "denied by NVML"
            major, minor = ctypes.c_int(), ctypes.c_int()
            if not nvml.nvmlDeviceGetCudaComputeCapability(handle, ctypes.byref(major), ctypes.byref(minor)):
                item.capability = f"{major.value}.{minor.value}"
    finally:
        nvml.nvmlShutdown()


def discover(run=subprocess.run):
    try:
        smi = run(["nvidia-smi", "-L"], check=True, text=True, capture_output=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise InventoryError("nvidia-smi -L could not read the NVIDIA inventory. Check the driver and device access as the deployment user.") from error
    try:
        cdi = run(["nvidia-ctk", "cdi", "list"], check=True, text=True, capture_output=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        cdi = ""
    devices = parse(smi, cdi)
    annotate_nvml(devices)
    # nvidia-smi provides useful physical-GPU telemetry when NVML cannot be loaded
    # or that binding cannot return a particular field. Never assign parent memory to a slice.
    try:
        stats = run(["nvidia-smi", "--query-gpu=uuid,memory.total,memory.free,compute_cap",
                     "--format=csv,noheader,nounits"], check=True, text=True, capture_output=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        stats = ""
    for line in stats.splitlines():
        fields = [value.strip() for value in line.split(",")]
        if len(fields) != 4 or fields[0].lower() not in devices:
            continue
        item = devices[fields[0].lower()]
        if item.total is None and all(value.isdecimal() for value in fields[1:3]):
            item.total, item.free = map(int, fields[1:3])
        if not item.capability and re.fullmatch(r"\d+\.\d+", fields[3]):
            item.capability = fields[3]
    for item in devices.values():
        if item.parent and not item.capability:
            item.capability = devices[item.parent.lower()].capability
    return devices


def parent_mig_allowed(device):
    nvidia = os.environ.get("NVIDIA_VISIBLE_DEVICES", "all").strip().lower()
    cuda = os.environ.get("CUDA_VISIBLE_DEVICES")
    explicitly_visible = {value.strip() for value in nvidia.split(",")}
    return ((nvidia == "all" or device.uuid.lower() in explicitly_visible or device.index in explicitly_visible)
            and (cuda is None or device.uuid.lower() in {value.strip().lower() for value in cuda.split(",")}))


def launch_aliases(device, parent_mig=False):
    if (not device.aliases and parent_mig and device.parent_alias and device.mig_binding
            and parent_mig_allowed(device)):
        return [device.parent_alias]
    return device.aliases


def require_selected(devices, uuid, alias, parent_mig=False):
    device = devices.get(uuid.lower())
    if device and device.access == "denied by NVML":
        raise InventoryError(f"The deployment user lacks access to {uuid}. Ask the host administrator to verify the allocation.")
    if device and parent_mig and alias == device.parent_alias and not launch_aliases(device, True):
        raise InventoryError(f"Parent CDI {alias} cannot use {uuid}. Check the authorized MIG UUID, per-slice NVML telemetry and readable capability nodes for a GPU instance with a single compute instance.")
    if not device or alias not in launch_aliases(device, parent_mig):
        raise InventoryError(f"Allocated device {uuid} no longer matches CDI name {alias}. Check CDI and rerun setup.")
    return device


def validate_allocations(devices, allocated, aliases, parent_mig=()):
    identities = {uuid.lower() for uuid in allocated}
    mig_groups = {}
    for uuid in allocated:
        alias = aliases.get(uuid, PREFIX + uuid)
        device = require_selected(devices, uuid, alias, uuid in parent_mig)
        if device.parent and device.parent.lower() in identities:
            raise InventoryError("A MIG assignment overlaps an allocated whole parent GPU")
        if alias == device.parent_alias:
            gi = device.mig_binding[1]
            if gi in mig_groups:
                raise InventoryError(f"MIG devices {mig_groups[gi]} and {uuid} share GPU instance memory")
            mig_groups[gi] = uuid


def parent_mig_args(device, alias, mask=True):
    if alias != device.parent_alias:
        return []
    gpu, gi, ci = device.mig_binding
    cuda = f"--env=CUDA_VISIBLE_DEVICES={device.uuid}" if mask else "--unsetenv=CUDA_VISIBLE_DEVICES"
    return [f"--device={CAPS}/nvidia-cap{minor}" for minor in (gi, ci)] + [
        "--cap-drop=MKNOD", cuda, f"--env=SAHAYA_MIG_BINDING={gpu}:{gi}:{ci}",
    ]


if __name__ == "__main__":
    uuid, alias = sys.argv[1:]
    try:
        args = parent_mig_args(require_selected(discover(), uuid, alias, parent_mig=True), alias)
        if not args:
            raise InventoryError(f"{uuid} is no longer mapped through the configured parent CDI entry")
        print(*args, sep="\n")
    except InventoryError as error:
        sys.exit(str(error))
