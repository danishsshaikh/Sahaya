import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sahaya_cli", ROOT / "deploy/sahaya.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def device(number, kind="MIG"):
    return f"{kind}-00000000-0000-0000-0000-{number:012d}"


class InteractiveSetup(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        for name in (
            "deploy/sahaya", "deploy/sahaya.py", "deploy/installer.py", "deploy/assets.py", "deploy/diagnostics.py",
            "deploy/llm/stack.py", "deploy/llm/inventory.py", "deploy/llm/replicas.example.json",
            "deploy/production.features.env", "scripts/prepare-deployment-env.mjs",
        ):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)
        self.replicas = self.root / "deploy/llm/replicas.json"
        self.token = self.root / "deploy/llm/gateway-token"
        self.site = self.root / ".env.site"
        self.environment = self.root / ".env"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        managed = self.root / ".models/tools/hf/bin"
        managed.mkdir(parents=True)
        self.fake("python", "printf '1.13.0\\n'\n", managed)
        self.fake("hf", "printf 'download help\\n'\n", managed)
        self.fake("podman", '''
case "$1" in --version) echo 'podman version 6.2.1';; --runtime) shift 2;; esac
case "$1" in info) echo 'true v2 runc';; ps) printf '%s' "${TEST_RUNNING:-}";; esac
''')

    def fake(self, name, body, directory=None):
        target = (directory or self.bin) / name
        target.write_text("#!/bin/sh\n" + body)
        target.chmod(0o700)

    def set_inventory(self, mig=True, aliases=True, slots=4, capability="9.0"):
        parents = [device(100 + index, "GPU") for index in range(2)]
        cards, stats, cdi = [], [], []
        for index, uuid in enumerate(parents):
            cards.append(f"GPU {index}: NVIDIA H200 (UUID: {uuid})")
            compute = capability if isinstance(capability, str) else capability[index]
            total, free = (15360, 14904) if compute == "7.5" else (81920, 79872)
            stats.append(f"{uuid}, {total}, {free}, {compute}")
            cdi.append(f"nvidia.com/gpu={index}" if aliases else f"nvidia.com/gpu={uuid}")
            if mig:
                for slice_index in range(slots // 2):
                    mig_uuid = device(1 + index * (slots // 2) + slice_index)
                    cards.append(f"  MIG 1g.18gb Device {slice_index}: (UUID: {mig_uuid})")
                    cdi.append(f"nvidia.com/gpu={index}:{slice_index}" if aliases else f"nvidia.com/gpu={mig_uuid}")
        self.fake("nvidia-smi", "case \"$1\" in\n-L) cat <<'FIXTURE'\n" + "\n".join(cards) +
                  "\nFIXTURE\n;;\n*) cat <<'FIXTURE'\n" + "\n".join(stats) + "\nFIXTURE\n;;\nesac\n")
        self.fake("nvidia-ctk", "cat <<'FIXTURE'\n" + "\n".join(cdi) + "\nFIXTURE\n")

    def execute(self, answers=(), *flags, succeeds=True, running="", action="setup", env=None):
        result = subprocess.run(
            [self.root / "deploy/sahaya", action, *flags], input="\n".join(answers) + ("\n" if answers else ""),
            capture_output=True, text=True, cwd=self.bin,
            env={**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "TEST_RUNNING": running,
                 **(env or {})},
            timeout=20,
        )
        self.assertEqual(result.returncode == 0, succeeds, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def diagnostic_log(self, output):
        path = Path(next(line.removeprefix("Diagnostic log: ") for line in output.splitlines()
                         if line.startswith("Diagnostic log: ")))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        return path, path.read_text()

    def test_malformed_configuration_reports_step_path_and_traceback(self):
        self.replicas.write_text('{"OPENAI_API_KEY":"private-fixture-key", "replicas":]}')
        output = self.execute(("n",), action="install", succeeds=False)
        self.assertIn("[FAILED] Step 2 of 6", output)
        self.assertIn("replicas.json at line 1, column", output)
        self.assertIn("Configuration recovery declined", output)
        path, log = self.diagnostic_log(output)
        self.assertIn("Command: deploy/sahaya install", log)
        self.assertIn("Traceback (most recent call last)", log)
        self.assertIn("JSONDecodeError", log)
        self.assertNotIn("private-fixture-key", log + output)
        retrieved = self.execute(action="logs")
        self.assertIn(str(path), retrieved)
        self.assertIn(log, retrieved)
        self.replicas.write_text("[]")
        self.assertIn("JSON object with a replicas array", self.execute(("n",), action="install", succeeds=False))

    def test_permission_failure_and_fallback_location(self):
        state = self.root / "state"
        blocked = self.root / ".models/logs"
        blocked.touch()
        self.site.write_text("PRIVATE_PASSWORD=fixture")
        self.site.chmod(0)
        try:
            output = self.execute(action="install", succeeds=False, env={"XDG_STATE_HOME": str(state)})
        finally:
            self.site.chmod(0o600)
        path, log = self.diagnostic_log(output)
        self.assertTrue(path.is_relative_to(state))
        self.assertIn("Permission denied", output)
        self.assertIn(str(self.site), output)
        self.assertIn("PermissionError", log)
        self.assertNotIn("PRIVATE_PASSWORD", log)
        self.assertIn(str(path), self.execute(action="logs", env={"XDG_STATE_HOME": str(state)}))

    def test_early_bootstrap_failure_has_a_private_redacted_log(self):
        for version in ("python3", "python3.10", "python3.11", "python3.12", "python3.13", "python3.14"):
            self.fake(version, "exit 1\n")
        self.fake("uname", "printf 'Linux\\n'\n")
        self.fake("uv", 'printf "Registry password=%s\\n" "$REGISTRY_PASSWORD" >&2; exit 7\n')
        output = self.execute(("yes",), action="install", succeeds=False,
                              env={"REGISTRY_PASSWORD": "private-bootstrap-password"})
        _, log = self.diagnostic_log(output)
        self.assertIn("Install the private Python interpreter (exit 7)", output)
        self.assertIn("Python probe exit 1: python3", log)
        self.assertIn("Exit 7: Install the private Python interpreter", log)
        self.assertNotIn("private-bootstrap-password", log + output)

    def test_subprocess_error_reports_command_status_and_redacts_output(self):
        self.fake("podman", '''
case "$1" in --version) echo 'podman version 6.2.1';; --runtime) shift 2;; esac
case "$1" in
  info) echo 'true v2 runc';;
  ps) printf 'List denied. Authorization: Bearer runtime-key-123\n' >&2; exit 19;;
esac
''')
        output = self.execute((), "--verbose", action="install", succeeds=False)
        _, log = self.diagnostic_log(output)
        self.assertIn("List podman containers for deployment sahaya", output)
        self.assertIn("status 19", output)
        self.assertIn("Run: podman ps", output)
        self.assertIn("List denied.", log)
        self.assertIn("CalledProcessError", log)
        self.assertNotIn("runtime-key-123", log + output)

    def test_gpu_discovery_logs_the_failed_device_query(self):
        self.fake("nvidia-smi", "printf 'Could not initialize NVML: Driver Not Loaded\n' >&2; exit 9\n")
        output = self.execute(action="inspect", succeeds=False)
        _, log = self.diagnostic_log(output)
        self.assertIn("Detect available GPU devices", output)
        self.assertIn("nvidia-smi -L could not read", output)
        self.assertIn("Driver Not Loaded", log)
        self.assertIn("Exit 9: nvidia-smi -L", log)

    def read_settings(self):
        return dict(line.split("=", 1) for line in self.site.read_text().splitlines() if line and not line.startswith("#"))

    def snapshot(self):
        return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in
                (self.replicas, self.token, self.site, self.environment)}

    def test_allocates_four_mig_ranks_without_interactive_gpu_selection(self):
        self.set_inventory()
        prompts = ["l", "1", "4", "s", "s", "s", "", "Example.EDU", "y"]
        output = self.execute(prompts, "--instance", "sahaya-stage", "--oci-runtime", "runc")
        self.assertNotIn("Available GPU devices", output)
        self.assertNotIn("GPU resource pool", output)
        self.assertNotIn("device number", output)
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["replicas"][0]["devices"], [device(n) for n in range(1, 5)])
        self.assertEqual(config["cdi_devices"][device(4)], "nvidia.com/gpu=1:1")
        site = self.read_settings()
        self.assertEqual(site["SAHAYA_HTTP_PORT"], "13000")
        self.assertEqual(site["SAHAYA_PODMAN_RUNTIME"], "runc")
        token = self.token.read_text().strip()
        self.assertRegex(token, r"^[a-f0-9]{64}$")
        self.assertNotIn(token, output)
        self.assertIn("NEXT_PUBLIC_ENABLE_VIDEO_EXPORT=true", self.environment.read_text())
        for path in (self.site, self.environment, self.token):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        before = self.snapshot()
        self.execute()
        self.assertEqual(before, self.snapshot())
        self.assertIn("Model provisioning declined", self.execute(("n",), action="install", succeeds=False))
        self.assertEqual(before, self.snapshot())
        output = self.execute((), "--rotate-credentials", succeeds=False, running="sahaya-stage-app\n")
        self.assertIn("running services", output)
        self.assertEqual(before, self.snapshot())
        self.execute(("y",), "--rotate-credentials")
        self.assertNotEqual(token, self.token.read_text().strip())
        self.assertEqual(before[self.replicas][0], self.replicas.read_bytes())

    def test_network_confirmation_reprompts_and_probes_cannot_consume_input(self):
        self.set_inventory(mig=False, capability="7.5")
        self.fake("nft", "exit 1\n")
        self.fake("apt-get", "touch nftables_test.deb\n")
        self.fake("dpkg-deb", """mkdir -p "$3/usr/sbin"
printf '#!/bin/sh\nprintf "nftables v1.0.0\\n"\n' > "$3/usr/sbin/nft"
chmod 700 "$3/usr/sbin/nft"
""")
        self.fake("podman", '''
case "$1" in --version) printf 'podman version 6.2.1\n';; --runtime) shift 2;; esac
case "$1" in
  info)
    read -r ignored || true
    case "$3" in *NetworkBackendInfo*) printf 'netavark 2.1.0\n';; *) printf 'true v2 runc\n';; esac ;;
  ps) ;;
esac
''')
        declined = self.execute(("No",), succeeds=False)
        self.assertIn("installation declined", declined)
        self.assertFalse(self.site.exists())
        eof = self.execute((), succeeds=False)
        self.assertIn("Input ended", eof)
        self.assertNotIn("installation declined", eof)
        choices = ("maybe", " Y ", "1", "1", "c", "", "g", "", "2", "YeS", "c", "",
                   "", "example.edu", "YES")
        output = self.execute(choices, "--instance", "sahaya-nft-stage", "--profile", "tyrone-t4")
        self.assertIn("Please enter yes or no", output)
        self.assertIn("Qwen with vLLM", output)
        self.assertTrue((self.root / ".models/tools/nft/usr/sbin/nft").is_file())
        site = self.read_settings()
        self.assertEqual(site["QWEN3_TTS_DTYPE"], "float16")
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["reserved_devices"], [device(101, "GPU")])
        self.assertEqual(stat.S_IMODE(self.token.stat().st_mode), 0o600)
        before = self.snapshot()
        self.execute()
        self.assertEqual(self.snapshot(), before)

    def test_two_whole_gpu_config_shares_explicitly_and_uses_cpu_enhancer(self):
        self.set_inventory(mig=False, aliases=False)
        args = ["l", "1", "1", "g", "", "1", "g", "", "2", "c", ""]
        output = self.execute(args + ["y", "4096", "", "example.edu", "y"])
        self.assertIn("Estimated peak Ming VRAM", output)
        self.assertIn("Estimated shared peak", output)
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["shared_devices"], [device(100, "GPU")])
        self.assertEqual(config["reserved_devices"], [device(100, "GPU"), device(101, "GPU")])
        self.assertEqual(self.read_settings()["RESEMBLE_ENHANCE_DEVICE"], "cpu")

    def test_t4_staging_uses_one_gpu_and_separate_loopback_ports(self):
        self.set_inventory(mig=False, capability="7.5")
        answers = ["", "", "s", "s", "s", "13001", "example.edu", "y"]
        self.execute(answers, "--instance", "sahaya-tyrone-stage", "--profile", "tyrone-t4",
                     env={"NVIDIA_VISIBLE_DEVICES": "1"})
        site = self.read_settings()
        self.assertEqual(site["OPENAI_BASE_URL"], "http://sahaya-tyrone-stage-llm-gateway:18000/v1")
        self.assertEqual(site["OPENAI_MODELS"], cli.stack.STAGING_MODEL)
        self.assertEqual(site["SAHAYA_HTTP_PORT"], "13001")
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["replicas"][0]["devices"], [device(101, "GPU")])
        self.assertEqual(cli.assets.selected(site, config), ["llm-tyrone"])

    def test_sharing_over_budget_and_cancellation_leave_configuration_absent(self):
        self.set_inventory(mig=False)
        args = ["l", "1", "1", "g", "", "1", "s", "s"]
        output = self.execute(args + ["y", "8192", "", "example.edu"], succeeds=False)
        self.assertIn("exceeding", output)
        self.assertFalse(self.site.exists())
        self.assertFalse(self.token.exists())

    def test_missing_cdi_prevents_local_allocation(self):
        self.set_inventory(mig=False)
        self.fake("nvidia-ctk", "exit 1\n")
        output = self.execute(["l"], succeeds=False)
        self.assertNotIn("Available GPU devices", output)
        self.assertIn("No selectable GPU", output)
        self.assertFalse(self.site.exists())

    def test_engine_unavailable_and_operator_managed_env(self):
        self.set_inventory()
        self.fake("podman", "echo 'podman version 4.1.0'\n")
        self.assertIn("4.4+ is required", self.execute(succeeds=False))
        self.environment.write_text("OPENAI_API_KEY=existing\n")
        self.environment.chmod(0o600)
        self.assertIn("Restore .env.site", self.execute(succeeds=False))
        self.assertEqual(self.environment.read_text(), "OPENAI_API_KEY=existing\n")

    def test_busy_app_port_prompts_for_an_unused_port(self):
        self.set_inventory(mig=False, capability="7.5")
        self.fake("ss", "echo 'LISTEN 0 5 127.0.0.1:13000 0.0.0.0:*'\n")
        answers = ["", "", "s", "s", "s", "", "13009", "example.edu", "y"]
        output = self.execute(answers, "--profile", "tyrone-t4", "--instance", "fixture-stage")
        self.assertIn("Port already in use: 13000", output)
        self.assertEqual(self.read_settings()["SAHAYA_HTTP_PORT"], "13009")

    def test_multiple_llm_instances_respect_authorized_devices(self):
        self.set_inventory()
        answers = ["l", "2", "1", "c", "2", "g", "2", "4", "5", "6",
                   "c", "2", "", "example.edu", "y"]
        visible = ",".join(device(n) for n in range(1, 5))
        output = self.execute(answers, "--max-model-len", "auto", env={"NVIDIA_VISIBLE_DEVICES": visible})
        self.assertIn("from the authorized resource pool", output)
        config = json.loads(self.replicas.read_text())
        self.assertEqual([member["devices"] for member in config["replicas"]], [[device(1)], [device(2)]])
        self.assertEqual(config["voice_instances"], {
            "ming": [None, None], "qwen": [device(3), device(4)], "enhance": [None, None],
        })
        self.assertEqual(config["max_context"], "auto")
        site = self.read_settings()
        self.assertEqual(site["SAHAYA_MING_ENDPOINTS"], "http://ming3-tts:8773,http://ming3-tts-2:8773")
        self.assertEqual(site["SAHAYA_QWEN_ENDPOINTS"], "http://qwen3-tts:8771,http://qwen3-tts-2:8771")
        self.assertEqual(site["VOICE_ENHANCEMENT_MAX_CONCURRENCY"], "2")
        self.assertEqual(len(cli.services(site, config, "podman")), 9)

    def test_keeps_individual_gpu_assignment_for_all_speech_services(self):
        self.set_inventory()
        answers = ["l", "", "1", "g", "", "3", "g", "", "5", "g", "", "6", "", "example.edu", "y"]
        output = self.execute(answers)
        for role in ("Ming", "Qwen TTS", "Resemble Enhance"):
            self.assertIn(f"{role} device number", output)
        self.assertEqual(json.loads(self.replicas.read_text())["voice_instances"], {
            "ming": [device(2)], "qwen": [device(3)], "enhance": [device(4)],
        })

    def test_legacy_fields_migrate_without_changing_explicit_vllm_settings(self):
        self.set_inventory()
        answers = ["l", "1", "4", "s", "s", "s", "", "example.edu", "y"]
        self.execute(answers)
        config = json.loads(self.replicas.read_text())
        config.pop("pipeline_parallel")
        config.update(tensor_parallel=2, max_context=16384, max_concurrent=2)
        config.pop("voice_instances")
        self.replicas.write_text(json.dumps(config))
        before = self.snapshot()
        self.execute()
        self.assertEqual(self.snapshot()[self.site], before[self.site])
        self.assertEqual(self.snapshot()[self.token], before[self.token])
        self.assertEqual(json.loads(self.replicas.read_text()),
                         {**config, "pipeline_parallel": 2})

    def test_gemma_defaults_to_six_single_device_instances_and_keeps_speech_prompts(self):
        self.set_inventory(slots=10)
        output = self.execute(["2", "", "g", "", "9", "g", "", "10", "g", "", "11", "", "example.edu", "y"])
        self.assertIn("Number of Gemma LLM instances [6]", output)
        self.assertIn("Ming device number", output)
        self.assertIn("Qwen TTS device number", output)
        self.assertIn("Resemble Enhance device number", output)
        self.assertNotIn("Pipeline parallel size", output)
        self.assertNotIn("Gemma device number", output)
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["profile"], cli.stack.GEMMA_PROFILE)
        self.assertEqual([member["devices"] for member in config["replicas"]], [[device(n)] for n in range(1, 7)])
        self.assertEqual(config["instance_counts"], {"gemma": 6, "ming": 1, "qwen": 1, "enhance": 1})
        self.assertEqual(self.read_settings()["OPENAI_BASE_URL"], "http://sahaya-llm-gateway:8000/v1")
        self.assertEqual(cli.assets.selected(self.read_settings(), config)[:2], ["gemma-mtp-target", "gemma-mtp-assistant"])

    def test_guided_gemma_t4_keeps_native_context_and_chooses_an_unused_namespace(self):
        self.set_inventory(mig=False, capability="7.5")
        self.fake("nvidia-ctk", "printf 'nvidia.com/gpu=1\n'\n")
        answers = ["2", "1", "r", "http://ming.example.test:8773", "r", "http://qwen.example.test:8771", "s", "",
                   "example.edu", "y"]
        output = self.execute([*answers, "n"], action="install", succeeds=False,
                              running="sahaya-app\nsahaya-tyrone-gemma-t4-app\n")
        self.assertIn("Model provisioning declined", output)
        self.assertIn("Number of Gemma LLM instances [1]", output)
        self.assertNotIn("Pipeline parallel size", output)
        self.assertNotIn("device number", output)
        self.assertNotIn("Choose another", output)
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["replicas"], [{"port": 8001, "devices": [device(101, "GPU")]}])
        self.assertEqual(config["image"], cli.stack.GEMMA_T4_IMAGE)
        self.assertNotIn("max_context", config)
        self.assertNotIn("--max-model-len", cli.stack.replica_args(config, config["replicas"][0]))
        self.assertNotIn("instance_counts", config)
        site = self.read_settings()
        self.assertEqual(site["SAHAYA_INSTANCE"], "sahaya-tyrone-gemma-t4-2")
        self.assertEqual(site["OPENAI_BASE_URL"], "http://sahaya-tyrone-gemma-t4-2-llm-gateway:18000/v1")
        self.assertEqual(site["MING3_TTS_BASE_URL"], "http://ming.example.test:8773")
        self.assertEqual(site["QWEN3_TTS_BASE_URL"], "http://qwen.example.test:8771")
        for key in (*cli.VOICE_MODES, "SAHAYA_WITH_VIDEO"):
            self.assertEqual(site[key], "false")
        self.assertEqual(cli.assets.selected(site, config), ["gemma-mtp-target", "gemma-mtp-assistant"])
        self.execute()

    def test_explicit_t4_still_requires_sm75(self):
        self.set_inventory(mig=False)
        self.assertIn("compute capability 7.5", self.execute(
            ("2",), "--profile", "tyrone-gemma-t4", succeeds=False))

    def test_guided_gemma_prefers_production_on_a_mixed_host(self):
        self.set_inventory(mig=False, capability=("7.5", "9.0"))
        self.execute(["2", "1", "s", "s", "s", "", "example.edu", "y"])
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["profile"], cli.stack.GEMMA_PROFILE)
        self.assertEqual(config["image"], cli.stack.PRODUCTION_IMAGE)
        self.assertEqual(config["replicas"][0]["devices"], [device(101, "GPU")])
        self.assertEqual(self.read_settings()["SAHAYA_INSTANCE"], "sahaya")

    def test_guided_t4_keeps_manual_speech_device_and_cpu_choices(self):
        self.set_inventory(mig=False, capability="7.5")
        answers = ["2", "1", "c", "1", "g", "1", "2", "y", "c", "1", "", "example.edu", "y"]
        output = self.execute(answers, "--max-model-len", "auto")
        self.assertIn("Ming: [g]pu, [s]kip, [r]emote, [c]pu", output)
        self.assertIn("Qwen TTS: [g]pu, [s]kip, [r]emote", output)
        self.assertIn("Resemble Enhance: [g]pu, [s]kip, [c]pu", output)
        self.assertIn("Qwen TTS device number", output)
        config = json.loads(self.replicas.read_text())
        self.assertEqual(config["voice_instances"], {"ming": [None], "qwen": [device(101, "GPU")], "enhance": [None]})
        self.assertEqual(config["max_context"], "auto")

    def test_apply_reallocates_surplus_gemma_gpu_and_preserves_credentials(self):
        self.set_inventory(slots=10)
        self.execute(["2", "7", "g", "", "10", "g", "", "11", "g", "", "12", "", "example.edu", "y"])
        before = self.snapshot()
        config = json.loads(self.replicas.read_text())
        config["instance_counts"].update(gemma=6, ming=2)
        self.replicas.write_text(json.dumps(config))
        self.execute(action="apply")
        updated = json.loads(self.replicas.read_text())
        self.assertEqual(updated["replicas"], config["replicas"][:6])
        self.assertEqual(updated["voice_instances"]["ming"], [device(8), device(7)])
        self.assertEqual(updated["voice_instances"]["qwen"], config["voice_instances"]["qwen"])
        self.assertEqual(updated["voice_instances"]["enhance"], config["voice_instances"]["enhance"])
        self.assertEqual(self.read_settings()["SAHAYA_MING_ENDPOINTS"], "http://ming3-tts:8773,http://ming3-tts-2:8773")
        self.assertEqual(self.snapshot()[self.token], before[self.token])
        self.assertIn("already configured", self.execute(action="apply"))
        updated["instance_counts"].update(gemma=7, ming=1)
        self.replicas.write_text(json.dumps(updated))
        self.execute(action="apply")
        self.assertEqual(json.loads(self.replicas.read_text())["replicas"], config["replicas"])

    def test_apply_rejects_insufficient_resources_before_publishing(self):
        self.set_inventory()
        self.execute(["2", "3", "g", "", "6", "s", "s", "", "example.edu", "y"])
        config = json.loads(self.replicas.read_text())
        config["instance_counts"]["ming"] = 2
        self.replicas.write_text(json.dumps(config))
        before = self.snapshot()
        self.assertIn("Insufficient authorized GPU", self.execute(action="apply", succeeds=False))
        self.assertEqual(before, self.snapshot())

    def test_live_apply_restores_configuration_after_worker_failure(self):
        self.set_inventory()
        self.execute(["2", "3", "g", "", "6", "s", "s", "", "example.edu", "y"])
        config = json.loads(self.replicas.read_text())
        config["instance_counts"].update(gemma=2, ming=2)
        self.replicas.write_text(json.dumps(config))
        original = {path: path.read_bytes() for path in (self.replicas, self.site, self.environment, self.token)}
        devices = {uuid.lower(): cli.inventory.Device(uuid, "MIG", alias.rsplit("=", 1)[1], aliases=[alias])
                   for uuid, alias in config["cdi_devices"].items()}
        running = set(cli.services(self.read_settings(), config, "podman").values())
        paths = dict(ROOT=self.root, REPLICAS=self.replicas, SITE=self.site, ENV=self.environment, TOKEN=self.token)
        with (patch.multiple(cli, **paths), patch.object(cli, "discover_devices", return_value=devices),
              patch.object(cli, "active_names", return_value=running), patch.object(cli.installer, "check_engine"),
              patch.object(cli.assets, "pending", return_value=[]), patch.object(cli, "images_ready", return_value=True),
              patch.object(cli, "app_image_current", return_value=True),
              patch.object(cli, "apply_runtime", side_effect=[cli.SetupError("worker failed"), None]) as runtime):
            with self.assertRaisesRegex(cli.SetupError, "worker failed"):
                cli.apply_counts(None)
        self.assertEqual({path: path.read_bytes() for path in original}, original)
        forward, reverse = runtime.call_args_list
        self.assertEqual(forward.args[:2], (reverse.args[1], reverse.args[0]))
        backups = list((self.root / ".models/config-backups").glob("scale-rolled-back-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)

    def test_recovery_backs_up_invalid_config_and_keeps_site_credentials(self):
        self.set_inventory(mig=False)
        answers = ["l", "", "1", "s", "s", "s", "", "example.edu", "y"]
        self.execute(answers)
        credentials = self.read_settings()
        invalid = b"broken\xff"
        self.replicas.write_bytes(invalid)
        before = self.snapshot()
        self.assertIn("recovery declined", self.execute(["n"], succeeds=False))
        self.assertEqual(before, self.snapshot())
        self.assertIn("Preserving the previous model configuration", self.execute(["y", *answers]))
        backups = list((self.root / ".models" / "config-backups").glob("replicas-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), invalid)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertEqual(self.snapshot()[self.token], before[self.token])
        self.assertEqual(self.read_settings()["OPENMAIC_SESSION_SIGNING_SECRET"],
                         credentials["OPENMAIC_SESSION_SIGNING_SECRET"])
        self.assertIn("QWEN3_TTS_CLASSROOM_ENABLED=false", self.environment.read_text())
        self.assertIn("VOICE_ENHANCEMENT_ENABLED=false", self.environment.read_text())

    def test_saved_gpu_outside_current_inventory_triggers_recovery(self):
        self.set_inventory(mig=False)
        answers = ["l", "", "1", "s", "s", "s", "", "example.edu", "y"]
        self.execute(answers)
        config = json.loads(self.replicas.read_text())
        config["replicas"][0]["devices"] = [device(999, "GPU")]
        self.replicas.write_text(json.dumps(config))
        before = self.snapshot()
        self.assertIn("choose GPU allocations again", self.execute(["n"], succeeds=False))
        self.assertEqual(before, self.snapshot())
        self.execute(["y", *answers])
        self.assertEqual(json.loads(self.replicas.read_text())["replicas"][0]["devices"], [device(100, "GPU")])
        self.assertEqual(self.snapshot()[self.token], before[self.token])

    def test_refreshes_stale_generated_environment_after_confirmation(self):
        self.set_inventory(mig=False)
        self.execute(["l", "", "1", "s", "s", "s", "", "example.edu", "y"])
        original = self.environment.read_bytes()
        with self.environment.open("a") as settings:
            settings.write("STALE_SETTING=old\n")
        stale = self.environment.read_bytes()
        self.assertIn("refresh declined", self.execute(["n"], succeeds=False))
        self.assertEqual(self.environment.read_bytes(), stale)
        self.execute(["y"])
        self.assertEqual(self.environment.read_bytes(), original)
        backup, = (self.root / ".models/config-backups").glob("generated-*.env")
        self.assertEqual(backup.read_bytes(), stale)


class Validation(unittest.TestCase):
    def test_guided_parent_cdi_places_four_gemma_and_two_ming_on_distinct_slices(self):
        parents = [device(100, "GPU"), device(101, "GPU")]
        alias = "nvidia.com/gpu=0"
        children = [device(index) for index in range(1, 8)]
        smi = []
        for gpu, parent in enumerate(parents):
            smi.append(f"GPU {gpu}: NVIDIA H200 (UUID: {parent})")
            smi.extend(f"  MIG {'1g.18gb':<13}Device {index:2d}: (UUID: {device(gpu * 7 + index + 1)})"
                       for index in range(7))
        stats = "\n".join(f"{parent}, 145000, 145000, 9.0" for parent in parents)

        def run(command, **_options):
            output = {"-L": "\n".join(smi), "cdi": f"{alias}\nnvidia.com/gpu=1"}.get(command[1], stats)
            return subprocess.CompletedProcess(command, 0, stdout=output)

        def annotate(devices):
            for item in devices.values():
                if item.parent == parents[0]:
                    index = int(item.index.split(":")[1])
                    item.total = item.free = 5000 if index == 0 else 18000
                    item.mig_binding = (8, 30 + 2 * index, 31 + 2 * index)
                elif item.parent == parents[1]:
                    item.access = "denied by NVML"

        config = json.loads((cli.stack.ROOT / "replicas.example.json").read_text())
        # Select GPU Ming manually, including the smaller slice skipped by Gemma.
        answers = ["2", "7", "4", "g", "2", "2", "7", "s", "s", ""]
        with (patch("builtins.input", side_effect=answers), patch.object(cli.installer, "busy_ports", return_value=[]),
              patch.dict(os.environ, {"NVIDIA_VISIBLE_DEVICES": "all"}, clear=True),
              patch.object(cli.inventory, "annotate_nvml", side_effect=annotate),
              patch.object(sys, "stdout", io.StringIO()) as output):
            devices = cli.inventory.discover(run=run)
            site = cli.configure_allocations(config, {}, devices, "sahaya", "podman", fresh=False)
            token = "x" * 64
            site.update(OPENMAIC_ALLOWED_EMAIL_DOMAIN="example.edu", OPENMAIC_SESSION_SIGNING_SECRET=token,
                        OPENAI_API_KEY=token, SAHAYA_DEPLOY_ENGINE="podman")
            cli.validate_setup(config, site, devices, token)
        self.assertIn("Enter a value from 1 to 6.", output.getvalue())
        self.assertEqual(len(devices), 16)
        self.assertEqual(devices[children[0].lower()].description, "MIG 1g.18gb")
        self.assertEqual([replica["devices"] for replica in config["replicas"]], [[uuid] for uuid in children[1:5]])
        self.assertEqual(config["voice_instances"]["ming"], [children[0], children[5]])
        self.assertEqual(config["cdi_devices"], dict.fromkeys(children[:6], alias))
        self.assertEqual(site["PODMAN_MING_PARENT_MIG_UUIDS"], f"{children[0]},{children[5]}")
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": children[1]}):
            self.assertFalse(cli.inventory.launch_aliases(devices[children[5].lower()], parent_mig=True))
        with self.assertRaisesRegex(ValueError, "no longer matches CDI"):
            cli.inventory.require_selected(devices, children[1], alias)

    def test_gpu_discovery_respects_saved_scope_and_access(self):
        uuids = [device(n, "GPU") for n in range(4)]
        devices = {
            uuid.lower(): cli.inventory.Device(uuid, "H200", str(index), aliases=[f"nvidia.com/gpu={index}"])
            for index, uuid in enumerate(uuids)
        }
        devices[uuids[2].lower()].access = "denied by NVML"
        devices[uuids[3].lower()].aliases.clear()
        with patch.dict(os.environ, {"NVIDIA_VISIBLE_DEVICES": "all"}):
            selected = cli.authorized_devices(devices, uuids[1:])
        self.assertEqual([item.uuid for item in selected], [uuids[1]])

    def test_auto_placement_retains_eligible_saved_ranks(self):
        gpus = [cli.inventory.Device(device(n, "GPU"), "H200", str(n)) for n in range(4)]
        previous = [{"devices": [gpus[3].uuid, gpus[1].uuid]}]
        self.assertEqual(cli.allocate_llm((gpus, []), previous, 2, 2),
                         [[gpus[3], gpus[1]], [gpus[0], gpus[2]]])

    def test_numeric_prompt_keeps_hardware_bounds(self):
        with patch("builtins.input", side_effect=["4", "2"]), patch.object(sys, "stdout", io.StringIO()) as output:
            self.assertEqual(cli.number("Number of Gemma LLM instances", 1, 1, 2), 2)
        self.assertIn("Enter a value from 1 to 2.", output.getvalue())

    def test_auto_placement_reports_insufficient_unique_devices(self):
        gpus = [cli.inventory.Device(device(n, "GPU"), "H200", str(n)) for n in range(2)]
        with self.assertRaisesRegex(cli.SetupError, "Only 2 LLM instances can be placed"):
            cli.allocate_llm((gpus,), [], 4, 1)

    def test_compose_renders_isolated_workers_with_assigned_gpus(self):
        if cli.installer.version("docker", "compose", "version", "--short") < (2, 24, 4):
            self.skipTest("Docker Compose 2.24.4+ is required to render this fixture")
        site = {
            "SAHAYA_VOICE_MANAGED": "true", "SAHAYA_LOCAL_MING": "true", "SAHAYA_LOCAL_QWEN": "true",
            "SAHAYA_MING_COUNT": "2", "SAHAYA_QWEN_COUNT": "2", "SAHAYA_ENHANCE_COUNT": "2",
            "MING3_TTS_DEVICE": "cpu", "QWEN3_TTS_GPU_DEVICE": device(1),
            "QWEN3_TTS_GPU_DEVICES": f"{device(1)},{device(2)}",
            "SAHAYA_QWEN_MEMORY_FRACTIONS": "0.24,unset",
            "SAHAYA_WITH_ENHANCEMENT": "true", "ENHANCE_GPU_DEVICES": f"{device(3)},{device(4)}",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("docker-compose.yml", "docker-compose.ming-cpu.yml", "docker-compose.enhance.yml"):
                shutil.copy2(ROOT / name, root)
            env_file = root / ".env"
            env_file.write_text("")
            with patch.object(cli, "ROOT", root), patch.object(cli, "ENV", env_file):
                _, compose, _ = cli.commands(site, "docker")
            result = subprocess.run([*compose, "config", "--format", "json"], cwd=root, check=True,
                                    capture_output=True, text=True, env={**os.environ, "QWEN3_TTS_GPU_DEVICE": "all"})
        effective = json.loads(result.stdout)["services"]
        for index, name in enumerate(("qwen3-tts", "qwen3-tts-2"), 1):
            assigned = effective[name]["deploy"]["resources"]["reservations"]["devices"]
            self.assertEqual([entry["device_ids"] for entry in assigned], [[device(index)]])
        self.assertNotIn("build", effective["qwen3-tts-2"])
        self.assertEqual(effective["qwen3-tts-2"]["image"], "sahaya-qwen3-tts")
        ming = effective["ming3-tts-2"]
        self.assertFalse(ming["deploy"]["resources"]["reservations"].get("devices"))
        self.assertTrue(next(mount for mount in ming["volumes"] if mount["target"] == "/app/data")["read_only"])
        self.assertEqual(ming["environment"]["MING3_TTS_DEVICE"], "cpu")

    def test_managed_app_reuses_an_image_only_when_its_build_settings_match(self):
        site = {"SAHAYA_VOICE_MANAGED": "true", "SAHAYA_WITH_ENHANCEMENT": "true",
                "NEXT_PUBLIC_ENABLE_VIDEO_EXPORT": "false"}
        labels = {"org.sahaya.voice-instances": "1", "org.sahaya.enhancement": "true",
                  "org.sahaya.video-export": "false"}
        with patch.object(cli, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(labels))):
            self.assertTrue(cli.app_image_current(site, "podman", "sahaya"))
            self.assertFalse(cli.app_image_current({**site, "SAHAYA_WITH_ENHANCEMENT": "false"}, "podman", "sahaya"))

    def test_stale_cleanup_only_removes_stopped_speech_containers_for_this_deployment(self):
        existing = {"stage-qwen3-tts", "stage-qwen3-tts-2", "other-qwen3-tts-2", "stage-app"}
        with patch.object(cli, "active_names", return_value=existing), patch.object(cli, "run") as run:
            with self.assertRaisesRegex(cli.SetupError, "still running"):
                cli.remove_stale_voice_containers("podman", "stage", {"stage-qwen3-tts"}, {"stage-qwen3-tts-2"})
            run.assert_not_called()
            cli.remove_stale_voice_containers("podman", "stage", {"stage-qwen3-tts"}, set())
            run.assert_called_once_with("podman", "rm", "stage-qwen3-tts-2")

    def test_diagnostic_redaction_handles_headers_flags_and_signed_urls(self):
        sensitive = ("fixture-api", "fixture-cookie", "second-cookie", "flag-token",
                     "url-pass", "signing-value", "header-value")
        payload = (
            'OPENAI_API_KEY="fixture-api"\n'
            "Cookie: auth=fixture-cookie; other=second-cookie\n"
            "--token flag-token\n"
            "https://operator:url-pass@example.test/download?signature=signing-value\n"
            "Authorization: Basic header-value\n"
            "Registry connection failed"
        )
        result = cli.diagnostics.redact(payload)
        for value in sensitive:
            self.assertNotIn(value, result)
        self.assertIn("Registry connection failed", result)

    def test_private_subprocess_output_is_available_to_caller_only(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "example"
            log.touch(mode=0o600)
            with patch.dict(os.environ, {"SAHAYA_DIAGNOSTIC_LOG": str(log), "SAHAYA_INSTALL_LIVE": "1"}):
                result = cli.diagnostics.run([sys.executable, "-c", "import sys; print(sys.stdin.read())"],
                                             input="operator-private-input", text=True, live_output=True,
                                             capture_output=True, private_output=True)
            self.assertIn("operator-private-input", result.stdout)
            self.assertNotIn("operator-private-input", log.read_text())
            self.assertIn("Subprocess output omitted", log.read_text())

    def test_live_gpu_preflight_keeps_captured_output_for_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "deployment.log"
            log.touch(mode=0o600)
            script = "import sys; print('SAHAYA_GPU_REPORT sample'); print('check failed', file=sys.stderr); sys.exit(5)"
            with (patch.dict(os.environ, {"SAHAYA_DIAGNOSTIC_LOG": str(log), "SAHAYA_INSTALL_LIVE": "1"}),
                  patch.object(sys, "stdout", io.StringIO()) as stdout, patch.object(sys, "stderr", io.StringIO()) as stderr):
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    cli.diagnostics.run([sys.executable, "-c", script], text=True, capture_output=True,
                                        live_output=True, prefix="vLLM-1 GPU preflight")
            self.assertEqual(caught.exception.stdout, "SAHAYA_GPU_REPORT sample\n")
            self.assertEqual(caught.exception.stderr, "check failed\n")
            self.assertIn("[vLLM-1 GPU preflight] SAHAYA_GPU_REPORT sample", stdout.getvalue())
            self.assertIn("[vLLM-1 GPU preflight] check failed", stderr.getvalue())

    def test_install_streams_stdout_and_stderr_before_command_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "deployment.log"
            log.touch(mode=0o600)
            release = root / "release"
            script = """import pathlib, sys, time
print('Build layer downloaded', flush=True)
print('GPU probe stderr fixture-private-value', file=sys.stderr, flush=True)
until = time.monotonic() + 6
while not pathlib.Path(sys.argv[1]).exists() and time.monotonic() < until:
    time.sleep(0.01)
"""
            original = cli.diagnostics.live_line
            seen = set()
            ready = threading.Event()

            def observe(line, **options):
                original(line, **options)
                seen.add(line.split()[0])
                if {"Build", "GPU"} <= seen:
                    ready.set()

            with (patch.dict(os.environ, {"SAHAYA_INSTALL_LIVE": "1", "SAHAYA_DIAGNOSTIC_LOG": str(log)}),
                  patch.object(cli.diagnostics, "live_line", side_effect=observe),
                  patch.object(sys, "stdout", io.StringIO()) as stdout, patch.object(sys, "stderr", io.StringIO())):
                worker = threading.Thread(target=cli.installer.logged,
                    args=("Building fixture", sys.executable, "-c", script, str(release)),
                    kwargs={"secrets": ("fixture-private-value",)})
                worker.start()
                try:
                    self.assertTrue(ready.wait(4), stdout.getvalue())
                    self.assertTrue(worker.is_alive())
                    self.assertIn("GPU probe stderr [redacted]", stdout.getvalue())
                finally:
                    release.touch()
                    worker.join(7)
            self.assertFalse(worker.is_alive())
            self.assertIn("Build layer downloaded", log.read_text())
            self.assertNotIn("fixture-private-value", log.read_text())

    def test_install_follows_only_selected_containers_and_reaps_log_clients(self):
        for engine in ("podman", "docker"):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                log = root / "deployment.log"
                log.touch(mode=0o600)
                fake = root / engine
                fake.write_text(f"#!{sys.executable}\n" + """import os, pathlib, signal, sys
if sys.argv[1] == 'ps':
    print('first stage-vllm-1 Up 1 second')
    print('second stage-ming3-tts Up 1 second')
    print('other other-ming3-tts Up 1 second')
elif sys.argv[1] == 'logs':
    assert '--since' in sys.argv and '--follow' in sys.argv
    marker = pathlib.Path(os.environ['TEST_LOG_DIRECTORY']) / sys.argv[-1]
    def stopped(*_):
        marker.touch()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stopped)
    print(sys.argv[-1] + ' loading fixture weights', flush=True)
    signal.pause()
""")
                fake.chmod(0o700)
                original = cli.diagnostics.live_line
                ready = threading.Event()
                seen = set()

                def observe(line, **options):
                    original(line, **options)
                    if "loading fixture" in line:
                        seen.add(options["prefix"])
                    if {"vLLM-1", "Ming-1"} <= seen:
                        ready.set()

                with (patch.dict(os.environ, {"SAHAYA_DIAGNOSTIC_LOG": str(log), "TEST_LOG_DIRECTORY": str(root),
                                              "PATH": str(root) + os.pathsep + os.environ["PATH"]}),
                      patch.object(sys, "stdout", io.StringIO()) as output,
                      patch.object(cli.diagnostics, "live_line", side_effect=observe)):
                    with cli.installer.follow_startup_logs(engine, {"stage-vllm-1": "vLLM-1", "stage-ming3-tts": "Ming-1"}):
                        self.assertTrue(ready.wait(4), output.getvalue())
                        self.assertFalse((root / "first").exists())
                self.assertTrue((root / "first").exists())
                self.assertTrue((root / "second").exists())
                self.assertIn("[vLLM-1] first loading fixture weights", log.read_text())
                self.assertIn("[Ming-1] second loading fixture weights", output.getvalue())
                self.assertNotIn("other loading fixture weights", log.read_text())

    def test_install_reports_the_service_and_exit_reason_on_failed_readiness(self):
        site = {"SAHAYA_LOCAL_MING": "false", "SAHAYA_LOCAL_QWEN": "false", "SAHAYA_WITH_VIDEO": "false"}
        state = json.dumps({"Status": "exited", "ExitCode": 7, "Error": "fixture startup failure"})
        with (patch.dict(os.environ, {"SAHAYA_INSTALL_LIVE": "1"}), patch.object(cli.installer, "output", return_value=state),
              patch.object(sys, "stdout", io.StringIO()) as stdout, patch.object(sys, "stderr", io.StringIO()) as stderr):
            with self.assertRaisesRegex(cli.SetupError, "Sahaya: exited, exit 7.*fixture startup failure"):
                cli.readiness(site, {"managed_llm": False}, "podman", wait=True)
        self.assertIn("[Sahaya] Stopped", stdout.getvalue())
        self.assertIn("fixture startup failure", stderr.getvalue())

    def test_llm_start_creates_missing_networks_with_diagnostics_enabled(self):
        stack = cli.stack
        gpu = device(1, "GPU")
        config = json.loads((stack.ROOT / "replicas.example.json").read_text())
        config.update(profile=stack.GEMMA_T4_PROFILE, image=stack.GEMMA_T4_IMAGE, pipeline_parallel=1,
                      cache_dir=".", replicas=[{"port": 8001, "devices": [gpu]}])
        devices = {gpu.lower(): stack.inventory.Device(gpu, "GPU", "0", aliases=[stack.inventory.PREFIX + gpu])}
        client, backend = "tyrone-test-llm", "tyrone-test-llm-backend"
        for failure in (None, "ls", "inspect", "create"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                replicas = root / "replicas.json"
                replicas.write_text(json.dumps(config))
                token = root / "gateway-token"
                token.touch(mode=0o600)
                token.write_text("x" * 64)
                for snapshot in (stack.snapshot_path(config), stack.assistant_path()):
                    checkpoint = root / snapshot / "model.safetensors"
                    checkpoint.parent.mkdir(parents=True)
                    checkpoint.touch()
                log = root / "deployment.log"
                log.touch(mode=0o600)
                calls = []

                def engine(command, **_options):
                    args = command[1:]
                    calls.append(args)
                    if args[0] == "info":
                        return subprocess.CompletedProcess(command, 0, "true v2 runc\n", "")
                    if args[0] == "network":
                        action = args[1]
                        if action == failure:
                            return subprocess.CompletedProcess(command, 125, "", "Error: permission denied\n")
                        if action == "ls":
                            names = client if failure == "inspect" else client + "-other"
                            return subprocess.CompletedProcess(command, 0, names + "\n", "")
                        if action == "inspect":
                            return subprocess.CompletedProcess(command, 125, "", "Error: network not found\n")
                    return subprocess.CompletedProcess(command, 0, "", "")

                argv = ["stack.py", "start", "--instance", "tyrone-test", "--config", str(replicas)]
                with (patch.object(sys, "argv", argv), patch.object(sys, "stderr", io.StringIO()),
                      patch.dict(os.environ, {"SAHAYA_DIAGNOSTIC_LOG": str(log)}),
                      patch.object(stack, "diagnostics", cli.diagnostics),
                      patch.object(subprocess, "run", side_effect=engine),
                      patch.object(stack.inventory, "discover", return_value=devices),
                      patch.object(stack, "probe_replicas")):
                    if failure:
                        with self.assertRaises(SystemExit) as stopped:
                            stack.main()
                        self.assertEqual(stopped.exception.code, 1)
                    else:
                        stack.main()

                created = [args for args in calls if args[:2] == ["network", "create"]]
                if failure:
                    self.assertEqual(created, [["network", "create", client]] if failure == "create" else [])
                    self.assertFalse(any(args[0] == "run" for args in calls))
                    self.assertIn(f"Exit 125: podman network {failure}", log.read_text())
                else:
                    self.assertEqual(created, [["network", "create", client], ["network", "create", "--internal", backend]])
                    self.assertTrue(any(args[0] == "run" and "tyrone-test-llm-gateway" in args for args in calls))

    def test_runtime_fallback_tests_a_cached_image_without_a_network(self):
        def output(*command):
            if command[1] == "--version":
                return "podman version 6.2.1"
            if command[1] == "image":
                return "sha256:fixture"
            if "info" in command:
                return "true v2 " + ("runc" if "--runtime" in command else "crun")
            if "run" in command:
                self.assertIn("--pull=never", command)
                self.assertEqual(command[command.index("--network") + 1], "none")
                self.assertNotIn("--device", command)
                return "ready" if "runc" in command else ""
            self.fail(command)

        with patch.object(cli.installer, "output", side_effect=output):
            self.assertEqual(cli.installer.check_engine("podman", probe=True), "runc")

    def test_reuses_verified_checkpoint_bytes_without_copying(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / "prior"
            cached = cache / "fake/model.safetensors"
            cached.parent.mkdir(parents=True)
            cached.write_bytes(b"fixture")
            model = cli.assets.Model("test/model", "pinned", "fake", ("model.safetensors",))
            with patch.object(cli.assets, "ROOT", root):
                stats = cached.stat()
                (cache / model.marker.name).write_text(json.dumps({
                    cached.name: [stats.st_size, stats.st_mtime_ns],
                }))
                cli.assets.reuse(model, cache)
                self.assertTrue(cli.assets.verified(model))
                self.assertEqual((model.snapshot / cached.name).stat().st_ino, stats.st_ino)
                self.assertEqual(cached.read_bytes(), b"fixture")

    def test_legacy_gemma_gguf_is_still_supported(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = Path(temp) / "old-gemma.gguf"
            fixture.write_bytes(b"GGUF" + (3).to_bytes(4, "little") + (1).to_bytes(8, "little") + bytes(8))
            self.assertEqual(cli.gemma_path(fixture), fixture.resolve())
        old = {"managed_llm": False, "llm_backend": "gemma"}
        self.assertIn("gemma", cli.assets.selected({"GEMMA_DOWNLOAD": "true"}, old))
        self.assertEqual(cli.services({}, old, "podman")["AI model"], "sahaya-llama-gemma")

    def test_interrupted_download_resumes_and_verified_snapshot_is_reused(self):
        payload = b"fixture checkpoint"
        file = SimpleNamespace(rfilename="model.safetensors", size=len(payload),
                               lfs=SimpleNamespace(sha256=hashlib.sha256(payload).hexdigest()))
        model = cli.assets.Model("test/model", "pinned", "fake", ("model.safetensors",))
        attempts = []

        def snapshot_download(**options):
            if options.get("dry_run"):
                return [SimpleNamespace(file_size=len(payload), will_download=True)]
            attempts.append(options["revision"])
            if len(attempts) == 1:
                raise ConnectionError("simulated network interruption")
            (options["local_dir"] / file.rfilename).write_bytes(payload)

        hub = SimpleNamespace(
            HfApi=lambda **_: SimpleNamespace(model_info=lambda *_args, **_kwargs: SimpleNamespace(
                sha="pinned", siblings=[file],
            )),
            snapshot_download=snapshot_download,
        )
        with tempfile.TemporaryDirectory() as root, patch.object(cli.assets, "ROOT", Path(root)), patch.dict(
            sys.modules, {"huggingface_hub": hub}
        ):
            with self.assertRaises(ConnectionError):
                cli.assets.fetch_checkpoint(model, None)
            self.assertFalse(cli.assets.verified(model))
            cli.assets.fetch_checkpoint(model, None)
            self.assertTrue(cli.assets.verified(model))
            cli.assets.fetch_checkpoint(model, None)
        self.assertEqual(attempts, ["pinned", "pinned"])

    def test_alias_and_access_validation(self):
        gpu, mig = device(1, "GPU"), device(2)
        records = cli.inventory.parse(f"GPU 0: H200 (UUID: {gpu})\n  MIG 1g.18gb Device 3: (UUID: {mig})",
                                      "nvidia.com/gpu=gpu0\nnvidia.com/gpu=mig0:3")
        self.assertEqual(records[mig.lower()].parent, gpu)
        self.assertEqual(records[mig.lower()].aliases, ["nvidia.com/gpu=mig0:3"])
        records[mig.lower()].access = "denied by NVML"
        with self.assertRaisesRegex(ValueError, "lacks access"):
            cli.inventory.require_selected(records, mig, "nvidia.com/gpu=mig0:3")

    def test_custom_runtime_and_docker_cpu_override(self):
        _, _, llm = cli.commands({"SAHAYA_INSTANCE": "stage", "SAHAYA_PODMAN_RUNTIME": "crun",
                                   "PODMAN_KEEP_GROUPS": "true"}, "podman")
        self.assertEqual(llm[-5:], ["--instance", "stage", "--oci-runtime", "crun", "--keep-groups"])
        _, app, _ = cli.commands({"RESEMBLE_ENHANCE_DEVICE": "cpu", "SAHAYA_WITH_ENHANCEMENT": "true",
                                  "SAHAYA_LOCAL_MING": "false"}, "docker")
        self.assertIn("docker-compose.enhance-cpu.yml", app)
        self.assertNotIn("gpu-ming", app)

    def test_stopped_deployment_uses_only_its_owned_commands(self):
        with patch.object(cli, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(cli.operate("stop", "podman", {"SAHAYA_INSTANCE": "stage"}, {}), 0)
        self.assertIn("--env-file", run.call_args_list[0].args)
        self.assertIn("stage", run.call_args_list[1].args)
        self.assertFalse(cli.owns_name("sahaya-manim-publisher", "sahaya"))
        self.assertFalse(cli.owns_name("stage-other-app", "stage"))

    def test_verify_uses_host_accessible_gateway_url(self):
        settings = {
            "OPENAI_BASE_URL": "http://container-only:18001/v1",
            "SAHAYA_LLM_VERIFY_URL": "http://127.0.0.1:18001/v1",
            "OPENAI_MODELS": "staging-model",
            "OPENAI_API_KEY": "fixture-key",
            "SAHAYA_LOCAL_MING": "false",
            "SAHAYA_LOCAL_QWEN": "false",
            "SAHAYA_WITH_VIDEO": "false",
        }
        with patch.object(cli, "run") as run, patch.object(cli, "readiness", return_value={"Application": "Ready"}):
            cli.operate("verify", "podman", settings, {"managed_llm": False})
        command = run.call_args.args
        self.assertIn(settings["SAHAYA_LLM_VERIFY_URL"], command)
        self.assertNotIn(settings["OPENAI_API_KEY"], command)

    def test_missing_host_utility_and_declined_node_install(self):
        with patch.object(cli.installer, "output", return_value=""):
            with self.assertRaisesRegex(cli.SetupError, "sudo apt-get install -- curl"):
                cli.installer.check_utilities("curl")
            with patch.object(cli.installer.platform, "system", return_value="Linux"), patch.object(
                cli.installer.platform, "machine", return_value="x86_64"
            ), patch.object(cli.installer, "confirm", return_value=False):
                with self.assertRaisesRegex(cli.SetupError, "Node.js installation declined"):
                    cli.installer.node()

    def test_missing_hf_and_declined_local_install(self):
        with patch.object(cli.installer, "output", return_value=""), patch.object(cli.installer, "confirm", return_value=False):
            with self.assertRaisesRegex(cli.SetupError, "installation declined"):
                cli.installer.hf_python()

    def test_missing_venv_reports_distribution_package(self):
        with patch.object(cli.installer.importlib.util, "find_spec", return_value=None), patch.object(cli.installer.shutil, "which", return_value=None):
            with self.assertRaisesRegex(cli.SetupError, "sudo apt-get install python"):
                cli.installer.hf_python()

    def test_disk_gate_reports_required_and_available_space(self):
        with patch.object(cli.assets.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(50, 40, 10)):
            with self.assertRaisesRegex(cli.SetupError, "Insufficient checkpoint disk"):
                cli.assets.check_disk(ROOT, 30)


if __name__ == "__main__":
    unittest.main()
