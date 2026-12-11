"""Run inside the exact serving image with the replica's explicit GPU devices."""
import ctypes
from datetime import timedelta
import json
import os
from pathlib import Path
import runpy
import stat
import sys
from uuid import UUID

import torch
import torch.distributed as dist


def cuda_devices():
    driver = ctypes.CDLL("libcuda.so.1")
    driver_version = ctypes.c_int()
    if driver.cuInit(0) or driver.cuDriverGetVersion(ctypes.byref(driver_version)):
        raise RuntimeError("Cannot initialize the host CUDA driver")
    identities = []
    for rank in range(torch.cuda.device_count()):
        device = ctypes.c_int()
        uuid = (ctypes.c_ubyte * 16)()
        if driver.cuDeviceGet(ctypes.byref(device), rank) or driver.cuDeviceGetUuid_v2(uuid, device):
            raise RuntimeError(f"Cannot identify CUDA device {rank}")
        identities.append(str(UUID(bytes=bytes(uuid))))
    return driver_version.value, identities


def verify_parent_mig(expected):
    gpu, gi, ci = map(int, os.environ["SAHAYA_MIG_BINDING"].split(":"))
    caps = Path("/dev/nvidia-caps")

    def device_number(path):
        info = path.lstat()
        if not stat.S_ISCHR(info.st_mode):
            raise RuntimeError(f"Parent CDI exposed an unexpected device at {path}")
        return info.st_rdev

    if any(line.split()[4] == str(caps) for line in Path("/proc/self/mountinfo").read_text().splitlines()):
        raise RuntimeError("Parent CDI exposes the entire NVIDIA capability directory")
    cap_numbers = {device_number(caps / f"nvidia-cap{minor}") for minor in (gi, ci)}
    if len(cap_numbers) != 2 or {os.minor(number) for number in cap_numbers} != {gi, ci}:
        raise RuntimeError("Parent CDI exposed incorrect MIG capability devices")
    parent = device_number(Path(f"/dev/nvidia{gpu}"))
    gpu_numbers = {parent}
    for path in (Path("/dev/nvidiactl"), Path("/dev/nvidia-modeset")):
        if path.exists():
            gpu_numbers.add(device_number(path))
    majors = {os.major(number) for number in cap_numbers | {parent}}
    for directory, _, files in os.walk("/dev"):
        for name in files:
            path = Path(directory) / name
            info = path.lstat()
            if (stat.S_ISCHR(info.st_mode) and os.major(info.st_rdev) in majors
                    and info.st_rdev not in cap_numbers | gpu_numbers):
                raise RuntimeError(f"Parent CDI exposes an additional NVIDIA device at {path}")
    driver, visible = cuda_devices()
    if visible != expected:
        raise RuntimeError(f"Parent CDI CUDA enumerated {visible}, expected exactly {expected}")
    if torch.tensor([19, 23], device="cuda:0").sum().item() != 42:
        raise RuntimeError("Parent CDI CUDA computation failed")
    return driver, visible


def check_architecture(snapshot, pp, context, staging, assistant=None, gemma_t4=False):
    from vllm import ModelRegistry
    from vllm.config import ModelConfig
    from vllm.model_executor.models.interfaces import supports_pp

    config = json.loads((Path(snapshot) / "config.json").read_text())
    expected = ("Gemma4UnifiedForConditionalGeneration" if assistant else
                "Qwen3ForCausalLM" if staging else "Qwen3_5ForConditionalGeneration")
    if config.get("architectures") != [expected]:
        raise RuntimeError("Unexpected checkpoint architecture")
    quantization = "compressed-tensors" if assistant else None if staging else "fp8"
    if quantization and config.get("quantization_config", {}).get("quant_method") != quantization:
        raise RuntimeError(f"The checkpoint must contain {quantization} quantization metadata")
    metadata = ModelConfig(model=snapshot, model_impl="vllm", dtype="float16" if staging or gemma_t4 else "auto",
                           quantization=quantization, max_model_len=context, enforce_eager=bool(assistant))
    implementation, _ = ModelRegistry.resolve_model_cls(config["architectures"], metadata)
    if pp > 1 and not supports_pp(implementation):
        raise RuntimeError("The installed model implementation lacks pipeline-parallel support")
    if assistant:
        from vllm.config import ParallelConfig, SpeculativeConfig
        draft = json.loads((Path(assistant) / "config.json").read_text())
        if draft.get("model_type") != "gemma4_unified_assistant" or draft.get("quantization_config"):
            raise RuntimeError("Gemma MTP requires the pinned unquantized Unified assistant")
        spec = SpeculativeConfig(method="mtp", model=assistant, num_speculative_tokens=4,
                                 target_model_config=metadata, target_parallel_config=ParallelConfig())
        if spec.draft_model_config.hf_config.model_type != "gemma4_mtp" or spec.method == "draft_model":
            raise RuntimeError("Gemma MTP was not registered as the native assistant")


def main():
    rank = int(os.environ["LOCAL_RANK"])
    world = int(os.environ["WORLD_SIZE"])
    requested = sys.argv[1].split(",")
    snapshot, pp, context, utilization, profile, *assistants = sys.argv[2:]
    assistant = next(iter(assistants), None)
    staging = profile == "tyrone-t4"
    gemma_t4 = profile == "tyrone-gemma-t4"
    expected = [device.split("-", 1)[1].lower() for device in requested]
    cuda, visible = verify_parent_mig(expected) if os.environ.get("SAHAYA_MIG_BINDING") else cuda_devices()
    if len(visible) != world or set(visible) != set(expected):
        raise RuntimeError(f"CUDA enumerated {visible}, expected exactly {expected}")

    version = ctypes.c_int()
    if not (staging or assistant) or world > 1:
        nccl = ctypes.CDLL(os.getenv("VLLM_NCCL_SO_PATH", "libnccl.so.2"))
        if nccl.ncclGetVersion(ctypes.byref(version)):
            raise RuntimeError("Cannot query the loaded NCCL library")
    torch.cuda.set_device(rank)
    free, total = torch.cuda.mem_get_info(rank)
    gpu = torch.cuda.get_device_properties(rank)
    print("SAHAYA_GPU_REPORT " + json.dumps({
        "rank": rank,
        "free_mib": free // 2**20, "total_mib": total // 2**20,
        "torch": torch.__version__, "torch_cuda": torch.version.cuda,
        "driver_cuda": cuda, "nccl": version.value,
    }), flush=True)
    if any(device.startswith("MIG-") for device in requested) and world > 1:
        if cuda < 13000 or version.value < 23100 or os.getenv("NCCL_MNNVL_ENABLE") != "0":
            raise RuntimeError("Multi-rank MIG requires driver CUDA 13+, loaded NCCL 2.31+, and NCCL_MNNVL_ENABLE=0")
    if staging and (gpu.major, gpu.minor) < (7, 5):
        raise RuntimeError(f"Rank {rank} is below the Turing FP16 capability floor")
    if gemma_t4:
        if not assistant or world != 1 or (gpu.major, gpu.minor) != (7, 5):
            raise RuntimeError("Tyrone Gemma MTP requires one CUDA SM75 device and the pinned assistant")
        try:
            runpy.run_path("/opt/sahaya/turing_patch.py")["verify_installed"]()
        except (OSError, ValueError, KeyError) as error:
            raise RuntimeError("The pinned SM75 attention backport could not be verified") from error
    elif assistant and gpu.major < 8:
        raise RuntimeError("Gemma MTP requires Ampere or newer for the pinned BF16-activation checkpoint")
    if not staging and not assistant and gpu.major < 9:
        raise RuntimeError(f"Rank {rank} does not support Hopper FP8 kernels")
    if free < total * float(utilization):
        raise RuntimeError(f"Rank {rank} has insufficient free VRAM for the configured utilization")
    if assistant:
        disk_bytes = sum((Path(path) / "model.safetensors").stat().st_size for path in (snapshot, assistant))
        if disk_bytes >= total * float(utilization):
            raise RuntimeError("Gemma MTP target and assistant exceed the preflight VRAM budget before KV cache and runtime")

    if world > 1:
        dist.init_process_group("nccl", timeout=timedelta(seconds=40))
        try:
            value = torch.tensor([rank + 1], device=f"cuda:{rank}")
            dist.all_reduce(value)
            if value.item() != world * (world + 1) // 2:
                raise RuntimeError("NCCL all-reduce returned an incorrect result")
            sent = torch.tensor([rank], device=f"cuda:{rank}")
            received = torch.empty_like(sent)
            ops = [
                dist.P2POp(dist.isend, sent, (rank + 1) % world),
                dist.P2POp(dist.irecv, received, (rank - 1) % world),
            ]
            for request in dist.batch_isend_irecv(ops):
                request.wait()
            if received.item() != (rank - 1) % world:
                raise RuntimeError("NCCL point-to-point transfer returned an incorrect result")
        finally:
            dist.destroy_process_group()
    if rank == 0:
        check_architecture(snapshot, int(pp), None if context == "model" else -1 if context == "auto" else int(context),
                           staging, assistant, gemma_t4)
        print("GPU visibility, communication and vLLM model registration verified.", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--verify-ming-mig"]:
        verify_parent_mig([sys.argv[2].removeprefix("MIG-").lower()])
        free, total = torch.cuda.mem_get_info(0)
        print(f"Verified Ming CUDA access to {sys.argv[2]} ({free // 2**20}/{total // 2**20} MiB free).")
    else:
        main()
