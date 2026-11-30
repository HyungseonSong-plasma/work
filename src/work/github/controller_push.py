# FileRank: C
"""Controller callbacks for create-once Push requests and read-only reconciliation."""

import base64
from dataclasses import dataclass, field
import json
import re
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode

from work.github.push import actions_push_inputs, authorize_apply
from work.libs.controller import ControllerState, Task, Verification
from work.libs.frame import validate_callback
from work.libs.github import (CLIENT, PushRunKey, WorkflowRegistry, find_push_run,
                              parse_pr_parameters, validate_sha)
from work.libs.workflow import parse_push_request


_PATH = "request.json"
_RECEIVER = ".github/workflows/push_request_validation.yml"
_STAGES = {"pr_merge.py": "merge", "branch_delete.py": "delete",
           "delete actions": "actions_delete"}


def _missing(read):
    try:
        return read()
    except HTTPError as error:
        if error.code != 404:
            raise
        return None


def _rows(data, key):
    rows = data[key]
    total = data["total_count"]
    if (type(total) is not int or not 0 <= total <= 100
            or type(rows) is not list or len(rows) != total):
        raise ValueError("Incomplete controller evidence listing.")
    return rows


def _id(value):
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid evidence ID.")
    return value


def _markers(log, kind):
    """Accept actual timestamped JSON output, not the echoed command."""
    if type(log) is not str:
        raise ValueError("Expected decoded job log.")
    for line in log.splitlines():
        stamp, _, raw = line.partition(" ")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", stamp):
            continue
        if not raw.startswith("{"):
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if type(row) is dict and row.get("probe") == kind:
            yield row


@dataclass(frozen=True)
class ControllerPush:
    """Bind one immutable approved request to one plan/task.

    The caller owns a trusted revision-pinned plan, append-only request refs,
    owner credentials capable of triggering Push, and read-only log/effect
    callbacks. A missing request on resume is ambiguous, never a retry signal.
    No new approval path, dispatch, ref update or deletion is provided.
    """

    repository: str
    repository_id: int
    default_branch: str
    plan_id: str
    task_name: str
    route: str
    request_id: str
    raw: bytes
    routes: WorkflowRegistry = field(repr=False)
    read_log: object = field(repr=False)
    verify_effect: object = field(default=None, repr=False)
    api: object = field(default=CLIENT.request, repr=False)
    api_url: str = "https://api.github.com"
    _request: object = field(init=False, repr=False)

    def __post_init__(self):
        if (self.route not in ("single", "serial", "actions-delete")
                or not isinstance(self.request_id, str)
                or not re.fullmatch(r"(?:probe-[a-z0-9][a-z0-9_-]*|apply-queue-[1-9][0-9]*)", self.request_id)
                or not isinstance(self.plan_id, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.plan_id)
                or not isinstance(self.task_name, str) or not self.task_name.strip()):
            raise ValueError("Invalid controller request identity.")
        PushRunKey(self.repository, self.repository_id, self.ingress, self.branch, "0"*40)
        if (not isinstance(self.default_branch, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", self.default_branch)
                or self.default_branch.startswith(("run/", "controller-state/"))):
            raise ValueError("Invalid default branch.")
        if self.route == "actions-delete":
            routes = WorkflowRegistry()
            routes.register(("delete actions",), "actions_delete.yml")
            validator = lambda chain, params: actions_push_inputs(params)
        else:
            routes = self.routes
            validator = lambda chain, params: parse_pr_parameters(params)
        workflow = self.route.replace("-", "_") + ("_run.yml" if self.route != "actions-delete" else ".yml")
        request = parse_push_request(self.raw, branch=self.branch, route=self.route,
                                     workflow=workflow, routes=routes, validate_parameters=validator)
        object.__setattr__(self, "_request", request)
        validate_callback(self.read_log, 1, error_type=ValueError, message="Expected job log reader.")
        if self.apply:
            validate_callback(self.verify_effect, 2, error_type=ValueError,
                              message="Applied request requires an effect verifier.")

    @property
    def apply(self):
        return self.request_id.startswith("apply-queue-")

    @property
    def branch(self):
        return f"run/{self.route}/{self.request_id}"

    @property
    def ingress(self):
        return "push_" + self.route.replace("-", "_") + "_request.yml"

    @property
    def root(self):
        return "repos/" + self.repository

    def task(self):
        return Task(self.task_name, self.execute, self.verify)

    def _state(self, state):
        if (type(state) is not ControllerState or state.plan_id != self.plan_id
                or state.current != self.task_name or state.phase != "waiting"):
            raise ValueError("Expected the current persisted execution intent.")

    def _repo(self):
        repo = self.api("GET", self.root)
        if (repo["full_name"], repo["id"], repo["default_branch"]) != (
                self.repository, self.repository_id, self.default_branch):
            raise ValueError("Controller repository mismatch.")
        _id(repo["owner"]["id"])
        return repo

    def _ref(self, branch):
        row = self.api("GET", self.root + "/git/ref/heads/" + branch)
        if row["ref"] != "refs/heads/" + branch or row["object"]["type"] != "commit":
            raise ValueError("Unexpected request ref.")
        return validate_sha(row["object"]["sha"])

    def _tree(self, sha):
        row = self.api("GET", self.root + "/git/trees/" + validate_sha(sha))
        if row["sha"] != sha or row["truncated"] is not False:
            raise ValueError("Unexpected request tree.")
        return row["tree"]

    def _commit(self, sha):
        row = self.api("GET", self.root + "/git/commits/" + validate_sha(sha))
        if row["sha"] != sha:
            raise ValueError("Unexpected request commit.")
        return row

    def _check(self, head):
        req = self._request
        commit = self._commit(head)
        if [p["sha"] for p in commit["parents"]] != [req.base_sha]:
            raise ValueError("Request parent mismatch.")
        base_tree = self._tree(self._commit(req.base_sha)["tree"]["sha"])
        tree = self._tree(commit["tree"]["sha"])
        entries = [row for row in tree if row["path"] == _PATH]
        if (any(row["path"] == _PATH for row in base_tree) or len(entries) != 1
                or sorted((x["path"], x["mode"], x["type"], x["sha"]) for x in base_tree)
                != sorted((x["path"], x["mode"], x["type"], x["sha"])
                          for x in tree if x["path"] != _PATH)):
            raise ValueError("Only a new request.json may be added.")
        entry = entries[0]
        if (entry["mode"], entry["type"]) != ("100644", "blob"):
            raise ValueError("Expected a regular request blob.")
        sha = validate_sha(entry["sha"])
        blob = self.api("GET", self.root + "/git/blobs/" + sha)
        if (blob["sha"] != sha or blob["encoding"] != "base64"
                or type(blob["size"]) is not int or blob["size"] != len(self.raw)
                or base64.b64decode(blob["content"].replace("\n", ""), validate=True) != self.raw):
            raise ValueError("Request bytes mismatch.")
        return head

    def _fresh_base(self, repo):
        req = self._request
        if self._ref(self.default_branch) != req.base_sha:
            raise ValueError("Request base drift.")
        if self.apply:
            ctx = SimpleNamespace(repository=self.repository, env={"GITHUB_API_URL": self.api_url})
            if authorize_apply(ctx, repo, req, self.api) is not True:
                raise ValueError("Request lacks queue approval.")
        base_tree = self._commit(req.base_sha)["tree"]["sha"]
        if any(row["path"] == _PATH for row in self._tree(base_tree)):
            raise ValueError("Request path already exists on base.")
        return base_tree

    def external_request(self, state):
        """Read-only preflight for an external owner publisher; never republish."""
        if (type(state) is not ControllerState or state.plan_id != self.plan_id
                or state.current != self.task_name or state.phase != "ready"):
            raise ValueError("Expected a fresh ready controller task.")
        repo = self._repo()
        if _missing(lambda: self._ref(self.branch)) is not None:
            raise ValueError("External request already exists.")
        base_tree = self._fresh_base(repo)
        return {"branch": self.branch, "base_sha": self._request.base_sha,
                "base_tree_sha": base_tree, "request_json": self.raw.decode("utf-8")}

    def execute(self, state):
        self._state(state)
        if state.detail != "Execution intent":
            raise ValueError("Not a fresh execution intent.")
        repo = self._repo()
        head = _missing(lambda: self._ref(self.branch))
        if head is not None:
            return self._check(head)
        req = self._request
        base_tree = self._fresh_base(repo)
        git = self.root + "/git/"
        tree = self.api("POST", git + "trees", {"base_tree": base_tree, "tree": [
            {"path": _PATH, "mode": "100644", "type": "blob", "content": self.raw.decode("utf-8")}]})
        commit = self.api("POST", git + "commits", {"message": "Controller request " + self.request_id,
                         "tree": validate_sha(tree["sha"]), "parents": [req.base_sha]})
        head = self._check(validate_sha(commit["sha"]))
        if self._ref(self.default_branch) != req.base_sha:
            raise ValueError("Request base drift before publication.")
        row = self.api("POST", git + "refs", {"ref": "refs/heads/" + self.branch, "sha": head})
        if (row["ref"] != "refs/heads/" + self.branch or row["object"]["type"] != "commit"
                or row["object"]["sha"] != head or self._ref(self.branch) != head):
            raise ValueError("Request publication not confirmed.")
        return head

    def _worker_jobs(self, worker):
        rows = _rows(self.api("GET", self.root + f"/actions/runs/{worker}/jobs?per_page=100"), "jobs")
        names = [row["name"] for row in rows]
        ids = [_id(row["id"]) for row in rows]
        if len(set(names)) != len(names) or len(set(ids)) != len(ids):
            raise ValueError("Ambiguous worker jobs.")
        if any(row["run_id"] != worker for row in rows):
            raise ValueError("Worker job identity mismatch.")
        return {row["name"]: row for row in rows}

    def _worker(self, ingress, head, created):
        if not isinstance(created, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", created):
            raise ValueError("Invalid ingress creation time.")
        req = self._request
        query = urlencode({"branch": self.default_branch, "head_sha": req.base_sha,
                           "event": "workflow_run", "created": ">=" + created, "per_page": 100})
        path = self.root + "/actions/workflows/push_request_validation.yml/runs?" + query
        rows = _rows(self.api("GET", path), "workflow_runs")
        found = []
        seen = set()
        pending = False
        for row in rows:
            worker = _id(row["id"])
            if worker in seen:
                raise ValueError("Duplicate worker identity.")
            seen.add(worker)
            if (row["path"], row["head_sha"], row["head_branch"], row["event"]) != (
                    _RECEIVER, req.base_sha, self.default_branch, "workflow_run"):
                raise ValueError("Unexpected receiver listing.")
            if row["created_at"] < created:
                raise ValueError("Receiver precedes ingress.")
            if row["status"] != "completed":
                pending = True
                continue
            run = self.api("GET", self.root + f"/actions/runs/{worker}")
            if any(run[key] != row[key] for key in (
                    "id", "path", "head_sha", "head_branch", "event", "run_attempt", "status", "conclusion", "created_at")):
                raise ValueError("Worker identity changed.")
            for field in ("repository", "head_repository"):
                if (run[field]["full_name"], run[field]["id"]) != (self.repository, self.repository_id):
                    raise ValueError("Worker repository mismatch.")
            jobs = self._worker_jobs(worker)
            validate = jobs.get("validate")
            if not validate or validate["conclusion"] == "skipped":
                continue
            log = self.read_log(_id(validate["id"]))
            received = {"probe": "PUSH_REQUEST_RECEIVED", "ingress_run_id": ingress,
                        "push_sha": head, "branch": self.branch, "worker_run_id": worker,
                        "worker_sha": req.base_sha}
            if received not in _markers(log, "PUSH_REQUEST_RECEIVED"):
                continue
            expected = {"probe": "PUSH_WORKER_VALIDATION_PASS", "request_id": self.request_id,
                        "execution": list(req.execution), "ingress_run_id": ingress,
                        "push_sha": head, "worker_run_id": worker, "worker_sha": req.base_sha,
                        "mutation": False, "apply_requested": self.apply}
            found.append((run, jobs, expected, expected in _markers(log, "PUSH_WORKER_VALIDATION_PASS")))
        if len(found) > 1:
            raise ValueError("Ambiguous correlated workers.")
        return found[0] if found and not pending else None

    def verify(self, state):
        self._state(state)
        repo = self._repo()
        head = _missing(lambda: self._ref(self.branch))
        if head is None:
            return Verification("waiting", "Request publication unknown; do not retry.")
        self._check(head)
        run = find_push_run(self.api, PushRunKey(self.repository, self.repository_id,
                                                self.ingress, self.branch, head))
        if run is None:
            return Verification("waiting", "Ingress not visible.")
        ingress = _id(run["id"])
        if run["actor"]["id"] != repo["owner"]["id"]:
            raise ValueError("Unexpected ingress actor.")
        if run["status"] != "completed":
            return Verification("waiting", "Ingress pending.")
        if run["conclusion"] != "success":
            return Verification("blocked", "Ingress failed: " + str(ingress))
        result = self._worker(ingress, head, run["created_at"])
        if result is None:
            return Verification("waiting", "Correlated completed worker not visible.")
        worker, jobs, expected, passed = result
        if (worker["run_attempt"] != 1 or worker["conclusion"] != "success" or not passed):
            return Verification("blocked", "Receiver failed: " + str(worker["id"]))
        required = {_STAGES[name] for name in self._request.execution} if self.apply else set()
        if set(jobs) != {"validate", *_STAGES.values()}:
            raise ValueError("Unexpected receiver job set.")
        for name, job in jobs.items():
            success = name == "validate" or name in required
            if job["status"] != "completed" or job["conclusion"] != ("success" if success else "skipped"):
                return Verification("blocked", "Receiver stage mismatch: " + name)
            if name in required and expected not in _markers(self.read_log(job["id"]), "PUSH_WORKER_VALIDATION_PASS"):
                return Verification("blocked", "Missing stage correlation: " + name)
        effect = self.verify_effect(self._request, worker["id"]) if self.apply else Verification("complete", "validation-only")
        if type(effect) is not Verification:
            raise ValueError("Expected verified effect.")
        if effect.status != "complete":
            return effect
        return Verification("complete", json.dumps({"request_id": self.request_id, "head_sha": head,
                            "ingress_run_id": ingress, "worker_run_id": worker["id"],
                            "effect": effect.evidence}, sort_keys=True))
