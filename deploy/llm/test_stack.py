import copy
import json
from pathlib import Path
import unittest

from stack import MODEL, proxy_config, replica_args, validate, validate_parent_allocations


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
            "--pipeline-parallel-size": "4", "--tensor-parallel-size": "1",
            "--max-model-len": "16384", "--gpu-memory-utilization": "0.9",
        }.items():
            self.assertEqual(args[args.index(flag) + 1], value)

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

    def test_parent_and_slice_overlap(self):
        parent = device(1, "GPU")
        child = device(2)
        inventory = f"GPU 0: NVIDIA H200 (UUID: {parent})\n  MIG slice (UUID: {child})"
        with self.assertRaisesRegex(ValueError, "parent"):
            validate_parent_allocations(inventory, [parent, child])

    def test_proxy_checks_health_and_forwards_only_supported_routes(self):
        cfg = proxy_config(validate(self.config), 8000)
        for rule in ("retries 0", "balance leastconn", "httpchk GET /health",
                     "sahaya-vllm-1:8001", "/v1/models /v1/chat/completions", "nbsrv(qwen) lt 1"):
            self.assertIn(rule, cfg)
        self.assertNotIn("retry-on", cfg)


if __name__ == "__main__":
    unittest.main()
