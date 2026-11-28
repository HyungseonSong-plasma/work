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
