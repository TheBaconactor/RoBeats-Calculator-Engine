from __future__ import annotations

import io
import json
import subprocess
import sys
import textwrap
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from gear_optimizer.gpu.executor import GpuFatalError, GpuServiceTimeoutError
from gear_optimizer.service import solves, worker
from gear_optimizer.service import workers as service
from gear_optimizer.service.runtime import runtime

# The worker's side of the protocol, for the tests of the service's side.
_FAKE_WORKER = textwrap.dedent("""
    import json, sys, time
    promotion = None
    for line in sys.stdin:
        request = json.loads(line)
        token = request.pop("id")
        action = request.get("action")
        if action == "defer":
            another = json.loads(next(sys.stdin))
            second = another.pop("id")
            print(json.dumps({"id": second, "ok": True}) + "\\t" + json.dumps([another]), flush=True)
        if action == "exit":
            raise SystemExit(1)
        if action == "hang":
            time.sleep(60)
        if action == "noise":
            print("not json", flush=True)
        if action == "lost-gpu":
            print(json.dumps({"id": token, "ok": False, "error": "GPU gone", "restart": True}), flush=True)
            sys.stdin.read()
            break
        elif action == "fail":
            print(json.dumps({"id": token, "ok": False, "error": "bad chart", "restart": False}), flush=True)
        else:
            print(json.dumps({"id": token, "ok": True}) + "\\t" + json.dumps([request]), flush=True)
        if "promotionId" in request:
            promotion = request["promotionId"]
        elif promotion is not None:
            print(json.dumps({"promotionId": promotion, "error": None}), flush=True)
            promotion = None
    if promotion is not None:
        print(json.dumps({"promotionId": promotion, "error": None}), flush=True)
""")


@pytest.fixture
def solve_worker(tmp_path, monkeypatch):
    """A _SolveWorker on a fake worker process; `.starts` counts its processes."""
    real_popen = subprocess.Popen
    subject = service._SolveWorker(tmp_path / "worker")
    subject.starts = 0

    def popen(_command, **kwargs):
        subject.starts += 1
        subject.env = kwargs["env"]
        return real_popen([sys.executable, "-c", _FAKE_WORKER], **kwargs)

    monkeypatch.setattr(service.subprocess, "Popen", popen)
    yield subject
    subject.stop()


def test_one_process_answers_every_request(solve_worker):
    assert json.loads(solve_worker.request({"n": 1})) == [{"n": 1}]
    assert json.loads(solve_worker.request({"n": 2})) == [{"n": 2}]
    assert solve_worker.starts == 1


def test_pending_catalog_promotion_releases_the_solve_slot(solve_worker, monkeypatch):
    from types import SimpleNamespace

    submitted = threading.Event()
    request = solve_worker.request

    def observe(payload, *, promotion=None):
        result = request(payload, promotion=promotion)
        if promotion is not None:
            submitted.set()
        return result

    monkeypatch.setattr(solve_worker, "request", observe)
    monkeypatch.setattr(runtime(), "worker", solve_worker)
    monkeypatch.setattr(runtime(), "limit", 1)
    monkeypatch.setattr(service, "_SOLVE_TIMEOUT_S", 3)
    catalog = SimpleNamespace(uploaded=False, wait_for_promotion=True, worker_payload=lambda: {"n": 1})
    optimize = SimpleNamespace(uploaded=False, wait_for_promotion=False, worker_payload=lambda: {"n": 2})

    with ThreadPoolExecutor(max_workers=1) as threads:
        catalog_result = threads.submit(solves._run_solve, catalog)
        assert submitted.wait(timeout=2)
        assert not catalog_result.done()
        assert json.loads(solves._run_solve(optimize)) == [{"n": 2}]
        assert json.loads(catalog_result.result(timeout=2)) == [{"n": 1, "promotionId": 0}]
    assert solve_worker.starts == 1


def test_a_failed_request_keeps_the_process(solve_worker):
    with pytest.raises(RuntimeError, match="bad chart"):
        solve_worker.request({"action": "fail"})
    assert json.loads(solve_worker.request({"n": 1})) == [{"n": 1}]
    assert solve_worker.starts == 1


@pytest.mark.parametrize(("action", "message"), [("lost-gpu", "GPU gone"), ("exit", "exited")])
def test_a_lost_process_fails_its_request_and_the_next_one_starts_fresh(solve_worker, action, message):
    with pytest.raises(RuntimeError, match=message):
        solve_worker.request({"action": action})
    assert json.loads(solve_worker.request({"n": 1})) == [{"n": 1}]
    assert solve_worker.starts == 2


@pytest.mark.parametrize("restart", [False, True])
def test_worker_drains_catalog_promotions_on_shutdown_and_reported_gpu_failure(solve_worker, restart):
    from concurrent.futures import Future

    promotion = Future()
    solve_worker.request({"n": 1}, promotion=promotion)
    assert not promotion.done()
    if restart:
        with pytest.raises(RuntimeError, match="GPU gone"):
            solve_worker.request({"action": "lost-gpu"})
    else:
        solve_worker.stop()
    assert promotion.result(timeout=2) is None


def test_stray_output_is_not_an_answer(solve_worker):
    assert json.loads(solve_worker.request({"action": "noise", "n": 1})) == [{"action": "noise", "n": 1}]


def test_a_solve_past_the_timeout_kills_the_process(solve_worker, monkeypatch):
    monkeypatch.setattr(service, "_SOLVE_TIMEOUT_S", 0.5)
    with pytest.raises(RuntimeError, match="timed out"):
        solve_worker.request({"action": "hang"})
    assert json.loads(solve_worker.request({"n": 1})) == [{"n": 1}]
    assert solve_worker.starts == 2


def test_stop_twice_is_stop_once(solve_worker):
    solve_worker.request({"n": 1})
    solve_worker.stop()
    solve_worker.stop()
    assert solve_worker._proc is None


def test_each_worker_has_its_own_result_database_and_frontier_caches_when_asked(solve_worker, tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("TIMELINE_FRONTIER_CACHE_DIR", "/shared/timeline")
    monkeypatch.setenv("FG_RESPONSE_FRONTIER_CACHE_DIR", "/shared/fg")
    solve_worker.request({"n": 1})
    assert solve_worker.env["EVOLUTION_DB_PATH"] == str(tmp_path / "worker" / "bin" / "service_result.db")
    assert solve_worker.env["TIMELINE_FRONTIER_CACHE_DIR"] == str(Path("/shared/timeline"))

    uploaded = service._SolveWorker(tmp_path / "upload", frontier_root=tmp_path / "upload")
    uploaded.starts = 0
    env = uploaded._frontier_env()
    assert env == {
        "TIMELINE_FRONTIER_CACHE_DIR": str(tmp_path / "upload" / "timeline"),
        "FG_RESPONSE_FRONTIER_CACHE_DIR": str(tmp_path / "upload" / "fg"),
    }


def _quiet_startup(monkeypatch, events: list[str] | None = None) -> None:
    import gear_optimizer.cli as cli
    import gear_optimizer.core.logging_config as logging_config

    def note(name: str):
        return lambda: None if events is None else events.append(name)

    monkeypatch.setattr(worker, "make_process_background_only", note("background"))
    monkeypatch.setattr(worker, "reassert_process_background_only", note("reassert"))
    monkeypatch.setattr(logging_config, "configure_default_logging", note("logging"))
    monkeypatch.setattr(cli, "apply_service_frontier_threads", note("frontier_threads"))
    monkeypatch.setattr(sys, "__stdout__", sys.__stdout__)  # the worker keeps its own stdout from everything else


def test_the_worker_marks_itself_a_daemon_before_native_startup(monkeypatch):
    events: list[str] = []
    _quiet_startup(monkeypatch, events)
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO()))
    assert worker.main() == 0
    assert events == ["background", "logging", "frontier_threads", "reassert"]


def _read_frames(out):
    for line in out.getvalue().splitlines():
        header, _, data = line.partition(b"\t")
        answer = json.loads(header)
        if "promotionId" not in answer:
            assert answer.pop("id") == 9
        yield answer | (json.loads(data) if data else {})


def _serve(monkeypatch, failures: list) -> tuple[list[dict], int]:
    """worker.main over one request per entry of `failures` (the exception that request's solve raises, or None).
    Returns the protocol answers and the number of solves."""
    _quiet_startup(monkeypatch)
    from gear_optimizer.gpu import executor as gpu_executor

    solves: list[dict] = []
    starts: list[int] = []

    def solve(request, _executor, *, search_lock):
        failure = failures[len(solves)]
        solves.append(request)
        if failure is not None:
            raise failure
        return {"loadouts": [{"score": 1}]}, None

    monkeypatch.setattr(worker, "solve", solve)
    monkeypatch.setattr(gpu_executor, "start_gpu_executor", lambda: starts.append(1) or SimpleNamespace(wait_ready=lambda: None))
    line = json.dumps({"id": 9, "uploaded": True, "chartText": "c", "songName": "Song"}) + "\n"
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO((line * len(failures)).encode())))
    out = io.BytesIO()
    monkeypatch.setattr(worker.sys, "stdout", SimpleNamespace(buffer=out))
    assert worker.main() == 0
    assert len(starts) == min(1, len(failures))
    return list(_read_frames(out)), len(solves)


def test_a_failed_request_is_answered_and_the_worker_keeps_serving(monkeypatch):
    answers, solves = _serve(monkeypatch, [ValueError("bad chart"), None])
    assert answers == [
        {"ok": False, "error": "ValueError: bad chart", "restart": False},
        {"ok": True, "loadouts": [{"score": 1}]},
    ]
    assert solves == 2


def test_chart_error_text_cannot_stop_the_shared_worker(monkeypatch):
    answers, solves = _serve(monkeypatch, [ValueError("invalid chart field: device lost"), None])
    assert answers[0]["restart"] is False
    assert answers[1]["ok"] is True
    assert solves == 2


@pytest.mark.parametrize("failure", [
    GpuServiceTimeoutError("GPU service request timed out"),
    GpuFatalError("Vulkan: VK_ERROR_DEVICE_LOST (device lost)"),
])
def test_a_request_that_lost_the_gpu_ends_the_worker(monkeypatch, failure):
    answers, solves = _serve(monkeypatch, [failure, None])
    assert [answer["restart"] for answer in answers] == [True]
    assert solves == 1


def test_past_the_memory_guard_the_worker_exits_after_answering(monkeypatch):
    monkeypatch.setattr(worker, "memory_release_requested", lambda: True)
    answers, solves = _serve(monkeypatch, [None, None])
    assert answers == [{"ok": True, "restart": True, "loadouts": [{"score": 1}]}]
    assert solves == 1


def test_background_promoter_retries_transient_sqlite_lock_and_counts_success(monkeypatch):
    import sqlite3

    calls: list[str] = []

    def fake_promote(_encoded, _target, _mode, song, _tier):
        calls.append(song)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(worker.db, "promote_rows", fake_promote)
    promoter = worker._BackgroundPromoter(maxsize=4, retry_delays=(0.0, 0.0))
    promoter.enqueue([], "db.sqlite", "precise", "LockedSong", "T5")
    promoter.drain()
    assert calls == ["LockedSong", "LockedSong", "LockedSong"]
    assert promoter.stats() == {"pending": 0, "succeeded": 1, "failed": 0}


def test_background_promoter_counts_permanent_failures_and_keeps_draining(monkeypatch):
    import sqlite3

    calls: list[str] = []

    def fake_promote(_encoded, _target, _mode, song, _tier):
        calls.append(song)
        if song == "AlwaysLocked":
            raise sqlite3.OperationalError("database is locked")
        if song == "ReadOnly":
            raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(worker.db, "promote_rows", fake_promote)
    promoter = worker._BackgroundPromoter(maxsize=4, retry_delays=(0.0, 0.0))
    promoter.enqueue([], "db.sqlite", "precise", "AlwaysLocked", "T5")
    promoter.enqueue([], "db.sqlite", "precise", "ReadOnly", "T5")
    promoter.enqueue([], "db.sqlite", "precise", "Healthy", "T5")
    promoter.drain()
    assert calls == ["AlwaysLocked", "AlwaysLocked", "AlwaysLocked", "ReadOnly", "Healthy"]
    assert promoter.stats() == {"pending": 0, "succeeded": 1, "failed": 2}


def test_background_promoter_uses_bounded_queue():
    promoter = worker._BackgroundPromoter()
    try:
        assert promoter._queue.maxsize == worker._PROMOTE_QUEUE_MAXSIZE
    finally:
        promoter.drain()


def test_a_waiting_catalog_build_is_answered_as_failed_when_the_sqlite_write_fails(monkeypatch):
    import sqlite3

    _quiet_startup(monkeypatch)
    from gear_optimizer.gpu import executor as gpu_executor

    def solve(_request, _executor, *, search_lock):
        return {"loadouts": [{"score": 1}]}, ([], "db.sqlite", "precise", "Song", "T5")

    def fail_write(_encoded, _target, _mode, _song, _tier):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(worker, "solve", solve)
    monkeypatch.setattr(worker.db, "promote_rows", fail_write)
    monkeypatch.setattr(gpu_executor, "start_gpu_executor", lambda: SimpleNamespace(wait_ready=lambda: None))
    line = json.dumps({"id": 9, "uploaded": True, "chartText": "c", "songName": "Song", "promotionId": 7}) + "\n"
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(line.encode())))
    out = io.BytesIO()
    monkeypatch.setattr(worker.sys, "stdout", SimpleNamespace(buffer=out))

    assert worker.main() == 0
    answer, promotion = list(_read_frames(out))
    assert answer["ok"] is True
    assert promotion == {"promotionId": 7, "error": "catalog promotion failed for Song (precise)"}


def test_a_waiting_catalog_build_is_answered_after_the_sqlite_commit(monkeypatch):
    _quiet_startup(monkeypatch)
    from gear_optimizer.gpu import executor as gpu_executor

    def solve(_request, _executor, *, search_lock):
        return {"loadouts": [{"score": 1}]}, ([], "db.sqlite", "precise", "Song", "T5")

    writes: list[str] = []
    monkeypatch.setattr(worker, "solve", solve)
    monkeypatch.setattr(worker.db, "promote_rows", lambda *_args: writes.append("committed"))
    monkeypatch.setattr(gpu_executor, "start_gpu_executor", lambda: SimpleNamespace(wait_ready=lambda: None))
    line = json.dumps({"id": 9, "uploaded": True, "chartText": "c", "songName": "Song", "promotionId": 7}) + "\n"
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(line.encode())))
    out = io.BytesIO()
    monkeypatch.setattr(worker.sys, "stdout", SimpleNamespace(buffer=out))

    assert worker.main() == 0
    assert writes == ["committed"]
    assert list(_read_frames(out)) == [
        {"ok": True, "loadouts": [{"score": 1}]}, {"promotionId": 7, "error": None}
    ]


def test_a_full_promotion_queue_cannot_stall_the_solve_loop(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow_write(_encoded, _target, _mode, song, _tier):
        if song == "first":
            started.set()
            assert release.wait(timeout=5.0)

    monkeypatch.setattr(worker.db, "promote_rows", slow_write)
    promoter = worker._BackgroundPromoter(maxsize=1, retry_delays=(0.0,))
    try:
        first = promoter.enqueue([], "db.sqlite", "precise", "first", "T5")
        assert started.wait(timeout=5.0)
        second = promoter.enqueue([], "db.sqlite", "precise", "second", "T5")

        handed_off: list[object] = []

        def enqueue_third():
            handed_off.append(promoter.enqueue([], "db.sqlite", "precise", "third", "T5"))

        thread = threading.Thread(target=enqueue_third)
        thread.start()
        thread.join(timeout=1.0)
        assert not thread.is_alive(), "a full promotion queue blocked the handoff"
        (third,) = handed_off
        with pytest.raises(RuntimeError, match="promotion queue is full"):
            third.result()
    finally:
        release.set()
        promoter.drain()
    assert first.result() is None and second.result() is None


def test_the_next_reply_can_arrive_first_without_decoding_the_body(solve_worker):
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(solve_worker.request, {"action": "defer"})
        # Wait for registration under the worker lock, so the deferred request goes first.
        for _ in range(200):
            with solve_worker._lock:
                if solve_worker._pending:
                    break
            threading.Event().wait(0.01)
        assert solve_worker.request({"n": 2}) == b'[{"n": 2}]'
        assert first.result(timeout=2) == b'[{"action": "defer"}]'

def test_official_result_can_pass_a_cold_upload(monkeypatch):
    _quiet_startup(monkeypatch)
    from gear_optimizer.gpu import executor as gpu_executor

    ready, building, official = threading.Event(), threading.Event(), threading.Event()

    class Replies(io.BytesIO):
        def write(self, frame):
            result = super().write(frame)
            if json.loads(frame.partition(b"\t")[0])["id"] == 2:
                official.set()
            return result

    def solve(request, _executor, *, search_lock):
        assert ready.is_set()
        if request["uploaded"]:
            building.set()
            assert official.wait(5)
        else:
            assert building.wait(5)
        return {"jobId": request["id"]}, None

    monkeypatch.setattr(worker, "solve", solve)
    monkeypatch.setattr(gpu_executor, "start_gpu_executor", lambda: SimpleNamespace(wait_ready=ready.set))
    requests = b'{"id":1,"uploaded":true}\n{"id":2,"uploaded":false}\n'
    out = Replies()
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(requests)))
    monkeypatch.setattr(worker.sys, "stdout", SimpleNamespace(buffer=out))
    assert worker.main() == 0
    assert [json.loads(line.partition(b"\t")[2]) for line in out.getvalue().splitlines()] == [{"jobId": 2}, {"jobId": 1}]
