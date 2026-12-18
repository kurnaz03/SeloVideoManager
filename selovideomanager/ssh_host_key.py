"""Verify a saved SSH host fingerprint before credentials are sent."""

import base64
import hashlib
import hmac


def host_fingerprint(key):
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")


class PinnedHostKeyPolicy:
    def __init__(self, expected):
        self.expected = expected or ""

    def missing_host_key(self, client, hostname, key):
        actual = host_fingerprint(key)
        if self.expected and not hmac.compare_digest(self.expected, actual):
            raise RuntimeError("SSH sunucu parmak izi değişmiş; kimlik doğrulama durduruldu.")
        # First enrollment uses the same trust-on-first-use policy as before.
