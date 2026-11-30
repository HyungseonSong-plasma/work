# FileRank: C
"""GitHub-backed ControllerState checkpoints on a dedicated append-only ref."""

import base64
from dataclasses import asdict
import json
import re
from urllib.error import HTTPError
from uuid import uuid4

from work.libs.controller import ControllerState
from work.libs.github import CLIENT, validate_sha


_PATH = "state.json"
_LIMIT = 65536


def _encode(state):
    if type(state) is not ControllerState:
        raise ValueError("Expected ControllerState.")
    if type(state.phase) is not str or type(state.detail) is not str:
        raise ValueError("Invalid state text fields.")
    raw = (json.dumps(dict(asdict(state), schema=1), sort_keys=True,
                      ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(raw) > _LIMIT:
        raise ValueError("Controller state exceeds size limit.")
    return raw


def _decode(raw):
    if not 0 < len(raw) <= _LIMIT:
        raise ValueError("Invalid state size.")
    data = json.loads(raw.decode("ascii"))
    if (type(data) is not dict or set(data) != {
            "schema", "plan_id", "tasks", "evidence", "phase", "detail"}
            or type(data["schema"]) is not int or data["schema"] != 1
            or type(data["tasks"]) is not list or type(data["evidence"]) is not list):
        raise ValueError("Invalid controller state schema.")
    state = ControllerState(data["plan_id"], tuple(data["tasks"]), tuple(data["evidence"]),
                            data["phase"], data["detail"])
    # Canonical round-trip rejects duplicate keys, alternate encodings and extra fields.
    if _encode(state) != raw:
        raise ValueError("Noncanonical controller state.")
    return state


def _transition(old, new):
    if (old.plan_id != new.plan_id or old.tasks != new.tasks or old.done
            or old.phase == "blocked" or old == new):
        raise ValueError("Invalid checkpoint transition.")
    if old.phase == "ready":
        valid = new.phase == "waiting" and new.evidence == old.evidence
    else:
        valid = ((new.phase in ("waiting", "blocked") and new.evidence == old.evidence)
                 or (new.phase == "ready" and new.evidence[:-1] == old.evidence
                     and len(new.evidence) == len(old.evidence) + 1))
    if not valid:
        raise ValueError("Invalid checkpoint transition.")


class ControllerStore:
    """One runner's revision-bound restore/checkpoint callbacks.

    The branch must be dedicated to this plan and append-only: no force pushes,
    deletion or reuse. The caller owns authorization, exclusive runner use and
    trusted evidence. A unique child commit plus non-force ref update prevents
    competing writers from both acquiring the same revision under that contract.
    Ambiguous writes fail closed; the next invocation must restore again.
    """

    def __init__(self, repository, plan_id, *, api=CLIENT.request):
        if (type(repository) is not str or not re.fullmatch(
                r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repository)
                or type(plan_id) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", plan_id)):
            raise ValueError("Invalid controller storage identity.")
        self._root = "repos/" + repository + "/git/"
        self.plan_id = plan_id
        self.branch = "controller-state/" + plan_id
        self._api = api
        self._snapshot = None

    def _ref_sha(self, ref):
        if ref["ref"] != "refs/heads/" + self.branch or ref["object"]["type"] != "commit":
            raise ValueError("Unexpected controller ref.")
        return validate_sha(ref["object"]["sha"])

    def _head(self):
        return self._ref_sha(self._api("GET", self._root + "ref/heads/" + self.branch))

    def _read(self, head):
        commit = self._api("GET", self._root + "commits/" + head)
        tree_sha = validate_sha(commit["tree"]["sha"])
        if commit["sha"] != head:
            raise ValueError("Controller commit mismatch.")
        tree = self._api("GET", self._root + "trees/" + tree_sha)
        if tree["sha"] != tree_sha or tree["truncated"] is not False or len(tree["tree"]) != 1:
            raise ValueError("Unexpected controller tree.")
        entry = tree["tree"][0]
        if (entry["path"], entry["mode"], entry["type"]) != (_PATH, "100644", "blob"):
            raise ValueError("Expected a regular state file.")
        blob_sha = validate_sha(entry["sha"])
        blob = self._api("GET", self._root + "blobs/" + blob_sha)
        if (blob["sha"] != blob_sha or blob["encoding"] != "base64"
                or type(blob["size"]) is not int or not 0 < blob["size"] <= _LIMIT):
            raise ValueError("Unexpected controller blob.")
        raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
        if len(raw) != blob["size"]:
            raise ValueError("Controller blob size mismatch.")
        state = _decode(raw)
        if state.plan_id != self.plan_id:
            raise ValueError("Controller plan mismatch.")
        return state

    @property
    def revision(self):
        """Return the revision of the last confirmed restore or checkpoint."""
        if self._snapshot is None:
            raise ValueError("No confirmed controller revision.")
        return self._snapshot[0]

    def restore(self):
        self._snapshot = None
        head = self._head()
        state = self._read(head)
        self._snapshot = (head, state)
        return state

    def _commit(self, state, parents):
        raw = _encode(state)
        tree = self._api("POST", self._root + "trees", {"tree": [
            {"path": _PATH, "mode": "100644", "type": "blob", "content": raw.decode("ascii")}
        ]})
        # Distinct contenders must not accidentally generate the same Git object.
        commit = self._api("POST", self._root + "commits", {
            "message": "Controller checkpoint " + uuid4().hex,
            "tree": validate_sha(tree["sha"]), "parents": parents,
        })
        head = validate_sha(commit["sha"])
        if head in parents:
            raise ValueError("Unexpected checkpoint commit identity.")
        return head

    def _confirm(self, ref, head, state):
        if self._ref_sha(ref) != head or self._head() != head or self._read(head) != state:
            raise ValueError("Controller checkpoint not confirmed.")
        self._snapshot = (head, state)
        return True

    def initialize(self, initial):
        """Explicitly create a new state-only branch; never reset an existing ref."""
        self._snapshot = None
        _encode(initial)
        if initial.plan_id != self.plan_id or initial.phase != "ready" or initial.evidence:
            raise ValueError("Expected fresh state for this plan.")
        try:
            self._head()
        except HTTPError as error:
            if error.code != 404:
                raise
        else:
            raise ValueError("Controller ref already exists.")
        head = self._commit(initial, [])
        ref = self._api("POST", self._root + "refs",
                        {"ref": "refs/heads/" + self.branch, "sha": head})
        return self._confirm(ref, head, initial)

    def checkpoint(self, old, new):
        """Advance only the revision returned by this store's last confirmed read."""
        snapshot, self._snapshot = self._snapshot, None
        _encode(old)
        _encode(new)
        if snapshot is None or snapshot[1] != old or old.plan_id != self.plan_id:
            raise ValueError("Checkpoint requires the restored revision.")
        _transition(old, new)
        parent = snapshot[0]
        if self._head() != parent:
            raise ValueError("Controller revision changed.")
        head = self._commit(new, [parent])
        ref = self._api("PATCH", self._root + "refs/heads/" + self.branch,
                        {"sha": head, "force": False})
        return self._confirm(ref, head, new)
