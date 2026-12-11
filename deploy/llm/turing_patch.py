"""Adapt the Triton tile clamp from vLLM #39018 to the pinned T4 image."""
from hashlib import sha256
from importlib.metadata import distribution
import sys

SOURCE = "vllm/v1/attention/ops/triton_unified_attention.py"
ORIGINAL_SHA256 = "992a2bc892e2e2b43fbd3c8163816ccf7e97ced56cb542bd827adb0ddb2df9fa"
ANCHOR = b"    _is_pow2_nq = (num_queries_per_kv & (num_queries_per_kv - 1)) == 0\n"
# v0.28.0 can override tile sizes after _get_tile_size. Clamp after those
# overrides so the same limit applies to prefill and MTP's 2D verify path.
BACKPORT = b"""\
    # Sahaya SM75 backport of vLLM #39018.
    if (
        head_size_padded >= 512
        and q.element_size() >= 2
        and current_platform.is_cuda()
        and torch.cuda.get_device_capability(q.device) == (7, 5)
    ):
        TILE_SIZE_PREFILL = min(TILE_SIZE_PREFILL, 16)
        TILE_SIZE_DECODE = min(TILE_SIZE_DECODE, 16)
\n"""


def patch_source(source):
    if sha256(source).hexdigest() != ORIGINAL_SHA256 or source.count(ANCHOR) != 1:
        raise ValueError("The vLLM attention source differs from v0.28.0. Review the Turing backport before building.")
    patched = source.replace(ANCHOR, BACKPORT + ANCHOR, 1)
    compile(patched, SOURCE, "exec")
    return patched


def installed_source():
    vllm = distribution("vllm")
    if vllm.version.split("+", 1)[0] != "0.28.0":
        raise ValueError(f"The Turing backport requires vLLM 0.28.0, found {vllm.version}.")
    return vllm.locate_file(SOURCE)


def verify_installed():
    patched = installed_source().read_bytes()
    if patched.count(BACKPORT) != 1 or sha256(patched.replace(BACKPORT, b"", 1)).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("The pinned SM75 attention backport is missing or has changed.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        verify_installed()
    elif len(sys.argv) == 1:
        path = installed_source()
        path.write_bytes(patch_source(path.read_bytes()))
        verify_installed()
    else:
        sys.exit("Usage: turing_patch.py [--check]")
