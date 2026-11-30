# FileRank: C
"""Offline controller lifecycle, recovery and architecture contracts."""

from dataclasses import FrozenInstanceError, replace
from unittest.mock import Mock

from work.libs.controller import ControllerFrame, ControllerState, Task, Verification
from work.libs.frame import Registry
from work.libs.testing import TestSuite
from tests.wiring import register


def fixture():
    registry = Registry()
    calls = []
    first = Task("first", Mock(), Mock(return_value=Verification("complete", "sha-1")))
    second = Task("second", Mock(), Mock(return_value=Verification("complete", "run-2")))
    for task in (first, second):
        registry.add(task.name, task, duplicate="Duplicate task.")
    store = [ControllerState("plan-v1", ("first", "second"))]

    def checkpoint(old, new):
        calls.append((old, new))
        if store[0] != old:
            return False
        store[0] = new
        return True

    frame = ControllerFrame("plan-v1", registry, lambda: store[0], checkpoint)
    return frame, store, calls, registry, first, second


class StateRemote:
    """Minimal append-only Git data API simulator, including competing updates."""

    def __init__(self):
        self.ref = None
        self.objects = {}
        self.calls = []
        self.counter = 0
        self.before_patch = None
        self.lose_response = False

    def _save(self, data):
        self.counter += 1
        sha = f"{self.counter:040x}"
        self.objects[sha] = dict(data, sha=sha)
        return self.objects[sha]

    def _ref(self):
        return {"ref": "refs/heads/controller-state/plan-v1",
                "object": {"type": "commit", "sha": self.ref}}

    def __call__(self, method, endpoint, payload=None):
        from urllib.error import HTTPError
        import base64
        self.calls.append((method, endpoint, payload))
        kind = endpoint.split("/git/", 1)[1]
        if method == "GET":
            if kind.startswith("ref/"):
                if self.ref is None:
                    raise HTTPError(endpoint, 404, "missing", {}, None)
                return self._ref()
            return self.objects[kind.rsplit("/", 1)[1]]
        if method == "POST" and kind == "trees":
            row = payload["tree"][0]
            raw = row["content"].encode("ascii")
            blob = self._save({"encoding": "base64", "size": len(raw),
                               "content": base64.b64encode(raw).decode("ascii")})
            return self._save({"truncated": False, "tree": [
                {"path": row["path"], "mode": row["mode"], "type": row["type"], "sha": blob["sha"]}]})
        if method == "POST" and kind == "commits":
            return self._save({"tree": {"sha": payload["tree"]},
                               "parents": payload["parents"], "message": payload["message"]})
        if method == "POST" and kind == "refs":
            if self.ref is not None:
                raise HTTPError(endpoint, 422, "exists", {}, None)
            self.ref = payload["sha"]
            return self._ref()
        if method == "PATCH" and kind.startswith("refs/"):
            if self.before_patch:
                callback, self.before_patch = self.before_patch, None
                callback()
            if payload["force"] is not False or self.objects[payload["sha"]]["parents"] != [self.ref]:
                raise HTTPError(endpoint, 422, "non-fast-forward", {}, None)
            self.ref = payload["sha"]
            if self.lose_response:
                raise TimeoutError("write outcome unknown")
            return self._ref()
        raise AssertionError((method, endpoint, payload))



class PushRemote:
    """Simulated Git data + exact receipt/worker API; no remote operations."""

    def __init__(self, base):
        import base64
        self.base = base
        self.remote = StateRemote()
        self.remote.counter = 100
        self.calls = []
        self.branch = None
        self.repo = {"full_name": "owner/repo", "id": 42, "default_branch": "main", "owner": {"id": 7}}
        self.remote.objects[base] = {"sha": base, "tree": {"sha": "b"*40}, "parents": []}
        self.remote.objects["b"*40] = {"sha": "b"*40, "truncated": False, "tree": []}
        self.ingress = None
        self.worker = None
        self.logs = {}
        self.jobs = []
        self.approval = None

    def __call__(self, method, endpoint, payload=None):
        from urllib.error import HTTPError
        self.calls.append((method, endpoint, payload))
        path = endpoint.split("repos/owner/repo", 1)[1]
        if path == "":
            return self.repo
        if path.startswith("/git/ref/heads/"):
            branch = path.removeprefix("/git/ref/heads/")
            sha = self.base if branch == "main" else self.branch
            if sha is None:
                raise HTTPError(endpoint, 404, "missing", {}, None)
            return {"ref": "refs/heads/"+branch, "object": {"type": "commit", "sha": sha}}
        if method == "POST" and path == "/git/refs":
            if self.branch is not None:
                raise HTTPError(endpoint, 422, "exists", {}, None)
            self.branch = payload["sha"]
            return {"ref": payload["ref"], "object": {"type": "commit", "sha": self.branch}}
        if path.startswith("/git/"):
            result = self.remote(method, endpoint, payload)
            if method == "POST" and path == "/git/commits":
                result["parents"] = [{"sha": p} for p in result["parents"]]
            return result
        if path.startswith("/issues/comments/"):
            return self.approval
        if any(path.startswith("/actions/workflows/push_"+route+"_request.yml/runs?")
               for route in ("single", "serial", "actions_delete")):
            rows = [] if self.ingress is None else [self.ingress]
            return {"total_count": len(rows), "workflow_runs": rows}
        if path.startswith("/actions/workflows/push_request_validation.yml/runs?"):
            rows = [] if self.worker is None else [self.worker]
            return {"total_count": len(rows), "workflow_runs": rows}
        if path == "/actions/runs/11":
            return self.ingress
        if path == "/actions/runs/12":
            return self.worker
        if path == "/actions/runs/12/jobs?per_page=100":
            return {"total_count": len(self.jobs), "jobs": self.jobs}
        raise AssertionError((method, endpoint, payload))

    def evidence(self, adapter, *, apply=False):
        import json
        common = {"repository": self.repo, "head_repository": self.repo,
                  "run_attempt": 1, "status": "completed", "conclusion": "success", "actor": {"id": 7},
                  "created_at": "2026-11-28T12:00:00Z"}
        self.ingress = dict(common, id=11, workflow_id=21, path=".github/workflows/"+adapter.ingress,
                            head_branch=adapter.branch, head_sha=self.branch, event="push")
        self.worker = dict(common, id=12, workflow_id=22, path=".github/workflows/push_request_validation.yml",
                           head_branch="main", head_sha=self.base, event="workflow_run")
        execution = json.loads(adapter.raw)["execution"]
        selected = {{"pr_merge.py": "merge", "branch_delete.py": "delete", "delete actions": "actions_delete"}[x] for x in execution}
        names = ("validate", "merge", "delete", "actions_delete")
        self.jobs = [{"id": i+31, "run_id": 12, "name": name, "status": "completed",
                      "conclusion": "success" if name == "validate" or (apply and name in selected) else "skipped"}
                     for i, name in enumerate(names)]
        received = {"probe": "PUSH_REQUEST_RECEIVED", "ingress_run_id": 11, "push_sha": self.branch,
                    "branch": adapter.branch, "worker_run_id": 12, "worker_sha": self.base}
        passed = {"probe": "PUSH_WORKER_VALIDATION_PASS", "request_id": adapter.request_id,
                  "execution": execution, "ingress_run_id": 11, "push_sha": self.branch,
                  "worker_run_id": 12, "worker_sha": self.base, "mutation": False, "apply_requested": apply}
        log = "\n".join("2026-11-28T12:00:00.123Z "+json.dumps(x) for x in (received, passed))
        self.logs = {job["id"]: log for job in self.jobs}


def push_fixture(request_id="probe-c3", effect=None, route="single"):
    import json
    from work.github.controller_push import ControllerPush
    from work.libs.github import WorkflowRegistry
    base = "a"*40
    remote = PushRemote(base)
    routes = WorkflowRegistry()
    routes.register(("pr_merge.py",), "single_run.yml")
    routes.register(("pr_merge.py", "branch_delete.py"), "serial_run.yml")
    execution = {"single": ["pr_merge.py"], "serial": ["pr_merge.py", "branch_delete.py"],
                 "actions-delete": ["delete actions"]}[route]
    parameters = ({"run_id": 8, "expected_head_sha": "c"*40, "expected_run_attempt": 1}
                  if route == "actions-delete" else {"pr_number": 8, "expected_head_sha": "c"*40})
    data = {"schema": 1, "request_id": request_id, "base_sha": base,
            "execution": execution, "parameters": parameters}
    raw = json.dumps(data).encode()
    adapter = ControllerPush("owner/repo", 42, "main", "plan-v1", "first", route, request_id,
                             raw, routes, lambda job: remote.logs[job], effect, api=remote)
    pending = ControllerState("plan-v1", ("first",), phase="waiting", detail="Execution intent")
    return remote, adapter, pending



@register("controller")
class ControllerContract(TestSuite):
    def test_one_task_and_evidence_gate(self):
        def check(ctx):
            frame, store, calls, _, first, second = fixture()
            self.assertEqual(frame.initial(), store[0])
            state = frame.run()
            self.assertEqual(state.evidence, ("sha-1",))
            self.assertEqual(state.current, "second")
            self.assertEqual(calls[0][1].phase, "waiting")
            first.execute.assert_called_once_with(calls[0][1])
            first.verify.assert_called_once_with(calls[0][1])
            second.execute.assert_not_called()
            second.verify.assert_not_called()
            state = frame.run()
            self.assertTrue(state.done)
            self.assertIsNone(state.current)
            self.assertEqual(state.evidence, ("sha-1", "run-2"))
            self.assertEqual(len(calls), 4)
            self.assertEqual(frame.run(), state)
            self.assertEqual(len(calls), 4)
            second.execute.assert_called_once()
            second.verify.assert_called_once()

        self.run_contract(check=check)

    def test_waiting_reconciles_without_dispatch(self):
        def check(ctx):
            frame, store, calls, registry, first, second = fixture()
            first.verify.return_value = Verification("waiting", "CI pending")
            state = frame.run()
            self.assertEqual(state.phase, "waiting")
            self.assertEqual(state.evidence, ())
            resumed = ControllerFrame(frame.plan_id, registry, frame.restore, frame.checkpoint)
            first.verify.return_value = Verification("complete", "run-1")
            self.assertEqual(resumed.run().evidence, ("run-1",))
            first.execute.assert_called_once()
            self.assertEqual(first.verify.call_count, 2)
            second.execute.assert_not_called()

        self.run_contract(check=check)

    def test_ambiguous_execution_and_verification_failures(self):
        cases = (("execution", "execute"), ("verification", "verify"))

        def check(ctx, stage):
            frame, store, calls, _, first, second = fixture()
            callback = getattr(first, stage)
            callback.side_effect = RuntimeError("ambiguous")
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                frame.run()
            self.assertEqual(store[0].phase, "waiting")
            self.assertEqual(store[0].evidence, ())
            callback.side_effect = None
            self.assertEqual(frame.run().evidence, ("sha-1",))
            first.execute.assert_called_once()
            second.execute.assert_not_called()

        self.run_cases(cases, check)

    def test_checkpoint_failure_does_not_advance_or_replay(self):
        def check(ctx):
            frame, store, calls, registry, first, second = fixture()
            rejected = ControllerFrame(frame.plan_id, registry, frame.restore, Mock(return_value=False))
            self.assert_rejected(rejected.run)
            first.execute.assert_not_called()
            first.verify.assert_not_called()
            self.assertEqual(store[0].phase, "ready")
            def fail_final(old, new):
                return frame.checkpoint(old, new) if new.phase == "waiting" else False
            rejected = ControllerFrame(frame.plan_id, registry, frame.restore, fail_final)
            self.assert_rejected(rejected.run)
            self.assertEqual(store[0].phase, "waiting")
            self.assertEqual(frame.run().evidence, ("sha-1",))
            first.execute.assert_called_once()
            second.execute.assert_not_called()

        self.run_contract(check=check)

    def test_blocked_is_stable_and_invalid_verification_rejected(self):
        def check(ctx):
            frame, store, calls, _, first, second = fixture()
            first.verify.return_value = True
            self.assert_rejected(frame.run)
            self.assertEqual(store[0].phase, "waiting")
            first.verify.return_value = Verification("blocked", "identity mismatch")
            state = frame.run()
            self.assertEqual(state.phase, "blocked")
            self.assertEqual(frame.run(), state)
            first.execute.assert_called_once()
            self.assertEqual(first.verify.call_count, 2)
            second.execute.assert_not_called()
            self.assertEqual(len(calls), 2)

        self.run_contract(check=check)

    def test_state_and_plan_validation(self):
        def check(ctx):
            frame, store, calls, registry, first, second = fixture()
            initial = store[0]
            for changes in ({"plan_id": ""}, {"tasks": ()}, {"tasks": ("a", "a")},
                            {"evidence": ("",)}, {"evidence": ("a", "b", "c")},
                            {"phase": "waiting"}, {"phase": "unknown"}, {"detail": "bad"},
                            {"phase": "blocked", "detail": "bad", "evidence": ("a", "b")}):
                self.assert_rejected(replace, initial, **changes)
            for state in (replace(initial, plan_id="other"), replace(initial, tasks=("second", "first")), None):
                store[0] = state
                self.assert_rejected(frame.run)
            first.execute.assert_not_called()
            self.assertEqual(calls, [])
            with self.assertRaises(FrozenInstanceError):
                initial.phase = "blocked"
            registry.clear()
            self.assertEqual(frame.tasks, ("first", "second"))
            self.assert_rejected(ControllerFrame, "plan-v1", registry, frame.restore, frame.checkpoint)
            registry["wrong"] = first
            self.assert_rejected(ControllerFrame, "plan-v1", registry, frame.restore, frame.checkpoint)
            self.assert_rejected(Task, "x", lambda: None, first.verify)
            self.assert_rejected(Verification, "complete", "")
            self.assert_rejected(Verification, "ready", "x")

        self.run_contract(check=check)

    def test_architecture_boundary(self):
        def check(ctx):
            from tests.architecture import source_violations
            path = "src/work/libs/controller.py"
            self.assertEqual(source_violations(path, "from work.libs.frame import Registry"), ())
            for target in ("work.libs.github", "work.libs.workflow", "work.app.cli", "work.config"):
                self.assertTrue(source_violations(path, "import " + target))
            self.assertTrue(source_violations("src/work/libs/frame.py", "import work.libs.controller"))
            self.assertTrue(source_violations("src/work/app/cli.py", "import work.libs.controller"))

        self.run_contract(check=check)

    def test_store_initialize_and_resume(self):
        def check(ctx):
            from work.github.controller import ControllerStore
            remote = StateRemote()
            store = ControllerStore("owner/repo", "plan-v1", api=remote)
            initial = ControllerState("plan-v1", ("first", "second"))
            self.assertTrue(store.initialize(initial))
            root = remote.ref
            self.assertEqual(remote.objects[root]["parents"], [])
            self.assert_rejected(store.initialize, initial)
            self.assertEqual(remote.ref, root)
            frame, _, _, registry, first, second = fixture()
            first.verify.return_value = Verification("waiting", "CI pending")
            runner = ControllerFrame("plan-v1", registry, store.restore, store.checkpoint)
            self.assertEqual(runner.run().phase, "waiting")
            resumed = ControllerStore("owner/repo", "plan-v1", api=remote)
            runner = ControllerFrame("plan-v1", registry, resumed.restore, resumed.checkpoint)
            first.verify.return_value = Verification("complete", "run-1")
            self.assertEqual(runner.run().evidence, ("run-1",))
            first.execute.assert_called_once()
            second.execute.assert_not_called()
            self.assertEqual(resumed.restore().evidence, ("run-1",))

        self.run_contract(check=check)

    def test_store_conflict_and_distinct_contenders(self):
        def check(ctx):
            from urllib.error import HTTPError
            from work.github.controller import ControllerStore
            remote = StateRemote()
            one = ControllerStore("owner/repo", "plan-v1", api=remote)
            two = ControllerStore("owner/repo", "plan-v1", api=remote)
            initial = ControllerState("plan-v1", ("first",))
            one.initialize(initial)
            two.restore()
            pending = replace(initial, phase="waiting", detail="Execution intent")
            remote.before_patch = lambda: two.checkpoint(initial, pending)
            with self.assertRaises(HTTPError):
                one.checkpoint(initial, pending)
            messages = [payload["message"] for method, path, payload in remote.calls
                        if method == "POST" and path.endswith("/commits")]
            self.assertEqual(len(messages), len(set(messages)))
            self.assertEqual(one.restore(), pending)
            self.assert_rejected(two.checkpoint, initial, pending)
            self.assertEqual(two.restore(), pending)

        self.run_contract(check=check)

    def test_store_stale_and_ambiguous_write(self):
        def check(ctx):
            from work.github.controller import ControllerStore
            remote = StateRemote()
            one = ControllerStore("owner/repo", "plan-v1", api=remote)
            two = ControllerStore("owner/repo", "plan-v1", api=remote)
            initial = ControllerState("plan-v1", ("first",))
            one.initialize(initial)
            two.restore()
            pending = replace(initial, phase="waiting", detail="intent")
            remote.lose_response = True
            with self.assertRaises(TimeoutError):
                one.checkpoint(initial, pending)
            count = len([row for row in remote.calls if row[0] == "POST"])
            self.assert_rejected(one.checkpoint, initial, pending)
            self.assert_rejected(two.checkpoint, initial, pending)
            self.assertEqual(count, len([row for row in remote.calls if row[0] == "POST"]))
            self.assertEqual(one.restore(), pending)

        self.run_contract(check=check)

    def test_store_invalid_state_and_transition(self):
        def check(ctx):
            from work.github.controller import ControllerStore
            remote = StateRemote()
            store = ControllerStore("owner/repo", "plan-v1", api=remote)
            initial = ControllerState("plan-v1", ("first", "second"))
            self.assert_rejected(ControllerStore, "owner/repo", "../main", api=remote)
            store.initialize(initial)
            for invalid in (replace(initial, evidence=("premature",)),
                            replace(initial, plan_id="other"),
                            replace(initial, tasks=("second", "first")),
                            replace(initial, phase="blocked", detail="bad")):
                store.restore()
                count = len(remote.calls)
                self.assert_rejected(store.checkpoint, initial, invalid)
                self.assertEqual(len(remote.calls), count)
            tree = remote.objects[remote.objects[remote.ref]["tree"]["sha"]]
            tree["truncated"] = True
            self.assert_rejected(store.restore)
            tree["truncated"] = False
            blob = remote.objects[tree["tree"][0]["sha"]]
            blob["size"] += 1
            self.assert_rejected(store.restore)

        self.run_contract(check=check)

    def test_store_architecture_boundary(self):
        def check(ctx):
            from tests.architecture import source_violations
            self.assertEqual(source_violations("src/work/github/controller.py",
                                              "from work.libs.controller import ControllerState"), ())
            self.assertTrue(source_violations("src/work/github/push.py",
                                              "from work.libs.controller import ControllerState"))
            self.assertTrue(source_violations("src/work/app/cli.py",
                                              "from work.libs.controller import ControllerState"))

        self.run_contract(check=check)

    def test_push_publish_once_and_reconcile(self):
        def check(ctx):
            import json
            remote, adapter, pending = push_fixture()
            self.assertEqual(adapter.verify(pending).status, "waiting")
            self.assertTrue(all(method == "GET" for method, _, _ in remote.calls))
            head = adapter.execute(pending)
            self.assertEqual(remote.branch, head)
            writes = len([row for row in remote.calls if row[0] != "GET"])
            self.assertEqual(adapter.execute(pending), head)
            self.assertEqual(adapter.verify(pending).status, "waiting")
            remote.evidence(adapter)
            result = adapter.verify(pending)
            self.assertEqual(result.status, "complete")
            evidence = json.loads(result.evidence)
            self.assertEqual((evidence["head_sha"], evidence["ingress_run_id"], evidence["worker_run_id"]),
                             (head, 11, 12))
            self.assertEqual(writes, len([row for row in remote.calls if row[0] != "GET"]))

        self.run_contract(check=check)

    def test_push_drift_and_wrong_state_fail_closed(self):
        def check(ctx):
            remote, adapter, pending = push_fixture()
            self.assert_rejected(adapter.execute, replace(pending, plan_id="other"))
            self.assert_rejected(adapter.execute, replace(pending, detail="Ingress pending."))
            self.assert_rejected(adapter.execute, replace(pending, phase="ready", detail=""))
            self.assertEqual(remote.calls, [])
            remote.base = "d"*40
            self.assert_rejected(adapter.execute, pending)
            self.assertTrue(all(method == "GET" for method, _, _ in remote.calls))

        self.run_contract(check=check)

    def test_push_correlated_worker_and_effect_gate(self):
        def check(ctx):
            import json
            effect = Mock(return_value=Verification("waiting", "effect pending"))
            remote, adapter, pending = push_fixture("apply-queue-99", effect)
            remote.approval = {"id": 99, "user": {"id": 7}, "author_association": "OWNER",
                               "created_at": "same", "updated_at": "same",
                               "issue_url": "https://api.github.com/repos/owner/repo/issues/8",
                               "body": "/queue "+json.dumps({"execution": "pr_merge.py", "expected_head_sha": "c"*40})}
            adapter.execute(pending)
            remote.evidence(adapter, apply=True)
            remote.logs[32] = ""
            self.assertEqual(adapter.verify(pending).status, "blocked")
            effect.assert_not_called()
            remote.evidence(adapter, apply=True)
            self.assertEqual(adapter.verify(pending).status, "waiting")
            effect.return_value = Verification("complete", "merged exact SHA")
            self.assertEqual(adapter.verify(pending).status, "complete")
            self.assertEqual(effect.call_count, 2)

        self.run_contract(check=check)

    def test_push_missing_or_wrong_evidence_never_completes(self):
        cases = (("unrelated", "unrelated"), ("missing_validation", "missing_validation"),
                 ("stage_skip", "stage_skip"), ("ingress_failure", "ingress_failure"),
                 ("worker_failure", "worker_failure"))

        def check(ctx, case):
            remote, adapter, pending = push_fixture()
            adapter.execute(pending)
            remote.evidence(adapter)
            if case == "unrelated":
                remote.logs[31] = remote.logs[31].replace(adapter.branch, "run/single/other")
            elif case == "missing_validation":
                remote.logs[31] = remote.logs[31].splitlines()[0]
            elif case == "stage_skip":
                remote.jobs[0]["conclusion"] = "failure"
            elif case == "ingress_failure":
                remote.ingress["conclusion"] = "failure"
            else:
                remote.worker["conclusion"] = "failure"
            expected = "waiting" if case == "unrelated" else "blocked"
            self.assertEqual(adapter.verify(pending).status, expected)

        self.run_cases(cases, check)

    def test_push_request_policy_and_byte_identity(self):
        def check(ctx):
            from work.github.controller_push import ControllerPush
            self.assert_rejected(push_fixture, "apply-manual-forbidden")
            self.assert_rejected(push_fixture, "apply-queue-99")
            remote, adapter, pending = push_fixture("apply-queue-99", Mock())
            remote.approval = {"id": 98}
            self.assert_rejected(adapter.execute, pending)
            self.assertTrue(all(method == "GET" for method, _, _ in remote.calls))
            remote, adapter, pending = push_fixture()
            head = adapter.execute(pending)
            blob = remote.remote.objects[remote.remote.objects[remote.remote.objects[head]["tree"]["sha"]]["tree"][0]["sha"]]
            blob["size"] += 1
            self.assert_rejected(adapter.verify, pending)
            self.assert_rejected(adapter.execute, pending)

        self.run_contract(check=check)

    def test_push_architecture_boundary(self):
        def check(ctx):
            from tests.architecture import source_violations
            self.assertEqual(source_violations("src/work/github/controller_push.py",
                                              "from work.libs.controller import Task"), ())
            self.assertTrue(source_violations("src/work/github/push.py",
                                              "from work.libs.controller import Task"))

        self.run_contract(check=check)

    def test_push_registered_routes(self):
        cases = (("serial", "serial"), ("actions_delete", "actions-delete"))

        def check(ctx, route):
            remote, adapter, pending = push_fixture(route=route)
            adapter.execute(pending)
            remote.evidence(adapter)
            self.assertEqual(adapter.verify(pending).status, "complete")

        self.run_cases(cases, check)

    def test_push_lost_publication_response_and_pending_worker(self):
        def check(ctx):
            remote, adapter, pending = push_fixture()
            def lose_response(method, endpoint, payload=None):
                result = remote(method, endpoint, payload)
                if method == "POST" and endpoint.endswith("/git/refs"):
                    raise TimeoutError("publication ambiguous")
                return result
            losing = replace(adapter, api=lose_response)
            with self.assertRaises(TimeoutError):
                losing.execute(pending)
            self.assertIsNotNone(remote.branch)
            writes = len([row for row in remote.calls if row[0] != "GET"])
            remote.evidence(adapter)
            remote.worker["status"] = "in_progress"
            self.assertEqual(adapter.verify(pending).status, "waiting")
            remote.worker["status"] = "completed"
            self.assertEqual(adapter.verify(pending).status, "complete")
            self.assertEqual(writes, len([row for row in remote.calls if row[0] != "GET"]))

        self.run_contract(check=check)

    def test_push_incomplete_and_duplicate_worker_listing(self):
        cases = (("incomplete", False), ("duplicate", True))

        def check(ctx, duplicate):
            remote, adapter, pending = push_fixture()
            adapter.execute(pending)
            remote.evidence(adapter)
            def bad_listing(method, endpoint, payload=None):
                result = remote(method, endpoint, payload)
                if "/push_request_validation.yml/runs?" in endpoint:
                    return {"total_count": 2, "workflow_runs": [remote.worker, remote.worker] if duplicate else [remote.worker]}
                return result
            self.assert_rejected(replace(adapter, api=bad_listing).verify, pending)

        self.run_cases(cases, check)

    def test_controller_cli_registration_and_status(self):
        def check(ctx):
            import os
            from unittest.mock import patch
            from work.app import cli
            from work.app.wiring import workflow_commands
            from work.app.commands import controller
            self.assertNotIn("controller", workflow_commands())
            for operation in ("init", "status", "step", "prepare"):
                for phase, expected in (("ready", 0), ("waiting", 0), ("blocked", 1)):
                    with patch.dict(os.environ, {"GITHUB_API_URL": "https://api.github.com"}), \
                            patch.object(controller, "ControllerSession") as session, patch("builtins.print"):
                        session.return_value.run.return_value = {"phase": phase}
                        self.assertEqual(cli.main(["controller", operation, "--plan", "p.json", "--sha256", "a"*64]), expected)
                        session.assert_called_once_with("p.json", "a"*64, controller.route_registry)
                        session.return_value.run.assert_called_once_with(operation)

        self.run_contract(check=check)

    def test_controller_plan_digest_and_owner_gate(self):
        def check(ctx):
            from hashlib import sha256
            import json
            from pathlib import Path
            from tempfile import TemporaryDirectory
            from work.github.controller_plan import ControllerSession
            from work.libs.github import WorkflowRegistry
            remote = StateRemote()
            repo = {"full_name": "owner/repo", "id": 42, "default_branch": "main", "owner": {"id": 7}}
            calls = []
            def api(method, endpoint, payload=None):
                calls.append((method, endpoint))
                if endpoint == "repos/owner/repo":
                    return repo
                if endpoint == "user":
                    return {"id": 8, "type": "User"}
                # StateRemote fixture has a fixed plan ref; translate its response.
                result = remote(method, endpoint, payload)
                if "ref" in result:
                    return dict(result, ref="refs/heads/controller-state/"+digest)
                return result
            routes = WorkflowRegistry()
            routes.register(("pr_merge.py",), "single_run.yml")
            request = {"schema": 1, "request_id": "probe-c4", "base_sha": "a"*40,
                       "execution": ["pr_merge.py"], "parameters": {"pr_number": 8, "expected_head_sha": "c"*40}}
            plan = {"schema": 1, "repository": "owner/repo", "repository_id": 42, "default_branch": "main",
                    "tasks": [{"name": "first", "route": "single", "request": request}]}
            raw = json.dumps(plan).encode()
            digest = sha256(raw).hexdigest()
            with TemporaryDirectory() as folder:
                path = Path(folder)/"plan.json"
                path.write_bytes(raw)
                self.assert_rejected(ControllerSession, path, "0"*64, routes, api=api)
                self.assertEqual(calls, [])
                session = ControllerSession(path, digest, routes, api=api)
                self.assertEqual(session.run("init")["plan_id"], digest)
                original = remote.ref
                self.assertEqual(session.run("status")["current"], "first")
                self.assert_rejected(session.run, "step")
                self.assertEqual(remote.ref, original)
                path.write_bytes(raw + b" ")
                self.assert_rejected(ControllerSession, path, digest, routes, api=api)
                plan["tasks"].append(plan["tasks"][0])
                duplicate = json.dumps(plan).encode()
                path.write_bytes(duplicate)
                self.assert_rejected(ControllerSession, path, sha256(duplicate).hexdigest(), routes, api=api)

        self.run_contract(check=check)

    def test_controller_effect_pr_merge_and_branch(self):
        def check(ctx):
            from urllib.error import HTTPError
            from work.github.controller_plan import EffectVerifier
            from work.libs.workflow import PushRequest
            import json
            repo = {"id": 42, "full_name": "owner/repo"}
            pr = {"number": 8, "state": "closed", "merged": True, "merge_commit_sha": "d"*40,
                  "base": {"repo": repo, "ref": "main"}, "head": {"repo": repo, "ref": "feature/x", "sha": "c"*40}}
            jobs = [{"id": i+30, "run_id": 12, "name": name, "status": "completed", "conclusion": "success"}
                    for i, name in enumerate(("validate", "merge", "delete", "actions_delete"))]
            logs = {31: "2026-11-28T12:00:00Z Merged PR #8: "+"d"*40,
                    32: "2026-11-28T12:00:00Z Deleted merged PR head: feature/x"}
            present = []
            def api(method, endpoint, payload=None):
                self.assertEqual(method, "GET")
                if endpoint.endswith("/pulls/8"):
                    return pr
                if endpoint.endswith("/jobs?per_page=100"):
                    return {"total_count": 4, "jobs": jobs}
                if present:
                    return {}
                raise HTTPError(endpoint, 404, "missing", {}, None)
            verifier = EffectVerifier("owner/repo", 42, "main", api, lambda job: logs[job])
            req = PushRequest("apply-queue-1", "a"*40, ("pr_merge.py","branch_delete.py"),
                              json.dumps({"pr_number": 8, "expected_head_sha": "c"*40}), "serial_run.yml")
            self.assertEqual(verifier(req, 12).status, "complete")
            present.append(True)
            self.assertEqual(verifier(req, 12).status, "blocked")
            present.clear()
            logs[32] = "2026-11-28T12:00:00Z Skip: branch already absent."
            self.assertEqual(verifier(req, 12).status, "blocked")
            pr["head"]["sha"] = "e"*40
            self.assertEqual(verifier(req, 12).status, "blocked")

        self.run_contract(check=check)

    def test_controller_effect_actions_exact_output(self):
        def check(ctx):
            from urllib.error import HTTPError
            from work.github.controller_plan import EffectVerifier
            from work.libs.workflow import PushRequest
            import json
            jobs = [{"id": i+30, "run_id": 12, "name": name, "status": "completed", "conclusion": "success"}
                    for i, name in enumerate(("validate", "merge", "delete", "actions_delete"))]
            logs = ["2026-11-28T12:00:00Z Deleted Actions run: 8"]
            def api(method, endpoint, payload=None):
                self.assertEqual(method, "GET")
                if endpoint.endswith("/jobs?per_page=100"):
                    return {"total_count": 4, "jobs": jobs}
                self.assertTrue(endpoint.endswith("/actions/runs/8"))
                raise HTTPError(endpoint, 404, "missing", {}, None)
            verifier = EffectVerifier("owner/repo", 42, "main", api, lambda job: logs[0])
            req = PushRequest("apply-queue-1", "a"*40, ("delete actions",),
                              json.dumps({"run_id":8,"expected_head_sha":"c"*40,"expected_run_attempt":1,"source_pr":9}),
                              "actions_delete.yml")
            self.assertEqual(verifier(req, 12).status, "complete")
            logs[0] = "2026-11-28T12:00:00Z echo Deleted Actions run: 8"
            self.assertEqual(verifier(req, 12).status, "blocked")

        self.run_contract(check=check)

    def test_controller_log_redirect_drops_authentication(self):
        def check(ctx):
            import io
            import os
            from urllib.error import HTTPError
            from unittest.mock import patch
            from work.github.controller_plan import read_job_log
            first, second = Mock(), Mock()
            first.open.side_effect = HTTPError("https://api.github.com", 302, "redirect",
                                               {"Location":"https://logs.example.test/signed"}, io.BytesIO())
            second.open.return_value = io.BytesIO(b"job log")
            with patch.dict(os.environ, {"GH_TOKEN":"fixture"}), \
                    patch("work.github.controller_plan.build_opener", side_effect=[first, second]):
                self.assertEqual(read_job_log("owner/repo", 8), "job log")
            self.assertEqual(first.open.call_args.args[0].get_header("Authorization"), "Bearer fixture")
            self.assertIsNone(second.open.call_args.args[0].get_header("Authorization"))

        self.run_contract(check=check)

    def test_external_prepare_preflight(self):
        def check(ctx):
            remote, adapter, pending = push_fixture()
            ready = replace(pending, phase="ready", detail="")
            publication = adapter.external_request(ready)
            self.assertEqual(publication, {"branch": adapter.branch, "base_sha": remote.base,
                                           "base_tree_sha": "b"*40,
                                           "request_json": adapter.raw.decode("utf-8")})
            self.assertTrue(all(method == "GET" for method, _, _ in remote.calls))
            self.assert_rejected(adapter.external_request, pending)
            self.assert_rejected(adapter.external_request, replace(ready, plan_id="other"))
            remote.base = "d"*40
            self.assert_rejected(adapter.external_request, ready)
            remote.base = "a"*40
            adapter.execute(pending)
            count = len(remote.calls)
            self.assert_rejected(adapter.external_request, ready)
            self.assertTrue(all(method == "GET" for method, _, _ in remote.calls[count:]))

        self.run_contract(check=check)

    def test_external_prepare_requires_exact_queue_approval(self):
        def check(ctx):
            import json
            remote, adapter, pending = push_fixture("apply-queue-99", Mock())
            ready = replace(pending, phase="ready", detail="")
            remote.approval = {"id": 98}
            self.assert_rejected(adapter.external_request, ready)
            remote.approval = {"id": 99, "user": {"id": 7}, "author_association": "OWNER",
                               "created_at": "same", "updated_at": "same",
                               "issue_url": "https://api.github.com/repos/owner/repo/issues/8",
                               "body": "/queue "+json.dumps({"execution": "pr_merge.py", "expected_head_sha": "c"*40})}
            self.assertEqual(adapter.external_request(ready)["branch"], adapter.branch)
            self.assertTrue(all(method == "GET" for method, _, _ in remote.calls))

        self.run_contract(check=check)

    def test_external_prepare_checkpoint_and_resume(self):
        def check(ctx):
            from hashlib import sha256
            import json
            from pathlib import Path
            from tempfile import TemporaryDirectory
            from work.github.controller_plan import ControllerSession
            from work.libs.github import WorkflowRegistry
            state_remote = StateRemote()
            request_remote, adapter, _ = push_fixture()
            routes = WorkflowRegistry()
            routes.register(("pr_merge.py",), "single_run.yml")
            raw = json.dumps({"schema": 1, "repository": "owner/repo", "repository_id": 42,
                              "default_branch": "main", "tasks": [
                                  {"name": "first", "route": "single", "request": json.loads(adapter.raw)}]}).encode()
            digest = sha256(raw).hexdigest()
            def api(method, endpoint, payload=None):
                if "/controller-state/" in endpoint or (method == "POST" and endpoint.endswith(("/git/trees", "/git/commits"))):
                    result = state_remote(method, endpoint, payload)
                    if "ref" in result:
                        return dict(result, ref="refs/heads/controller-state/"+digest)
                    return result
                if endpoint.endswith("/git/refs") and method == "POST":
                    self.assertEqual(payload["ref"], "refs/heads/controller-state/"+digest)
                    result = state_remote(method, endpoint, payload)
                    return dict(result, ref=payload["ref"])
                if "/git/" in endpoint and endpoint.rsplit("/", 1)[1] in state_remote.objects:
                    return state_remote(method, endpoint, payload)
                return request_remote(method, endpoint, payload)
            with TemporaryDirectory() as folder:
                path = Path(folder)/"plan.json"
                path.write_bytes(raw)
                session = ControllerSession(path, digest, routes, api=api)
                session.run("init")
                initial = state_remote.ref
                self.assertEqual(session.store.revision, initial)
                output = session.run("prepare")
                self.assertEqual(output["phase"], "waiting")
                self.assertEqual(output["detail"], "Execution intent")
                self.assertEqual(output["publication"]["state_sha"], state_remote.ref)
                self.assertNotEqual(state_remote.ref, initial)
                self.assertEqual(output["publication"]["request_json"], json.dumps(json.loads(adapter.raw), sort_keys=True, separators=(",", ":")))
                self.assertIsNone(request_remote.branch)
                self.assertTrue(all(method == "GET" for method, _, _ in request_remote.calls))
                resumed = ControllerSession(path, digest, routes, api=api)
                self.assert_rejected(resumed.run, "prepare")
                self.assertNotIn("publication", resumed.run("status"))
                self.assertEqual(resumed.run("step")["phase"], "waiting")
                self.assertIsNone(request_remote.branch)

        self.run_contract(check=check)

    def test_controller_envelope_binding(self):
        def check(ctx):
            import base64, json
            from hashlib import sha256
            from work.github.controller_receive import _envelope
            plan = json.dumps({"repository":"owner/repo","repository_id":42,"default_branch":"main"}).encode()
            digest = sha256(plan).hexdigest()
            branch = "controller/run/"+digest+"/first"
            row = {"schema":1,"operation":"init","plan_sha256":digest,
                   "plan_base64":base64.b64encode(plan).decode(),"expected_state_sha":None}
            def parse(value, ref=branch):
                return _envelope(json.dumps(value).encode(),"owner/repo",42,"main",ref)
            self.assertEqual(parse(row), ("init",digest,plan,None))
            self.assertEqual(parse(dict(row,operation="prepare",expected_state_sha="a"*40)),
                             ("prepare",digest,plan,"a"*40))
            for bad in (dict(row,schema=True),dict(row,operation="execute"),
                        dict(row,operation="step"),dict(row,expected_state_sha="a"*40),
                        dict(row,plan_base64="e30="),dict(row,extra=True)):
                self.assert_rejected(parse,bad)
            self.assert_rejected(parse,row,"controller/run/"+digest+"/a/b")
            self.assert_rejected(_envelope,json.dumps(row).encode(),"other/repo",42,"main",branch)

        self.run_contract(check=check)

    def test_external_revision_blocks_stale_and_fresh_step(self):
        def check(ctx):
            from hashlib import sha256
            import json
            from pathlib import Path
            from tempfile import TemporaryDirectory
            from work.github.controller_plan import ControllerSession
            from work.libs.github import WorkflowRegistry
            remote = StateRemote()
            repo = {"full_name":"owner/repo","id":42,"default_branch":"main","owner":{"id":7}}
            routes = WorkflowRegistry()
            routes.register(("pr_merge.py",),"single_run.yml")
            raw = json.dumps({"schema":1,"repository":"owner/repo","repository_id":42,
                              "default_branch":"main","tasks":[{"name":"first","route":"single",
                              "request":{"schema":1,"request_id":"probe-c6b","base_sha":"a"*40,
                              "execution":["pr_merge.py"],"parameters":{"pr_number":8,"expected_head_sha":"c"*40}}}]}).encode()
            digest = sha256(raw).hexdigest()
            def api(method,endpoint,payload=None):
                if endpoint == "repos/owner/repo":
                    return repo
                result = remote(method,endpoint,payload)
                return dict(result,ref="refs/heads/controller-state/"+digest) if "ref" in result else result
            with TemporaryDirectory() as tmp:
                path = Path(tmp)/"plan.json"
                path.write_bytes(raw)
                ControllerSession(path,digest,routes,api=api).run("init")
                head = remote.ref
                stale = ControllerSession(path,digest,routes,api=api,expected_revision="f"*40)
                self.assert_rejected(stale.run,"status")
                self.assert_rejected(stale.run,"prepare")
                self.assert_rejected(stale.run,"step")
                exact = ControllerSession(path,digest,routes,api=api,expected_revision=head)
                self.assertEqual(exact.run("status")["phase"],"ready")
                self.assert_rejected(exact.run,"step")
                self.assertEqual(remote.ref,head)

        self.run_contract(check=check)

    def test_controller_request_tree_is_data_only(self):
        def check(ctx):
            import base64
            from work.github.controller_receive import _request_bytes
            base, head, old_tree, new_tree, blob = ("a"*40,"b"*40,"c"*40,"d"*40,"e"*40)
            original = {"path":"src","mode":"040000","type":"tree","sha":"f"*40}
            entry = {"path":"controller.json","mode":"100644","type":"blob","sha":blob}
            rows = {"commits/"+base:{"sha":base,"tree":{"sha":old_tree}},
                    "commits/"+head:{"sha":head,"tree":{"sha":new_tree},"parents":[{"sha":base}]},
                    "trees/"+old_tree:{"sha":old_tree,"truncated":False,"tree":[original]},
                    "trees/"+new_tree:{"sha":new_tree,"truncated":False,"tree":[original,entry]},
                    "blobs/"+blob:{"sha":blob,"encoding":"base64","size":2,"content":base64.b64encode(b"{}").decode()}}
            def api(method,endpoint):
                self.assertEqual(method,"GET")
                return rows[endpoint.split("/git/",1)[1]]
            self.assertEqual(_request_bytes(api,"repos/owner/repo",base,head),b"{}")
            entry["mode"] = "120000"
            self.assert_rejected(_request_bytes,api,"repos/owner/repo",base,head)
            entry["mode"] = "100644"
            rows["trees/"+new_tree]["tree"] = [dict(original,sha="0"*40),entry]
            self.assert_rejected(_request_bytes,api,"repos/owner/repo",base,head)
            rows["trees/"+new_tree]["tree"] = [original,entry]
            rows["commits/"+head]["parents"] = [{"sha":"0"*40}]
            self.assert_rejected(_request_bytes,api,"repos/owner/repo",base,head)

        self.run_contract(check=check)

    def test_receiver_state_write_boundary(self):
        def check(ctx):
            import json
            from work.github.controller_receive import _state_api
            api = Mock(return_value={})
            root = "repos/owner/repo"
            git = root+"/git/"
            digest, revision = "a"*64, "b"*40
            ref = "refs/heads/controller-state/"+digest
            payload = {"tree":[{"path":"state.json","mode":"100644","type":"blob",
                                "content":json.dumps({"plan_id":digest})}]}
            prepare = _state_api(api,root,digest,"prepare",revision)
            prepare("POST",git+"trees",payload)
            prepare("POST",git+"commits",{"message":"checkpoint","tree":"c"*40,"parents":[revision]})
            prepare("PATCH",git+ref,{"sha":"d"*40,"force":False})
            self.assertEqual(api.call_count,3)
            for method,endpoint,body in (
                    ("POST",git+"refs",{"ref":"refs/heads/run/single/probe-x","sha":"d"*40}),
                    ("PATCH",git+"refs/heads/main",{"sha":"d"*40,"force":False}),
                    ("PATCH",git+ref,{"sha":"d"*40,"force":True}),
                    ("POST",git+"commits",{"message":"checkpoint","tree":"c"*40,"parents":[]}),
                    ("POST",git+"trees",{"tree":[dict(payload["tree"][0],path="request.json")]}),
                    ("DELETE",root+"/actions/runs/12",None)):
                self.assert_rejected(prepare,method,endpoint,body)
            status = _state_api(api,root,digest,"status",revision)
            self.assert_rejected(status,"POST",git+"trees",payload)
            self.assertEqual(api.call_count,3)
            init = _state_api(api,root,digest,"init",None)
            init("POST",git+"refs",{"ref":ref,"sha":"d"*40})
            self.assert_rejected(init,"PATCH",git+ref,{"sha":"d"*40,"force":False})
            self.assertEqual(api.call_count,4)

        self.run_contract(check=check)

    def test_controller_receive_owner_and_state_lifecycle(self):
        def check(ctx):
            import base64, json
            from hashlib import sha256
            from types import SimpleNamespace
            from urllib.error import HTTPError
            from work.github.controller_receive import receive
            from work.libs.github import WorkflowRegistry
            root = "repos/owner/repo"
            base, head, oldtree, newtree, blob = ("a"*40,"b"*40,"c"*40,"d"*40,"e"*40)
            repo = {"full_name":"owner/repo","id":42,"default_branch":"main","owner":{"id":7}}
            plan = {"schema":1,"repository":"owner/repo","repository_id":42,"default_branch":"main",
                    "tasks":[{"name":"first","route":"single","request":{"schema":1,
                    "request_id":"probe-receiver","base_sha":base,"execution":["pr_merge.py"],
                    "parameters":{"pr_number":8,"expected_head_sha":"f"*40}}}]}
            raw = json.dumps(plan).encode()
            digest = sha256(raw).hexdigest()
            branch = "controller/run/"+digest+"/one"
            envelope = {"schema":1,"operation":"init","plan_sha256":digest,
                        "plan_base64":base64.b64encode(raw).decode(),"expected_state_sha":None}
            run = {"id":11,"workflow_id":21,"repository":repo,"head_repository":repo,
                   "head_sha":head,"head_branch":branch,"event":"push","run_attempt":1,
                   "path":".github/workflows/push_controller_request.yml","status":"completed",
                   "conclusion":"success","actor":{"id":7}}
            reports = []
            remote = StateRemote()
            calls = []
            routes = WorkflowRegistry()
            routes.register(("pr_merge.py",),"single_run.yml")
            context = SimpleNamespace(env={"GITHUB_API_URL":"https://api.github.com","GITHUB_SHA":base},
                                      repository="owner/repo",ref="refs/heads/main",run_id=12,
                                      workflow_ref="owner/repo/.github/workflows/controller.yml@refs/heads/main",
                                      require_event=Mock(),
                                      read_event=lambda:{"repository":repo,"workflow_run":dict(run),"action":"completed"},
                                      report=lambda msg:reports.append(json.loads(msg)))
            def api(method,endpoint,payload=None):
                calls.append((method,endpoint,payload))
                path = endpoint.removeprefix(root)
                if path == "":
                    return repo
                if path.startswith("/actions/workflows/push_controller_request.yml/runs?"):
                    return {"total_count":1,"workflow_runs":[run]}
                if path == "/actions/runs/11":
                    return run
                if path.startswith("/git/ref/heads/"):
                    name = path.removeprefix("/git/ref/heads/")
                    if name in ("main",branch):
                        return {"ref":"refs/heads/"+name,"object":{"type":"commit","sha":base if name=="main" else head}}
                    if name == "run/single/probe-receiver":
                        raise HTTPError(endpoint,404,"missing",{},None)
                if path == "/git/commits/"+base:
                    return {"sha":base,"tree":{"sha":oldtree}}
                if path == "/git/commits/"+head:
                    return {"sha":head,"tree":{"sha":newtree},"parents":[{"sha":base}]}
                if path == "/git/trees/"+oldtree:
                    return {"sha":oldtree,"truncated":False,"tree":[]}
                if path == "/git/trees/"+newtree:
                    return {"sha":newtree,"truncated":False,"tree":[{"path":"controller.json","mode":"100644","type":"blob","sha":blob}]}
                if path == "/git/blobs/"+blob:
                    data = json.dumps(envelope).encode()
                    return {"sha":blob,"size":len(data),"encoding":"base64","content":base64.b64encode(data).decode()}
                result = remote(method,endpoint,payload)
                return dict(result,ref="refs/heads/controller-state/"+digest) if "ref" in result else result
            run["actor"] = {"id":8}
            self.assert_rejected(receive,context,routes,api)
            self.assertFalse(remote.calls)
            self.assertFalse(reports)
            run["actor"] = {"id":7}
            self.assertEqual(receive(context,routes,api),0)
            initial = remote.ref
            self.assertEqual(reports[-1]["state_sha"],initial)
            self.assertEqual(reports[-1]["receipt_run_id"],11)
            self.assertEqual(reports[-1]["result"]["phase"],"ready")
            envelope.update(operation="prepare",expected_state_sha=initial)
            self.assertEqual(receive(context,routes,api),0)
            waiting = remote.ref
            self.assertNotEqual(waiting,initial)
            self.assertEqual(reports[-1]["result"]["publication"]["state_sha"],waiting)
            self.assertEqual(reports[-1]["result"]["phase"],"waiting")
            before = len([x for x in calls if x[0]!="GET"])
            self.assert_rejected(receive,context,routes,api)
            envelope.update(operation="status",expected_state_sha=waiting)
            self.assertEqual(receive(context,routes,api),0)
            self.assertEqual(reports[-1]["state_sha"],waiting)
            self.assertEqual(len([x for x in calls if x[0]!="GET"]),before)
            self.assertEqual(before,6)

        self.run_contract(check=check)
