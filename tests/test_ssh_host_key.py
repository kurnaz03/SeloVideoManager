import importlib.util
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ssh_host_key", ROOT / "selovideomanager/ssh_host_key.py")
ssh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ssh)


class Key:
    def __init__(self, value):
        self.value = value

    def asbytes(self):
        return self.value


class HostKeyTests(unittest.TestCase):
    def test_first_and_matching_keys_are_accepted(self):
        key = Key(b"first")
        ssh.PinnedHostKeyPolicy("").missing_host_key(None, "host", key)
        ssh.PinnedHostKeyPolicy(ssh.host_fingerprint(key)).missing_host_key(None, "host", key)

    def test_changed_key_is_rejected(self):
        with self.assertRaises(RuntimeError):
            ssh.PinnedHostKeyPolicy(ssh.host_fingerprint(Key(b"first"))).missing_host_key(None, "host", Key(b"other"))


if __name__ == "__main__":
    unittest.main()
