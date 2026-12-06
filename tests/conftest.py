from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

# 必须在任何 backend.* 模块导入之前设定：避免收集期把 DB_PATH 绑到
# 仓库内 root 属主的 data/glassdraw.db（node 用户只读）。
_SESSION_DB = Path(tempfile.mkdtemp(prefix="glassdraw_pytest_")) / "pytest_session.db"
os.environ.setdefault("GLASSDRAW_DB", str(_SESSION_DB))

from gd_f12_support import Gd12World  # noqa: E402


@pytest.fixture()
def gd_world() -> Gd12World:
    world = Gd12World()
    world.setup_incident()
    try:
        yield world
    finally:
        world.restore_paths()
        world.close()
