"""Temporary file and task state management."""

import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from threading import Lock
from typing import Dict

from app.config import settings

TASK_BASE_DIR = settings.task_base_dir


@dataclass
class TaskState:
    task_id: str
    status: str = "pending"  # pending | processing | completed | error
    progress: int = 0
    total: int = 0
    current_image: str = ""
    message: str = ""
    created_at: float = field(default_factory=time.time)
    # Result data
    coco_json: dict | None = None
    stats: dict | None = None
    annotated_image_path: str | None = None
    source_image_path: str | None = None
    selected_classes: list[str] = field(default_factory=list)
    # Batch-specific
    batch_coco_list: list = field(default_factory=list)
    gallery: list = field(default_factory=list)  # list of {filename, annotated_path}
    stats_per_image: list = field(default_factory=list)
    stats_summary: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)


_task_store: Dict[str, TaskState] = {}
_lock = Lock()


def _ensure_task_base_dir() -> str:
    os.makedirs(TASK_BASE_DIR, exist_ok=True)
    return TASK_BASE_DIR


def create_task() -> TaskState:
    """Create a new task with a unique ID and working directory."""
    task_id = uuid.uuid4().hex
    task_dir = os.path.join(_ensure_task_base_dir(), task_id)
    os.makedirs(task_dir, exist_ok=True)

    task = TaskState(task_id=task_id)
    with _lock:
        _task_store[task_id] = task
    return task


def get_task(task_id: str) -> TaskState | None:
    with _lock:
        return _task_store.get(task_id)


def get_task_dir(task_id: str) -> str:
    path = os.path.join(_ensure_task_base_dir(), task_id)
    os.makedirs(path, exist_ok=True)
    return path


def cleanup_expired_tasks():
    """Remove tasks older than TTL."""
    cutoff = time.time() - settings.task_ttl_minutes * 60
    with _lock:
        expired = [tid for tid, t in _task_store.items() if t.created_at < cutoff]
        for tid in expired:
            del _task_store[tid]

    # Also remove orphaned directories left by restarts. Task state is held in
    # memory, so relying only on _task_store would leak every pre-restart job.
    if not os.path.isdir(TASK_BASE_DIR):
        return
    for entry in os.scandir(TASK_BASE_DIR):
        try:
            if entry.is_dir(follow_symlinks=False) and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            continue
