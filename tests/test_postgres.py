"""Store tests against a real Postgres. Skipped unless TEST_DATABASE_URL is set (CI sets it)."""

import os
import threading

import pytest

from app.store import Store

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def store():
    s = Store(URL)
    s.execute("DROP TABLE IF EXISTS dead_letters, human_queue, drafts, attempts, jobs")
    s.migrate()
    return s


def test_enqueue_is_idempotent(store):
    a = store.enqueue("<m1>", {"x": 1})
    b = store.enqueue("<m1>", {"x": 1})
    assert a[1] is True and b == (a[0], False)


def test_concurrent_claims_never_take_the_same_job(store):
    for i in range(20):
        store.enqueue(f"<m{i}>", {"i": i})
    claimed, lock = [], threading.Lock()

    def worker():
        s = Store(URL)
        while (job := s.claim()) is not None:
            with lock:
                claimed.append(job["id"])

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(set(claimed)) and len(claimed) == 20
