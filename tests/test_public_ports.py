import importlib.util
import pathlib
import unittest

spec = importlib.util.spec_from_file_location(
    "public_ports", pathlib.Path(__file__).resolve().parents[1] / "selovideomanager" / "public_ports.py"
)
public_ports = importlib.util.module_from_spec(spec)
spec.loader.exec_module(public_ports)


class PublicM3uUrlTests(unittest.TestCase):
    def test_https_uses_tls_origin(self):
        url = "https://panel.example/get.php?username=test&password=test&type=m3u_plus"
        self.assertEqual(public_ports.with_port(url, "8081"), url)

    def test_https_preserves_explicit_tls_port_and_ipv6(self):
        url = "https://[2001:db8::1]:8443/live/test"
        self.assertEqual(public_ports.with_port(url, "8081"), url)

    def test_http_keeps_legacy_m3u_port(self):
        self.assertEqual(public_ports.with_port("http://panel.example/get.php?x=1", "8081"),
                         "http://panel.example:8081/get.php?x=1")

    def test_no_port_and_non_http_unchanged(self):
        self.assertEqual(public_ports.with_port("http://example/a", ""), "http://example/a")
        self.assertEqual(public_ports.with_port("rtmp://example/a", "8081"), "rtmp://example/a")


if __name__ == "__main__":
    unittest.main()
