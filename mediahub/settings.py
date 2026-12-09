"""Local model settings. Secrets remain in memory or the launch environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading

from .ai import ModelConfig


class ModelSettings:
    def __init__(self, path: Path, vault=None):
        self.path = Path(path)
        self.vault = vault
        self.lock = threading.RLock()
        self.current = ModelConfig.from_env()
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            config = ModelConfig(str(saved.get("base_url", "")), str(saved.get("model", "")),
                                 self.current.api_key if saved.get("base_url") == self.current.base_url else "")
            if config.enabled:
                config.endpoint()
            self.current = config
        if self.vault and self.vault.available:
            saved_key = self.vault.read("model-key")
            if saved_key and saved_key.get("base_url") == self.current.base_url and not self.current.api_key:
                self.current = ModelConfig(self.current.base_url, self.current.model, saved_key.get("api_key", ""))

    def get(self):
        with self.lock:
            return self.current

    def public(self):
        config = self.get()
        return {"base_url": config.base_url, "model": config.model,
                "has_key": bool(config.api_key), "enabled": config.enabled,
                "secure_storage": bool(self.vault and self.vault.available)}

    def update(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("invalid model configuration")
        base, model = payload.get("base_url", ""), payload.get("model", "")
        key = payload.get("api_key")
        if not isinstance(base, str) or not isinstance(model, str):
            raise ValueError("invalid model configuration")
        if key is not None and not isinstance(key, str):
            raise ValueError("invalid API key")
        base, model = base.strip().rstrip("/"), model.strip()
        if len(base) > 2048 or len(model) > 256 or (key is not None and len(key) > 4096):
            raise ValueError("configuration too long")
        if any(ord(c) < 32 for c in base + model + (key or "")):
            raise ValueError("invalid control character")
        with self.lock:
            old = self.current
            secret = key if key is not None else (old.api_key if base == old.base_url else "")
            candidate = ModelConfig(base, model, secret)
            if bool(base) != bool(model):
                raise ValueError("base URL and model are both required")
            if candidate.enabled:
                candidate.endpoint()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".model-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"base_url": base, "model": model}, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            if self.vault and self.vault.available:
                self.vault.write("model-key", {"base_url": base, "api_key": secret})
            self.current = candidate
            return self.public()
