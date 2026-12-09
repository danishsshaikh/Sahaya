import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("sahaya_cli", str(ROOT / "deploy/sahaya"))
spec = importlib.util.spec_from_loader(loader.name, loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)


def device(number, kind="MIG"):
    return f"{kind}-00000000-0000-0000-0000-{number:012d}"


class InteractiveSetup(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        for name in (
            "deploy/sahaya", "deploy/llm/stack.py", "deploy/llm/replicas.example.json",
            "deploy/production.features.env", "scripts/prepare-deployment-env.mjs",
        ):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)
        self.replicas = self.root / "deploy/llm/replicas.json"
        self.token = self.root / "deploy/llm/gateway-token"
        self.site = self.root / ".env.site"
        self.environment = self.root / ".env"
        self.devices = [device(n) for n in range(1, 9)] + [device(9, "GPU")]
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fake_output("nvidia-ctk", "\n".join([
            "nvidia.com/gpu=0", "nvidia.com/gpu=all",
            *(f"nvidia.com/gpu={uuid}" for uuid in self.devices),
        ]))
        self.fake_output("nvidia-smi", "\n".join([
            f"GPU 0: NVIDIA H200 (UUID: {self.devices[-1]})",
            *(f"  MIG 1g.18gb Device {i}: (UUID: {uuid})" for i, uuid in enumerate(self.devices[:-1])),
        ]))

    def fake_output(self, name, output):
        target = self.bin / name
        target.write_text("#!/bin/sh\ncat <<'FIXTURE'\n" + output + "\nFIXTURE\n")
        target.chmod(0o700)

    def setup(self, answers="", *flags, succeeds=True):
        result = subprocess.run(
            [sys.executable, self.root / "deploy/sahaya", "setup", *flags], input=answers,
            capture_output=True, text=True, cwd=self.bin,
            env={**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"]}, timeout=20,
        )
        self.assertEqual(result.returncode == 0, succeeds, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def read_settings(self, path):
        return dict(
            line.split("=", 1) for line in path.read_text().splitlines() if line and not line.startswith("#")
        )

    def snapshot(self):
        return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in
                (self.replicas, self.token, self.site, self.environment)}

    def test_setup_validates_and_preserves_single_source_allocations(self):
        output = self.setup("1\n1\n2\n3\n4\n9\n5\n6\n7\n@bad\nExample.EDU\n")
        self.assertIn("already assigned", output)
        self.assertIn("overlaps an allocated whole parent GPU", output)
        self.assertIn("without an address", output)
        self.assertIn("MIG 1g.18gb", output)
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["replicas"][0]["devices"], self.devices[:4])
        self.assertEqual(config["reserved_devices"], self.devices[4:7])
        site = self.read_settings(self.site)
        self.assertEqual(site["OPENMAIC_ALLOWED_EMAIL_DOMAIN"], "example.edu")
        for (_, podman_key, docker_key), uuid in zip(cli.TTS_DEVICES, self.devices[4:7]):
            self.assertEqual(site[podman_key], "nvidia.com/gpu=" + uuid)
            self.assertEqual(site[docker_key], uuid)
        token = self.token.read_text().strip()
        self.assertRegex(token, r"^[a-f0-9]{64}$")
        self.assertRegex(site["OPENMAIC_SESSION_SIGNING_SECRET"], r"^[a-f0-9]{64}$")
        self.assertNotEqual(token, site["OPENMAIC_SESSION_SIGNING_SECRET"])
        self.assertNotIn(token, output)
        self.assertNotIn(site["OPENMAIC_SESSION_SIGNING_SECRET"], output)
        env = self.read_settings(self.environment)
        self.assertEqual(env["OPENAI_API_KEY"], token)
        self.assertEqual(env["NEXT_PUBLIC_ENABLE_VIDEO_EXPORT"], "true")
        self.assertEqual(env["NEXT_PUBLIC_FEATURE_CLASSROOM_CHAT"], "false")
        for path in (self.site, self.environment, self.token):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        before = self.snapshot()
        self.setup()
        self.assertEqual(before, self.snapshot())
        self.environment.unlink()
        self.setup()
        self.assertEqual(self.environment.read_bytes(), before[self.environment][0])

    def test_reconfigure_and_explicit_rotation_preserve_other_fields(self):
        self.setup("1\n2\n3\n4\n5\n6\n7\nexample.edu\n")
        original = self.read_settings(self.site)
        with self.site.open("a") as site:
            site.write('SARVAM_API_KEY="private optional credential"\nSAHAYA_DATA_DIR=/example/data\n')
        subprocess.run(["node", "scripts/prepare-deployment-env.mjs"], cwd=self.root, check=True, capture_output=True)
        self.setup("\n\n\n\n8\n\n\nother.edu\n", "--reconfigure")
        current = self.read_settings(self.site)
        self.assertEqual(current["OPENMAIC_ALLOWED_EMAIL_DOMAIN"], "other.edu")
        self.assertEqual(current["MING3_GPU_DEVICE"], self.devices[7])
        for key in ("OPENAI_API_KEY", "OPENMAIC_SESSION_SIGNING_SECRET"):
            self.assertEqual(current[key], original[key])
        self.assertEqual(current["SARVAM_API_KEY"], '"private optional credential"')
        self.assertEqual(current["SAHAYA_DATA_DIR"], "/example/data")
        self.assertEqual(json.loads(self.replicas.read_text())["reserved_devices"], [self.devices[7], *self.devices[5:7]])
        output = self.setup("", "--rotate-credentials")
        updated = self.read_settings(self.site)
        self.assertNotEqual(updated["OPENAI_API_KEY"], current["OPENAI_API_KEY"])
        self.assertNotEqual(updated["OPENMAIC_SESSION_SIGNING_SECRET"], current["OPENMAIC_SESSION_SIGNING_SECRET"])
        self.assertEqual(updated["OPENAI_API_KEY"], self.token.read_text().strip())
        self.assertEqual(updated["MING3_GPU_DEVICE"], current["MING3_GPU_DEVICE"])
        self.assertEqual(updated["SARVAM_API_KEY"], current["SARVAM_API_KEY"])
        self.assertNotIn(updated["OPENAI_API_KEY"], output)

    def test_cancellation_and_missing_cdi_do_not_write_configuration(self):
        self.assertIn("cancelled", self.setup("1\nq\n", succeeds=False))
        self.fake_output("nvidia-ctk", "nvidia.com/gpu=all\nnvidia.com/gpu=" + self.devices[0])
        self.assertIn("Found 1 GPU/MIG", self.setup(succeeds=False))
        self.assertFalse(any(path.exists() for path in (self.site, self.environment, self.replicas, self.token)))

    def test_operator_managed_env_is_preserved(self):
        self.environment.write_text("OPENAI_API_KEY=existing\n")
        self.environment.chmod(0o600)
        self.assertIn("Restore .env.site", self.setup(succeeds=False))
        self.assertEqual(self.environment.read_text(), "OPENAI_API_KEY=existing\n")
        self.assertFalse(self.token.exists())


class DeploymentCommands(unittest.TestCase):
    def test_failed_publish_restores_existing_files(self):
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            first, second = directory / "token", directory / "site"
            first.write_bytes(b"original token")
            second.write_bytes(b"original settings")
            replace = os.replace

            def fail_second(staged, target):
                if staged.name == "new-site":
                    raise PermissionError("fixture write failure")
                replace(staged, target)

            with patch.object(cli.os, "replace", side_effect=fail_second):
                with self.assertRaises(PermissionError):
                    cli.publish_config(directory, {first: b"replacement token", second: b"replacement settings"})
            self.assertEqual(first.read_bytes(), b"original token")
            self.assertEqual(second.read_bytes(), b"original settings")

    def test_start_routes_to_existing_launchers(self):
        for engine in ("podman", "docker"):
            with patch.object(cli, "run") as run:
                cli.operate("start", engine)
            llm, app = [call.args for call in run.call_args_list]
            self.assertEqual(llm[2:], ("--engine", engine, "start", "--replace-stopped"))
            if engine == "podman":
                self.assertEqual(app[1:], ("--mode", "tts", "start"))
            else:
                self.assertEqual(app[:2], ("docker", "compose"))
                self.assertEqual(app[-3:], ("up", "--wait", "--no-build"))

    def test_status_and_stop_check_both_stacks(self):
        for engine, app_status in (("podman", "status"), ("docker", "ps")):
            for action in ("status", "stop"):
                with patch.object(cli, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                    self.assertEqual(cli.operate(action, engine), 0)
                self.assertEqual(run.call_args_list[0].args[-1], app_status if action == "status" else "stop")
                self.assertEqual(run.call_args_list[1].args[-1], action)

    def test_download_uses_pinned_revisions_and_can_be_rerun(self):
        def fake_run(*args, **_kwargs):
            if args[:2] == ("git", "clone"):
                args[-1].mkdir()
            return subprocess.CompletedProcess(args, 0, stdout="")

        with tempfile.TemporaryDirectory() as scratch, patch.object(cli, "ROOT", Path(scratch)):
            with patch.object(cli, "run", side_effect=fake_run) as run:
                cli.download()
                cli.download()
        args = [call.args for call in run.call_args_list]
        downloads = [command for command in args if command[:2] == ("hf", "download")]
        self.assertEqual(len(downloads), 8)
        self.assertEqual(downloads[:4], downloads[4:])
        self.assertEqual(downloads[0][2:5], (cli.stack.MODEL, "--revision", cli.stack.REVISION))
        self.assertEqual([cmd[4] for cmd in downloads[1:4]], [
            "ffd36ab5764c39c7e5565dfed66a3aeeced58ab9",
            "fd4b254389122332181a7c3db7f27e918eec64e3",
            "4e3510ce4a8391159f665903544c5150bee7b2cb",
        ])
        self.assertEqual(len([command for command in args if command[:2] == ("git", "clone")]), 2)
        self.assertEqual({cmd[-1] for cmd in args if "checkout" in cmd}, {
            "c88c023ea6ccc08fd1e7a1d289cb6246c21deff1", "022e286b98fbec7e1e916cb940cdf532cd9f488e",
        })
        self.assertIn(("chmod", "-R", "a+rX", ".models/resemble-enhance/enhancer_stage2"), args)


if __name__ == "__main__":
    unittest.main()
