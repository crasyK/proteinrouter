"""One copy of each artifact, addressed by the sha256 of its bytes."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path


class ContentStore:
    def __init__(self, root: Path):
        self.root = root

    def put(self, raw: bytes) -> str:
        digest = hashlib.sha256(raw).hexdigest()
        path = self._path(digest)
        if path.is_file():
            return digest
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, path)
        return digest

    def has(self, digest: str) -> bool:
        return self._path(digest).is_file()

    def _path(self, digest: str) -> Path:
        return self.root / "sha256" / digest[:2] / digest
