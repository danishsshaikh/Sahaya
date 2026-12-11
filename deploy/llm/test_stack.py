import copy
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import acceptance
from acceptance import RejectRedirects, gateway_request
import stack
from stack import (
    MODEL, classify_failure, print_status, probe_replicas, proxy_config, replica_args, validate,
    inventory, STAGING_IMAGE, STAGING_MODEL, STAGING_PROFILE, snapshot_path,
)


def device(number, kind="MIG"):
    return f"{kind}-00000000-0000-0000-0000-{number:012x}"


class StackValidation(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(Path(__file__).with_name("replicas.example.json").read_text())
        self.config["replicas"][0]["devices"] = [device(i) for i in range(4)]

    def test_initial_settings_pin_model_precision_and_offload(self):
        replica, = validate(self.config)
        args = replica_args(self.config, replica)
        for flag, value in {
            "--served-model-name": MODEL, "--cpu-offload-gb": "0", "--quantization": "fp8",
            "--pipeline-parallel-size": "4", "--gpu-memory-utilization": "0.9",
        }.items():
            self.assertEqual(args[args.index(flag) + 1], value)
        for flag in ("--tensor-parallel-size", "--max-model-len", "--max-num-seqs"):
            self.assertNotIn(flag, args)

    def test_explicit_vllm_overrides_survive(self):
        self.config.update(tensor_parallel=2, pipeline_parallel=2, max_concurrent=2, max_context=16384)
        for context in (16384, "auto", -1):
            with self.subTest(context=context):
                self.config["max_context"] = context
                replica, = validate(self.config)
                args = replica_args(self.config, replica)
                for flag, value in {"--tensor-parallel-size": "2", "--max-num-seqs": "2",
                                    "--max-model-len": str(context)}.items():
                    self.assertEqual(args[args.index(flag) + 1], value)

    def test_tyrone_staging_uses_single_rank_fp16_and_its_own_snapshot(self):
        self.config.update(profile=STAGING_PROFILE, image=STAGING_IMAGE,
                           pipeline_parallel=1, tensor_parallel=1, max_context=8192)
        self.config["replicas"][0]["devices"] = [device(0, "GPU")]
        replica, = validate(self.config)
        args = replica_args(self.config, replica)
        self.assertEqual(args[0], "/weights/" + snapshot_path(self.config))
        self.assertEqual(args[args.index("--served-model-name") + 1], STAGING_MODEL)
        self.assertEqual(args[args.index("--dtype") + 1], "float16")
        self.assertNotIn("--quantization", args)
        self.assertEqual(args[args.index("--cpu-offload-gb") + 1], "0")

    def test_gemma_pins_native_mtp_without_overriding_scheduler_or_context(self):
        self.config.update(profile=stack.GEMMA_PROFILE, pipeline_parallel=1)
        self.config["replicas"][0]["devices"] = [device(1)]
        replica, = validate(self.config)
        args = replica_args(self.config, replica)
        self.assertEqual(args[0], "/weights/" + snapshot_path(self.config))
        self.assertIn(stack.GEMMA_REVISION, args[0])
        self.assertEqual(json.loads(args[args.index("--speculative-config") + 1]), {
            "method": "mtp", "model": "/weights/" + stack.assistant_path(), "num_speculative_tokens": 4,
        })
        self.assertIn(stack.GEMMA_ASSISTANT_REVISION, stack.assistant_path())
        self.assertIn("--enforce-eager", args)
        for flag in ("--pipeline-parallel-size", "--tensor-parallel-size", "--max-model-len", "--max-num-seqs"):
            self.assertNotIn(flag, args)
        overrides = replica_args({**self.config, "max_context": "auto", "max_concurrent": 7}, replica)
        self.assertEqual(overrides[overrides.index("--max-model-len") + 1], "auto")
        self.assertEqual(overrides[overrides.index("--max-num-seqs") + 1], "7")
        for key in ("pipeline_parallel", "tensor_parallel"):
            with self.assertRaisesRegex(ValueError, "exactly one device"):
                validate({**self.config, key: 2})

    def test_gemma_verification_exercises_schema_reasoning_and_auto_tool_calls(self):
        seen = []

        def response(_opener, _url, _token, path, payload):
            if path == "/models":
                return io.BytesIO(json.dumps({"data": [{"id": stack.GEMMA_MODEL}]}).encode())
            if payload.get("stream"):
                return io.BytesIO(b'data: {"choices":[{"delta":{"content":"Answer"}}],"usage":{"completion_tokens":2}}\n'
                                  b'data: [DONE]\n')
            message = {"content": "An answer"}
            if payload.get("response_format"):
                seen.append("schema")
                message["content"] = '{"answer":42}'
            if payload.get("chat_template_kwargs"):
                seen.append("reasoning")
                self.assertTrue(payload["chat_template_kwargs"]["enable_thinking"])
                message["reasoning"] = "Mocked reasoning"
            if payload.get("tools"):
                self.assertEqual(payload["tool_choice"], "auto")
                seen.append("tool")
                message["tool_calls"] = [{"function": {"name": "lookup", "arguments": '{"answer":42}'}}]
            return io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

        args = SimpleNamespace(base_url="http://127.0.0.1:8000/v1", model=stack.GEMMA_MODEL,
                               token_file=None, container=None, concurrency=1)
        with (patch.object(acceptance, "gateway_request", side_effect=response),
              patch.dict("os.environ", {"SAHAYA_ACCEPTANCE_TOKEN": "fixture"}),
              redirect_stdout(io.StringIO())):
            acceptance.run_checks(args)
        self.assertEqual(seen, ["schema", "reasoning", "tool"])

    def test_gemma_reconcile_removes_surplus_and_keeps_running_model(self):
        self.config.update(profile=stack.GEMMA_PROFILE, pipeline_parallel=1, cache_dir=".")
        self.config["replicas"][0]["devices"] = [device(1)]
        old = {**self.config, "replicas": [*self.config["replicas"], {"port": 8002, "devices": [device(2)]}]}
        calls = []

        def run(command, **kwargs):
            args = command[1:]
            calls.append(args)
            output = ""
            if args[0] == "ps":
                output = "sahaya-vllm-1\nsahaya-vllm-2" if "replica" in args[-3] else "gateway-id"
            elif args[:2] == ["network", "inspect"]:
                output = json.dumps([{"Internal": args[-1].endswith("-backend")}])
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / "replicas.json"
            current.write_text(json.dumps(self.config))
            previous = root / "previous.json"
            previous.write_text(json.dumps(old))
            token = root / "gateway-token"
            token.write_text("x" * 64)
            token.chmod(0o600)
            for name in (snapshot_path(self.config), stack.assistant_path()):
                location = root / name
                location.mkdir(parents=True)
                (location / "model.safetensors").touch()
            records = {device(1).lower(): inventory.Device(device(1), "MIG", "0:0",
                       aliases=[inventory.PREFIX + device(1)])}
            arguments = ["stack.py", "reconcile", "--engine", "docker", "--config", str(current),
                         "--previous-config", str(previous)]
            with (patch.object(sys, "argv", arguments), patch.object(stack, "diagnostics", None),
                  patch.object(stack.subprocess, "run", side_effect=run),
                  patch.object(inventory, "discover", return_value=records), patch.object(stack, "probe_replicas") as probe):
                stack.main()
                self.assertEqual(probe.call_args.args[3], [None])
        self.assertIn(["rm", "-f", "sahaya-vllm-2"], calls)
        self.assertFalse(any("sahaya-vllm-1" in command for command in calls))
        self.assertTrue(any("--name" in command and "sahaya-llm-gateway" in command for command in calls))

    def test_requires_exact_distinct_cdi_uuids(self):
        for invalid in [[], [device(0)] * 4, ["all", device(1), device(2), device(3)]]:
            cfg = copy.deepcopy(self.config)
            cfg["replicas"][0]["devices"] = invalid
            with self.assertRaises(ValueError):
                validate(cfg)

    def test_replica_ports_devices_and_reserved_allocations(self):
        self.config["replicas"].append({"port": 8002, "devices": [device(i) for i in range(4, 8)]})
        validate(self.config)
        for key, value in [("port", 8001), ("devices", [device(0), device(5), device(6), device(7)])]:
            cfg = copy.deepcopy(self.config)
            cfg["replicas"][1][key] = value
            with self.assertRaises(ValueError):
                validate(cfg)
        self.config["reserved_devices"] = [device(0)]
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            validate(self.config)
        self.config["reserved_devices"] = [device(9), device(9)]
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            validate(self.config)

    def test_parent_and_slice_overlap(self):
        parent = device(1, "GPU")
        child = device(2)
        records = inventory.parse(f"GPU 0: NVIDIA H200 (UUID: {parent})\n  MIG slice Device 0: (UUID: {child})",
                                  f"nvidia.com/gpu={parent}\nnvidia.com/gpu={child}")
        with self.assertRaisesRegex(ValueError, "parent"):
            inventory.validate_allocations(records, [parent, child], {})

    def test_proxy_checks_health_and_forwards_only_supported_routes(self):
        cfg = proxy_config(validate(self.config), 8000)
        for rule in ("retries 0", "balance leastconn", "httpchk GET /health",
                     "sahaya-vllm-1:8001", "/v1/models /v1/chat/completions", "nbsrv(qwen) lt 1"):
            self.assertIn(rule, cfg)
        self.assertNotIn("retry-on", cfg)

    def test_keep_groups_does_not_change_rank_count(self):
        launched = []

        def run(*args, **kwargs):
            launched.extend(args)
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        with patch("stack.subprocess.run"), redirect_stdout(io.StringIO()):
            probe_replicas(run, ["podman"], self.config["image"], validate(self.config), self.config, [], True)
        self.assertIn("keep-groups", launched)
        self.assertIn("--nproc-per-node=4", launched)

    def test_probe_failure_reports_metrics_and_action_without_raw_logs(self):
        secret = "private-log-fixture"
        output = "SAHAYA_GPU_REPORT " + json.dumps({
            "rank": 0, "free_mib": 512, "total_mib": 15000, "driver_cuda": 13000,
            "nccl": 23203, "torch": "2.13.0+cu130", "token": secret,
        }) + "\n"
        error = subprocess.CalledProcessError(
            1, ["podman"], output=output, stderr=f"Rank 0 has insufficient free VRAM {secret}"
        )
        shared = io.StringIO()

        def fail(*_args, **_kwargs):
            raise error

        with patch("stack.subprocess.run"), redirect_stdout(shared):
            with self.assertRaisesRegex(ValueError, r"LLM instance 1.*\[vram\]") as caught:
                probe_replicas(
                    fail,
                    ["podman"], self.config["image"], validate(self.config), self.config, [], False,
                )
        self.assertIn('"free_mib": 512', shared.getvalue())
        self.assertNotIn(secret, shared.getvalue() + str(caught.exception))
        self.assertEqual(classify_failure(output + "checkpoint architecture mismatch"), "architecture")

    def test_status_omits_raw_container_state_and_logs(self):
        secret = "private-logs-fixture"

        def run(action, *_args, **_kwargs):
            if action == "inspect":
                state = {"Status": "exited", "ExitCode": 137, "OOMKilled": True, "Error": secret}
                return subprocess.CompletedProcess([], 0, stdout="/sahaya-vllm-1 " + json.dumps(state), stderr="")
            return subprocess.CompletedProcess([], 0, stdout=secret, stderr="")

        report = io.StringIO()
        with redirect_stdout(report):
            print_status(run, ["fixture"])
        self.assertEqual(json.loads(report.getvalue())["failure"], "vram")
        self.assertNotIn(secret, report.getvalue())

    def test_status_reports_measured_context_fit_without_raw_logs(self):
        def run(action, *_args, **_kwargs):
            output = ('/sahaya-vllm-1 {"Status":"exited"}' if action == "inspect" else
                      "max seq len (262144), (4.26 GiB KV cache is needed, which is larger than "
                      "the available KV cache memory (3.12 GiB). private-details")
            return subprocess.CompletedProcess([], 0, stdout=output, stderr="")

        output = io.StringIO()
        with redirect_stdout(output):
            print_status(run, ["fixture"])
        report = json.loads(output.getvalue())
        self.assertEqual((report["failure"], report["context_tokens"]), ("context", 262144))
        self.assertEqual((report["kv_required_gib"], report["kv_available_gib"]), (4.26, 3.12))
        self.assertNotIn("private-details", output.getvalue())

    def test_acceptance_request_never_forwards_auth_on_redirect(self):
        class Opener:
            @staticmethod
            def open(request, timeout):
                self.assertEqual(request.unredirected_hdrs["Authorization"], "Bearer synthetic-token")
                self.assertNotIn("Authorization", request.headers)
                self.assertEqual(timeout, 120)
                handler = RejectRedirects()
                self.assertIsNone(handler.redirect_request(
                    request, None, 302, "", {}, "https://untrusted.example/v1"
                ))

        gateway_request(Opener(), "http://127.0.0.1:8000/v1", "synthetic-token", "/models")

    def test_acceptance_http_error_keeps_upstream_message_private(self):
        secret = "private-response-fixture"
        error = HTTPError("https://gateway.example/v1/models", 401, secret, {}, None)
        report = io.StringIO()
        with (
            patch("sys.argv", ["acceptance.py", "--token-file", "/tmp/token"]),
            patch("acceptance.run_checks", side_effect=error),
            redirect_stderr(report),
            self.assertRaises(SystemExit) as exit_status,
        ):
            acceptance.main()
        self.assertEqual(exit_status.exception.code, 1)
        self.assertIn("Check that the gateway token and app credential match.", report.getvalue())
        self.assertNotIn(secret, report.getvalue())


if __name__ == "__main__":
    unittest.main()
