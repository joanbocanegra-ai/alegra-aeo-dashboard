"""Outbox local de alertas: reintento persistente SIN reejecutar la medición.

Cuando el webhook falla, la alerta se encola en disco. `flush()` reintenta sólo
las pendientes; las que fallan PERMANECEN. El outbox es puramente estado de
NOTIFICACIÓN: no toca la medición, la DB ni el estado de publicación.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone

_PREFIX = "alert-"
_SUFFIX = ".json"


def _atomic_write(path: str, data: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".swp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


class Outbox:
    def __init__(self, directory: str):
        self.dir = directory        # perezoso: no crea el directorio hasta encolar

    @staticmethod
    def _is_entry(name: str) -> bool:
        return name.startswith(_PREFIX) and name.endswith(_SUFFIX)

    def enqueue(self, event: dict) -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        name = f"{_PREFIX}{ts}-{uuid.uuid4().hex[:8]}{_SUFFIX}"
        path = os.path.join(self.dir, name)
        _atomic_write(path, json.dumps(event or {}, ensure_ascii=False, indent=2))
        return path

    def pending(self):
        out = []
        if not os.path.isdir(self.dir):
            return out
        for name in sorted(os.listdir(self.dir)):
            if not self._is_entry(name):
                continue
            path = os.path.join(self.dir, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    out.append((path, json.load(f)))
            except Exception:
                continue
        return out

    def remove(self, path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    def flush(self, notifier) -> dict:
        """Reintenta las alertas pendientes; no reejecuta nada más."""
        sent = failed = 0
        for path, event in self.pending():
            try:
                notifier.send(event.get("batch_id", ""), event)
            except Exception:
                failed += 1
                continue
            self.remove(path)
            sent += 1
        return {"sent": sent, "failed": failed, "remaining": len(self.pending())}
