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
                                 self.current.api_key if saved.get("base_url") == self.current.base_url else "",
                                 saved.get("reasoning_effort", ""), saved.get("report_style", "standard"), saved.get("custom_prompt", ""))
            if config.enabled:
                config.endpoint()
            self.current = config
        if self.vault and self.vault.available:
            saved_key = self.vault.read("model-key")
            if saved_key and saved_key.get("base_url") == self.current.base_url and not self.current.api_key:
                self.current = ModelConfig(self.current.base_url, self.current.model, saved_key.get("api_key", ""),
                                           self.current.reasoning_effort, self.current.report_style, self.current.custom_prompt)

    def get(self):
        with self.lock:
            return self.current

    def public(self):
        config = self.get()
        return {"base_url": config.base_url, "model": config.model,
                "has_key": bool(config.api_key), "enabled": config.enabled,
                "reasoning_effort": config.reasoning_effort, "report_style": config.report_style, "custom_prompt": config.custom_prompt,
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
            effort = payload.get("reasoning_effort", old.reasoning_effort)
            style = payload.get("report_style", old.report_style)
            if effort not in ("","low","medium","high") or style not in ("standard","brief","action"):
                raise ValueError("invalid report preferences")
            prompt = payload.get("custom_prompt", old.custom_prompt)
            if not isinstance(prompt,str) or len(prompt)>4000 or any(ord(c)<32 and c not in "\n\r\t" for c in prompt):
                raise ValueError("invalid custom prompt")
            candidate = ModelConfig(base, model, secret, effort, style, prompt.strip())
            if bool(base) != bool(model):
                raise ValueError("base URL and model are both required")
            if candidate.enabled:
                candidate.endpoint()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".model-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"base_url": base, "model": model, "reasoning_effort": effort, "report_style": style, "custom_prompt": candidate.custom_prompt}, f, ensure_ascii=False)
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
