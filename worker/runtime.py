from __future__ import annotations

import inspect
import logging
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol

from shared.job_contract import AnnotationJobRequest
from shared.job_progress import JobProgressEvent
from shared.redact import redact_url_secrets
from worker import executor

NO_ANNOTATION_ERROR = "no_annotation_produced"
PERMANENT_ERROR_MARKERS = (
    "locus_schema_mismatch", "profile or organism", "name or locus", NO_ANNOTATION_ERROR,
)

log = logging.getLogger(__name__)

STALL_WARN_AFTER_SEC = 120.0
STALL_WARN_INTERVAL_SEC = 60.0


def execute_annotation_job(
    request_dict: dict[str, Any],
    *,
    job_id: str | None = None,
    on_progress=None,
) -> dict[str, Any]:
    """Validate a backend payload and execute it through the worker backend."""
    request = AnnotationJobRequest(**request_dict)
    return executor.run_annotation_job(request, job_id=job_id, on_progress=on_progress)


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    request: dict[str, Any]


class JobSource(Protocol):
    def claim_one(self) -> JobSpec | None: ...

    def on_complete(self, job_id: str, result: Any) -> None: ...

    def on_fail(self, job_id: str, error: str, retryable: bool) -> None: ...

    def is_exhausted(self) -> bool: ...

    def wait_or_sleep(self, timeout: float) -> None: ...


@dataclass
class ActiveJob:
    job_id: str
    started_at: float
    future: Future[Any] | None = None
    locus: str | None = None
    progress: JobProgressEvent | None = None


def _supports_kwarg(execute_fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(execute_fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    param = sig.parameters.get(name)
    if param is None:
        return False
    return param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _supports_job_id(execute_fn: Any) -> bool:
    return _supports_kwarg(execute_fn, "job_id")


def _supports_on_progress(execute_fn: Any) -> bool:
    return _supports_kwarg(execute_fn, "on_progress")


def _is_retryable(error_message: str) -> bool:
    return not any(marker in error_message for marker in PERMANENT_ERROR_MARKERS)


class WorkerRuntime:
    def __init__(
        self,
        *,
        config,
        fleet_config,
        job_source: JobSource,
        execute_fn,
        heartbeat_fn=None,
        collect_metrics: bool = False,
        metrics_collector=None,
    ) -> None:
        self._config = config
        self._fleet_config = fleet_config
        self._job_source = job_source
        self._execute_fn = execute_fn
        self._heartbeat_fn = heartbeat_fn
        self._collect_metrics = collect_metrics
        self._metrics_collector = metrics_collector

        self._max_slots = int(getattr(fleet_config, "max_slots", getattr(config, "max_slots", 0)))
        self._heartbeat_seconds = float(getattr(config, "heartbeat_seconds", 15))
        if self._heartbeat_seconds <= 0:
            self._heartbeat_seconds = 15.0

        self._pool = ThreadPoolExecutor(max_workers=max(1, self._max_slots))
        self._active_jobs: dict[str, ActiveJob] = {}
        self._cancelled_jobs: set[str] = set()
        self._jobs_lock = threading.Lock()
        self._jobs_completed = 0
        self._jobs_failed = 0

        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._shutdown_requested = threading.Event()

        self._execute_supports_job_id = _supports_job_id(execute_fn)
        self._execute_supports_on_progress = _supports_on_progress(execute_fn)

        self._stall_warn_after_sec = _float_env(
            "WORKER_STALL_WARN_AFTER_SEC",
            STALL_WARN_AFTER_SEC,
        )
        self._stall_warn_interval_sec = _float_env(
            "WORKER_STALL_WARN_INTERVAL_SEC",
            STALL_WARN_INTERVAL_SEC,
        )
        self._last_stall_warn_at = 0.0

    @property
    def active_jobs(self) -> dict[str, ActiveJob]:
        return self._active_jobs

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested.is_set()

    def free_slots(self) -> int:
        with self._jobs_lock:
            return max(0, self._max_slots - len(self._active_jobs))

    def snapshot(self) -> dict[str, Any]:
        with self._jobs_lock:
            now = time.monotonic()
            active = []
            for job_id, job in self._active_jobs.items():
                progress = None
                if job.progress is not None:
                    progress = job.progress.model_dump(exclude_none=True)
                active.append(
                    {
                        "job_id": job_id,
                        "locus": job.locus,
                        "elapsed_s": max(0.0, now - job.started_at),
                        "progress": progress,
                    }
                )
            jobs_total = None
            for attr in ("jobs_submitted", "jobs_total"):
                value = getattr(self._job_source, attr, None)
                if isinstance(value, int):
                    jobs_total = value
                    break
            return {
                "jobs_completed": self._jobs_completed,
                "jobs_failed": self._jobs_failed,
                "jobs_total": jobs_total,
                "active": active,
            }

    def _on_job_progress(self, job_id: str, event: JobProgressEvent) -> None:
        with self._jobs_lock:
            active = self._active_jobs.get(job_id)
            if active is not None:
                active.progress = event

    def cancel_job(self, job_id: str) -> None:
        """Stop a backend-cancelled job. Its slot frees once the subprocess
        exits, and neither `on_complete` nor `on_fail` is reported for it."""
        with self._jobs_lock:
            if job_id not in self._active_jobs or job_id in self._cancelled_jobs:
                return
            self._cancelled_jobs.add(job_id)
        log.info("Cancelling job %s", job_id)
        if not executor.terminate_job(job_id):
            log.warning(
                "Cancelled job %s has no subprocess to stop (in-process execution?); "
                "it will run to the end and its result will be discarded",
                job_id,
            )

    def request_shutdown(self) -> None:
        self._shutdown_requested.set()
        executor.terminate_active_jobs()

    def run(self) -> dict[str, Any] | None:
        try:
            executor.prepare_cache_dir()
        except OSError as exc:
            log.warning("Could not prepare paper cache dir before jobs: %s", exc)
        self._start_heartbeat_thread()
        self._emit_heartbeat()
        if self._collect_metrics:
            self._metrics_begin()
        try:
            while not self._done():
                if self._shutdown_requested.is_set():
                    executor.terminate_active_jobs()
                self._reap_finished()
                if not self._shutdown_requested.is_set():
                    self._claim_to_capacity()
                self._maybe_warn_stalled_jobs()
                if self._done():
                    break
                self._job_source.wait_or_sleep(timeout=0.1)
            self._reap_finished()
            return self._maybe_build_report()
        finally:
            if self._collect_metrics:
                self._metrics_end()
            self._stop_heartbeat_thread()
            if self._shutdown_requested.is_set():
                executor.terminate_active_jobs()
                self._pool.shutdown(wait=False, cancel_futures=True)
            else:
                self._pool.shutdown(wait=True)

    def _done(self) -> bool:
        if self._active_jobs:
            return False
        if self._shutdown_requested.is_set():
            return True
        return self._job_source.is_exhausted()

    def _claim_to_capacity(self) -> None:
        while self.free_slots() > 0:
            job = self._job_source.claim_one()
            if job is None:
                return
            self._start_job(job)

    def _start_job(self, job: JobSpec) -> None:
        locus = job.request.get("locus") or job.request.get("name") or "?"
        log.info("Started job %s (locus=%s)", job.job_id, locus)
        # Register the job before submitting it to the pool so that an
        # on_progress callback invoked immediately after the worker thread
        # starts can never find _active_jobs missing the entry (see
        # _on_job_progress). The lock is only held for the dict insert, not
        # across the submit() call, so it cannot deadlock with
        # _on_job_progress's own brief lock acquisition.
        active = ActiveJob(
            job_id=job.job_id,
            started_at=time.monotonic(),
            locus=locus,
        )
        with self._jobs_lock:
            self._active_jobs[job.job_id] = active
        active.future = self._pool.submit(self._execute, job)

    def _execute(self, job: JobSpec) -> Any:
        kwargs: dict[str, Any] = {}
        if self._execute_supports_job_id:
            kwargs["job_id"] = job.job_id
        if self._execute_supports_on_progress:
            kwargs["on_progress"] = lambda event: self._on_job_progress(job.job_id, event)
        if kwargs:
            return self._execute_fn(job.request, **kwargs)
        return self._execute_fn(job.request)

    def _reap_finished(self) -> None:
        finished: list[tuple[str, Future[Any]]] = []
        with self._jobs_lock:
            for job_id, active in self._active_jobs.items():
                if active.future is not None and active.future.done():
                    finished.append((job_id, active.future))

        for job_id, future in finished:
            with self._jobs_lock:
                active = self._active_jobs.pop(job_id, None)
                cancelled = job_id in self._cancelled_jobs
                self._cancelled_jobs.discard(job_id)
            wall_ms = 0
            if active is not None:
                wall_ms = max(0, int((time.monotonic() - active.started_at) * 1000))
            if cancelled:
                log.info("Stopped cancelled job %s after %dms", job_id, wall_ms)
                on_cancelled = getattr(self._job_source, "on_cancelled", None)
                if callable(on_cancelled):
                    on_cancelled(job_id)
                continue
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 - report all execution errors.
                error = redact_url_secrets(str(exc))
                log.warning("Failed job %s after %dms: %s", job_id, wall_ms, error)
                self._job_source.on_fail(job_id, error, _is_retryable(error))
                with self._jobs_lock:
                    self._jobs_failed += 1
                self._metrics_record_job_done(job_id, wall_ms=wall_ms, failed=True)
            else:
                if not isinstance(result, dict):
                    # The annotator returns None when no section survived
                    # filtering (nothing to aggregate). Reporting that as a
                    # completion sends result=null, which the backend rejects
                    # with 422; fail the job with a readable reason instead.
                    error = (
                        f"{NO_ANNOTATION_ERROR}: the pipeline finished without an "
                        "annotation (no usable section evidence after filtering)"
                    )
                    log.warning("Failed job %s after %dms: %s", job_id, wall_ms, error)
                    self._report_failure(job_id, error, retryable=False)
                    self._metrics_record_job_done(job_id, wall_ms=wall_ms, failed=True)
                    continue
                log.info("Completed job %s in %dms", job_id, wall_ms)
                try:
                    self._job_source.on_complete(job_id, result)
                except Exception as exc:  # noqa: BLE001 - never let one job kill the worker.
                    error = redact_url_secrets(f"backend rejected completion: {exc}")
                    log.error("Could not complete job %s: %s", job_id, error)
                    self._report_failure(job_id, error, retryable=False)
                    self._metrics_record_job_done(job_id, wall_ms=wall_ms, failed=True)
                    continue
                with self._jobs_lock:
                    self._jobs_completed += 1
                self._metrics_record_job_done(job_id, wall_ms=wall_ms, failed=False)

    def _report_failure(self, job_id: str, error: str, *, retryable: bool) -> None:
        try:
            self._job_source.on_fail(job_id, error, retryable)
        except Exception as exc:  # noqa: BLE001 - lease expiry will requeue it.
            log.error("Could not report failure for job %s: %s", job_id, exc)
        with self._jobs_lock:
            self._jobs_failed += 1

    def _maybe_warn_stalled_jobs(self) -> None:
        if not self._active_jobs:
            return
        now = time.monotonic()
        if now - self._last_stall_warn_at < self._stall_warn_interval_sec:
            return

        stalled: list[tuple[str, int]] = []
        for job_id, active in self._active_jobs.items():
            elapsed_sec = max(0, int(now - active.started_at))
            if elapsed_sec >= self._stall_warn_after_sec:
                stalled.append((job_id, elapsed_sec))

        if not stalled:
            return

        self._last_stall_warn_at = now
        summary = ", ".join(f"{job_id} ({elapsed}s)" for job_id, elapsed in stalled)
        log.warning(
            "Still waiting on %d job(s): %s. Check router dispatch/chat logs. "
            "If Ollama vanished from top, look for 'Ollama server ... exited unexpectedly'.",
            len(stalled),
            summary,
        )

    def _start_heartbeat_thread(self) -> None:
        if self._heartbeat_fn is None:
            return
        if self._heartbeat_thread is not None:
            return

        def _loop() -> None:
            while not self._heartbeat_stop.wait(self._heartbeat_seconds):
                self._emit_heartbeat()

        self._heartbeat_thread = threading.Thread(
            target=_loop,
            name="worker-runtime-heartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def _stop_heartbeat_thread(self) -> None:
        self._heartbeat_stop.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=5)

    def _emit_heartbeat(self) -> None:
        if self._heartbeat_fn is None:
            return
        try:
            self._heartbeat_fn(active_jobs=len(self._active_jobs), free_slots=self.free_slots())
        except Exception:
            # Runtime should continue processing jobs if heartbeat fails.
            return

    def _metrics_begin(self) -> None:
        if self._metrics_collector is None:
            return
        self._metrics_collector.begin_batch()

    def _metrics_end(self) -> None:
        if self._metrics_collector is None:
            return
        self._metrics_collector.end_batch()

    def _metrics_record_job_done(self, job_id: str, *, wall_ms: int, failed: bool) -> None:
        if not self._collect_metrics:
            return
        if self._metrics_collector is None:
            return
        self._metrics_collector.record_job_done(job_id, wall_ms=wall_ms, failed=failed)

    def _maybe_build_report(self) -> dict[str, Any] | None:
        build_report = getattr(self._job_source, "build_report", None)
        if callable(build_report):
            return build_report()
        return None

