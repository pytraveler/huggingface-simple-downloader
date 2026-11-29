"""Queue changes while a worker is between chunks of an HTTP download."""

from threading import Event
from time import monotonic, sleep

import httpx

from hfdl import manager, transfer


def wait_until(condition):
    deadline = monotonic() + 3
    while not condition():
        assert monotonic() < deadline
        sleep(0.005)


def make_job(tmp_path, name):
    return manager.Job(name, name, f"https://huggingface.co/org/model/resolve/main/{name}",
                       tmp_path / name, transfer.CHUNK + 1)


class PausedStream(httpx.SyncByteStream):
    def __init__(self, started, release):
        self.started = started
        self.release = release

    def __iter__(self):
        yield b"x" * transfer.CHUNK
        self.started.set()
        assert self.release.wait(5)
        yield b"y"


def test_adds_a_file_and_cancels_active_and_waiting_files(tmp_path, monkeypatch):
    first = make_job(tmp_path, "active.bin")
    pending = make_job(tmp_path, "waiting.bin")
    added = make_job(tmp_path, "new.bin")
    started, release = Event(), Event()
    hits = []
    clock = [100.0]

    def respond(request):
        name = request.url.path.rsplit("/", 1)[1]
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(first.size)})
        hits.append(name)
        if name == first.path:
            return httpx.Response(200, stream=PausedStream(started, release))
        return httpx.Response(200, content=b"x" * transfer.CHUNK + b"y")

    monkeypatch.setattr(manager, "make_client", lambda **_: httpx.Client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(transfer, "now", lambda: clock[0])
    queue = manager.Manager(threads=1)
    queue.start([first, pending])
    try:
        assert started.wait(3)
        queue.select({added.path}, [added])
        clock[0] += manager.CANCEL_GRACE - 1
        queue.cancel_due()
        assert queue.snapshot().counts == {manager.RUNNING: 1, manager.PENDING: 2}

        queue.select({first.path, added.path}, [])
        clock[0] += 1
        queue.cancel_due()
        assert queue.snapshot().counts == {manager.RUNNING: 1, manager.PENDING: 1, manager.REMOVED: 1}

        queue.select({added.path}, [])
        clock[0] += manager.CANCEL_GRACE
        queue.cancel_due()
        assert queue.snapshot().counts[manager.REMOVING] == 1
    finally:
        release.set()
        wait_until(lambda: not queue.running)

    assert hits == [first.path, added.path]
    assert queue.snapshot().counts == {manager.REMOVED: 2, manager.DONE: 1}
    assert transfer.part_path(first.dest).stat().st_size == transfer.CHUNK
    assert not first.dest.exists()
    assert added.dest.stat().st_size == added.size
    assert queue.snapshot().fraction == 1


def test_rechecking_a_file_during_cancellation_resumes_it(tmp_path, monkeypatch):
    job = make_job(tmp_path, "active.bin")
    started, release = Event(), Event()
    ranges = []
    clock = [100.0]

    def respond(request):
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(job.size)})
        offset = request.headers.get("range")
        ranges.append(offset)
        if offset is None:
            return httpx.Response(200, stream=PausedStream(started, release))
        return httpx.Response(206, content=b"y")

    monkeypatch.setattr(manager, "make_client", lambda **_: httpx.Client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(transfer, "now", lambda: clock[0])
    queue = manager.Manager(threads=2)
    queue.start([job])
    try:
        assert started.wait(3)
        queue.select(set(), [])
        clock[0] += manager.CANCEL_GRACE
        queue.cancel_due()
        queue.select({job.path}, [])
        assert queue.snapshot().counts == {manager.REMOVING: 1}
    finally:
        release.set()
        wait_until(lambda: not queue.running)

    assert ranges == [None, f"bytes={transfer.CHUNK}-"]
    assert queue.snapshot().counts == {manager.DONE: 1}
    assert job.dest.read_bytes() == b"x" * transfer.CHUNK + b"y"
    assert not transfer.part_path(job.dest).exists()
