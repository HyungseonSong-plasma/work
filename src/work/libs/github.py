# FileRank: C
"""GitHub framework: wire contracts, routing, mutation and transport bindings."""

from dataclasses import dataclass
import json
import re
from urllib.parse import urlencode

from work.libs.frame import FrameContract, Registry, validate_unique
from work.libs._github_transport import CLIENT, GitHubClient, git_session


# Input and remote-state validation

def validate_sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("Expected a full lowercase Git commit SHA.")
    return value


def validate_pr_number(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError("Invalid pull request number.")
    return value


def require_default_ref(ref, default):
    if not isinstance(default, str) or not default or ref != f"refs/heads/{default}":
        raise ValueError("Run only on the current default branch.")


def is_unchanged_comment(comment):
    """Check the original comment timestamps; callers own approval policy."""
    return comment["created_at"] == comment["updated_at"]


def parse_execute_comment(body):
    prefix = "/execute "
    if not isinstance(body, str) or not body.startswith(prefix):
        raise ValueError("Not an execution command.")
    return json.loads(body[len(prefix):])


def parse_pr_parameters(raw):
    parameters = json.loads(raw)
    if not isinstance(parameters, dict) or set(parameters) != {
        "pr_number", "expected_head_sha"
    }:
        raise ValueError("Provide pr_number and expected_head_sha only.")
    return (validate_pr_number(parameters["pr_number"]),
            validate_sha(parameters["expected_head_sha"]))


def review_repository(api, repository, ref):
    """Read repository metadata and require its current default ref."""
    root = f"repos/{repository}"
    repo = api("GET", root)
    require_default_ref(ref, repo["default_branch"])
    return root, repo


def matches_pr_head(pr, repository, default, sha):
    """Compare the reviewed base repository/ref and exact head SHA."""
    return (pr["base"]["ref"] == default
            and pr["base"]["repo"]["full_name"] == repository
            and pr["head"]["sha"] == sha)


# Ordered workflow routing

class WorkflowRegistry:
    """Map exact, ordered execution chains to explicitly registered workflows."""

    def __init__(self):
        self._routes = Registry()

    @staticmethod
    def _key(execution):
        if isinstance(execution, (str, bytes)):
            raise ValueError("Execution must be a sequence of script names.")
        key = tuple(execution)
        if not key or any(not isinstance(name, str) or not name for name in key):
            raise ValueError("Expected a nonempty execution chain.")
        validate_unique(key, "Duplicate scripts in workflow route.")
        return key

    def register(self, execution, workflow):
        key = self._key(execution)
        self._routes.add(key, workflow, duplicate="Duplicate workflow route.",
                         validate=self._validate_workflow)

    @staticmethod
    def _validate_workflow(workflow):
        if (not isinstance(workflow, str) or not workflow.endswith((".yml", ".yaml"))
                or "/" in workflow or "\\" in workflow):
            raise ValueError("Expected a workflow filename.")
        stem = workflow.rsplit(".", 1)[0]
        if not stem.replace("_", "").replace("-", "").isalnum():
            raise ValueError("Expected a workflow filename.")

    def resolve(self, execution):
        key = self._key(execution)
        return self._routes.resolve(key, unknown="Unregistered workflow route.")


    @classmethod
    def from_entries(cls, entries, allowed_executions):
        """Load validated route data, never importing or executing configuration values."""
        if not isinstance(entries, list) or not entries:
            raise ValueError("Invalid workflow registry.")
        registry = cls()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"execution", "workflow"}:
                raise ValueError("Invalid workflow route entry.")
            if not isinstance(entry["execution"], list):
                raise ValueError("Workflow execution must be an array.")
            chain = cls._key(entry["execution"])
            if not set(chain).issubset(allowed_executions):
                raise ValueError("Workflow contains a disabled or unknown execution.")
            registry.register(chain, entry["workflow"])
        return registry


# A JSON mutation must be prepared before it can run and confirmed afterwards.
_GUARDED_JSON_MUTATION = FrameContract(("prepare", "mutate", "confirm"))


@dataclass(frozen=True)
class JsonMutation:
    api: object
    method: str
    endpoint: str
    payload: dict

    def execute(self):
        if type(self) is not JsonMutation or self.method not in ("POST", "PUT", "PATCH"):
            raise TypeError("Expected a prepared JSON mutation.")
        return self.api(self.method, self.endpoint, self.payload)


def guarded_json_mutation(prepare, confirm):
    """Bind domain checks around the fixed JSON mutation executor."""
    return _GUARDED_JSON_MUTATION.bind(prepare=prepare, mutate=JsonMutation.execute,
                                      confirm=confirm)


# Exact Push run identity (read-only; callers own polling and request persistence).

@dataclass(frozen=True)
class PushRunKey:
    repository: str
    repository_id: int
    workflow: str
    branch: str
    head_sha: str

    def __post_init__(self):
        if not isinstance(self.repository, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            raise ValueError("Expected owner/repository.")
        if type(self.repository_id) is not int or self.repository_id <= 0:
            raise ValueError("Invalid repository ID.")
        WorkflowRegistry._validate_workflow(self.workflow)
        if (not isinstance(self.branch, str) or not self.branch
                or self.branch.startswith("refs/") or self.branch.startswith("/")
                or any(not part or part in (".", "..") for part in self.branch.split("/"))
                or not re.fullmatch(r"[A-Za-z0-9_./-]+", self.branch)):
            raise ValueError("Expected a branch name.")
        validate_sha(self.head_sha)

    def verify(self, run):
        """Verify the GitHub response, not merely the query filters."""
        if not isinstance(run, dict):
            raise ValueError("Invalid workflow run.")
        for field in ("repository", "head_repository"):
            repo = run.get(field)
            if (not isinstance(repo, dict) or type(repo.get("id")) is not int
                    or repo["id"] != self.repository_id
                    or repo.get("full_name") != self.repository):
                raise ValueError("Run repository mismatch.")
        if (run.get("path") != f".github/workflows/{self.workflow}"
                or run.get("head_branch") != self.branch
                or run.get("head_sha") != self.head_sha
                or run.get("event") != "push"
                or type(run.get("run_attempt")) is not int
                or run["run_attempt"] != 1
                or type(run.get("id")) is not int or run["id"] <= 0
                or type(run.get("workflow_id")) is not int or run["workflow_id"] <= 0):
            raise ValueError("Run identity mismatch.")
        return run["id"]


def find_push_run(api, key):
    """Return one independently re-fetched run, None for absent; never guess/retry.

    GitHub filtered run searches are capped at 1000 results. Reject incomplete,
    inconsistent or ambiguous responses instead of treating them as absence.
    """
    if not isinstance(key, PushRunKey):
        raise TypeError("Expected PushRunKey.")
    root = f"repos/{key.repository}/actions"
    endpoint = f"{root}/workflows/{key.workflow}/runs"
    found = []
    total = None
    for page in range(1, 11):
        query = urlencode({"branch": key.branch, "head_sha": key.head_sha,
                           "event": "push", "per_page": 100, "page": page})
        result = api("GET", f"{endpoint}?{query}")
        if (not isinstance(result, dict) or type(result.get("total_count")) is not int
                or not 0 <= result["total_count"] <= 1000
                or not isinstance(result.get("workflow_runs"), list)):
            raise ValueError("Invalid or incomplete run listing.")
        count = result["total_count"]
        if total is None:
            total = count
        rows = result["workflow_runs"]
        if total != count or len(rows) != min(100, max(0, total - len(found))):
            raise ValueError("Inconsistent run listing.")
        for run in rows:
            found.append((key.verify(run), run["workflow_id"]))
        if len(found) == total:
            break
    if len(found) != total:
        raise ValueError("Incomplete run listing.")
    if not found:
        return None
    if len(found) != 1:
        raise ValueError("Ambiguous push run identity.")
    run_id, workflow_id = found[0]
    run = api("GET", f"{root}/runs/{run_id}")
    if key.verify(run) != run_id or run["workflow_id"] != workflow_id:
        raise ValueError("Run changed during lookup.")
    return run
