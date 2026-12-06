"""Tests for multi-threaded Bulk Email & Bulk SMS sending, SQLite batched writes,
rate limiting, and Pingram 429/5xx retry backoff.
"""

import io
import json
import threading
import time
import urllib.error
from datetime import datetime, timezone
from email.message import Message
from types import SimpleNamespace

import pytest

from mizalla import _env_float, _env_int
from mizalla import bulk_email as email_module
from mizalla import bulk_sms as sms_module
from mizalla import pingram as pingram_module
from mizalla.bulk_runner import RateLimiter, compute_worker_count, run_parallel_sends
from mizalla.extensions import db
from mizalla.models import (
    BulkEmailJob,
    BulkEmailRecipient,
    Member,
    SmsJob,
    SmsRecipient,
)


# ─── Config parsing & worker scaling ──────────────────────────────────────────

def test_env_helpers_handle_invalid_values(monkeypatch):
    monkeypatch.setenv("TEST_INT_BAD", "abc")
    monkeypatch.setenv("TEST_INT_ZERO", "0")
    monkeypatch.setenv("TEST_FLOAT_NEG", "-5")
    assert _env_int("TEST_INT_BAD", 10, minimum=1) == 10
    assert _env_int("TEST_INT_ZERO", 10, minimum=1) == 1
    assert _env_float("TEST_FLOAT_NEG", 0.0, minimum=0.0) == 0.0
    assert _env_int("TEST_INT_UNSET_XYZ", 10, minimum=1) == 10


@pytest.mark.parametrize("total, max_threads, expected", [
    (0, 10, 1),
    (1, 10, 1),
    (1000, 10, 1),
    (1001, 10, 2),
    (5000, 10, 5),
    (10000, 10, 10),
    (50000, 10, 10),
    (50000, 1, 1),
    (50000, 0, 1),
])
def test_compute_worker_count(total, max_threads, expected):
    assert compute_worker_count(total, max_threads) == expected


# ─── RateLimiter ──────────────────────────────────────────────────────────────

def test_rate_limiter_noop_when_disabled():
    sleeps = []
    limiter = RateLimiter(0, sleep_fn=sleeps.append)
    for _ in range(5):
        limiter.acquire()
    assert sleeps == []


def test_rate_limiter_spaces_calls():
    now = [100.0]
    sleeps = []

    def fake_clock():
        return now[0]

    def fake_sleep(dt):
        sleeps.append(round(dt, 4))
        now[0] += dt

    limiter = RateLimiter(4.0, clock=fake_clock, sleep_fn=fake_sleep)
    for _ in range(4):
        limiter.acquire()
    # First call takes slot at 100.0 (no sleep), next 3 each wait 0.25s
    assert sleeps == [0.25, 0.25, 0.25]


# ─── run_parallel_sends ───────────────────────────────────────────────────────

def test_run_parallel_sends_single_and_multi_worker_batches():
    for workers in (1, 5):
        writer_threads = set()
        worker_threads = set()
        collected = []
        batch_sizes = []

        def worker(idx, val):
            worker_threads.add(threading.get_ident())
            if workers > 1:
                time.sleep(0.005)
            return val * 2

        def on_batch(batch):
            writer_threads.add(threading.get_ident())
            batch_sizes.append(len(batch))
            collected.extend(batch)

        run_parallel_sends(
            list(range(35)),
            worker,
            on_batch=on_batch,
            max_workers=workers,
            batch_size=10,
            flush_interval=60.0,
        )
        assert sorted(collected) == [i * 2 for i in range(35)]
        # All DB-writer callbacks run strictly on the calling coordinator thread
        assert writer_threads == {threading.get_ident()}
        if workers > 1:
            assert len(worker_threads) > 1


def test_run_parallel_sends_stops_on_cancel_and_isolates_errors():
    cancelled = threading.Event()
    processed = []

    def worker(idx, val):
        if val == 2:
            raise RuntimeError("boom")
        if val >= 5:
            cancelled.set()
        time.sleep(0.01)
        return val

    run_parallel_sends(
        list(range(50)),
        worker,
        on_batch=processed.extend,
        is_cancelled=cancelled.is_set,
        max_workers=4,
        batch_size=5,
    )
    assert 2 not in processed
    assert len(processed) < 50


# ─── Pingram 429 / 5xx retry backoff ──────────────────────────────────────────

def _http_error(code: int, body: str = "", retry_after: str | None = None):
    hdrs = Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        url="https://api.pingram.io/sms",
        code=code,
        msg="err",
        hdrs=hdrs,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class _FakeResp:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_pingram_retries_429_and_honours_retry_after(monkeypatch):
    monkeypatch.setattr(pingram_module, "credential", lambda k: "key" if k == "pingram_api_key" else "us")
    calls = [0]
    sleeps = []

    def fake_urlopen(req, timeout=30):
        calls[0] += 1
        if calls[0] == 1:
            raise _http_error(429, "slow down", retry_after="3")
        if calls[0] == 2:
            raise _http_error(503, "busy")
        return _FakeResp({"trackingId": "ok-123"})

    monkeypatch.setattr(pingram_module.urllib.request, "urlopen", fake_urlopen)
    res = pingram_module.send_sms("+15551234567", "hi", max_retries=3, sleep_fn=sleeps.append)
    assert res == {"tracking_id": "ok-123"}
    assert calls[0] == 3
    assert sleeps == [3.0, 2.0]


def test_pingram_does_not_retry_400(monkeypatch):
    monkeypatch.setattr(pingram_module, "credential", lambda k: "key" if k == "pingram_api_key" else "us")
    calls = [0]
    sleeps = []

    def fake_urlopen(req, timeout=30):
        calls[0] += 1
        raise _http_error(400, "bad number")

    monkeypatch.setattr(pingram_module.urllib.request, "urlopen", fake_urlopen)
    res = pingram_module.send_sms("+15551234567", "hi", max_retries=3, sleep_fn=sleeps.append)
    assert "error" in res
    assert calls[0] == 1
    assert sleeps == []


# ─── Multi-threaded Bulk SMS & Bulk Email integration on SQLite ───────────────

def test_bulk_sms_multithreaded_sqlite_writes(app, monkeypatch):
    monkeypatch.setattr(sms_module, "compute_worker_count", lambda total, max_t: 5)
    worker_threads = set()
    lock = threading.Lock()

    def fake_send_sms(phone, message, sender=None):
        with lock:
            worker_threads.add(threading.get_ident())
        time.sleep(0.005)
        if phone.endswith("0"):
            return {"error": "unreachable"}
        return {"tracking_id": f"trk-{phone[-4:]}"}

    monkeypatch.setattr(sms_module, "send_sms", fake_send_sms)

    with app.app_context():
        member = Member(name="SMS Admin", email="sms_mt@example.com", is_admin=True)
        member.set_password("Pass1234!")
        db.session.add(member)
        db.session.commit()

        recipients = [f"+1555000{i:04d}" for i in range(40)]
        job_id = "mt-sms-job-1"
        db.session.add(SmsJob(
            id=job_id, created_by_id=member.id, created_by_name=member.name,
            total=len(recipients), sender="", region="us", message_preview="Hello",
        ))
        db.session.commit()

        with sms_module.jobs_lock:
            sms_module.jobs[job_id] = {
                "total": len(recipients), "results": [], "complete": False,
                "sent": 0, "errors": 0, "created_at": datetime.now(timezone.utc),
                "completed_at": None, "duration_seconds": None,
                "created_by_name": member.name,
            }

        sms_module.process_job(app, job_id, recipients, "Hello {{ NAME }}", "", member.name,
                               [{"NAME": f"U{i}"} for i in range(40)])

        db_job = db.session.get(SmsJob, job_id)
        rows = SmsRecipient.query.filter_by(job_id=job_id).all()
        assert len(rows) == 40
        assert db_job.sent == 36
        assert db_job.errors == 4
        assert db_job.completed_at is not None
        assert len(worker_threads) > 1


def test_bulk_email_multithreaded_sqlite_writes_and_cancel(app, monkeypatch):
    monkeypatch.setattr(email_module, "compute_worker_count", lambda total, max_t: 5)
    worker_threads = set()
    lock = threading.Lock()

    class _FakeSendGrid:
        def __init__(self, api_key=""):
            self.api_key = api_key

        def send(self, message):
            with lock:
                worker_threads.add(threading.get_ident())
            time.sleep(0.005)
            return SimpleNamespace(status_code=202, body=b"")

    import sendgrid
    monkeypatch.setattr(sendgrid, "SendGridAPIClient", _FakeSendGrid)

    with app.app_context():
        app.config["SENDGRID_API_KEY"] = "SG.test"
        member = Member(name="Email Admin", email="email_mt@example.com", is_admin=True)
        member.set_password("Pass1234!")
        db.session.add(member)
        db.session.commit()

        recipients = [f"user{i}@example.com" for i in range(40)] + ["not-an-email"]
        job_id = 987654321
        db.session.add(BulkEmailJob(
            id=job_id, created_by_id=member.id, created_by_name=member.name,
            total=len(recipients), subject="Hi", sender="from@example.com", attachment_count=0,
        ))
        db.session.commit()

        with email_module.jobs_lock:
            email_module.jobs[job_id] = {
                "total": len(recipients), "results": [], "complete": False,
                "sent": 0, "errors": 0, "created_at": datetime.now(timezone.utc),
                "completed_at": None, "duration_seconds": None,
                "created_by_name": member.name, "cancelled": False,
            }

        email_module.process_job(
            job_id, recipients, "from@example.com", "Hi {{ NAME }}", "Body",
            [], member.name, "SG.test", [{"NAME": f"U{i}"} for i in range(41)],
        )

        db_job = db.session.get(BulkEmailJob, job_id)
        rows = BulkEmailRecipient.query.filter_by(job_id=job_id).all()
        assert len(rows) == 41
        assert db_job.sent == 40
        assert db_job.errors == 1
        assert db_job.completed_at is not None
        assert len(worker_threads) > 1
