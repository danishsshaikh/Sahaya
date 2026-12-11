"""Provision and verify the pinned model artifacts."""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sys

from installer import ROOT, SetupError, run
from llm import stack
import diagnostics

GEMMA_MODEL = "gemma-4-12b-it"
GEMMA_FILE = "gemma-4-12B-it-qat-UD-Q4_K_XL.gguf"
GEMMA_IMAGE = "ghcr.io/ggml-org/llama.cpp:server-cuda-b13119@sha256:69767ed034dd325226b3981e1ee5a4a54b74cc7de838b1142afc72eda444c061"


@dataclass(frozen=True)
class Model:
    repo: str
    revision: str
    target: str
    required: tuple[str, ...]
    source: tuple[str, str] | None = None
    pattern: str | None = None

    @property
    def location(self):
        return ROOT / ".models" / self.target

    @property
    def marker(self):
        return ROOT / ".models" / f".verified-{self.target}-{self.revision}.json"

    @property
    def snapshot(self):
        if self.target == "hf":
            return self.location / f"models--{self.repo.replace('/', '--')}/snapshots/{self.revision}"
        return self.location


MODELS = {
    "gemma": Model("unsloth/gemma-4-12B-it-qat-GGUF", "980b060c40a8539ac159e0501a3e0f66a6365af3",
                   "gemma", (GEMMA_FILE,), pattern=GEMMA_FILE),
    "llm": Model(stack.MODEL, stack.REVISION, "hf", ("config.json", "model.safetensors.index.json")),
    "gemma-mtp-target": Model(stack.GEMMA_MODEL, stack.GEMMA_REVISION, "hf", (
        "config.json", "generation_config.json", "model.safetensors", "tokenizer.json",
        "tokenizer_config.json", "processor_config.json", "chat_template.jinja",
    )),
    "gemma-mtp-assistant": Model(stack.GEMMA_ASSISTANT, stack.GEMMA_ASSISTANT_REVISION, "hf", (
        "config.json", "generation_config.json", "model.safetensors",
    )),
    "llm-tyrone": Model(stack.STAGING_MODEL, stack.STAGING_REVISION, "hf",
                        ("config.json", "model.safetensors.index.json")),
    "ming": Model("inclusionAI/Ming-3.0-tts-0.5b", "ffd36ab5764c39c7e5565dfed66a3aeeced58ab9",
                  "ming3-tts", ("config.json", "campplus.onnx", "model.safetensors", "tokenizer_config.json"),
                  ("inclusionAI/Ming-3.0-tts.git", "c88c023ea6ccc08fd1e7a1d289cb6246c21deff1")),
    "qwen": Model("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "fd4b254389122332181a7c3db7f27e918eec64e3",
                   "qwen3-tts", ("config.json", "model.safetensors", "speech_tokenizer/model.safetensors"),
                   ("QwenLM/Qwen3-TTS.git", "022e286b98fbec7e1e916cb940cdf532cd9f488e")),
    "enhance": Model("ResembleAI/resemble-enhance", "4e3510ce4a8391159f665903544c5150bee7b2cb",
                     "resemble-enhance", tuple("enhancer_stage2/" + name for name in (
                         "hparams.yaml", "ds/G/latest", "ds/G/default/mp_rank_00_model_states.pt"
                     )), pattern="enhancer_stage2/**"),
}


def selected(site, config):
    return [name for name, enabled in (
        ("gemma", config.get("llm_backend") == "gemma" and site.get("GEMMA_DOWNLOAD") == "true"),
        ("llm-tyrone" if stack.is_staging(config) else "llm", config.get("managed_llm", True) and not stack.is_gemma(config)),
        ("gemma-mtp-target", config.get("managed_llm", True) and stack.is_gemma(config)),
        ("gemma-mtp-assistant", config.get("managed_llm", True) and stack.is_gemma(config)),
        ("ming", site.get("SAHAYA_LOCAL_MING", "true") == "true"),
        ("qwen", site.get("SAHAYA_LOCAL_QWEN", "true") == "true"),
        ("enhance", site.get("SAHAYA_WITH_ENHANCEMENT") == "true"),
    ) if enabled]


def source_ready(model):
    if not model.source:
        return True
    path = ROOT / ".models/sources" / model.target
    if not (path / ".git").is_dir():
        return False
    commit = run("git", "-C", path, "rev-parse", "HEAD", check=False, capture_output=True)
    if commit.returncode or commit.stdout.strip() != model.source[1]:
        return False
    status = run("git", "-C", path, "status", "--porcelain", check=False, capture_output=True)
    return status.returncode == 0 and not status.stdout


def verify_manifest(model, cache=None):
    marker = model.marker if cache is None else cache / model.marker.name
    snapshot = model.snapshot if cache is None else cache / model.snapshot.relative_to(ROOT / ".models")
    try:
        entries = json.loads(marker.read_text())
        if not set(model.required) <= entries.keys():
            return None
        for name, fingerprint in entries.items():
            relative = PurePosixPath(name)
            if relative.is_absolute() or ".." in relative.parts or not name:
                return None
            file = snapshot / name
            stats = file.stat()
            if not file.is_file() or [stats.st_size, stats.st_mtime_ns] != fingerprint:
                return None
        return entries
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, AttributeError) as error:
        diagnostics.failure(error)
        return None


def verified(model):
    return verify_manifest(model) is not None


def reuse(model, cache):
    if cache is None:
        return
    entries = verify_manifest(model, cache)
    source = cache / model.snapshot.relative_to(ROOT / ".models")
    if entries and not verified(model):
        for name in entries:
            destination = model.snapshot / name
            if destination.exists() or destination.is_symlink():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link((source / name).resolve(strict=True), destination)
            except OSError:
                # An inaccessible or cross-filesystem cache is not modified.
                break
        else:
            if all([(model.snapshot / name).stat().st_size,
                     (model.snapshot / name).stat().st_mtime_ns] == value
                   for name, value in entries.items()):
                model.marker.write_text(json.dumps(entries))
                print(f"Reused verified files for {model.repo}.", flush=True)
    if model.source:
        git_source = cache / "sources" / model.target
        destination = ROOT / ".models/sources" / model.target
        if not destination.exists() and (git_source / ".git").is_dir():
            exists = run("git", "-C", git_source, "cat-file", "-e", model.source[1] + "^{commit}",
                         check=False, capture_output=True)
            if not exists.returncode:
                destination.parent.mkdir(parents=True, exist_ok=True)
                run("git", "clone", "--local", git_source, destination)
                print(f"Reused the local source repository for {model.target}.", flush=True)


def pending(site, config):
    return [name for name in selected(site, config)
            if not verified(MODELS[name]) or not source_ready(MODELS[name])]


def check_disk(directory, required):
    free = shutil.disk_usage(directory).free
    if free < required:
        raise SetupError(f"Insufficient checkpoint disk space: need {required / 2**30:.1f} GiB, have {free / 2**30:.1f} GiB. Check the deployment quota.")


def checkpoint_fingerprint(path, metadata):
    if not path.is_file():
        return None
    stats = path.stat()
    if stats.st_size != metadata.size:
        return None
    if metadata.lfs and metadata.lfs.sha256:
        digest = hashlib.sha256()
        expected = metadata.lfs.sha256
    else:
        expected = getattr(metadata, "blob_id", None)
        if not expected:
            return [stats.st_size, stats.st_mtime_ns]
        digest = hashlib.sha1()
        digest.update(f"blob {stats.st_size}\0".encode())
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return [stats.st_size, stats.st_mtime_ns] if digest.hexdigest() == expected else None


def fetch_checkpoint(model, token):
    from huggingface_hub import HfApi, snapshot_download
    if verified(model):
        return
    model.location.mkdir(parents=True, exist_ok=True)
    info = HfApi(token=token).model_info(model.repo, revision=model.revision, files_metadata=True)
    if info.sha != model.revision:
        raise SetupError(f"The registry did not return the pinned revision for {model.repo}.")
    files = {item.rfilename: item for item in info.siblings
             if not model.pattern or fnmatch(item.rfilename, model.pattern)}
    if not set(model.required) <= files.keys():
        raise SetupError(f"The pinned manifest for {model.repo} is missing required files.")
    verified_files = {}
    missing = {}
    for name, metadata in files.items():
        if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts:
            raise SetupError("The pinned manifest contains an invalid file path.")
        fingerprint = checkpoint_fingerprint(model.snapshot / name, metadata)
        if fingerprint:
            verified_files[name] = fingerprint
        else:
            missing[name] = metadata
    if missing:
        options = dict(repo_id=model.repo, revision=model.revision, token=token,
                       allow_patterns=list(missing), max_workers=4)
        options["cache_dir" if model.target == "hf" else "local_dir"] = model.location
        plan = snapshot_download(**options, dry_run=True)
        size = sum(file.file_size for file in plan if file.will_download)
        check_disk(model.location, size)
        print(f"Downloading {len(missing)} files for {model.repo} ({size / 2**30:.2f} GiB planned).", flush=True)
        snapshot_download(**options)
        for name, metadata in missing.items():
            fingerprint = checkpoint_fingerprint(model.snapshot / name, metadata)
            if not fingerprint:
                raise SetupError(f"Checkpoint {model.repo} has a missing or invalid file: {name}. Verify its cache before retrying.")
            verified_files[name] = fingerprint
    scratch = model.marker.with_suffix(".tmp")
    scratch.write_text(json.dumps(verified_files))
    scratch.replace(model.marker)
    print(f"Verified {len(verified_files)} files for {model.repo}.", flush=True)


def fetch_source(model):
    if not model.source:
        return
    repository, revision = model.source
    path = ROOT / ".models/sources" / model.target
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        run("git", "clone", f"https://github.com/{repository}", path)
    if run("git", "-C", path, "status", "--porcelain", capture_output=True).stdout:
        raise SetupError(f"The {model.target} source checkout has local changes.")
    if not source_ready(model):
        run("git", "-C", path, "checkout", "--detach", revision)
    if not source_ready(model):
        raise SetupError(f"Cannot verify the pinned {model.target} source revision.")


def make_checkpoint_readable(directory):
    for path in [directory, *directory.rglob("*")]:
        metadata = path.stat()
        mode = metadata.st_mode & 0o777
        required = 0o555 if path.is_dir() else 0o444
        if mode & required == required:
            continue
        if path.is_symlink() or (path.is_file() and metadata.st_nlink > 1):
            raise SetupError(f"{path.name} is shared and must already be readable by the container user.")
        path.chmod(mode | required)


def provision(names):
    from huggingface_hub.errors import GatedRepoError, HfHubHTTPError, RevisionNotFoundError
    import httpx
    token = None
    cache = os.environ.get("SAHAYA_REUSE_CACHE")
    for name in names:
        model = MODELS[name]
        diagnostics.step(f"Verify or download {model.repo} at {model.revision}")
        try:
            reuse(model, Path(cache) if cache else None)
            try:
                fetch_checkpoint(model, token)
            except HfHubHTTPError as error:
                if not isinstance(error, GatedRepoError) and (
                    error.response is None or error.response.status_code not in (401, 403)
                ):
                    raise
                token = getpass(f"Approved Hugging Face read token for {model.repo}: ").strip()
                diagnostics.remember(token)
                if not token:
                    raise SetupError("Hugging Face authentication was declined.") from None
                fetch_checkpoint(model, token)
        except RevisionNotFoundError as error:
            raise SetupError(f"Pinned revision unavailable for {model.repo}. Check the approved repository and revision.") from error
        except HfHubHTTPError as error:
            code = error.response.status_code if error.response is not None else "unknown"
            raise SetupError(f"Hugging Face returned HTTP {code} for {model.repo}. Check repository access and any license approval, then retry.") from error
        except httpx.TransportError as error:
            raise SetupError(f"Network failure downloading {model.repo}. Check trusted registry connectivity and rerun to resume.") from error
        except OSError as error:
            raise SetupError(f"Could not access checkpoint data for {model.repo}: {error.strerror or error} ({error.filename or model.location}). Check free disk, quota and permissions; then rerun.") from error
        diagnostics.step(f"Verify the source checkout and model permissions for {model.target}")
        fetch_source(model)
        if name == "enhance":
            make_checkpoint_readable(model.location / "enhancer_stage2")


if __name__ == "__main__":
    try:
        provision(sys.argv[1:])
    except (SetupError, KeyboardInterrupt) as error:
        diagnostics.failure(error)
        sys.exit(diagnostics.redact(error) or "Download interrupted. Rerun to resume.")
    except Exception as error:
        diagnostics.failure(error, include_message=False)
        sys.exit(f"Model provisioning failed ({type(error).__name__}). Check registry access, disk space, and the pinned checkpoint, then retry.")
