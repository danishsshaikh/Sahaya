"""Read NVIDIA inventory without creating CUDA contexts or editing CDI specs."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import re
import subprocess

PREFIX = "nvidia.com/gpu="
UUID = re.compile(r"(?:MIG|GPU)-[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
class InventoryError(ValueError):
    pass


GPU_LINE = re.compile(r"^GPU (\d+): (.+?) \(UUID: ([^)]+)\)")
MIG_LINE = re.compile(r"^\s+MIG (.+?) Device (\d+): \(UUID: ([^)]+)\)")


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
    return devices


class Memory(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("total", "free", "used")]


def annotate_nvml(devices):
    try:
        nvml = ctypes.CDLL("libnvidia-ml.so.1")
    except OSError:
        return
    if nvml.nvmlInit_v2():
        return
    try:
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


def require_selected(devices, uuid, alias):
    device = devices.get(uuid.lower())
    if not device or alias not in device.aliases:
        raise InventoryError(f"Allocated device {uuid} no longer matches CDI name {alias}. Check CDI and rerun setup.")
    if device.access == "denied by NVML":
        raise InventoryError(f"The deployment user lacks access to {uuid}. Ask the host administrator to verify the allocation.")
    return device


def validate_allocations(devices, allocated, aliases):
    identities = {uuid.lower() for uuid in allocated}
    for uuid in allocated:
        device = require_selected(devices, uuid, aliases.get(uuid, PREFIX + uuid))
        if device.parent and device.parent.lower() in identities:
            raise InventoryError("A MIG assignment overlaps an allocated whole parent GPU")
