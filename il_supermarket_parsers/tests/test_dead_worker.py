"""A worker that dies must fail only its own task, never hang the run (#175)."""

import os
import signal
import time

import pytest

from il_supermarket_parsers.utils.multi_processing import MultiProcessor, ProcessJob


@pytest.fixture(autouse=True)
def _fail_instead_of_hang():
    """Abort the test after 60 s: the bug under test is a run that never returns."""

    def _on_alarm(signum, frame):  # pylint: disable=unused-argument
        raise TimeoutError("execute() hung")

    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(60)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


# Each test job looks at its "action" argument and either works, raises,
# exits the process without reporting, kills itself, or sleeps.
class _Job(ProcessJob):
    def job(self, **kwargs):
        action = kwargs["action"]
        if action == "raise":
            raise ValueError("bad file")
        if action == "exit":
            os._exit(137)  # pylint: disable=protected-access
        if action == "sigkill":
            os.kill(os.getpid(), signal.SIGKILL)
        if action == "sleep":
            time.sleep(60)
        return True


class _Runner(MultiProcessor):
    def __init__(self, actions, **kwargs):
        super().__init__(**kwargs)
        self.actions = actions

    def task_to_execute(self):
        return _Job

    def get_arguments_list(self, limit=None):
        return [
            {"store_enum": f"CHAIN_{i}", "file_type": "PROMO_FULL_FILE", "action": a}
            for i, a in enumerate(self.actions)
        ]


@pytest.mark.parametrize("dying", ["exit", "sigkill"])
def test_dead_worker_fails_only_its_task(dying):
    """A process that exits or is SIGKILLed fails its task; others still run."""
    actions = ["ok", "ok", dying, "ok", "raise", "ok", "ok"]
    results = _Runner(actions, multiprocessing=3).execute()

    assert len(results) == len(actions)
    assert [r["status"] for r in results] == [
        True,
        True,
        False,
        True,
        False,
        True,
        True,
    ]
    assert "worker process died" in results[2]["error"]
    assert results[4]["error"] == "bad file"


def test_task_timeout_fails_slow_task_only():
    """With a timeout set, only the slow task is killed and failed."""
    actions = ["ok", "sleep", "ok", "ok"]
    started = time.monotonic()
    results = _Runner(actions, multiprocessing=2, task_timeout_seconds=2).execute()

    assert time.monotonic() - started < 30
    assert [r["status"] for r in results] == [True, False, True, True]
    assert "timed out" in results[1]["error"]


def test_timeout_is_off_by_default(monkeypatch):
    """No timeout unless PARSER_TASK_TIMEOUT_SECONDS is set."""
    monkeypatch.delenv("PARSER_TASK_TIMEOUT_SECONDS", raising=False)
    assert _Runner([]).task_timeout_seconds is None
    monkeypatch.setenv("PARSER_TASK_TIMEOUT_SECONDS", "90")
    assert _Runner([]).task_timeout_seconds == 90
