# FileRank: C
"""Trusted default-branch receiver for immutable external controller operations."""

import base64
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from work.github.controller_plan import ControllerSession, _object, _PLAN_LIMIT
from work.libs.github import CLIENT, PushRunKey, find_push_run, validate_sha


_RECEIPT = "push_controller_request.yml"
_RECEIVER = ".github/workflows/controller.yml"
_PATH = "controller.json"
_LIMIT = 4 * ((_PLAN_LIMIT + 2) // 3) + 2048


def _envelope(raw, repository, repository_id, default, branch):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= _LIMIT:
        raise ValueError("Invalid controller envelope size.")
    row = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    if (type(row) is not dict or set(row) != {
            "schema", "operation", "plan_sha256", "plan_base64", "expected_state_sha"}
            or type(row["schema"]) is not int or row["schema"] != 1
            or row["operation"] not in ("init", "status", "prepare", "step")
            or not isinstance(row["plan_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", row["plan_sha256"])
            or not isinstance(row["plan_base64"], str)):
        raise ValueError("Invalid controller envelope.")
    digest = row["plan_sha256"]
    if not re.fullmatch(r"controller/run/" + digest + r"/[a-z0-9][a-z0-9_-]{0,63}", branch):
        raise ValueError("Controller envelope branch mismatch.")
    revision = row["expected_state_sha"]
    if row["operation"] == "init":
        if revision is not None:
            raise ValueError("Init requires an absent state revision.")
    else:
        validate_sha(revision)
    raw_plan = base64.b64decode(row["plan_base64"], validate=True)
    if (not 0 < len(raw_plan) <= _PLAN_LIMIT
            or sha256(raw_plan).hexdigest() != digest):
        raise ValueError("Controller envelope plan digest mismatch.")
    plan = json.loads(raw_plan.decode("utf-8"), object_pairs_hook=_object)
    if (type(plan) is not dict or type(plan.get("repository_id")) is not int
            or (plan.get("repository"), plan["repository_id"], plan.get("default_branch"))
            != (repository, repository_id, default)):
        raise ValueError("Controller envelope repository mismatch.")
    return row["operation"], digest, raw_plan, revision


def _request_bytes(api, root, base, head):
    def tree(commit_sha):
        commit = api("GET", root + "/git/commits/" + commit_sha)
        if commit["sha"] != commit_sha:
            raise ValueError("Controller commit identity mismatch.")
        sha = validate_sha(commit["tree"]["sha"])
        data = api("GET", root + "/git/trees/" + sha)
        if data["sha"] != sha or data["truncated"] is not False:
            raise ValueError("Controller tree identity mismatch.")
        return commit, data["tree"]

    commit, entries = tree(head)
    if [p["sha"] for p in commit["parents"]] != [base]:
        raise ValueError("Controller request must be one commit on receiver SHA.")
    _, original = tree(base)
    added = [item for item in entries if item["path"] == _PATH]
    def identity(rows):
        return sorted((x["path"], x["mode"], x["type"], x["sha"]) for x in rows)
    if (any(x["path"] == _PATH for x in original) or len(added) != 1
            or identity(original) != identity([x for x in entries if x["path"] != _PATH])
            or (added[0]["mode"], added[0]["type"]) != ("100644", "blob")):
        raise ValueError("Only a regular controller.json may be added.")
    sha = validate_sha(added[0]["sha"])
    blob = api("GET", root + "/git/blobs/" + sha)
    if (blob["sha"] != sha or blob["encoding"] != "base64"
            or type(blob["size"]) is not int or not 0 < blob["size"] <= _LIMIT):
        raise ValueError("Invalid controller envelope blob.")
    raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
    if len(raw) != blob["size"]:
        raise ValueError("Controller envelope blob size mismatch.")
    return raw


def _state_api(api, root, digest, operation, revision):
    """Limit receiver writes to the selected state checkpoint, not worker refs."""
    git = root + "/git/"
    ref = "refs/heads/controller-state/" + digest
    def request(method, endpoint, payload=None):
        if method == "GET":
            return api(method, endpoint, payload)
        allowed = False
        if operation != "status" and type(payload) is dict:
            if method == "POST" and endpoint == git + "trees":
                rows = payload.get("tree")
                if set(payload) == {"tree"} and type(rows) is list and len(rows) == 1:
                    row = rows[0]
                    allowed = (type(row) is dict and set(row) == {"path", "mode", "type", "content"}
                               and (row["path"], row["mode"], row["type"]) == ("state.json", "100644", "blob")
                               and type(row["content"]) is str
                               and json.loads(row["content"], object_pairs_hook=_object).get("plan_id") == digest)
            elif method == "POST" and endpoint == git + "commits":
                allowed = (set(payload) == {"message", "tree", "parents"}
                           and payload["parents"] == ([] if operation == "init" else [revision]))
            elif operation == "init" and method == "POST" and endpoint == git + "refs":
                allowed = set(payload) == {"ref", "sha"} and payload["ref"] == ref
            elif operation != "init" and method == "PATCH" and endpoint == git + ref:
                allowed = set(payload) == {"sha", "force"} and payload["force"] is False
        if not allowed:
            raise ValueError("Controller receiver permits only its own state checkpoint.")
        return api(method, endpoint, payload)
    return request


def receive(ctx, routes, api=CLIENT.request):
    """Accept only a successful owner receipt from the exact default-branch base."""
    ctx.require_event("workflow_run", fresh=True)
    event = ctx.read_event()
    repo, upstream = event["repository"], event["workflow_run"]
    default = repo["default_branch"]
    if (ctx.env["GITHUB_API_URL"] != "https://api.github.com"
            or repo["full_name"] != ctx.repository or event["action"] != "completed"
            or ctx.ref != "refs/heads/" + default
            or ctx.workflow_ref != ctx.repository + "/" + _RECEIVER + "@" + ctx.ref):
        raise ValueError("Unexpected controller receiver context.")
    root = "repos/" + ctx.repository
    live = api("GET", root)
    if (live["full_name"], live["id"], live["default_branch"], live["owner"]["id"]) != (
            ctx.repository, repo["id"], default, repo["owner"]["id"]):
        raise ValueError("Controller receiver repository drift.")
    base = validate_sha(ctx.env["GITHUB_SHA"])
    branch, head = upstream["head_branch"], validate_sha(upstream["head_sha"])
    key = PushRunKey(ctx.repository, repo["id"], _RECEIPT, branch, head)
    run = find_push_run(api, key)
    if (run is None or run["id"] != upstream["id"]
            or run["workflow_id"] != upstream["workflow_id"]
            or run["status"] != "completed" or run["conclusion"] != "success"
            or run["actor"]["id"] != repo["owner"]["id"]):
        raise ValueError("Untrusted controller receipt.")
    for name, expected in ((default, base), (branch, head)):
        ref = api("GET", root + "/git/ref/heads/" + name)
        if (ref["ref"] != "refs/heads/" + name or ref["object"]["type"] != "commit"
                or ref["object"]["sha"] != expected):
            raise ValueError("Controller receiver ref drift.")
    raw = _request_bytes(api, root, base, head)
    operation, digest, plan, revision = _envelope(raw, ctx.repository, repo["id"], default, branch)
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "plan.json"
        path.write_bytes(plan)
        session = ControllerSession(path, digest, routes,
                                    api=_state_api(api, root, digest, operation, revision),
                                    expected_revision=revision)
        result = session.run(operation)
        ctx.report(json.dumps({"probe": "CONTROLLER_OPERATION_RESULT", "receipt_run_id": run["id"],
                               "request_sha": head, "receiver_run_id": ctx.run_id,
                               "receiver_sha": base, "operation": operation,
                               "state_sha": session.store.revision, "result": result}, sort_keys=True))
    return 1 if result["phase"] == "blocked" else 0
