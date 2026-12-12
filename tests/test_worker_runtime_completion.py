"""Regression: a job that ends without an annotation must not crash the worker.

The annotator returns None when nothing survives section filtering. The
worker used to POST result=null, get a 422 from the backend, and die with the
job still leased (it was later requeued and its work lost).
"""

import time
from types import SimpleNamespace

import httpx


from worker.runtime import NO_ANNOTATION_ERROR, JobSpec, WorkerRuntime


class _Source:
    def __init__(self, jobs, *, reject_complete=False):
        self._jobs = list(jobs)
        self.completed = []
        self.failed = []
        self._reject_complete = reject_complete

    def claim_one(self):
        return self._jobs.pop(0) if self._jobs else None

    def on_complete(self, job_id, result):
        if self._reject_complete:
            request = httpx.Request("POST", f"http://backend/jobs/{job_id}/complete")
            response = httpx.Response(422, request=request)
            raise httpx.HTTPStatusError("422", request=request, response=response)
        self.completed.append((job_id, result))

    def on_fail(self, job_id, error, retryable):
        self.failed.append((job_id, error, retryable))

    def is_exhausted(self):
        return not self._jobs

    def wait_or_sleep(self, timeout):
        time.sleep(min(timeout, 0.01))


def _run(source, execute):
    WorkerRuntime(
        config=SimpleNamespace(max_slots=1, heartbeat_seconds=15),
        fleet_config=SimpleNamespace(max_slots=1),
        job_source=source,
        execute_fn=execute,
    ).run()


def test_none_result_fails_job_permanently_instead_of_completing():
    source = _Source([JobSpec(job_id="j1", request={"locus": "TcYC6_0047790"})])
    _run(source, lambda request: None)
    assert source.completed == []
    assert len(source.failed) == 1
    job_id, error, retryable = source.failed[0]
    assert job_id == "j1"
    assert NO_ANNOTATION_ERROR in error
    assert retryable is False


def test_rejected_completion_is_reported_and_worker_keeps_running():
    source = _Source(
        [
            JobSpec(job_id="j1", request={"locus": "Rv0001"}),
            JobSpec(job_id="j2", request={"locus": "Rv0002"}),
        ],
        reject_complete=True,
    )
    _run(source, lambda request: {"annotation": {"gene_id": request["locus"]}})
    assert [job_id for job_id, _error, _retry in source.failed] == ["j1", "j2"]
    assert all("backend rejected completion" in error for _id, error, _r in source.failed)


def test_dict_result_still_completes():
    source = _Source([JobSpec(job_id="j1", request={"locus": "Rv0001"})])
    _run(source, lambda request: {"annotation": {"gene_id": "Rv0001"}})
    assert source.completed == [("j1", {"annotation": {"gene_id": "Rv0001"}})]
    assert source.failed == []
