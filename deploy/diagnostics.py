"""Private deployment diagnostics shared by the CLI and its helpers."""

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import threading
import traceback

SECRET = re.compile(r"token|secret|authorization|passwd|password|api[_-]?key|access[_-]?key|"
                    r"credential|private[_-]?key|cookie|session", re.I)
FIELD = re.compile(
    r"""(?i)(["']?[\w-]*(?:token|secret|authorization|passwd|password|api[_-]?key|access[_-]?key|"""
    r"""credential|private[_-]?key|cookie|session)[\w-]*["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}]+)"""
)
stage = ""
operation = ""
verbose = False
_secrets = set()
_output_lock = threading.Lock()


def live_install():
    return os.environ.get("SAHAYA_INSTALL_LIVE") == "1"


def remember(*values):
    _secrets.update(value for value in values if isinstance(value, str) and value.strip())


def redact(value, env=None):
    text = str(value)
    private = (value for key, value in (os.environ if env is None else env).items()
               if SECRET.search(key) and value.strip() and key != "SAHAYA_DIAGNOSTIC_LOG")
    known = _secrets.union(private)
    known.update(line for value in tuple(known) for line in value.splitlines() if line.strip())
    for secret in sorted(known, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
        if shlex.quote(secret) != secret:
            text = text.replace(repr(secret), "[redacted]")
    text = re.sub(r"(?i)\b(Bearer|Basic)\s+[^\s,;\x22\x27]+", r"\1 [redacted]", text)
    text = re.sub(r"(?im)^(\s*(?:authorization|proxy-authorization|cookie|set-cookie)\s*:)[^\n]*",
                  r"\1 [redacted]", text)
    text = re.sub(r"""(?i)(--(?:api[-_]key|password|token|secret)(?:\s+|=))(?:"[^"]*"|'[^']*'|\S+)""",
                  r"\1[redacted]", text)
    text = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[redacted]@", text)
    text = re.sub(r"(?i)(https?://[^\s\x22\x27?]+)\?[^\s\x22\x27]+", r"\1?[redacted]", text)
    text = FIELD.sub(r"\1[redacted]", text)
    text = re.sub(r"\bhf_[a-zA-Z0-9]{12,}\b", "[redacted]", text)
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]", "", text)


def event(message, *, env=None, echo=True):
    path = os.environ.get("SAHAYA_DIAGNOSTIC_LOG")
    if not path:
        return
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    lines = "".join(f"{timestamp} {line}\n" for line in redact(message, env).splitlines())
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK), "w", encoding="utf-8") as log:
        info = os.fstat(log.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("The deployment log must be private and owned by the deployment account.")
        log.write(lines)
    if verbose and echo:
        print(lines, file=sys.stderr, end="", flush=True)


def live_line(line, *, prefix="", env=None, record=True, file=None):
    label = f"[{prefix}] " if prefix else ""
    line = label + redact(line, env).rstrip("\r\n")
    with _output_lock:
        if record:
            event(line, env=env, echo=False)
        print(line, file=file, flush=True)


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def step(label, *, phase=False):
    global stage, operation
    if phase:
        stage = label
    operation = label
    event(f"Operation: {label}")


def failure(error, include_message=True):
    # Do not include local variables or dump exception response objects.
    if include_message:
        event("".join(traceback.format_exception(type(error), error, error.__traceback__)))
    else:
        event("Traceback (most recent call last):\n" + "".join(traceback.format_tb(error.__traceback__))
              + type(error).__name__ + " (response data omitted)")


def unhandled(_type, error, _traceback):
    try:
        failure(error)
    except OSError:
        print("The diagnostic log could not be written.", file=sys.stderr)
    print(redact(f"[FAILED] {type(error).__name__}: {error}"), file=sys.stderr)
    if path := os.environ.get("SAHAYA_DIAGNOSTIC_LOG"):
        print(f"Diagnostic log: {path}\nView details: deploy/sahaya logs", file=sys.stderr)


def command_text(command, env=None):
    arguments = []
    hide_next = False
    for item in command:
        value = os.fsdecode(item)
        arguments.append("[redacted]" if hide_next else redact(value, env))
        # -e KEY and --token-file PATH name a variable/file, not a credential.
        hide_next = (value.startswith("--") and "=" not in value and not value.endswith("-file")
                     and bool(SECRET.search(value)))
    return shlex.join(arguments)


def run_live(command, *, capture=False, timeout=None, text=False, prefix="", **options):
    env = options.get("env")
    record = os.environ.get("SAHAYA_LIVE_RELAY") != "1"
    output = ([], [])
    logging_errors = []
    timeout_error = None
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace", **options) as process:
        def relay(stream, captured, file):
            for line in stream:
                if capture:
                    captured.append(line)
                try:
                    live_line(line, prefix=prefix, env=env, record=record and not logging_errors, file=file)
                except OSError as error:
                    if not logging_errors:
                        logging_errors.append(error)

        readers = [threading.Thread(target=relay, args=(stream, captured, file), daemon=True)
                   for stream, captured, file in zip((process.stdout, process.stderr), output, (sys.stdout, sys.stderr))]
        for reader in readers:
            reader.start()
        try:
            result = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            stop_process(process)
            timeout_error = error
        except KeyboardInterrupt:
            stop_process(process)
            raise
        finally:
            for reader in readers:
                reader.join(timeout=2)
        if logging_errors:
            raise logging_errors[0]
    stdout = stderr = None
    if capture:
        stdout, stderr = ("".join(lines) for lines in output)
        if not text:
            stdout, stderr = stdout.encode(), stderr.encode()
    if timeout_error:
        timeout_error.output, timeout_error.stderr = stdout, stderr
        raise timeout_error
    return subprocess.CompletedProcess(command, result, stdout, stderr)


def run(command, *, check=True, private_output=False, live_output=False, prefix="", **options):
    if not os.environ.get("SAHAYA_DIAGNOSTIC_LOG"):
        return subprocess.run(command, check=check, **options)
    env = options.get("env")
    capture = options.pop("capture_output", False)
    stdout = options.pop("stdout", None)
    stderr = options.pop("stderr", None)
    description = command_text(command, env)
    event(f"Run: {description} (cwd {options.get('cwd') or os.getcwd()})", env=env)
    stream = (live_install() and not private_output and "input" not in options and stdout is None and stderr is None
              and (live_output or not capture))
    try:
        if stream:
            result = run_live(command, prefix=prefix, capture=capture, **options)
        else:
            result = subprocess.run(command, check=False,
                                    stdout=subprocess.PIPE if stdout in (None, subprocess.DEVNULL) else stdout,
                                    stderr=subprocess.PIPE if stderr is None else stderr, **options)
    except (OSError, subprocess.SubprocessError) as error:
        failure(error)
        raise
    event(f"Exit {result.returncode}: {description}", env=env)
    if private_output:
        event("Subprocess output omitted because it may contain private configuration.")
    elif not stream:
        for stream, value in (("stdout", result.stdout), ("stderr", result.stderr)):
            if value:
                event(f"{stream}:\n{value}", env=env)
        if not capture and stdout is None and result.stdout:
            print(redact(result.stdout, env), end="", flush=True)
        if not capture and stderr is None and result.stderr and not verbose:
            print(redact(result.stderr, env), file=sys.stderr, end="", flush=True)
    if check and result.returncode:
        # Preserve result data for callers that make control-flow decisions
        # from the exit status or a machine-readable diagnostic.
        raise subprocess.CalledProcessError(result.returncode, description, result.stdout, result.stderr)
    return result
