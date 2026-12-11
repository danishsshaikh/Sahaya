import copy
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from fnmatch import fnmatchcase
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import acceptance
from acceptance import RejectRedirects, gateway_request
import stack
import turing_patch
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

    def test_gemma_t4_profile_is_single_gpu_and_preserves_the_same_mtp_pair(self):
        self.config.update(pipeline_parallel=1)
        self.config["replicas"][0]["devices"] = [device(1, "GPU")]
        production = {**self.config, "profile": stack.GEMMA_PROFILE}
        tyrone = {**self.config, "profile": stack.GEMMA_T4_PROFILE, "image": stack.GEMMA_T4_IMAGE, "max_context": 8192}
        production_args = replica_args(production, validate(production)[0])
        t4_args = replica_args(tyrone, validate(tyrone)[0])
        self.assertEqual(production_args[0], t4_args[0])
        for flag in ("--speculative-config", "--served-model-name", "--quantization"):
            self.assertEqual(production_args[production_args.index(flag) + 1], t4_args[t4_args.index(flag) + 1])
        for flag, value in {"--dtype": "float16", "--attention-backend": "TRITON_ATTN",
                            "--max-model-len": "8192", "--max-num-seqs": "1"}.items():
            self.assertEqual(t4_args[t4_args.index(flag) + 1], value)
            self.assertNotIn(flag, production_args)
        for flag in ("--language-model-only", "--max-num-batched-tokens"):
            self.assertIn(flag, t4_args)
            self.assertNotIn(flag, production_args)
        for edits in ({"gateway_bind": "10.0.0.1"}, {"image": stack.PRODUCTION_IMAGE}, {"pipeline_parallel": 2},
                      {"replicas": [{"port": 8001, "devices": [device(1)]}]},
                      {"replicas": [*tyrone["replicas"], {"port": 8002, "devices": [device(2, "GPU")]}]}):
            with self.assertRaises(ValueError):
                validate({**tyrone, **edits})

    def test_t4_build_uses_its_own_image(self):
        self.config["profile"] = stack.GEMMA_T4_PROFILE
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "replicas.json"
            config.write_text(json.dumps(self.config))
            with (patch.object(sys, "argv", ["stack.py", "build", "--config", str(config), "--instance", "t4-test"]),
                  patch.object(stack, "diagnostics", None), patch.object(stack.subprocess, "run") as run):
                stack.main()
        cmd = run.call_args_list[0].args[0]
        self.assertIn(stack.GEMMA_T4_IMAGE, cmd)
        self.assertIn(str(stack.ROOT / "Dockerfile.gemma-t4"), cmd)
        self.assertNotIn(stack.PRODUCTION_IMAGE, cmd)
        self.assertEqual(cmd[-1], str(stack.ROOT))

    def test_t4_build_context_includes_dockerfile_and_patch_inputs(self):
        context = stack.ROOT
        dockerfile = context / "Dockerfile.gemma-t4"
        sources = [source for line in dockerfile.read_text().splitlines()
                   if line.startswith("COPY ") for source in line.split()[1:-1]]
        self.assertIn("turing_patch.py", sources)
        rules = [line.strip() for line in (context / ".dockerignore").read_text().splitlines()
                 if line.strip() and not line.startswith("#")]
        for name in [dockerfile.name, *sources]:
            with self.subTest(name=name):
                self.assertTrue((context / name).is_file())
                # The last matching .dockerignore rule controls inclusion.
                matches = [rule for rule in rules if fnmatchcase(name, rule.removeprefix("!"))]
                self.assertTrue(not matches or matches[-1].startswith("!"),
                                f"{name} is excluded from the build context by {matches[-1:]}")

    def test_turing_backport_is_limited_to_sm75_large_half_precision_tiles(self):
        from hashlib import sha256

        source = (b"def tiles(head_size_padded, q, num_queries_per_kv):\n"
                  b"    TILE_SIZE_PREFILL = 32\n    TILE_SIZE_DECODE = 32\n"
                  + turing_patch.ANCHOR + b"    return TILE_SIZE_PREFILL, TILE_SIZE_DECODE\n")
        with patch.object(turing_patch, "ORIGINAL_SHA256", sha256(source).hexdigest()):
            patched = turing_patch.patch_source(source)
            with self.assertRaisesRegex(ValueError, "differs"):
                turing_patch.patch_source(source + b"\n")
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "attention.py"
                path.write_bytes(patched)
                with patch.object(turing_patch, "installed_source", return_value=path):
                    turing_patch.verify_installed()
                    path.write_bytes(source)
                    with self.assertRaisesRegex(ValueError, "missing"):
                        turing_patch.verify_installed()
        for cc, head, width, expected in (
            ((7, 5), 512, 2, (16, 16)), ((7, 5), 256, 2, (32, 32)),
            ((7, 5), 512, 1, (32, 32)), ((9, 0), 512, 2, (32, 32)),
        ):
            scope = {
                "current_platform": SimpleNamespace(is_cuda=lambda: True),
                "torch": SimpleNamespace(cuda=SimpleNamespace(get_device_capability=lambda _: cc)),
            }
            exec(patched, scope)
            self.assertEqual(scope["tiles"](head, SimpleNamespace(device="cuda:0", element_size=lambda: width), 1), expected)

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
            elif args[:2] == ["network", "ls"]:
                output = "sahaya-llm\nsahaya-llm-backend\n"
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
        self.assertNotIn(["network", "create", "sahaya-llm"], calls)
        self.assertNotIn(["network", "create", "--internal", "sahaya-llm-backend"], calls)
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

    def test_parent_mig_uses_nvml_minor_and_requires_exclusive_readable_capabilities(self):
        def assign(value):
            def query(_device, output):
                output._obj.value = value
                return 0
            return query

        nvml = SimpleNamespace(nvmlDeviceGetHandleByUUID=assign(1), nvmlDeviceGetMinorNumber=assign(8),
                               nvmlDeviceGetGpuInstanceId=assign(4), nvmlDeviceGetComputeInstanceId=assign(0))
        minors = {"gpu8/gi4/access": 42, "gpu8/gi4/ci0/access": 43, "gpu8/gi4/ci1/access": 44}

        def info(path):
            return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(19, int(path.name.removeprefix("nvidia-cap"))))

        with (patch.object(Path, "lstat", autospec=True, side_effect=info), patch.object(os, "access", return_value=True),
              patch.object(os, "listdir", return_value=["ci0", "access"]) as layout):
            self.assertEqual(inventory.mig_binding(nvml, None, device(8, "GPU"), minors), (8, 42, 43))
            layout.assert_called_once_with(inventory.MIG_CAPABILITIES / "gpu8/mig/gi4")
            layout.return_value = ["ci0", "ci1", "access"]
            self.assertIsNone(inventory.mig_binding(nvml, None, device(8, "GPU"), minors))
        with (patch.object(Path, "lstat", autospec=True, side_effect=info), patch.object(os, "access", return_value=False),
              patch.object(os, "listdir", return_value=["ci0", "access"])):
            self.assertIsNone(inventory.mig_binding(nvml, None, device(8, "GPU"), minors))

    def test_parent_cdi_preflight_uses_slice_specific_launch_arguments(self):
        parent = device(1, "GPU")
        child = device(2)
        alias = "nvidia.com/gpu=0"
        records = inventory.parse(f"GPU 0: H200 (UUID: {parent})\n  MIG 1g.18gb Device 0: (UUID: {child})", alias)
        records[child.lower()].mig_binding = (8, 42, 43)
        self.config.update(profile=stack.GEMMA_PROFILE, pipeline_parallel=1, cdi_devices={child: alias})
        self.config["replicas"][0]["devices"] = [child]
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": child, "NVIDIA_VISIBLE_DEVICES": child}):
            inventory.validate_allocations(records, [child], {child: alias}, stack.parent_mig_scope(self.config, "podman"))
        self.assertFalse(stack.parent_mig_scope(self.config, "docker"))
        launch_args = stack.allocation_args([child], False, self.config["cdi_devices"], records)
        self.assertEqual(launch_args, [f"--device={alias}", "--device=/dev/nvidia-caps/nvidia-cap42",
                                      "--device=/dev/nvidia-caps/nvidia-cap43", "--cap-drop=MKNOD",
                                      "--unsetenv=CUDA_VISIBLE_DEVICES", "--env=SAHAYA_MIG_BINDING=8:42:43"])
        failure = subprocess.CalledProcessError(125, ["podman"], stderr="fixture denied")
        run = Mock(side_effect=failure)
        with patch.object(subprocess, "run"), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "parent CDI preflight failed"):
                probe_replicas(run, ["podman"], self.config["image"], validate(self.config), self.config, [], False, records)
        for arg in launch_args:
            self.assertIn(arg, run.call_args.args)

    def test_parent_mig_probe_rejects_sibling_nodes_and_checks_exact_cuda_uuid(self):
        gpu_probe = {"__name__": "fixture"}
        with patch.dict(sys.modules, {"torch": Mock(), "torch.distributed": Mock()}):
            source = stack.ROOT / "gpu-probe.py"
            exec(compile(source.read_text(), str(source), "exec"), gpu_probe)
        cuda = Mock(return_value=(13000, ["expected"]))
        gpu_probe["cuda_devices"] = cuda
        gpu_probe["torch"].tensor.return_value.sum.return_value.item.return_value = 42
        nodes = {"nvidia8": (195, 8), "nvidia-cap42": (19, 42), "nvidia-cap43": (19, 43),
                 "nvidia-cap44": (19, 44)}

        def info(path):
            if path.name not in nodes:
                raise FileNotFoundError(path)
            return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(*nodes[path.name]))

        mounts = "25 24 0:18 / /dev rw - tmpfs tmpfs rw\n"
        paths = [("/dev/nvidia-caps", [], ["nvidia-cap42", "nvidia-cap43"])]
        with (patch.dict(os.environ, {"SAHAYA_MIG_BINDING": "8:42:43"}),
              patch.object(Path, "read_text", return_value=mounts), patch.object(Path, "lstat", autospec=True, side_effect=info),
              patch.object(Path, "exists", return_value=False), patch.object(os, "walk", return_value=paths)):
            self.assertEqual(gpu_probe["verify_parent_mig"](["expected"]), (13000, ["expected"]))
            with self.assertRaisesRegex(RuntimeError, "CUDA enumerated"):
                gpu_probe["verify_parent_mig"](["wrong"])
            paths[0][2].append("nvidia-cap44")
            with self.assertRaisesRegex(RuntimeError, "additional NVIDIA device"):
                gpu_probe["verify_parent_mig"](["expected"])
        self.assertEqual(cuda.call_count, 2)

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
