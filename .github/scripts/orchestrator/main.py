#!/usr/bin/env python3

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from json import dumps as json_dumps
from os import environ, getenv, path
from queue import Queue, Empty
from pathlib import Path
from re import compile as re_compile
from requests import request, Response
from time import sleep, time
from threading import Event, Semaphore, Lock
from typing import Any
from yaml import safe_load as yaml_safe_load
from jwt import encode as jwt_encode

# --- Input Environmental Variables ---

GH_CLIENT_ID = environ["GH_CLIENT_ID"]
GH_APP_PRIVATE_KEY = environ["GH_APP_PRIVATE_KEY"]
GH_APP_OWNER = environ["GH_APP_OWNER"]
GH_DOWNSTREAM_WORKFLOW_FILE = environ["GH_DOWNSTREAM_WORKFLOW_FILE"]
ITEM_NAMES = getenv("ITEM_NAMES", "")
EXCLUDED_ITEM_NAMES = getenv("EXCLUDED_ITEM_NAMES", "")
ITEM_TECHNOLOGY_ANNOTATIONS = getenv("ITEM_TECHNOLOGY_ANNOTATIONS", "Ansible Playbook")
ITEM_OTHERS_ANNOTATIONS = getenv("ITEM_OTHERS_ANNOTATIONS", "Deployable")
POLLING_INTERVAL_SECONDS = int(environ["POLLING_INTERVAL_SECONDS"])
RUN_TIMEOUT_MINUTES = int(environ["RUN_TIMEOUT_MINUTES"])
TOTAL_TIMEOUT_MINUTES = int(environ["TOTAL_TIMEOUT_MINUTES"])
MAX_CONCURRENT_WORKFLOWS = int(environ["MAX_CONCURRENT_WORKFLOWS"])

#  --- Global Static/Variable Defaults ---

API_BASE = "https://api.github.com"

REPO_ROOT_DIR = path.dirname(path.dirname(path.dirname(Path(__file__).parent.resolve())))
GH_WORKSPACE = getenv("GITHUB_WORKSPACE", REPO_ROOT_DIR)
CATALOG_FILE = f"{GH_WORKSPACE}/items.yaml"
SUMMARY_TEMPLATE_FILE = f"{GH_WORKSPACE}/.github/scripts/orchestrator/summary.template.md"

EWCCLI_ANNOTATION = "EWCCLI-compatible"
EWCCLI_GH_API_REPO_ENDPOINT = "ewcloud/ewccli"
# Replaced by prepare_ewccli_ref() on EWCCLI runs. Native runs dispatch refs/tags/<version> and never read this.
EWCCLI_REF = "main"
_EWCCLI_HEADS_PREFIX = "refs/heads/"
# After one leading refs/heads/ is stripped, another of these is a tag, pull, remote, or a doubled prefix.
_EWCCLI_FORBIDDEN_PREFIXES = ("refs/heads/", "refs/tags/", "refs/pull/", "refs/remotes/")
# Git branch rules the dispatcher accepts: no leading or trailing slash, no //, .., @{, or trailing .lock.
_EWCCLI_BRANCH_NAME = re_compile(r"^(?!/)(?!.*//)(?!.*\.\.)(?!.*@\{)(?!.*\.lock$)[A-Za-z0-9._/-]{1,255}(?<!/)$")
_EWCCLI_COMMIT_SHA = re_compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")

RED_LIGHT = "🔴"
YELLOW_LIGHT = "🟡"
GREEN_LIGHT = "🟢"
GRAY_LIGHT = "⚫"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#  --- Global Runtime State ---


class GitHubAppTokenCreator:
    def __init__(self, client_id: str, private_key: str, owner: str, refresh_buffer_seconds: int = 300) -> None:
        self.client_id = client_id
        self.private_key = private_key
        self.owner = owner
        self.refresh_buffer_seconds = refresh_buffer_seconds
        self._installation_id = None
        self._token = None
        self._expires_at = 0.0
        self._lock = Lock()  # get_token() is called concurrently by the dispatcher and tracker threads

    def _generate_jwt(self) -> str:
        now = int(time())
        payload = {"iat": now - 60, "exp": now + 9 * 60, "iss": self.client_id}
        return jwt_encode(payload, self.private_key, algorithm="RS256")  # type: ignore

    def _get_installation_id(self) -> int:
        if self._installation_id:
            return self._installation_id
        headers = {
            "Authorization": f"Bearer {self._generate_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        response = request("GET", f"https://api.github.com/orgs/{self.owner}/installation", headers=headers, timeout=30)
        response.raise_for_status()
        self._installation_id = response.json()["id"]
        return self._installation_id  # type: ignore

    def get_token(self) -> str:
        with self._lock:
            if self._token and time() < self._expires_at - self.refresh_buffer_seconds:
                return self._token

            headers = {
                "Authorization": f"Bearer {self._generate_jwt()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            response = request(
                "POST",
                f"https://api.github.com/app/installations/{self._get_installation_id()}/access_tokens",
                headers=headers,
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()
            self._token = data["token"]
            self._expires_at = (
                datetime.strptime(data["expires_at"], TIME_FORMAT).replace(tzinfo=timezone.utc).timestamp()
            )
            return self._token  # type: ignore


class Item:
    def __init__(self, raw: dict):
        self.key = raw["key"]
        self.name = raw["name"]
        self.owner = raw["repo_owner"]
        self.repo = raw["repo_name"]
        self.git_ref = raw["git_ref"]
        self.version = raw["version"]
        self.values = raw["values"]
        self.state = "PLANNED"
        self.dispatch_time: datetime | None = None
        self.run_id: int | None = None
        self.conclusion: str | None = None
        self.error: str | None = None

    def __repr__(self) -> str:
        return f"<Item {self.key} state={self.state}>"


class ThreadSafeDict:
    def __init__(self) -> None:
        self._dict: dict[str, Item] = dict({})
        self._lock: Lock = Lock()

    def add(self, item: Item) -> None:
        self._lock.acquire()
        self._dict.update({item.key: item})
        self._lock.release()

    def get(self, key: str) -> Item | None:
        self._lock.acquire()
        item = self._dict.get(key, None)
        self._lock.release()
        return item

    def pop(self, key: str) -> Item | None:
        self._lock.acquire()
        item = self._dict.pop(key, None)
        self._lock.release()
        return item

    def keys(self) -> list[str]:
        self._lock.acquire()
        keys = [key for key in self._dict.keys()]
        self._lock.release()
        return keys


pending: Queue = Queue()
concurrency_counter: Semaphore = Semaphore(MAX_CONCURRENT_WORKFLOWS)
in_progress: ThreadSafeDict = ThreadSafeDict()
done: Queue = Queue()
stop: Event = Event()
auth = GitHubAppTokenCreator(GH_CLIENT_ID, GH_APP_PRIVATE_KEY, GH_APP_OWNER)

# --- Subroutines ---


def github_api(method: str, path: str, payload: dict | Any = None, verbose: bool = False) -> Response:

    if verbose:
        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - Making HTTP {method} request to '{API_BASE}{path}' with payload: '{payload}'",
            flush=True,
        )

    response = request(
        method,
        f"{API_BASE}{path}",
        headers={
            "Authorization": f"Bearer {auth.get_token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        json=payload,
        timeout=15,
    )
    return response


def move_to_done(item: Item, state: str, error: str | None = None) -> None:
    item.state = state
    if error:
        item.error = error
    done.put(item)


def downstream_repo(item: Item) -> str:
    # The "owner/repo" where the item's test workflow runs
    if EWCCLI_ANNOTATION in ITEM_OTHERS_ANNOTATIONS:
        return EWCCLI_GH_API_REPO_ENDPOINT
    return f"{item.owner}/{item.repo}"


def _ewccli_ref_error(thread_id: str, message: str) -> SystemExit:
    return SystemExit(
        f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - {message}"
    )


def resolve_ewccli_ref(raw: str | None = None, thread_id: str = "main") -> str:
    # Blank means main. A single leading refs/heads/ is the same branch. Tags, SHAs, and pull refs are rejected.
    if raw is None:
        raw = getenv("EWCCLI_REF", "main")
    ref = raw.strip()
    if not ref:
        return "main"
    if ref.startswith(_EWCCLI_HEADS_PREFIX):
        ref = ref[len(_EWCCLI_HEADS_PREFIX) :]
    if (
        not ref
        or ref.startswith(_EWCCLI_FORBIDDEN_PREFIXES)
        or _EWCCLI_COMMIT_SHA.fullmatch(ref) is not None
        or _EWCCLI_BRANCH_NAME.fullmatch(ref) is None
    ):
        raise _ewccli_ref_error(
            thread_id,
            f"EWCCLI_REF '{raw}' is not a branch name in {EWCCLI_GH_API_REPO_ENDPOINT}. "
            "Expected a branch name or refs/heads/<name> (255 bytes; no tags, commit SHAs, or pull refs)",
        )
    return ref


def ensure_ewccli_branch_exists(branch: str, thread_id: str = "main") -> None:
    # Leave "/" unescaped. A %2F-encoded slash is a different branch name; GitHub expects the slash as a path separator.
    api_path = f"/repos/{EWCCLI_GH_API_REPO_ENDPOINT}/branches/{branch}"
    try:
        response = github_api("GET", api_path)
    except Exception as error:
        raise _ewccli_ref_error(
            thread_id,
            f"Failed to resolve EWCCLI branch '{branch}' in {EWCCLI_GH_API_REPO_ENDPOINT}: "
            f"{type(error).__name__}: {error}",
        ) from error

    if response.status_code == 404:
        raise _ewccli_ref_error(
            thread_id,
            f"EWCCLI branch '{branch}' was not found in {EWCCLI_GH_API_REPO_ENDPOINT}",
        )
    if response.status_code != 200:
        raise _ewccli_ref_error(
            thread_id,
            f"Failed to resolve EWCCLI branch '{branch}' in {EWCCLI_GH_API_REPO_ENDPOINT}: HTTP {response.status_code}",
        )


def prepare_ewccli_ref(thread_id: str = "main") -> None:
    # Native runs keep refs/tags/<version>. An invalid EWCCLI_REF on those runs is ignored.
    global EWCCLI_REF
    if EWCCLI_ANNOTATION not in ITEM_OTHERS_ANNOTATIONS:
        return
    EWCCLI_REF = resolve_ewccli_ref(thread_id=thread_id)
    ensure_ewccli_branch_exists(EWCCLI_REF, thread_id=thread_id)


def startup_status(item_count: int) -> str:
    status = f"Status: {item_count} pending, 0 in progress, 0 done"
    if EWCCLI_ANNOTATION in ITEM_OTHERS_ANNOTATIONS:
        status = f"EWCCLI branch: {EWCCLI_REF}. {status}"
    return status


def read_spec_items(thread_id: str = "main") -> dict:
    with open(CATALOG_FILE) as f:
        catalog = yaml_safe_load(f)

    filtered_item_names = set()
    if ITEM_NAMES:
        filtered_item_names = set(item_name.strip() for item_name in ITEM_NAMES.split(",") if item_name.strip())
        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Reading Items with names: {filtered_item_names}",
            flush=True,
        )

    excluded_item_names = set()
    if EXCLUDED_ITEM_NAMES:
        excluded_item_names = set(
            item_name.strip() for item_name in EXCLUDED_ITEM_NAMES.split(",") if item_name.strip()
        )
        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Excluding Items with names: {excluded_item_names}",
            flush=True,
        )

    filtered_item_technology_annotations = set(
        technology_annotation.strip() for technology_annotation in ITEM_TECHNOLOGY_ANNOTATIONS.split(",")
    )
    print(
        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Reading Items with technology annotations: {filtered_item_technology_annotations}",
        flush=True,
    )

    filtered_item_others_annotations = set(
        others_annotation.strip() for others_annotation in ITEM_OTHERS_ANNOTATIONS.split(",")
    )
    print(
        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Reading Items with others annotations: {filtered_item_others_annotations}",
        flush=True,
    )

    spec_items = {}

    for key, item in catalog["spec"]["items"].items():

        name = item.get("name")
        if ITEM_NAMES and name not in filtered_item_names:
            continue

        if EXCLUDED_ITEM_NAMES and name in excluded_item_names:
            continue

        values = item.get("values", {})
        if not values:
            continue

        others_annotations = set(item.get("annotations", {}).get("others", "").split(","))
        if not filtered_item_others_annotations == others_annotations:
            continue

        technology_annotations = set(item.get("annotations", {}).get("technology", "").split(","))
        if not filtered_item_technology_annotations == technology_annotations:
            continue

        spec_item = {subkey: item[subkey] for subkey in ["name", "version", "values", "sources"]}

        spec_items.update({key: spec_item})

    unmatched_item_names = filtered_item_names - excluded_item_names - {item["name"] for item in spec_items.values()}
    if unmatched_item_names:
        raise SystemExit(
            f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Requested item(s) {sorted(unmatched_item_names)} matched nothing. They are either not in the catalog, without `values`, or annotated other than technology={sorted(filtered_item_technology_annotations)} and others={sorted(filtered_item_others_annotations)} (exact, case-sensitive match). Check the spelling, and which workflow tests these items"
        )

    if len(spec_items) < 1:
        raise SystemExit(
            f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Item name and annotation filtering returned no matches. Nothing to test!"
        )

    return spec_items


def parse_items(spec_items: dict, thread_id: str = "main") -> list[Item]:

    items: list[Item] = []
    missing_env_inputs: list[str] = []

    for key, item in spec_items.items():

        values = dict(item.get("values", {}))
        if "inputSpec" in values:
            input_spec = {}
            for spec in values["inputSpec"]:
                input_name = spec["name"]
                if "default" in spec:
                    input_spec[input_name] = spec["default"]
                    continue

                env_var_name = input_name.upper().replace("-", "_")
                if not environ.get(env_var_name):
                    missing_env_inputs.append(f"{item['name']}.{input_name} ({env_var_name})")
                    print(
                        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Input '{input_name}' of '{item['name']}' has no default and env var '{env_var_name}' is unset or empty. Forwarding {json_dumps(environ.get(env_var_name))}",
                        flush=True,
                    )
                input_spec[input_name] = environ.get(env_var_name)

            values["inputSpecJson"] = json_dumps(input_spec)
            del values["inputSpec"]

        repo_url = item["sources"][0]
        owner, repo = repo_url.split("/")[-2:]
        repo = repo.replace(".git", "")

        items.append(
            Item(
                {
                    "key": key,
                    "name": item["name"],
                    "repo_owner": owner,
                    "repo_name": repo,
                    "git_ref": f"refs/tags/{item['version']}",
                    "version": item["version"],
                    "values": values,
                }
            )
        )

    if missing_env_inputs:
        print(
            f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - {len(missing_env_inputs)} input(s) have no default and no env var fallback, so their tests receive null/empty values: {', '.join(missing_env_inputs)}. Env var values are forwarded downstream in plain text, never use them for secrets",
            flush=True,
        )

    return items


def build_dispatch_request(item: Item) -> tuple[str, dict]:
    # Returns the workflow API path (without the trailing "/dispatches" or "/runs") and the dispatch payload
    workflow_path = f"/repos/{downstream_repo(item)}/actions/workflows/{GH_DOWNSTREAM_WORKFLOW_FILE}"

    if EWCCLI_ANNOTATION in ITEM_OTHERS_ANNOTATIONS:
        inputs = {"itemName": item.name, "catalogRef": environ["GITHUB_REF_NAME"]}
        if "inputSpecJson" in item.values:  # only Items with an `inputSpec` in their metadata carry this input
            inputs["inputSpecJson"] = item.values["inputSpecJson"]
        ref = EWCCLI_REF  # resolved once in prepare_ewccli_ref(); catalogRef stays the catalog repository ref
    else:
        inputs = item.values
        ref = item.git_ref

    return workflow_path, {"ref": ref, "inputs": inputs, "return_run_details": True}


def run_id_from_dispatch_response(response: Response) -> int | None:
    if response.status_code != 200:
        return None  # e.g. HTTP 204, when the API ignores `return_run_details`
    try:
        run_id = response.json().get("workflow_run_id")
    except Exception:
        return None
    return run_id if isinstance(run_id, int) and not isinstance(run_id, bool) else None


def search_run_id(item: Item, workflow_path: str, thread_id: str) -> tuple[int | None, str]:
    # Fallback for dispatch responses without a run ID: find the run by its creation time. Less reliable, as any
    # other run of the same workflow dispatched within the time window can be mistaken for ours
    assert item.dispatch_time is not None

    window_start = item.dispatch_time.replace(microsecond=0)
    dispatch_lag_seconds = 5
    window_end = window_start + timedelta(seconds=dispatch_lag_seconds + 1)

    workflow_runs: list = []
    register_error = ""

    register_max_attempts = 5
    register_retry_delay_seconds = 3
    for attempt in range(1, register_max_attempts + 1):

        sleep(register_retry_delay_seconds)

        runs = github_api(
            "GET",
            f"{workflow_path}/runs?event=workflow_dispatch&created={window_start.strftime(TIME_FORMAT)}..{window_end.strftime(TIME_FORMAT)}",
        )

        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Sent register request for '{item}' (attempt {attempt}/{register_max_attempts})",
            flush=True,
        )

        try:
            runs.raise_for_status()
            workflow_runs = runs.json().get("workflow_runs", [])
            register_error = ""  # reset any error from a previous attempt
            print(
                f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Registering {len(workflow_runs)} run(s): '{json_dumps(workflow_runs, indent=4)[:1000]}...'",
                flush=True,
            )
        except Exception:
            workflow_runs = []
            register_error = f"Failed to register workload run with HTTP error code {runs.status_code}"
            print(
                f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - {register_error}",
                flush=True,
            )

        if len(workflow_runs) >= 1:
            break

        if attempt < register_max_attempts:
            print(
                f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - No runs visible yet for '{item}', retrying in {register_retry_delay_seconds}s ({attempt}/{register_max_attempts})...",
                flush=True,
            )
            window_end = window_end + timedelta(
                seconds=1
            )  # increase search time window by 1 second in case GitHub API lags more than usual

    if len(workflow_runs) == 0:
        if not register_error:
            register_error = f"No runs match registration criteria for {item.name}"
        print(
            f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - {register_error}",
            flush=True,
        )
        return None, register_error

    if len(workflow_runs) > 1:
        print(
            f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Multiple possible runs for {item.name}. Cherry-picking the 1st one...",
            flush=True,
        )

    return workflow_runs[0]["id"], ""


def dispatch_and_register(thread_id: str) -> None:
    try:
        item = pending.get_nowait()
    except Empty:
        stop.wait(POLLING_INTERVAL_SECONDS)  # nothing left to dispatch, idle without busy-spinning
        return

    if not concurrency_counter.acquire(blocking=False):
        pending.put(item)
        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Max concurrency reached. Will wait before dispatching new workflows...",
            flush=True,
        )
        stop.wait(POLLING_INTERVAL_SECONDS)
        return

    acquired = True
    failed_state = "DISPATCH_FAILED"
    item.dispatch_time = datetime.now(timezone.utc)
    try:

        # dispatch
        workflow_path, payload = build_dispatch_request(item)
        dispatch = github_api("POST", f"{workflow_path}/dispatches", payload)

        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Sent dispatch request for '{item}'",
            flush=True,
        )

        try:
            dispatch.raise_for_status()
        except Exception:
            dispatch_error = f"Failed to dispatch workload run with HTTP error code {dispatch.status_code}"
            print(
                f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - {dispatch_error}",
                flush=True,
            )
            move_to_done(item, "DISPATCH_FAILED", dispatch_error)
            return  # returns through the `finally` statement at the bottom, which reduces the concurrency count

        # register
        failed_state = "REGISTER_FAILED"  # from here on, a downstream run exists but may be untracked
        run_id = run_id_from_dispatch_response(dispatch)
        if run_id is None:
            print(
                f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Dispatch response for '{item}' has no run ID (HTTP {dispatch.status_code}). Falling back to searching runs by creation time",
                flush=True,
            )
            run_id, register_error = search_run_id(item, workflow_path, thread_id)
            if run_id is None:
                move_to_done(item, "REGISTER_FAILED", register_error)
                return  # returns through the `finally` statement at the bottom, which reduces the concurrency count

        item.run_id = run_id
        item.state = "REGISTERED"
        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Registered run '{run_id}' for '{item}'",
            flush=True,
        )
        in_progress.add(item)
        acquired = False

    except Exception as e:
        error = f"Unexpected error: {type(e).__name__}: {e}"
        print(
            f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Failed to dispatch or register '{item}'. {error}",
            flush=True,
        )
        move_to_done(item, failed_state, error)

    finally:
        if acquired:
            concurrency_counter.release()


def terminal_state(conclusion: str | None) -> str:
    # Maps the conclusion of a completed downstream run to the item state
    return "COMPLETED" if conclusion == "success" else "FAILED"


def check_run(item: Item, thread_id: str) -> tuple[str, str | None]:
    # Returns the downstream run's (status, conclusion). Raises on any request or HTTP error
    run = github_api("GET", f"/repos/{downstream_repo(item)}/actions/runs/{item.run_id}")

    print(
        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Sent check request for '{item}'",
        flush=True,
    )

    run.raise_for_status()
    run_json = run.json()

    print(
        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Checking run: '{json_dumps(run_json, indent=4)[:1000]}...'",
        flush=True,
    )

    return run_json["status"], run_json["conclusion"]


def track_status(thread_id: str) -> None:

    keys = in_progress.keys()

    for key in keys:
        if stop.is_set():
            return  # items still in progress are wrapped up by the main thread

        item = in_progress.get(key)
        if item is None:
            continue

        item.state = "RUNNING"

        try:
            status, conclusion = check_run(item, thread_id)
        except Exception as e:
            # NOTE: Transient errors (network, HTTP 5xx, token refresh, etc.) are retried on the next poll.
            #       An item that keeps failing is eventually timed out by the per-run deadline below
            print(
                f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Failed to check status for {item.name} (run ID: '{item.run_id}') with exception: '{type(e).__name__}: {e}'",
                flush=True,
            )
            status, conclusion = None, None

        if status == "completed":
            item = in_progress.pop(key)
            if item is None:
                continue

            item.conclusion = conclusion
            move_to_done(item, terminal_state(conclusion))
            concurrency_counter.release()
            continue

        run_deadline = item.dispatch_time + timedelta(minutes=RUN_TIMEOUT_MINUTES)  # type: ignore
        if datetime.now(timezone.utc) >= run_deadline:  # type: ignore
            item = in_progress.pop(key)
            if item is None:
                continue

            timeout_error = f"Forcing timeout on '{item}' due to per-run deadline reached"
            print(
                f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - {timeout_error}",
                flush=True,
            )
            move_to_done(item, "TIMED_OUT", "Per-run deadline reached")
            concurrency_counter.release()


def ewccli_ref_summary_line() -> str:
    if EWCCLI_ANNOTATION not in ITEM_OTHERS_ANNOTATIONS:
        return ""
    return f"- **EWCCLI branch:** `{EWCCLI_REF}`\n"


def reduce_summarize(
    spec_items: dict,
    planned_items: list[Item] | None = None,
    unfinished_state: str = "TIMED_OUT",
    unfinished_error: str = "Total deadline reached",
    orchestrator_error: str | None = None,
    final_status_check: bool = False,
    thread_id: str = "main",
) -> None:
    while not pending.empty():
        item = pending.get_nowait()
        move_to_done(item, unfinished_state, unfinished_error)

    for key in in_progress.keys():
        item = in_progress.pop(key)
        if item is None:
            continue

        state: str = unfinished_state
        error: str | None = unfinished_error
        if final_status_check:
            try:
                status, conclusion = check_run(item, thread_id)
                if status == "completed":
                    item.conclusion = conclusion
                    state, error = terminal_state(conclusion), None
            except Exception as e:
                print(
                    f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Final status check failed for {item.name} (run ID: '{item.run_id}') with exception: '{type(e).__name__}: {e}'",
                    flush=True,
                )

        move_to_done(item, state, error)
        concurrency_counter.release()

    items: list[Item] = []
    while not done.empty():
        item = done.get_nowait()
        items.append(item)

    reported_keys = {item.key for item in items}
    for item in planned_items or []:
        if item.key not in reported_keys:
            print(
                f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Lost track of '{item}' due to an orchestrator error",
                flush=True,
            )
            item.state = "ABORTED"
            item.error = "Lost track of item due to an orchestrator error"
            items.append(item)

    if "ECMWF" in GH_DOWNSTREAM_WORKFLOW_FILE.upper():
        site = "ECMWF"
    elif "EUMETSAT" in GH_DOWNSTREAM_WORKFLOW_FILE.upper():
        site = "EUMETSAT"
    else:
        site = "UNKNOWN"
        print(
            f"::warning::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Unable to parse site from GH_DOWNSTREAM_WORKFLOW_FILE. By convention, the workflow filename should include any of: ['ecmwf', 'eumetsat']. Got: '{GH_DOWNSTREAM_WORKFLOW_FILE}'",
            flush=True,
        )

    status_rows = []
    is_any_failed_or_timeout = False
    for item in items:
        state_viz = {
            "PLANNED": f"`planning` {GRAY_LIGHT}",
            "DISPATCH_FAILED": f"`dispatching denied` {GRAY_LIGHT}",
            "REGISTER_FAILED": f"`registering` {GRAY_LIGHT}",
            "ABORTED": f"`aborted` {GRAY_LIGHT}",
            "COMPLETED": f" `passing` {GREEN_LIGHT}",
            "FAILED": f" `failing` {RED_LIGHT}",
            "TIMED_OUT": f"`timing out` {YELLOW_LIGHT}",
        }.get(item.state, f"`unknown` {GRAY_LIGHT}")

        is_any_failed_or_timeout = is_any_failed_or_timeout | ("COMPLETED" not in item.state)

        if not item.run_id:
            run_link = "—"
        else:
            run_link = f"[{item.run_id}](https://github.com/{downstream_repo(item)}/actions/runs/{item.run_id})"

        row = (
            f"| {state_viz} **{item.name}** "
            f"| `{item.version}` "
            f"| `{item.owner}/{item.repo}` "
            f"| {run_link} "
            f"| {item.error.replace('|', '\\|') if item.error else '—'} |"
        )
        status_rows.append(row)

    status_table_content = "\n".join(status_rows) if status_rows else "| - | - | - | - | - |"

    template_path = Path(SUMMARY_TEMPLATE_FILE)
    try:
        template_content = template_path.read_text(encoding="utf-8")
        summary_contents = template_content.format(
            github_run_id=environ["GITHUB_RUN_ID"],
            github_ref_name=environ["GITHUB_REF_NAME"],
            ewccli_ref_line=ewccli_ref_summary_line(),
            site=site,
            status_row=status_table_content,
            execution_plan=json_dumps(spec_items, indent=2),
        )
        Path(environ["GITHUB_STEP_SUMMARY"]).write_text(summary_contents, encoding="utf-8")
    except Exception as e:
        print(
            f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Failed to write summary from template at {template_path}: {type(e).__name__}: {e}",
            flush=True,
        )
        print(status_table_content, flush=True)  # keep the results visible in the log

    if orchestrator_error:
        raise SystemExit(
            f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Orchestration ABORTED: {orchestrator_error}. Check the Summary for details"
        )

    if is_any_failed_or_timeout:
        raise SystemExit(
            f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Deployment test(s) FAILING! Check the Summary for details"
        )


# --- Worker Thread ---


def dispatcher(thread_id: str) -> None:

    print(f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Starting thread", flush=True)

    while not stop.is_set():
        try:
            dispatch_and_register(thread_id)
        except Exception as e:
            print(
                f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Failed to dispatch workflow due to an unexpected error: {type(e).__name__}: {e}",
                flush=True,
            )
            raise

    print(
        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Caught stop event. Exiting... ",
        flush=True,
    )


def tracker(thread_id: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Starting thread", flush=True)

    while not stop.is_set():

        try:
            track_status(thread_id)
        except Exception as e:
            print(
                f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Failed to check for workflow status due to an unexpected error: {type(e).__name__}: {e}",
                flush=True,
            )
            raise

        stop.wait(POLLING_INTERVAL_SECONDS)

    print(
        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Caught stop event. Exiting... ",
        flush=True,
    )


# --- Main Thread ---


def main() -> None:
    thread_id = "main"
    prepare_ewccli_ref(thread_id)  # exits before any item is queued when the EWCCLI branch is missing or invalid

    start_time = datetime.now(timezone.utc)
    buffer_minutes = 2
    total_deadline = (
        start_time + timedelta(minutes=TOTAL_TIMEOUT_MINUTES) - timedelta(minutes=buffer_minutes)
    )  # include few mins of buffer to have time for wrap up before the runtime force-quits

    spec_items = read_spec_items()
    items = parse_items(spec_items)
    planned_items = list(items)
    item_count = len(items)
    print(
        f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - {startup_status(item_count)}",
        flush=True,
    )

    while len(items) > 0:
        pending.put(items.pop())

    orchestrator_error = None
    with ThreadPoolExecutor(max_workers=2) as executor:
        workers = {
            "dispatcher": executor.submit(dispatcher, thread_id="dispatcher"),
            "tracker": executor.submit(tracker, thread_id="tracker"),
        }

        while True:
            seconds_to_deadline = (total_deadline - datetime.now(timezone.utc)).total_seconds()
            sleep(max(0, min(POLLING_INTERVAL_SECONDS, seconds_to_deadline)))

            print(
                f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Status: {pending.qsize()} pending, {len(in_progress.keys())} in progress, {done.qsize()} done",
                flush=True,
            )

            completion = (pending.qsize() == 0) & (len(in_progress.keys()) == 0) & (done.qsize() == item_count)
            if completion:
                break

            stopped_workers = [name for name, worker in workers.items() if worker.done()]
            if stopped_workers:
                for name in stopped_workers:
                    print(
                        f"::error::{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Worker thread '{name}' stopped unexpectedly: {workers[name].exception()!r}",
                        flush=True,
                    )
                orchestrator_error = f"worker thread(s) {', '.join(stopped_workers)} stopped unexpectedly"
                break

            if datetime.now(timezone.utc) >= total_deadline:
                print(
                    f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Total timeout reached",
                    flush=True,
                )
                break

        stop.set()
        print(
            f"{datetime.now(timezone.utc).strftime(TIME_FORMAT)} - thread {thread_id:<12} - Raised stop event...",
            flush=True,
        )

    if orchestrator_error:
        reduce_summarize(
            spec_items,
            planned_items,
            unfinished_state="ABORTED",
            unfinished_error=f"Orchestration aborted: {orchestrator_error}",
            orchestrator_error=orchestrator_error,
        )
    else:
        reduce_summarize(spec_items, planned_items, final_status_check=True)


if __name__ == "__main__":
    main()
