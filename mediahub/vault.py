"""Optional OS credential vault. Never fall back to plaintext files."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


class Vault:
    def __init__(self, directory: Path):
        self.scope = hashlib.sha256(str(directory.resolve()).encode()).hexdigest()[:32]
        self.backend = None
        try:
            import keyring
            backend = keyring.get_keyring()
            module = type(backend).__module__
            # Only explicit native stores are allowed, not third-party plaintext
            # stores or ambiguous chained/fallback backends.
            if module in {"keyring.backends.macOS", "keyring.backends.Windows"}:
                self.backend = backend
        except Exception:
            pass

    @property
    def available(self):
        return self.backend is not None

    def read(self, name):
        if not self.available:
            return None
        value = self.backend.get_password("MediaHub:" + self.scope, name)
        return json.loads(value) if value else None

    def write(self, name, value):
        if not self.available:
            return False
        self.backend.set_password("MediaHub:" + self.scope, name,
                                  json.dumps(value, ensure_ascii=False))
        return True
