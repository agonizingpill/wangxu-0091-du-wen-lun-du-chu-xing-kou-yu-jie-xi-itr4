"""pytest 环境：加载仓库根 .env，迁移并播种演示数据；测试数据用【TEST 前缀隔离。"""

import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")

os.environ.setdefault("DATABASE_URL", "postgresql://wangxu:wangxu-local-only@127.0.0.1:17890/wangxu")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("PROJECT_ID", "wangxu-0091")
os.environ.setdefault("JWT_SECRET", "pytest-local-secret-key-0123456789abcdefghij")

import pytest  # noqa: E402

from core.bootstrap import migrate  # noqa: E402
from core.db import transaction  # noqa: E402
from scripts.seed_demo import demo  # noqa: E402

TEST_PREFIX = "【TEST"


@pytest.fixture(scope="session", autouse=True)
def _schema_and_demo():
    migrate()
    demo()
    yield


def cleanup_marker_inquiries() -> None:
    with transaction() as conn:
        ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM ferry_inquiries WHERE utterance LIKE %s",
                (TEST_PREFIX + "%",),
            ).fetchall()
        ]
        if not ids:
            return
        conn.execute(
            "DELETE FROM jobs WHERE payload->>'inquiry' = ANY(%s)",
            ([str(i) for i in ids],),
        )
        conn.execute(
            "DELETE FROM ferry_inquiry_matches WHERE inquiry_id = ANY(%s)", (ids,)
        )
        conn.execute("DELETE FROM ferry_inquiries WHERE id = ANY(%s)", (ids,))


@pytest.fixture(autouse=True)
def _clean_markers():
    cleanup_marker_inquiries()
    yield
    cleanup_marker_inquiries()
