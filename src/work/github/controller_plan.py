# FileRank: C
"""Pinned controller plans and concrete read-only GitHub evidence adapters."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from work.github.controller import ControllerStore
from work.github.controller_push import ControllerPush
from work.github.push import actions_push_inputs
from work.libs.controller import ControllerFrame, Verification
from work.libs.frame import Registry
from work.libs.github import CLIENT, parse_pr_parameters, validate_sha


_API = "https://api.github.com"
_PLAN_LIMIT = 262144
_LOG_LIMIT = 8 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_log(response):
    raw = response.read(_LOG_LIMIT + 1)
    if len(raw) > _LOG_LIMIT:
        raise ValueError("Job log exceeds size limit.")
    return raw.decode("utf-8")


def read_job_log(repository, job_id):
    """Download one job log; never forward the authenticated request on redirect."""
    if (not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repository)
            or type(job_id) is not int or job_id <= 0):
        raise ValueError("Invalid job log identity.")
    request = Request(f"{_API}/repos/{repository}/actions/jobs/{job_id}/logs",
                      headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                               "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28"})
    try:
        try:
            with build_opener(_NoRedirect()).open(request, timeout=30) as response:
                return _read_log(response)
        except HTTPError as error:
            with error:
                if error.code != 302:
                    raise ValueError(f"Job log API HTTP {error.code}.") from None
                location = error.headers.get("Location", "")
            parsed = urlsplit(location)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                    or parsed.password or parsed.fragment):
                raise ValueError("Invalid job log redirect.")
            # Signed log URL is fetched anonymously, with no additional redirect.
            with build_opener(_NoRedirect()).open(Request(location), timeout=30) as response:
                return _read_log(response)
    except (URLError, OSError) as error:
        # A signed download URL must not appear in diagnostics.
        status = getattr(error, "code", None)
        raise ValueError(f"Job log download failed (HTTP {status})." if status
                         else "Job log download failed.") from None


def _output(log, message):
    return any(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z " +
                            re.escape(message), line) for line in log.splitlines())


def _absent(api, endpoint):
    try:
        api("GET", endpoint)
    except HTTPError as error:
        if error.code == 404:
            return True
        raise
    return False


class EffectVerifier:
    """Confirm actual worker output and the exact current GitHub result."""

    def __init__(self, repository, repository_id, default_branch, api, read_log):
        self.repository = repository
        self.repository_id = repository_id
        self.default = default_branch
        self.api = api
        self.read_log = read_log
        self.root = "repos/" + repository

    def _stage(self, worker, name):
        data = self.api("GET", self.root + f"/actions/runs/{worker}/jobs?per_page=100")
        rows = data["jobs"]
        if (type(data["total_count"]) is not int or data["total_count"] != len(rows)
                or len(rows) != 4 or len({row["name"] for row in rows}) != 4):
            raise ValueError("Incomplete effect job listing.")
        jobs = [row for row in rows if row["name"] == name]
        if len(jobs) != 1:
            raise ValueError("Missing effect job.")
        job = jobs[0]
        if (job["run_id"] != worker or job["status"] != "completed"
                or job["conclusion"] != "success"
                or type(job["id"]) is not int or job["id"] <= 0):
            raise ValueError("Unexpected effect job.")
        return self.read_log(job["id"])

    def __call__(self, request, worker):
        if request.execution == ("delete actions",):
            _, targets, _ = actions_push_inputs(request.parameters)
            log = self._stage(worker, "actions_delete")
            ids = [target["run_id"] for target in targets]
            for identifier in ids:
                if (not _output(log, f"Deleted Actions run: {identifier}")
                        or not _absent(self.api, self.root + f"/actions/runs/{identifier}")):
                    return Verification("blocked", "Actions deletion not confirmed.")
            return Verification("complete", json.dumps({"deleted_runs": ids}, sort_keys=True))

        number, sha = parse_pr_parameters(request.parameters)
        pr = self.api("GET", self.root + "/pulls/" + number)
        if (pr["number"] != int(number) or pr["state"] != "closed" or pr["merged"] is not True
                or pr["base"]["repo"]["full_name"] != self.repository
                or pr["base"]["repo"]["id"] != self.repository_id
                or pr["base"]["ref"] != self.default or pr["head"]["sha"] != sha):
            return Verification("blocked", "Reviewed PR merge state not confirmed.")
        evidence = {"pr": int(number), "head_sha": sha}
        if "pr_merge.py" in request.execution:
            merge_sha = validate_sha(pr["merge_commit_sha"])
            if not _output(self._stage(worker, "merge"), f"Merged PR #{number}: {merge_sha}"):
                return Verification("blocked", "Exact merge report not confirmed.")
            evidence["merge_sha"] = merge_sha
        if "branch_delete.py" in request.execution:
            branch = pr["head"]["ref"]
            repo = pr["head"]["repo"]
            if (not repo or repo["full_name"] != self.repository or repo["id"] != self.repository_id
                    or branch in {self.default, "main", "master"}
                    or not _output(self._stage(worker, "delete"), "Deleted merged PR head: " + branch)
                    or not _absent(self.api, self.root + "/git/ref/heads/" + quote(branch, safe="/"))):
                return Verification("blocked", "Exact branch deletion not confirmed.")
            evidence["deleted_branch"] = branch
        return Verification("complete", json.dumps(evidence, sort_keys=True))


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate plan JSON key.")
        result[key] = value
    return result


def _plan_bytes(path, expected):
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Expected full lowercase plan SHA-256.")
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular plan file.")
    with path.open("rb") as stream:
        raw = stream.read(_PLAN_LIMIT + 1)
    if len(raw) > _PLAN_LIMIT or sha256(raw).hexdigest() != expected:
        raise ValueError("Plan size or SHA-256 mismatch.")
    return raw


class ControllerSession:
    """Compile one trusted, digest-pinned manifest into a single-step runner."""

    def __init__(self, path, expected, routes, *, api=CLIENT.request, read_log=read_job_log,
                 expected_revision=None):
        data = json.loads(_plan_bytes(path, expected).decode("utf-8"), object_pairs_hook=_object)
        if (type(data) is not dict or set(data) != {
                "schema", "repository", "repository_id", "default_branch", "tasks"}
                or type(data["schema"]) is not int or data["schema"] != 1
                or type(data["tasks"]) is not list or not 1 <= len(data["tasks"]) <= 32):
            raise ValueError("Invalid controller plan schema.")
        self.repository = data["repository"]
        self.repository_id = data["repository_id"]
        self.default = data["default_branch"]
        self.api = api
        self.plan_id = expected
        self.expected_revision = (validate_sha(expected_revision) if expected_revision is not None else None)
        self.store = ControllerStore(self.repository, expected, api=api)
        registry = Registry()
        self._adapters = {}
        ids = set()
        log = lambda job: read_log(self.repository, job)
        effect = EffectVerifier(self.repository, self.repository_id, self.default, api, log)
        for row in data["tasks"]:
            if type(row) is not dict or set(row) != {"name", "route", "request"} or type(row["request"]) is not dict:
                raise ValueError("Invalid controller task schema.")
            identifier = row["request"]["request_id"]
            if not isinstance(identifier, str) or identifier in ids:
                raise ValueError("Duplicate or invalid request identity.")
            ids.add(identifier)
            request = json.dumps(row["request"], sort_keys=True, separators=(",", ":"),
                                 allow_nan=False).encode("utf-8")
            adapter = ControllerPush(self.repository, self.repository_id, self.default, expected,
                                     row["name"], row["route"], identifier, request, routes,
                                     log, effect, api=api)
            registry.add(row["name"], adapter.task(), duplicate="Duplicate controller task.")
            self._adapters[row["name"]] = adapter
        self.frame = ControllerFrame(expected, registry, self._restore_step, self.store.checkpoint)

    def _repo(self):
        repo = self.api("GET", "repos/" + self.repository)
        if (repo["full_name"], repo["id"], repo["default_branch"]) != (
                self.repository, self.repository_id, self.default):
            raise ValueError("Plan repository mismatch.")
        return repo

    def _restore(self):
        state = self.store.restore()
        if self.expected_revision is not None and self.store.revision != self.expected_revision:
            raise ValueError("Controller request state revision mismatch.")
        if state.plan_id != self.plan_id or state.tasks != self.frame.tasks:
            raise ValueError("Stored plan mismatch.")
        return state

    def _restore_step(self):
        state = self._restore()
        if not state.done and state.phase == "ready":
            if self.expected_revision is not None:
                raise ValueError("External step requires a persisted intent; use prepare.")
            repo = self._repo()
            # An installation/workflow token cannot satisfy owner ingress identity.
            actor = self.api("GET", "user")
            if (type(actor["id"]) is not int or actor["id"] != repo["owner"]["id"]
                    or actor.get("type") != "User"):
                raise ValueError("Fresh publication requires owner user credentials.")
        return state

    def _prepare(self):
        """Persist one external publication intent, then return its exact bytes.

        The external owner must recheck this state revision, base and absent
        request ref before creating the request once. Lost output is ambiguous:
        waiting states never issue a new publication descriptor.
        """
        old = self._restore()
        if old.done or old.phase != "ready":
            raise ValueError("External prepare requires a fresh ready task.")
        publication = self._adapters[old.current].external_request(old)
        intent = replace(old, phase="waiting", detail="Execution intent")
        if self.store.checkpoint(old, intent) is not True:
            raise ValueError("Checkpoint not confirmed.")
        return dict(asdict(intent), done=False, current=intent.current,
                    publication=dict(publication, state_sha=self.store.revision))

    def run(self, operation):
        self._repo()
        if operation == "prepare":
            return self._prepare()
        if operation == "init":
            state = self.frame.initial()
            self.store.initialize(state)
        elif operation == "status":
            state = self._restore()
        elif operation == "step":
            state = self.frame.run()
        else:
            raise ValueError("Unknown controller operation.")
        return dict(asdict(state), done=state.done, current=state.current)
