import pytest

from time import sleep, monotonic
from random import seed, uniform, randint, choice
from os import environ
from sys import path
from re import search
from pathlib import Path
from queue import Queue
from threading import Event, Semaphore, Lock, Thread
from unittest import mock
from unittest.mock import Mock


# The orchestrator reads several env vars at import time via environ[...], so set them before importing it
_REQUIRED_ENV_DEFAULTS = {
    "GH_CLIENT_ID": "test-id",
    "GH_APP_PRIVATE_KEY": "test-key",
    "GH_APP_OWNER": "test-owner",
    "GH_DOWNSTREAM_WORKFLOW_FILE": "downstream.yml",
    "POLLING_INTERVAL_SECONDS": "1",
    "RUN_TIMEOUT_MINUTES": "20",
    "TOTAL_TIMEOUT_MINUTES": "190",
    "MAX_CONCURRENT_WORKFLOWS": "1",
    "GITHUB_REF_NAME": "main",
}
for _key, _value in _REQUIRED_ENV_DEFAULTS.items():
    environ.setdefault(_key, _value)

# Make the directory that contains main.py importable
path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as orchestrator  # noqa: E402

orchestrator.stop.set()

_MOCK_SLEEP = sleep  # captured before any module monkey patching

# --- Fixtures & Mocks ---


@pytest.fixture(autouse=True)
def reset_orchestrator_state(monkeypatch):
    monkeypatch.setattr(orchestrator, "pending", Queue())
    monkeypatch.setattr(orchestrator, "in_progress", orchestrator.ThreadSafeDict())
    monkeypatch.setattr(orchestrator, "done", Queue())
    monkeypatch.setattr(orchestrator, "stop", Event())
    monkeypatch.setattr(orchestrator, "concurrency_counter", Semaphore(1))
    monkeypatch.setattr(orchestrator, "auth", orchestrator.GitHubAppTokenCreator("test-id", "test-key", "test-owner"))
    monkeypatch.setattr(orchestrator, "POLLING_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(orchestrator, "RUN_TIMEOUT_MINUTES", 20)
    monkeypatch.setattr(orchestrator, "GH_DOWNSTREAM_WORKFLOW_FILE", "downstream.yml")
    monkeypatch.setattr(orchestrator, "ITEM_TECHNOLOGY_ANNOTATIONS", "Ansible Playbook")
    monkeypatch.setattr(orchestrator, "ITEM_OTHERS_ANNOTATIONS", "Deployable")
    monkeypatch.setattr(orchestrator, "EWCCLI_REF", "main")
    monkeypatch.delenv("EWCCLI_REF", raising=False)
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setattr(orchestrator, "TOTAL_TIMEOUT_MINUTES", 2 + 10 / 60)

    def clamped_sleep(seconds=0, *_args, **_kwargs):
        _MOCK_SLEEP(min(seconds, 0.01) if seconds else 0)

    monkeypatch.setattr(orchestrator, "sleep", clamped_sleep)
    yield


def make_item(key="item-1"):
    return orchestrator.Item(
        {
            "key": key,
            "name": f"acme-{key}",
            "repo_owner": "acme",
            "repo_name": "repo",
            "git_ref": "refs/tags/v1.0.0",
            "version": "v1.0.0",
            "values": {},
        }
    )


def make_fake_github_api(jitter_seconds=0.005, min_polls=0, max_polls=2, run_details=False):
    register_calls = {}
    register_calls_lock = Lock()
    next_run_id = iter(range(1, 10_000))
    counter_lock = Lock()

    def _next_run_id():
        with counter_lock:
            return next(next_run_id)

    def _new_run():
        run_id = _next_run_id()
        with register_calls_lock:
            register_calls[run_id] = {
                "polls_remaining": randint(min_polls, max_polls),
                "conclusion": choice(["success", "success", "success", "failure"]),
            }
        return run_id

    def fake_github_api(method, path_, payload=None):
        _MOCK_SLEEP(uniform(0, jitter_seconds))

        if method == "POST" and "/dispatches" in path_:
            if run_details and (payload or {}).get("return_run_details"):
                run_id = _new_run()
                res = Mock(status_code=200)
                res.raise_for_status = Mock()
                res.json = Mock(return_value={"workflow_run_id": run_id, "run_url": "u", "html_url": "h"})
                return res
            res = Mock(status_code=204)
            res.raise_for_status = Mock()
            return res

        if method == "GET" and "/runs?event=workflow_dispatch" in path_:
            run_id = _new_run()
            res = Mock(status_code=200)
            res.raise_for_status = Mock()
            res.json = Mock(return_value={"workflow_runs": [{"id": run_id}]})
            return res

        match = search(r"/actions/runs/(\d+)$", path_)
        if method == "GET" and match:
            run_id = int(match.group(1))
            with register_calls_lock:
                state = register_calls[run_id]
                if state["polls_remaining"] > 0:
                    state["polls_remaining"] -= 1
                    status, conclusion = "in_progress", None
                else:
                    status, conclusion = "completed", state["conclusion"]
            res = Mock(status_code=200)
            res.raise_for_status = Mock()
            res.json = Mock(return_value={"status": status, "conclusion": conclusion})
            return res

        raise AssertionError(f"Unexpected github_api call: {method} {path_}")

    return fake_github_api


class SemaphoreTracker:
    # Wraps a real Semaphore's acquire/release to record peak concurrent holders

    def __init__(self, semaphore: Semaphore):
        self._real_acquire = semaphore.acquire
        self._real_release = semaphore.release
        self._lock = Lock()
        self.current = 0
        self.peak = 0

    def acquire(self, blocking=True):
        acquired = self._real_acquire(blocking=blocking)
        if acquired:
            with self._lock:
                self.current += 1
                self.peak = max(self.peak, self.current)
        return acquired

    def release(self):
        with self._lock:
            self.current -= 1
        self._real_release()


# --- Tests ---


@pytest.mark.parametrize("run_details", [False, True], ids=["search-registration", "run-details-registration"])
@pytest.mark.parametrize("max_concurrency", [1, 2, 5])
def test_concurrency_stress_drains_and_respects_concurrency_counter(
    reset_orchestrator_state, monkeypatch, max_concurrency, run_details
):
    seed(1000 + max_concurrency)

    item_count = 3 * max_concurrency + 2  # always more items than the concurrency level
    for i in range(item_count):
        orchestrator.pending.put(make_item(key=f"item-{i}"))

    monkeypatch.setattr(orchestrator, "concurrency_counter", Semaphore(max_concurrency))
    permits = SemaphoreTracker(orchestrator.concurrency_counter)

    fake_api = make_fake_github_api(run_details=run_details)

    dispatcher_thread = Thread(target=orchestrator.dispatcher, args=("dispatcher",), daemon=True)
    tracker_thread = Thread(target=orchestrator.tracker, args=("tracker",), daemon=True)

    with mock.patch.object(orchestrator.concurrency_counter, "acquire", side_effect=permits.acquire), mock.patch.object(
        orchestrator.concurrency_counter, "release", side_effect=permits.release
    ), mock.patch.object(orchestrator, "github_api", side_effect=fake_api):

        try:
            dispatcher_thread.start()
            tracker_thread.start()

            deadline = monotonic() + 15
            drained = False
            while monotonic() < deadline:
                if (
                    orchestrator.pending.empty()
                    and len(orchestrator.in_progress.keys()) == 0
                    and orchestrator.done.qsize() == item_count
                ):
                    drained = True
                    break
                _MOCK_SLEEP(0.02)

            if not drained:
                pytest.fail(
                    f"orchestrator failed to drain all {item_count} items within the bounded "
                    f"time window at MAX_CONCURRENT_WORKFLOWS={max_concurrency}: "
                    f"pending={orchestrator.pending.qsize()}, "
                    f"in_progress={len(orchestrator.in_progress.keys())}, "
                    f"done={orchestrator.done.qsize()}"
                )
        finally:
            orchestrator.stop.set()
            dispatcher_thread.join(timeout=5)
            tracker_thread.join(timeout=5)

    assert not dispatcher_thread.is_alive(), "dispatcher thread did not exit after the stop event"
    assert not tracker_thread.is_alive(), "tracker thread did not exit after the stop event"

    assert orchestrator.pending.empty()
    assert len(orchestrator.in_progress.keys()) == 0
    assert orchestrator.done.qsize() == item_count

    assert (
        permits.peak <= max_concurrency
    ), f"observed {permits.peak} concurrently held concurrency_counter permits, exceeding MAX_CONCURRENT_WORKFLOWS={max_concurrency}"
    assert permits.current == 0, "a concurrency_counter permit was leaked (acquired but never released)"

    completed_items = list(orchestrator.done.queue)
    assert all(item.state in ("COMPLETED", "FAILED") for item in completed_items), (
        "some items reached an unexpected terminal state: "
        f"{[(item.key, item.state) for item in completed_items if item.state not in ('COMPLETED', 'FAILED')]}"
    )


# --- EWCCLI ref ---


def _use_ewccli(monkeypatch) -> None:
    monkeypatch.setattr(orchestrator, "ITEM_OTHERS_ANNOTATIONS", "Deployable,EWCCLI-compatible")


def _github_response(status_code: int):
    response = Mock(status_code=status_code)
    return response


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("refs/heads/feature/x", "feature/x"),
        ("feature/x", "feature/x"),
        ("", "main"),
        ("   ", "main"),
        ("refs/heads/main", "main"),
    ],
)
def test_resolve_ewccli_ref_normalizes(raw, expected):
    assert orchestrator.resolve_ewccli_ref(raw) == expected


def test_resolve_ewccli_ref_defaults_when_env_unset(monkeypatch):
    monkeypatch.delenv("EWCCLI_REF", raising=False)
    assert orchestrator.resolve_ewccli_ref() == "main"


def test_resolve_ewccli_ref_blank_env_defaults_to_main(monkeypatch):
    monkeypatch.setenv("EWCCLI_REF", "  ")
    assert orchestrator.resolve_ewccli_ref() == "main"


@pytest.mark.parametrize(
    "raw",
    [
        "refs/tags/v1.2.3",
        "a" * 40,
        "ab" * 32,
        "refs/pull/1/head",
        "..",
        "refs/heads/",
        "feature/",
        "release.lock",
    ],
)
def test_invalid_ewccli_ref_exits_before_dispatch(monkeypatch, raw):
    _use_ewccli(monkeypatch)
    monkeypatch.setenv("EWCCLI_REF", raw)
    calls = []

    def fake_github_api(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError(f"github_api should not be called for invalid EWCCLI_REF {raw!r}")

    monkeypatch.setattr(orchestrator, "github_api", fake_github_api)
    with pytest.raises(SystemExit) as exc:
        orchestrator.prepare_ewccli_ref()
    assert calls == []
    assert raw in str(exc.value.code)


def test_ewccli_dispatch_uses_resolved_branch_and_keeps_catalog_inputs(monkeypatch):
    _use_ewccli(monkeypatch)
    monkeypatch.setenv("EWCCLI_REF", "env-is-not-reread")
    monkeypatch.setenv("GITHUB_REF_NAME", "catalog-branch")
    monkeypatch.setattr(orchestrator, "EWCCLI_REF", "feature/my-change")

    without_inputs = make_item()
    without_inputs.values = {"osImageName": "cirros"}
    path, payload = orchestrator.build_dispatch_request(without_inputs)
    assert path == "/repos/ewcloud/ewccli/actions/workflows/downstream.yml"
    assert payload["ref"] == "feature/my-change"
    assert payload["return_run_details"] is True
    assert payload["inputs"] == {"itemName": without_inputs.name, "catalogRef": "catalog-branch"}

    with_inputs = make_item(key="item-2")
    with_inputs.values = {"osImageName": "cirros", "inputSpecJson": '{"users_file": null}'}
    _, payload = orchestrator.build_dispatch_request(with_inputs)
    assert payload["ref"] == "feature/my-change"
    assert payload["inputs"] == {
        "itemName": with_inputs.name,
        "catalogRef": "catalog-branch",
        "inputSpecJson": '{"users_file": null}',
    }


def test_unset_ewccli_ref_dispatches_main(monkeypatch):
    _use_ewccli(monkeypatch)
    monkeypatch.delenv("EWCCLI_REF", raising=False)
    monkeypatch.setenv("GITHUB_REF_NAME", "catalog-branch")
    assert orchestrator.EWCCLI_REF == "main"

    _, payload = orchestrator.build_dispatch_request(make_item())
    assert payload["ref"] == "main"
    assert payload["inputs"]["catalogRef"] == "catalog-branch"
    assert "inputSpecJson" not in payload["inputs"]


def test_native_dispatch_ignores_ewccli_ref(monkeypatch):
    monkeypatch.setenv("EWCCLI_REF", "..")
    calls = []
    monkeypatch.setattr(orchestrator, "github_api", lambda *args, **kwargs: calls.append(args))

    orchestrator.prepare_ewccli_ref()
    assert calls == []
    assert orchestrator.EWCCLI_REF == "main"

    item = make_item()
    item.values = {"osImageName": "cirros"}
    path, payload = orchestrator.build_dispatch_request(item)
    assert path == "/repos/acme/repo/actions/workflows/downstream.yml"
    assert payload["ref"] == "refs/tags/v1.0.0"
    assert payload["inputs"] == {"osImageName": "cirros"}


def test_missing_ewccli_branch_exits_before_dispatch(monkeypatch):
    _use_ewccli(monkeypatch)
    monkeypatch.setenv("EWCCLI_REF", "feature/missing")
    calls = []

    def fake_github_api(method, path, payload=None, verbose=False):
        calls.append((method, path, payload))
        return _github_response(404)

    monkeypatch.setattr(orchestrator, "github_api", fake_github_api)
    monkeypatch.setattr(orchestrator, "read_spec_items", Mock(side_effect=AssertionError("catalog was read")))

    with pytest.raises(SystemExit) as exc:
        orchestrator.main()

    assert calls == [("GET", "/repos/ewcloud/ewccli/branches/feature/missing", None)]
    assert orchestrator.pending.empty()
    assert "was not found" in str(exc.value.code)


def test_existing_ewccli_branch_continues_into_catalog_load(monkeypatch):
    _use_ewccli(monkeypatch)
    monkeypatch.setenv("EWCCLI_REF", "refs/heads/feature/my-change")
    calls = []

    def fake_github_api(method, path, payload=None, verbose=False):
        calls.append((method, path, payload))
        return _github_response(200)

    monkeypatch.setattr(orchestrator, "github_api", fake_github_api)
    monkeypatch.setattr(orchestrator, "read_spec_items", Mock(side_effect=RuntimeError("catalog reached")))

    with pytest.raises(RuntimeError, match="catalog reached"):
        orchestrator.main()

    assert calls == [("GET", "/repos/ewcloud/ewccli/branches/feature/my-change", None)]
    assert orchestrator.EWCCLI_REF == "feature/my-change"
    assert orchestrator.pending.empty()


def test_ewccli_branch_lookup_failure_exits(monkeypatch):
    _use_ewccli(monkeypatch)
    monkeypatch.setenv("EWCCLI_REF", "feature/x")

    def fake_github_api(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(orchestrator, "github_api", fake_github_api)
    with pytest.raises(SystemExit) as exc:
        orchestrator.prepare_ewccli_ref()
    assert "TimeoutError: timed out" in str(exc.value.code)

    monkeypatch.setattr(orchestrator, "github_api", lambda *args, **kwargs: _github_response(500))
    with pytest.raises(SystemExit) as exc:
        orchestrator.prepare_ewccli_ref()
    assert "HTTP 500" in str(exc.value.code)


def test_startup_status_names_the_ewccli_branch(monkeypatch):
    _use_ewccli(monkeypatch)
    monkeypatch.setattr(orchestrator, "EWCCLI_REF", "feature/my-change")
    assert (
        orchestrator.startup_status(3) == "EWCCLI branch: feature/my-change. Status: 3 pending, 0 in progress, 0 done"
    )


def test_startup_status_for_native_runs_omits_the_branch():
    assert orchestrator.startup_status(3) == "Status: 3 pending, 0 in progress, 0 done"


def _write_summary(monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_RUN_ID", "99")
    monkeypatch.setenv("GITHUB_REF_NAME", "catalog-main")
    monkeypatch.setattr(orchestrator, "GH_DOWNSTREAM_WORKFLOW_FILE", "test-deployment-ansible-ecmwf.yml")
    orchestrator.reduce_summarize({})
    return summary.read_text(encoding="utf-8")


def test_summary_includes_ewccli_branch(monkeypatch, tmp_path):
    _use_ewccli(monkeypatch)
    monkeypatch.setattr(orchestrator, "EWCCLI_REF", "feature/my-change")
    text = _write_summary(monkeypatch, tmp_path)
    assert "- **Catalog Branch/Tag:** `catalog-main`" in text
    assert "- **EWCCLI branch:** `feature/my-change`" in text
    assert "- **Run ID:** `99`" in text


def test_summary_omits_ewccli_branch_for_native_runs(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "EWCCLI_REF", "feature/ignored")
    text = _write_summary(monkeypatch, tmp_path)
    assert "EWCCLI branch" not in text
    assert "- **Catalog Branch/Tag:** `catalog-main`" in text
    assert "- **Run ID:** `99`" in text
