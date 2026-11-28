# FileRank: C
"""GitHub workflow context and regulated command plan composition."""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from work.libs.command import CommandPlan
from work.libs.github import parse_pr_parameters, validate_sha


def require_execution_membership(executions, routes, *, unknown):
    """Require a nonempty registered chain before dispatch or subprocess execution."""
    if not executions or any(name not in routes for name in executions):
        raise ValueError(unknown)


def _identity(ctx, args):
    return ctx


class Context:
    """Per-invocation environment and reporting; no mutation of GitHub resources."""

    def __init__(self, env=None):
        self.env = dict(os.environ if env is None else env)

    @property
    def repository(self):
        return self.env["GITHUB_REPOSITORY"]

    @property
    def ref(self):
        return self.env["GITHUB_REF"]

    @property
    def actor_id(self):
        return self.env["GITHUB_ACTOR_ID"]

    @property
    def workflow_ref(self):
        return self.env["GITHUB_WORKFLOW_REF"]

    @property
    def run_id(self):
        return int(self.env["GITHUB_RUN_ID"])

    @property
    def execution(self):
        return self.env["EXECUTION"]

    @property
    def parameters(self):
        return self.env["EXECUTION_INPUTS"]

    @property
    def remote(self):
        return self.env["GITHUB_SERVER_URL"].rstrip("/") + f"/{self.repository}.git"

    def require_event(self, name, fresh=False):
        if self.env["GITHUB_EVENT_NAME"] != name or (
                fresh and self.env["GITHUB_RUN_ATTEMPT"] != "1"):
            raise ValueError(f"Requires {name}" + (" (first attempt)." if fresh else "."))
        return self

    def read_event(self):
        with open(self.env["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
            return json.load(stream)

    def summary(self, message):
        path = self.env.get("GITHUB_STEP_SUMMARY")
        if path:
            with Path(path).open("a", encoding="utf-8") as stream:
                stream.write(message)

    def report(self, message, detail=None):
        print(message, flush=True)
        self.summary((message if detail is None else detail) + "\n")


class PRContext(Context):
    """Validated PR execution parameters; remote state checks remain in handlers."""

    def __init__(self, execution, env=None, *, resolve):
        super().__init__(env)
        self.execution_id = execution
        self.resolve = resolve

    def validate(self):
        self.require_event("workflow_dispatch", fresh=True)
        self.resolve(self.execution_id, self.parameters)
        number, sha = parse_pr_parameters(self.parameters)
        # Require repository and ref before exposing the validated PR fields.
        self.repository, self.ref
        self.number, self.sha = number, sha
        return self


def _validate_context(ctx, args):
    return ctx.validate()


def context_plan(prepare, action, *, validate=_validate_context,
                 preflight=None, report=None, returns_status=False):
    """Compose a context factory and validator with the common command runner."""
    if preflight is not None:
        def prepare_context(args):
            preflight(args)
            return prepare(args)
    else:
        prepare_context = prepare
    return CommandPlan(prepare_context, validate, action, report, returns_status)


def workflow_plan(event, action, *, validate=_identity, report=None, returns_status=False):
    """Require the expected event and first attempt before command validation."""
    def verify(ctx, args):
        ctx.require_event(event, fresh=True)
        return validate(ctx, args)

    return context_plan(lambda args: Context(), action, validate=verify,
                        report=report, returns_status=returns_status)


def pr_plan(execution, action, *, resolve, preflight=None, report=None):
    """Enforce PR context validation, including fixed execution identifier."""
    return context_plan(lambda args: PRContext(execution, resolve=resolve), action,
                        preflight=preflight, report=report)


# Push requests are data only. Route and operation parameter policy are injected.

@dataclass(frozen=True)
class PushRequest:
    request_id: str
    base_sha: str
    execution: tuple
    parameters: str
    workflow: str


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError("Nonstandard JSON constant.")


def parse_push_request(raw, *, branch, route, workflow, routes, validate_parameters):
    """Parse a bounded UTF-8 request and bind it to an explicitly selected route.

    The caller supplies trusted route/parameter policy, independently verifies
    the base/commit/approval, and persists the request identity. This function
    neither authorizes an operation nor performs any remote side effect.
    """
    if not isinstance(raw, bytes) or not 0 < len(raw) <= 8192:
        raise ValueError("Expected a nonempty UTF-8 request of at most 8192 bytes.")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object,
                      parse_constant=_reject_json_constant)
    if (not isinstance(data, dict)
            or set(data) != {"schema", "request_id", "base_sha", "execution", "parameters"}
            or type(data["schema"]) is not int or data["schema"] != 1):
        raise ValueError("Invalid push request schema.")
    request_id = data["request_id"]
    if (not isinstance(request_id, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", request_id)
            or not isinstance(route, str)
            or not re.fullmatch(r"[a-z][a-z0-9-]*", route)
            or branch != f"run/{route}/{request_id}"):
        raise ValueError("Request and branch identity mismatch.")
    base_sha = validate_sha(data["base_sha"])
    if not isinstance(data["execution"], list) or not isinstance(data["parameters"], dict):
        raise ValueError("Expected execution array and parameters object.")
    execution = tuple(data["execution"])
    if routes.resolve(execution) != workflow:
        raise ValueError("Request workflow mismatch.")
    parameters = json.dumps(data["parameters"], sort_keys=True,
                            separators=(",", ":"), allow_nan=False)
    validate_parameters(execution, parameters)
    return PushRequest(request_id, base_sha, execution, parameters, workflow)
