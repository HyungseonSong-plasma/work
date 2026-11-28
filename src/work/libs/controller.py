# FileRank: C
"""One-task resumable lifecycle; adapters own storage and evidence semantics."""

from dataclasses import InitVar, dataclass, field, replace

from work.libs.frame import FrameContract, Registry, validate_callback, validate_unique


CONTROLLER_FRAME = FrameContract(("restore", "select", "execute", "verify", "checkpoint"))


def _nonempty(value):
    return type(value) is str and bool(value.strip())


@dataclass(frozen=True)
class Task:
    name: str
    execute: object
    verify: object

    def __post_init__(self):
        if not _nonempty(self.name):
            raise ValueError("Invalid task name.")
        for callback in (self.execute, self.verify):
            validate_callback(callback, 1, error_type=ValueError,
                              message="Task callbacks must accept state.")


@dataclass(frozen=True)
class Verification:
    status: str
    evidence: str

    def __post_init__(self):
        if self.status not in ("complete", "waiting", "blocked") or not _nonempty(self.evidence):
            raise ValueError("Invalid verification result.")


@dataclass(frozen=True)
class ControllerState:
    """Ordered plan identity, completed evidence prefix and current task phase."""

    plan_id: str
    tasks: tuple
    evidence: tuple = ()
    phase: str = "ready"
    detail: str = ""

    def __post_init__(self):
        if (not _nonempty(self.plan_id) or type(self.tasks) is not tuple
                or not self.tasks or not all(map(_nonempty, self.tasks))):
            raise ValueError("Invalid controller plan.")
        validate_unique(self.tasks, "Duplicate task name.")
        if (type(self.evidence) is not tuple or len(self.evidence) > len(self.tasks)
                or not all(map(_nonempty, self.evidence))):
            raise ValueError("Invalid completed evidence prefix.")
        if self.phase == "ready":
            if self.detail != "":
                raise ValueError("Ready state cannot contain a pending detail.")
        elif (self.phase not in ("waiting", "blocked") or self.done
              or not _nonempty(self.detail)):
            raise ValueError("Invalid pending state.")

    @property
    def done(self):
        return len(self.evidence) == len(self.tasks)

    @property
    def current(self):
        return None if self.done else self.tasks[len(self.evidence)]


@dataclass(frozen=True)
class ControllerFrame:
    """Run at most one task; never redispatch a persisted execution intent.

    restore() returns trusted state; checkpoint(old, new) must atomically persist
    only if old still matches, returning exactly True after durable success.
    execute(state) uses a stable plan/task identity; verify(state) reconciles
    read-only external evidence and returns Verification, not a success claim.
    An ambiguous dispatch remains waiting for reconciliation/operator recovery.
    Adapters own exclusive execution, authorization, plan revision and persistence.
    """

    plan_id: str
    registry: InitVar[Registry]
    restore: object
    checkpoint: object
    _tasks: tuple = field(init=False, repr=False)

    def __post_init__(self, registry):
        if not _nonempty(self.plan_id) or not isinstance(registry, Registry) or not registry:
            raise ValueError("Expected a named nonempty task registry.")
        tasks = tuple(registry.items())
        if any(type(task) is not Task or name != task.name for name, task in tasks):
            raise ValueError("Task registry identity mismatch.")
        object.__setattr__(self, "_tasks", tuple(task for _, task in tasks))
        validate_callback(self.restore, 0, error_type=ValueError, message="Invalid restore callback.")
        validate_callback(self.checkpoint, 2, error_type=ValueError, message="Invalid checkpoint callback.")

    @property
    def tasks(self):
        return tuple(task.name for task in self._tasks)

    def initial(self):
        return ControllerState(self.plan_id, self.tasks)

    def _select(self, state):
        if (type(state) is not ControllerState or state.plan_id != self.plan_id
                or state.tasks != self.tasks):
            raise ValueError("Controller state does not match the registered plan.")
        return state

    def _persist(self, old, new):
        if old != new and self.checkpoint(old, new) is not True:
            raise ValueError("Checkpoint not confirmed.")
        return new

    def _execute(self, state):
        if state.done or state.phase != "ready":
            return state
        intent = self._persist(state, replace(state, phase="waiting", detail="Execution intent"))
        self._tasks[len(intent.evidence)].execute(intent)
        return intent

    def _verify(self, state):
        if state.done or state.phase == "blocked":
            return state, state
        result = self._tasks[len(state.evidence)].verify(state)
        if type(result) is not Verification:
            raise ValueError("Expected verified evidence result.")
        if result.status == "complete":
            return state, replace(state, evidence=(*state.evidence, result.evidence),
                                  phase="ready", detail="")
        return state, replace(state, phase=result.status, detail=result.evidence)

    def _checkpoint(self, states):
        return self._persist(*states)

    def run(self):
        return CONTROLLER_FRAME.bind(restore=lambda _: self.restore(), select=self._select,
                                     execute=self._execute, verify=self._verify,
                                     checkpoint=self._checkpoint).execute(None)
