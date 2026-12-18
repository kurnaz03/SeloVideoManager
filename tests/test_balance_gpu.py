import importlib.util
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("balance_agent", ROOT / "selovideomanager/balance_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class BalanceGPUTests(unittest.TestCase):
    def test_detects_mixed_vendors_without_matching_compatible_as_ati(self):
        pci = """01:00.0 VGA compatible controller [0300]: NVIDIA Corporation [10de:1234]
02:00.0 VGA compatible controller [0300]: Advanced Micro Devices [AMD/ATI] [1002:1234]
03:00.0 Display controller [0380]: Intel Corporation [8086:1234]
04:00.0 Audio device [0403]: NVIDIA Corporation [10de:1111]
"""
        self.assertEqual([vendor for vendor, _ in agent._parse_gpu_devices(pci)], ["NVIDIA", "AMD", "Intel"])

    def test_tests_every_vendor_and_device(self):
        devices = [("NVIDIA", "nv"), ("AMD", "amd"), ("Intel", "intel")]
        nvidia = [("0", "GPU", "550")]
        render = [("AMD", "/dev/dri/renderD128"), ("Intel", "/dev/dri/renderD129")]
        with patch.object(agent.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            ok, _ = agent._verify_gpu_encoders(devices, nvidia, render)
        self.assertTrue(ok)
        self.assertEqual(run.call_count, 3)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn("h264_nvenc", commands[0])
        self.assertIn("/dev/dri/renderD128", commands[1])
        self.assertIn("/dev/dri/renderD129", commands[2])

    def test_missing_device_and_failed_encode_are_reported(self):
        devices = [("NVIDIA", "nv"), ("AMD", "amd")]
        self.assertFalse(agent._verify_gpu_encoders(devices, [], [])[0])
        with patch.object(agent.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
            self.assertFalse(agent._verify_gpu_encoders(devices, [("0", "GPU", "550")], [])[0])
        with patch.object(agent.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 15)):
            self.assertFalse(agent._verify_gpu_encoders([("Intel", "i")], [], [("Intel", "/dev/dri/renderD128")])[0])


if __name__ == "__main__":
    unittest.main()
