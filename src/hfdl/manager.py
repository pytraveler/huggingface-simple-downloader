"""The queue: N files at a time, one progress figure for all of them.

Everything in here runs on worker threads and nothing in here touches tkinter.
The window polls `snapshot()` on a timer and drains `events`; that is the whole
contract between the two halves, and it is the reason the GUI cannot be wedged
by a stalled socket.

Two measurements are less obvious than they look.

**Resumed bytes count towards done, but not towards speed.** A file that is
already 80% on disk starts at 80% - anything else makes the bar jump backwards
on a resume - but those bytes did not come down the wire just now, so they are
kept out of the rate. Hence `done` (absolute, per file) and `_moved` (what this
run actually transferred) are separate counters.

**The rate is measured over a window, not since the start.** Five seconds is
short enough to react when a mirror slows down and long enough not to flicker
between chunks. Averaging since the start would keep quoting a speed from ten
minutes ago, and an ETA built on it would be wrong in the one direction that
annoys people - optimistic.
"""

from __future__ import annotations

import copy
import queue
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from . import i18n, transfer
from .fmt import human_size
from .hub import make_client
from .i18n import Failure, Text

PENDING = "pending"
RUNNING = "running"
DONE = "done"
SKIPPED = "skipped"
FAILED = "failed"
CANCELLED = "cancelled"
REMOVING = "removing"
REMOVED = "removed"

RATE_WINDOW = 5.0
SAMPLE_EVERY = 0.35
CANCEL_GRACE = 10.0


@dataclass
class Job:
    """One file, its destination, and how far along it is."""

    path: str
    rel: str
    url: str
    dest: Path
    size: int | None = None

    done: int = 0
    total: int | None = None
    state: str = PENDING
    error: Text | None = None
    speed: float = 0.0
    resumed_from: int = 0

    mark_at: float = field(default=0.0, repr=False)
    mark_done: int = field(default=0, repr=False)
    prev_done: int = field(default=0, repr=False)
    sha256_url: str = ""
    cancel_at: float | None = field(default=None, init=False, repr=False)

    @property
    def name(self) -> str:
        return self.rel.replace("\\", "/").rsplit("/", 1)[-1]


@dataclass(frozen=True)
class Snapshot:
    """What the window draws. A copy, so nothing changes mid-repaint."""

    jobs: tuple[Job, ...] = ()
    running: bool = False
    paused: bool = False
    total_bytes: int = 0
    done_bytes: int = 0
    speed: float = 0.0
    eta: float | None = None
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def fraction(self) -> float:
        return min(1.0, self.done_bytes / self.total_bytes) if self.total_bytes else 0.0


class Manager:
    """Runs a list of `Job`s across a few threads until they are all finished."""

    def __init__(
        self, token: str = "", threads: int = 3, retries: int = 5, verify: bool = True
    ) -> None:
        self.token = token
        self.threads = max(1, threads)
        self.retries = retries
        self.verify = verify
        self.events: queue.Queue[Text] = queue.Queue()

        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        self._pending: deque[Job] = deque()
        self._controls: dict[str, transfer.Control] = {}
        self._selected: set[str] = set()
        self._samples: deque[tuple[float, int]] = deque()
        self._moved = 0
        self._last_sample = 0.0
        self._alive = 0
        self._running = False
        self._paused = False
        self._stopping = False

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def start(self, jobs: list[Job]) -> None:
        """Begin. Raises `Failure` before starting anything if the disk is too small."""
        if not jobs:
            return
        with self._lock:
            if self._running:
                return
            self._check_space(jobs)
            self._jobs.clear()
            self._selected = {job.path for job in jobs}
            self._paused = self._stopping = False
            self._samples.clear()
            self._moved = 0
            self._last_sample = 0.0
            self._enqueue(jobs)

    def select(self, paths: set[str], new_jobs: list[Job]) -> None:
        """Apply file-list check marks to the current batch."""
        with self._lock:
            if self._stopping or not self._jobs:
                return
            self._selected = paths
            deadline = transfer.now() + CANCEL_GRACE
            for job in self._jobs.values():
                if job.path in paths:
                    job.cancel_at = None
                elif job.state in (PENDING, RUNNING) and job.cancel_at is None:
                    job.cancel_at = deadline

            additions = [job for job in new_jobs if job.path not in self._jobs]
            additions += [
                job for job in self._jobs.values()
                if job.state == REMOVED and job.path in paths and job.path not in self._controls
            ]
            if additions:
                self._check_space(additions, include_queue=True)
                self._enqueue(additions)
                self.events.put(i18n.MSG_ADDED.fmt(n=len(additions)))

    def cancel_due(self) -> None:
        moment = transfer.now()
        with self._lock:
            removed_pending = False
            for job in self._jobs.values():
                if job.cancel_at is None or job.cancel_at > moment:
                    continue
                job.cancel_at = None
                if job.state == PENDING:
                    self._remove(job)
                    removed_pending = True
                elif job.state == RUNNING:
                    job.state = REMOVING
                    self._controls[job.path].stop()
            if removed_pending:
                self._pending = deque(job for job in self._pending if job.state == PENDING)

    def _check_space(self, jobs: list[Job], *, include_queue: bool = False) -> None:
        needed = sum(
            max(0, job.size - transfer.measure(job.dest, job.size)[0])
            for job in jobs if job.size
        )
        if include_queue:
            needed += sum(
                max(0, (job.size or 0) - job.done)
                for job in self._jobs.values() if job.state in (RUNNING, PENDING)
            )
        transfer.check_space(jobs[0].dest.parent, needed)

    def _enqueue(self, jobs: list[Job]) -> None:
        for job in jobs:
            job.state = PENDING
            self._jobs[job.path] = job
            self._pending.append(job)
        self._running = True
        self._launch_workers()

    def _launch_workers(self) -> None:
        count = min(self.threads - self._alive, len(self._pending))
        self._alive += count
        for _ in range(count):
            threading.Thread(target=self._work, name="hfdl-download", daemon=True).start()

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            for control in self._controls.values():
                control.pause()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            for control in self._controls.values():
                control.resume()

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            self._paused = False
            for control in self._controls.values():
                control.stop()
            for job in self._pending:
                job.state = CANCELLED
            self._pending.clear()
            for job in self._jobs.values():
                job.cancel_at = None

    def snapshot(self) -> Snapshot:
        with self._lock:
            jobs = tuple(copy.copy(job) for job in self._jobs.values())
            speed = self._rate()
            running = self._running
            paused = self._paused
        displayed = [job for job in jobs if job.state != REMOVED]
        total = sum(job.size or job.total or 0 for job in displayed)
        done = sum(min(job.done, job.size) if job.size else job.done for job in displayed)
        counts: dict[str, int] = {}
        for job in jobs:
            counts[job.state] = counts.get(job.state, 0) + 1
        left = max(0, total - done)
        return Snapshot(
            jobs=jobs,
            running=running,
            paused=paused,
            total_bytes=total,
            done_bytes=done,
            speed=speed,
            eta=(left / speed) if speed > 0 and left else (0.0 if not left else None),
            counts=counts,
        )

    def _work(self) -> None:
        try:
            client = make_client(verify=self.verify)
        except Exception as exc:
            with self._lock:
                while self._pending:
                    self._failure(self._pending.popleft(), i18n.ERR_NETWORK.fmt(err=exc))
            self._retire()
            return
        try:
            with client:
                while True:
                    with self._lock:
                        if not self._pending:
                            return
                        job = self._pending.popleft()
                        job.state = RUNNING
                        control = transfer.Control()
                        if self._paused:
                            control.pause()
                        self._controls[job.path] = control
                    try:
                        self._run_one(client, job, control)
                    finally:
                        with self._lock:
                            del self._controls[job.path]
                            if job.state == REMOVED and job.path in self._selected and not self._stopping:
                                self._enqueue([job])
        finally:
            self._retire()

    def _run_one(self, client: httpx.Client, job: Job, control: transfer.Control | None = None) -> None:
        control = control or transfer.Control()
        try:
            control.checkpoint()
            have, complete = transfer.measure(job.dest, job.size)
            with self._lock:
                if control.stopped:
                    raise transfer.Cancelled()
                if complete:
                    job.done = job.size or have
                    job.state = SKIPPED
                    job.cancel_at = None
                    self.events.put(i18n.MSG_SKIP_FILE.fmt(name=job.name))
                    return
                job.state = RUNNING
                job.done = job.prev_done = job.mark_done = have
                job.resumed_from = have
                job.mark_at = transfer.now()
            if have:
                self.events.put(i18n.MSG_RESUME_FILE.fmt(name=job.name, size=human_size(have)))
            result = transfer.fetch(
                client,
                job.url,
                job.dest,
                token=self.token,
                size=job.size,
                retries=self.retries,
                on_progress=lambda done, total, j=job: self._progress(j, done, total),
                control=control,
                calculate_sha256=bool(job.sha256_url),
            )
        except Exception as exc:
            with self._lock:
                if isinstance(exc, transfer.Cancelled) or control.stopped:
                    if job.state == REMOVING:
                        self._remove(job)
                    else:
                        job.state = CANCELLED
                        job.speed = 0.0
                else:
                    self._failure(job, exc.text if isinstance(exc, Failure) else i18n.ERR_NETWORK.fmt(err=exc))
            return

        if job.sha256_url:
            try:
                transfer.write_sha256_sidecar(result.path, job.sha256_url, result.local_sha256)
            except OSError as exc:
                self.events.put(i18n.WARN_SHA256_SIDECAR.fmt(
                    name=transfer.sha256_path(job.dest).name, err=exc
                ))

        with self._lock:
            job.state = DONE
            job.done = job.size or job.done
            job.speed = 0.0
            job.cancel_at = None
        self.events.put(i18n.MSG_DONE_FILE.fmt(name=job.name))

    def _progress(self, job: Job, done: int, total: int | None) -> None:
        moment = transfer.now()
        with self._lock:
            self._moved += max(0, done - job.prev_done)
            job.prev_done = done
            job.done = done
            if total:
                job.total = total
                if job.size is None:
                    job.size = total

            span = moment - job.mark_at
            if span >= SAMPLE_EVERY:
                instant = max(0, done - job.mark_done) / span
                job.speed = instant if job.speed <= 0 else job.speed * 0.6 + instant * 0.4
                job.mark_at, job.mark_done = moment, done

            if moment - self._last_sample >= SAMPLE_EVERY:
                self._last_sample = moment
                self._samples.append((moment, self._moved))
                while len(self._samples) > 2 and moment - self._samples[0][0] > RATE_WINDOW:
                    self._samples.popleft()

    def _rate(self) -> float:
        """Bytes per second over the sample window. The caller holds the lock."""
        if len(self._samples) < 2:
            return 0.0
        (first_at, first_b), (last_at, last_b) = self._samples[0], self._samples[-1]
        span = last_at - first_at
        return max(0.0, (last_b - first_b) / span) if span > 0 else 0.0

    def _failure(self, job: Job, error: Text) -> None:
        job.state = FAILED
        job.error = error
        job.speed = 0.0
        job.cancel_at = None
        self.events.put(i18n.MSG_FAIL_FILE.fmt(name=job.name, err=error.en))

    def _remove(self, job: Job) -> None:
        job.state = REMOVED
        job.speed = 0.0
        self.events.put(i18n.MSG_REMOVED.fmt(name=job.name))

    def _retire(self) -> None:
        """The last worker out reports the tally.

        Counted rather than probed with `is_alive()`: two workers finishing at
        once would each see the other still alive inside its own `finally`, and
        nobody would report.
        """
        with self._lock:
            self._alive -= 1
            if self._pending:
                self._launch_workers()
                return
            if self._alive > 0:
                return
            self._running = False
            self._paused = False
            self._samples.clear()
            jobs = self._jobs.values()
            if self._stopping:
                self.events.put(i18n.MSG_STOPPED)
            self.events.put(
                i18n.MSG_FINISHED.fmt(
                    ok=sum(1 for job in jobs if job.state == DONE),
                    skip=sum(1 for job in jobs if job.state == SKIPPED),
                    fail=sum(1 for job in jobs if job.state in (FAILED, CANCELLED)),
                )
            )
