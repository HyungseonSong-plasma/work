# FileRank: C
"""Resolve an exact Push request on the trusted default-branch receiver."""

import base64
import json
import re

from work.libs.github import (CLIENT, PushRunKey, WorkflowRegistry, find_push_run,
                              parse_pr_parameters, validate_pr_number, is_unchanged_comment)
from work.github.actions import actions_request, validate_actions_source, _approved_targets
from work.libs.workflow import parse_push_request


def validate_request(ctx, routes, api=CLIENT.request):
    ctx.require_event("workflow_run", fresh=True)
    event = ctx.read_event()
    repo = event["repository"]
    upstream = event["workflow_run"]
    if (repo["full_name"] != ctx.repository
            or ctx.ref != "refs/heads/" + repo["default_branch"]
            or ctx.workflow_ref != ctx.repository + "/.github/workflows/push_request_validation.yml@" + ctx.ref
            or event["action"] != "completed"):
        raise ValueError("Unexpected receiver context.")
    branch = upstream["head_branch"]
    parts = branch.split("/")
    if len(parts) != 3 or parts[0] != "run" or parts[1] not in ("single", "serial", "actions-delete"):
        raise ValueError("Unexpected request branch.")
    route = parts[1]
    key = PushRunKey(ctx.repository, repo["id"], "push_" + route.replace("-", "_") + "_request.yml",
                     branch, upstream["head_sha"])
    main_sha = ctx.env["GITHUB_SHA"]
    # Emit identity even if later validation rejects the request.
    ctx.report(json.dumps({"probe": "PUSH_REQUEST_RECEIVED", "ingress_run_id": upstream["id"],
                          "push_sha": key.head_sha, "branch": branch, "worker_run_id": ctx.run_id,
                          "worker_sha": main_sha}, sort_keys=True))
    run = find_push_run(api, key)
    if (run is None or run["id"] != upstream["id"]
            or run["workflow_id"] != upstream["workflow_id"]
            or run["status"] != "completed" or run["conclusion"] != "success"
            or run["actor"]["id"] != repo["owner"]["id"]):
        raise ValueError("Unexpected upstream identity or result.")
    root = "repos/" + ctx.repository
    commit = api("GET", root + "/git/commits/" + key.head_sha)
    if commit["sha"] != key.head_sha or [p["sha"] for p in commit["parents"]] != [main_sha]:
        raise ValueError("Request must be a single commit on the receiver's main SHA.")
    diff = api("GET", root + "/compare/" + main_sha + "..." + key.head_sha)
    files = diff["files"]
    if (diff["ahead_by"] != 1 or diff["behind_by"] != 0 or len(files) != 1
            or files[0]["filename"] != "request.json" or files[0]["status"] != "added"):
        raise ValueError("Only a new request.json may be added.")
    tree = api("GET", root + "/git/trees/" + commit["tree"]["sha"])
    entry = [item for item in tree["tree"] if item["path"] == "request.json"]
    if tree["truncated"] or len(entry) != 1 or entry[0]["type"] != "blob" or entry[0]["mode"] != "100644":
        raise ValueError("Expected a regular request blob.")
    blob = api("GET", root + "/git/blobs/" + entry[0]["sha"])
    if blob["sha"] != entry[0]["sha"] or blob["encoding"] != "base64" or not 0 < blob["size"] <= 8192:
        raise ValueError("Invalid request blob.")
    raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
    if len(raw) != blob["size"]:
        raise ValueError("Request size mismatch.")
    if route == "actions-delete":
        action_routes = WorkflowRegistry()
        action_routes.register(("delete actions",), "actions_delete.yml")
        request = parse_push_request(raw, branch=branch, route=route,
                                     workflow="actions_delete.yml", routes=action_routes,
                                     validate_parameters=lambda chain, parameters: actions_push_inputs(parameters))
        _, targets, _ = actions_push_inputs(request.parameters)
        if any(target["run_id"] in (run["id"], ctx.run_id) for target in targets):
            raise ValueError("Cannot delete the request or current worker run.")
    else:
        request = parse_push_request(raw, branch=branch, route=route, workflow=route + "_run.yml",
                                     routes=routes,
                                     validate_parameters=lambda chain, parameters: parse_pr_parameters(parameters))
    if request.base_sha != main_sha:
        raise ValueError("Request base drift.")
    # Owner-controlled push is the manual submission path. Queue work must retain
    # exact owner approval provenance. All legacy probe IDs remain read-only.
    apply = authorize_apply(ctx, repo, request, api)
    ctx.report(json.dumps({"probe": "PUSH_WORKER_VALIDATION_PASS",
                          "request_id": request.request_id, "execution": request.execution,
                          "ingress_run_id": run["id"], "push_sha": key.head_sha,
                          "worker_run_id": ctx.run_id, "worker_sha": main_sha,
                          "mutation": False, "apply_requested": apply}, sort_keys=True))
    return request, apply


def authorize_apply(ctx, repo, request, api):
    """Explicit manual opt-in or a matching unchanged owner /queue approval."""
    identifier = request.request_id
    if not identifier.startswith("apply-"):
        return False
    if request.execution == ("delete actions",):
        return authorize_actions_apply(ctx, repo, request, api)
    if re.fullmatch(r"apply-manual-[a-z0-9][a-z0-9_-]*", identifier):
        return True
    match = re.fullmatch(r"apply-queue-([1-9][0-9]*)", identifier)
    if not match:
        raise ValueError("Unknown apply request identity.")
    comment_id = int(match.group(1))
    number, sha = parse_pr_parameters(request.parameters)
    root = "repos/" + ctx.repository
    comment = api("GET", root + "/issues/comments/" + str(comment_id))
    api_url = ctx.env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    if (comment["id"] != comment_id or comment["user"]["id"] != repo["owner"]["id"]
            or comment["author_association"] != "OWNER"
            or comment["created_at"] != comment["updated_at"]
            or comment["issue_url"] != f"{api_url}/{root}/issues/{number}"
            or not comment["body"].startswith("/queue ")):
        raise ValueError("Invalid queue approval.")
    approved = json.loads(comment["body"][len("/queue "):])
    if approved != {"execution": " - ".join(request.execution), "expected_head_sha": sha}:
        raise ValueError("Queue approval does not match request.")
    return True


def actions_push_inputs(parameters):
    """Reuse existing single/batch wire contract; source_pr is approval metadata."""
    data = json.loads(parameters)
    if not isinstance(data, dict):
        raise ValueError("Expected Actions parameters.")
    source = data.pop("source_pr", None)
    if source is not None:
        source = validate_pr_number(source)
    if "execution" in data:
        raise ValueError("Execution belongs to the request envelope.")
    inputs = actions_request(dict(data, execution="delete actions"))
    return inputs, _approved_targets(inputs, "runs" in inputs), source


def _parse_queue(body):
    if not isinstance(body, str) or not body.startswith("/queue "):
        raise ValueError("Expected an owner queue approval.")
    return json.loads(body[len("/queue "):])


def authorize_actions_apply(ctx, repo, request, api):
    inputs, _, source = actions_push_inputs(request.parameters)
    identifier = request.request_id
    if re.fullmatch(r"apply-manual-[a-z0-9][a-z0-9_-]*", identifier):
        if source is not None:
            raise ValueError("Manual Actions deletion cannot include queue source.")
        return True
    match = re.fullmatch(r"apply-queue-([1-9][0-9]*)", identifier)
    if not match or source is None:
        raise ValueError("Expected queue comment ID and source PR.")
    validate_actions_source(api, ctx.repository, repo, "comment-" + match.group(1),
                            source, inputs,
                            api_url=ctx.env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
                            parse=_parse_queue)
    return True
