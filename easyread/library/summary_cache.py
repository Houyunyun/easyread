"""Bounded, versioned list summaries; direct/read-only summaries stay uncached."""
from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from ..app.i18n import tr
from .store import DataReadError, Workspace


@dataclass
class _Entry:
    version: tuple
    summary: dict
    size: int


def summary_version(ws: Workspace) -> tuple:
    names = ("paper.json", "item.json", "reader.json", "discussion.json", "job.json",
             "source.pdf", "source.html")
    def scan(folder, wanted):
        found = {}
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name in wanted:
                        try:
                            st = entry.stat()
                            found[entry.name] = (st.st_mtime_ns, st.st_size, st.st_dev,
                                                 st.st_ino, st.st_ctime_ns)
                        except FileNotFoundError:
                            pass
        except FileNotFoundError:
            pass
        return tuple(found.get(name) for name in wanted)
    # DirEntry metadata is supplied by Windows directory enumeration, avoiding
    # one filesystem round trip for every missing or unchanged file.
    return scan(ws.root, names) + scan(ws.root / "pages", ("page-001.webp", "web-cover.webp"))



class SummaryCache:
    def __init__(self, *, max_entries: int = 2048, max_bytes: int = 16 * 1024 * 1024):
        self._papers: dict[Path, _Entry] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._max_bytes = max_bytes

    def discard(self, root: Path) -> None:
        with self._lock:
            self._papers.pop(root, None)

    def snapshot(self, library) -> list[dict]:
        with self._lock:
            live, items, size = {}, [], 0
            def read_entry(ws):
                # Capture before loading so concurrent writes invalidate the next read.
                version = summary_version(ws)
                entry = self._papers.get(ws.root)
                try:
                    cacheable = True
                    if entry is None or entry.version != version:
                        summary, cacheable = library._summary(ws)
                        entry = _Entry(version, summary, len(json.dumps(summary, ensure_ascii=False).encode("utf-8")))
                    return ws.root, entry, cacheable, deepcopy(entry.summary)
                except DataReadError as e:
                    return ws.root, None, False, {"id": ws.id, "title_en": ws.id, "tags": [],
                        "status": "unread", "load_error": tr(
                            "无法读取数据文件：{path}；原文件已保留，请从备份恢复或联系维护者", path=str(e.path))}
            workspaces = library.all()
            def collect(results):
                nonlocal size
                for root, entry, cacheable, row in results:
                    items.append(row)
                    if cacheable and len(live) < self._max_entries and size + entry.size <= self._max_bytes:
                        live[root] = entry
                        size += entry.size
            # map preserves ordering; the outer lock serializes cache publication.
            if len(workspaces) < 32:
                collect(map(read_entry, workspaces))
            else:
                with ThreadPoolExecutor(max_workers=32) as pool:
                    collect(pool.map(read_entry, workspaces))
            self._papers = live  # Prune deletions, including external removals.
            return items
