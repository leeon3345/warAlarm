"""Content-hashed static URLs (T21 Step 1-B).

`static_url("css/dashboard.css")` -> `/static/css/dashboard.css?v=<first 10 hex of sha256(file)>`.

Hand-written `?v=` strings go stale (T20 rewrote dashboard.css while the template kept `?v=20261125b`). The hash is computed
at startup and cached; in development mode a changed mtime recomputes it, so editing a file shows up on the next reload.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
import threading

logger = logging.getLogger(__name__)

HASH_LENGTH = 10


class StaticUrlResolver:
    def __init__(self, static_dir: Path, *, url_prefix: str = "/static", watch_mtime: bool = False) -> None:
        self._dir = static_dir.resolve()
        self._prefix = url_prefix.rstrip("/")
        self._watch_mtime = watch_mtime
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def configure(self, *, watch_mtime: bool) -> None:
        """Called by `create_app`: only development mode re-hashes edited files."""
        self._watch_mtime = watch_mtime

    def warm(self) -> int:
        """Hash every static file once (application start); returns the number of files hashed."""
        count = 0
        if self._dir.is_dir():
            for path in sorted(self._dir.rglob("*")):
                if path.is_file():
                    self._digest(path.relative_to(self._dir).as_posix())
                    count += 1
        return count

    def _digest(self, rel: str) -> str | None:
        target = (self._dir / rel).resolve()
        if self._dir not in target.parents or not target.is_file():
            return None
        mtime = target.stat().st_mtime
        with self._lock:
            cached = self._cache.get(rel)
            if cached is not None and (not self._watch_mtime or cached[0] == mtime):
                return cached[1]
            digest = hashlib.sha256(target.read_bytes()).hexdigest()[:HASH_LENGTH]
            self._cache[rel] = (mtime, digest)
            return digest

    def __call__(self, path: str) -> str:
        rel = path.lstrip("/")
        digest = self._digest(rel)
        if digest is None:
            # A typo must be loud in tests but must not take a page down in production.
            logger.error("static_url: %r is not a file under %s", path, self._dir)
            return f"{self._prefix}/{rel}"
        return f"{self._prefix}/{rel}?v={digest}"
