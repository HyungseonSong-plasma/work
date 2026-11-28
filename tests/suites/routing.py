# FileRank: C
"""Offline routing contract tests."""

from contextlib import nullcontext
from unittest.mock import Mock, MagicMock, patch

from work.github import trigger
from work.app.commands.trigger import route_registry
from work.app.wiring import resolve_execution
from work.libs.github import WorkflowRegistry
from work.libs.testing import TestSuite
from tests.fixtures import WorkflowTestContext, REPO, REF
from tests.wiring import register


@register("routing")
class RoutingContract(TestSuite):
    context_type = WorkflowTestContext

    def test_routing_dispatches_only_one_workflow(self):
        cases = (
            ("merge", "pr_merge.py", "single_run.yml"),
            ("delete", "branch_delete.py", "single_run.yml"),
            ("serial", "pr_merge.py - branch_delete.py", "serial_run.yml"),
        )

        def check(ctx, expression, expected):
            dispatch = Mock()
            self.assertEqual(trigger.dispatch_request(ctx.event(expression), REPO, REF, dispatch,
                                                      routes=route_registry, resolve=resolve_execution),
                             (expected, "comment-12"))
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args[1], expected)

        self.run_cases(cases, check)

    def test_invalid_routes_do_not_dispatch(self):
        cases = (
            ("unauthorized_sender", "pr_merge.py", REPO, REF, 2, True),
            ("unregistered_route", "pr_merge.py", REPO, REF, 1, False),
            ("reverse_chain", "branch_delete.py - pr_merge.py", REPO, REF, 1, True),
            ("wrong_repository", "pr_merge.py", "other/work", REF, 1, True),
            ("wrong_ref", "pr_merge.py", REPO, "refs/heads/other", 1, True),
        )

        def check(ctx, expression, repository, ref, sender_id, registered):
            request = ctx.event(expression)
            request["sender"]["id"] = sender_id
            dispatch = Mock()
            registry = route_registry if registered else WorkflowRegistry()
            self.assert_rejected(trigger.dispatch_request, request, repository, ref, dispatch,
                                 routes=registry, resolve=resolve_execution)
            dispatch.assert_not_called()

        self.run_cases(cases, check)

    def test_workflow_registry_extends_without_routing_branch(self):
        def register_route(ctx):
            ctx.registry = WorkflowRegistry()
            ctx.registry.register(("first.py", "second.py", "third.py"), "new_run.yml")

        def check(ctx):
            self.assertEqual(ctx.registry.resolve(iter(("first.py", "second.py", "third.py"))),
                             "new_run.yml")

        steps = (("register", register_route),)
        self.run_scenario(steps, check)

    def test_workflow_registry_preserves_order(self):
        def register_route(ctx):
            ctx.registry = WorkflowRegistry()
            ctx.registry.register(("first.py", "second.py"), "serial.yml")

        def check(ctx):
            self.assert_rejected(ctx.registry.resolve, ("second.py", "first.py"))

        steps = (("register", register_route),)
        self.run_scenario(steps, check)

    def test_workflow_registry_rejects_duplicate(self):
        def register(ctx):
            ctx.registry = WorkflowRegistry()
            ctx.registry.register(("first.py",), "single.yml")

        def reject_duplicate(ctx):
            self.assert_rejected(ctx.registry.register, ("first.py",), "other.yml")

        def check(ctx):
            self.assertEqual(ctx.registry.resolve(("first.py",)), "single.yml")

        steps = (
            ("register", register),
            ("reject_duplicate", reject_duplicate),
        )
        self.run_scenario(steps, check)

    def test_workflow_registry_rejects_invalid_registration(self):
        cases = (
            ("empty_chain", (), "single.yml"),
            ("string_chain", "first.py", "single.yml"),
            ("duplicate_execution", ("first.py", "first.py"), "serial.yml"),
            ("path_workflow", ("first.py",), "../other.yml"),
            ("wrong_extension", ("first.py",), "other.py"),
        )

        def check(ctx, chain, workflow):
            registry = WorkflowRegistry()
            self.assert_rejected(registry.register, chain, workflow)

        self.run_cases(cases, check)

    def test_shared_validation_rejects_invalid_types(self):
        from work.libs.github import validate_sha, validate_pr_number, require_default_ref
        cases = (
            ("pr_boolean", validate_pr_number, (True,)),
            ("pr_none", validate_pr_number, (None,)),
            ("pr_zero_integer", validate_pr_number, (0,)),
            ("pr_empty", validate_pr_number, ("",)),
            ("pr_zero_string", validate_pr_number, ("0",)),
            ("pr_leading_zero", validate_pr_number, ("01",)),
            ("pr_negative", validate_pr_number, ("-1",)),
            ("sha_none", validate_sha, (None,)),
            ("sha_integer", validate_sha, (1,)),
            ("sha_uppercase", validate_sha, ("A" * 40,)),
            ("sha_short", validate_sha, ("a" * 39,)),
            ("ref_empty", require_default_ref, (REF, "")),
            ("ref_other", require_default_ref, (REF, "other")),
        )

        def check(ctx, validator, args):
            self.assert_rejected(validator, *args)

        self.run_cases(cases, check)

    def test_trigger_parses_owner_comment_once(self):
        def check(ctx):
            with patch.object(trigger, "owner_comment", wraps=trigger.owner_comment) as parse:
                trigger.dispatch_request(ctx.event("pr_merge.py"), REPO, REF, Mock(),
                                         routes=route_registry, resolve=resolve_execution)
                parse.assert_called_once()

        self.run_contract(check=check)

    def test_rest_transport_exact_request_and_response(self):
        cases = (("json_get", "GET", None), ("json_put", "PUT", {"sha": "a" * 40}))

        def check(ctx, method, payload):
            from work.libs.github import GitHubClient
            from io import BytesIO
            import os
            response = MagicMock()
            response.__enter__.return_value = BytesIO(b'{"confirmed": true}')
            send = Mock(return_value=response)
            with patch.dict(os.environ, {"GITHUB_API_URL": "https://api.example.test/",
                                         "GH_TOKEN": "offline-fixture"}, clear=True):
                result = GitHubClient(send).request(method, "repos/example/work", payload)
            self.assertEqual(result, {"confirmed": True})
            send.assert_called_once()
            request = send.call_args.args[0]
            self.assertEqual(send.call_args.kwargs, {"timeout": 30})
            self.assertEqual(request.full_url, "https://api.example.test/repos/example/work")
            self.assertEqual(request.get_method(), method)
            self.assertEqual(request.data, None if payload is None else b'{"sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}')
            self.assertEqual(dict(request.header_items()), {
                "Authorization": "Bearer offline-fixture",
                "Accept": "application/vnd.github+json",
                "Content-type": "application/json",
                "X-github-api-version": "2022-11-28"})
            response.__exit__.assert_called_once_with(None, None, None)

        self.run_cases(cases, check)

    def test_rest_mutations_require_explicit_status_and_exact_request(self):
        cases = (
            ("dispatch_200", "POST", 200, True), ("dispatch_204", "POST", 204, True),
            ("dispatch_202", "POST", 202, False), ("dispatch_201", "POST", 201, False),
            ("delete_204", "DELETE", 204, True), ("delete_200", "DELETE", 200, False),
            ("delete_202", "DELETE", 202, False),
        )

        def check(ctx, method, status, allowed):
            from work.libs.github import GitHubClient
            import os
            response = MagicMock()
            response.__enter__.return_value.status = status
            send = Mock(return_value=response)
            if method == "POST":
                operation = lambda: GitHubClient(send).dispatch(REPO, "single_run.yml",
                    {"ref": "main", "inputs": {"request_id": "comment-12"}})
                endpoint = "/repos/example/work/actions/workflows/single_run.yml/dispatches"
                data = b'{"ref": "main", "inputs": {"request_id": "comment-12"}}'
            else:
                operation = lambda: GitHubClient(send).delete("repos/example/work/actions/runs/12")
                endpoint = "/repos/example/work/actions/runs/12"
                data = None
            with patch.dict(os.environ, {"GITHUB_API_URL": "https://api.example.test",
                                         "GH_TOKEN": "offline-fixture"}, clear=True):
                if allowed:
                    self.assertIsNone(operation())
                else:
                    self.assert_rejected(operation)
            send.assert_called_once()
            request = send.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.example.test" + endpoint)
            self.assertEqual(request.get_method(), method)
            self.assertEqual(request.data, data)
            self.assertEqual(send.call_args.kwargs, {"timeout": 30})
            response.__exit__.assert_called_once()

        self.run_cases(cases, check)

    def test_rest_transport_does_not_retry_ambiguous_failure(self):
        cases = (("dispatch_timeout", "dispatch"), ("delete_timeout", "delete"),
                 ("json_timeout", "json"))

        def check(ctx, operation):
            from work.libs.github import GitHubClient
            import os
            send = Mock(side_effect=TimeoutError("ambiguous response"))
            with patch.dict(os.environ, {"GITHUB_API_URL": "https://api.example.test",
                                         "GH_TOKEN": "offline-fixture"}, clear=True):
                with self.assertRaisesRegex(TimeoutError, "ambiguous response"):
                    if operation == "dispatch":
                        GitHubClient(send).dispatch(REPO, "single_run.yml", {"ref": "main"})
                    elif operation == "delete":
                        GitHubClient(send).delete("repos/example/work/actions/runs/12")
                    else:
                        GitHubClient(send).request("PUT", "repos/example/work/pulls/7/merge", {"sha": "a" * 40})
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs, {"timeout": 30})

        self.run_cases(cases, check)

    def test_rest_json_transport_rejects_invalid_response_and_closes(self):
        from work.libs.github import GitHubClient
        from io import BytesIO
        import json
        import os

        def arrange(ctx):
            ctx.response = MagicMock()
            ctx.response.__enter__.return_value = BytesIO(b"not JSON")
            ctx.send = Mock(return_value=ctx.response)
            return patch.dict(os.environ, {"GITHUB_API_URL": "https://api.example.test",
                                          "GH_TOKEN": "offline-fixture"}, clear=True)

        def act(ctx):
            return GitHubClient(ctx.send).request("GET", "repos/example/work")

        def check(ctx, error):
            ctx.send.assert_called_once()
            ctx.response.__exit__.assert_called_once()
            self.assertIs(ctx.response.__exit__.call_args.args[0], json.JSONDecodeError)

        self.run_contract(act, check, arrange=arrange, raises=json.JSONDecodeError)

    def test_domain_imports_without_application_layer(self):
        def check(ctx):
            from tests.fixtures import import_probe
            result = import_probe(("work.libs.github", "work.github.trigger", "work.github.actions", "work.github.delete", "work.github.merge"),
                                  ("work.app",))
            self.assertEqual(result.returncode, 0, result.stderr)

        self.run_contract(check=check)

    def test_injected_route_resolver_cannot_dispatch_on_rejection(self):
        def arrange(ctx):
            ctx.resolver = Mock(side_effect=ValueError("rejected execution"))
            ctx.routes = Mock()
            ctx.dispatch = Mock()
            ctx.request = ctx.event("pr_merge.py")
            return nullcontext()

        def act(ctx):
            return trigger.dispatch_request(ctx.request, REPO, REF, ctx.dispatch,
                                            routes=ctx.routes, resolve=ctx.resolver)

        def check(ctx, error):
            self.assertRegex(str(error), "rejected execution")
            ctx.resolver.assert_called_once_with("pr_merge.py",
                '{"pr_number": 7, "expected_head_sha": "' + "a" * 40 + '"}')
            ctx.routes.resolve.assert_not_called()
            ctx.dispatch.assert_not_called()

        self.run_contract(act, check, arrange=arrange, raises=ValueError)

    def test_transport_bindings_preserve_identity(self):
        def check(ctx):
            from work.libs.github import CLIENT, GitHubClient, git_session
            from work.libs import _github_transport
            self.assertIs(CLIENT, _github_transport.CLIENT)
            self.assertIs(GitHubClient, _github_transport.GitHubClient)
            self.assertIs(git_session, _github_transport.git_session)
            self.assertIs(type(CLIENT), GitHubClient)

        self.run_contract(check=check)

    def test_transport_reads_current_environment_on_each_request(self):
        def check(ctx):
            import os
            from io import BytesIO
            from work.libs.github import GitHubClient

            response = MagicMock()
            response.__enter__.side_effect = [BytesIO(b'{}'), BytesIO(b'{}')]
            send = Mock(return_value=response)
            with patch.dict(os.environ, {}, clear=True):
                client = GitHubClient(send)
                with patch.dict(os.environ, {"GITHUB_API_URL": "https://first.example.test/",
                                             "GH_TOKEN": "first-fixture"}):
                    self.assertEqual(client.request("GET", "repos/example/work"), {})
                with patch.dict(os.environ, {"GITHUB_API_URL": "https://second.example.test",
                                             "GH_TOKEN": "second-fixture"}):
                    self.assertEqual(client.request("GET", "repos/example/work"), {})
            requests = [entry.args[0] for entry in send.call_args_list]
            self.assertEqual([request.full_url for request in requests], [
                "https://first.example.test/repos/example/work",
                "https://second.example.test/repos/example/work"])
            self.assertEqual([request.get_header("Authorization") for request in requests],
                             ["Bearer first-fixture", "Bearer second-fixture"])
            self.assertEqual([entry.kwargs for entry in send.call_args_list],
                             [{"timeout": 30}, {"timeout": 30}])
            self.assertEqual(response.__exit__.call_count, 2)

        self.run_contract(check=check)

    def test_github_library_import_is_domain_independent(self):
        def check(ctx):
            from tests.fixtures import import_probe
            result = import_probe(("work.libs.github",),
                                  ("work.app", "tests", "work.github", "work.config"))
            self.assertEqual(result.returncode, 0, result.stderr)

        self.run_contract(check=check)


    def test_push_request_routes_and_validates_parameters(self):
        def check(ctx):
            import json
            from work.libs.github import parse_pr_parameters
            from work.libs.workflow import parse_push_request

            raw = json.dumps({"schema": 1, "request_id": "request-7",
                              "base_sha": "b" * 40,
                              "execution": ["pr_merge.py", "branch_delete.py"],
                              "parameters": {"pr_number": 7, "expected_head_sha": "a" * 40}}).encode()
            validator = Mock(side_effect=lambda chain, params: parse_pr_parameters(params))
            request = parse_push_request(raw, branch="run/serial/request-7", route="serial",
                                         workflow="serial_run.yml", routes=route_registry,
                                         validate_parameters=validator)
            self.assertEqual((request.request_id, request.base_sha, request.execution, request.workflow),
                             ("request-7", "b" * 40, ("pr_merge.py", "branch_delete.py"), "serial_run.yml"))
            self.assertEqual(request.parameters, '{"expected_head_sha":"' + "a" * 40 + '","pr_number":7}')
            validator.assert_called_once_with(request.execution, request.parameters)

        self.run_contract(check=check)

    def test_push_request_rejects_invalid_inputs(self):
        raw = b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}"
        cases = (
            ("malformed", b"{", "run/single/request-7", "single_run.yml"),
            ("invalid_utf8", b"\xff", "run/single/request-7", "single_run.yml"),
            ("duplicate_root", b"{\"schema\":1,\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("duplicate_nested", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("nonstandard", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":NaN,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("overflow", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":1e999,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("boolean", b"{\"schema\":true,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("extra_key", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"},\"extra\":1}", "run/single/request-7", "single_run.yml"),
            ("unknown", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"unknown.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("duplicate_execution", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\",\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("reverse_order", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"branch_delete.py\",\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("wrong_id", raw, "run/single/request-8", "single_run.yml"),
            ("wrong_workflow", raw, "run/single/request-7", "serial_run.yml"),
            ("invalid_sha", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"main\",\"execution\":[\"pr_merge.py\"],\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("scalar_chain", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":\"pr_merge.py\",\"parameters\":{\"pr_number\":7,\"expected_head_sha\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}", "run/single/request-7", "single_run.yml"),
            ("scalar_parameters", b"{\"schema\":1,\"request_id\":\"request-7\",\"base_sha\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",\"execution\":[\"pr_merge.py\"],\"parameters\":[]}", "run/single/request-7", "single_run.yml"),
            ("oversized", raw + b" " * 8192, "run/single/request-7", "single_run.yml"),
        )

        def check(ctx, payload, branch, workflow):
            from work.libs.workflow import parse_push_request
            validator = Mock()
            self.assert_rejected(parse_push_request, payload, branch=branch, route="single",
                                 workflow=workflow, routes=route_registry, validate_parameters=validator)
            validator.assert_not_called()

        self.run_cases(cases, check)

    def test_push_request_reuses_operation_parameter_policy(self):
        def check(ctx):
            import json
            from work.libs.github import parse_pr_parameters
            from work.libs.workflow import parse_push_request

            raw = json.dumps({"schema": 1, "request_id": "request-7", "base_sha": "b" * 40,
                              "execution": ["pr_merge.py"], "parameters": {"pr_number": 7}}).encode()
            validator = Mock(side_effect=lambda chain, params: parse_pr_parameters(params))
            self.assert_rejected(parse_push_request, raw, branch="run/single/request-7",
                                 route="single", workflow="single_run.yml", routes=route_registry,
                                 validate_parameters=validator)
            validator.assert_called_once()

        self.run_contract(check=check)

    def test_find_push_run_exact_and_absent(self):
        cases = (("exact", True), ("absent", False))

        def check(ctx, present):
            from work.libs.github import PushRunKey, find_push_run

            run = {"id": 123, "workflow_id": 9, "repository": {"id": 7, "full_name": REPO},
                   "head_repository": {"id": 7, "full_name": REPO}, "head_sha": "a" * 40,
                   "head_branch": "run/single/request-7", "event": "push", "run_attempt": 1,
                   "path": ".github/workflows/single_run.yml", "status": "queued"}
            listing = {"total_count": int(present), "workflow_runs": [run] if present else []}
            api = Mock(side_effect=[listing, dict(run, status="completed", conclusion="success")]
                       if present else [listing])
            key = PushRunKey(REPO, 7, "single_run.yml", "run/single/request-7", "a" * 40)
            found = find_push_run(api, key)
            self.assertEqual(api.call_args_list[0].args,
                ("GET", "repos/example/work/actions/workflows/single_run.yml/runs?branch=run%2Fsingle%2Frequest-7&head_sha=" + "a" * 40 + "&event=push&per_page=100&page=1"))
            if present:
                self.assertEqual(found, dict(run, status="completed", conclusion="success"))
                self.assertEqual(api.call_args_list[1].args, ("GET", "repos/example/work/actions/runs/123"))
            else:
                self.assertIsNone(found)
            self.assertEqual(api.call_count, 2 if present else 1)

        self.run_cases(cases, check)

    def test_find_push_run_rejects_ambiguous_or_mismatched_evidence(self):
        cases = (
            ("duplicate", "listing", "id", 124),
            ("incomplete", "count", "total_count", 2),
            ("truncated", "count", "total_count", 1001),
            ("bool_count", "count", "total_count", True),
            ("wrong_sha", "row", "head_sha", "b" * 40),
            ("wrong_branch", "row", "head_branch", "run/single/other"),
            ("wrong_path", "row", "path", ".github/workflows/serial_run.yml"),
            ("wrong_event", "row", "event", "workflow_dispatch"),
            ("wrong_attempt", "row", "run_attempt", 2),
            ("bool_attempt", "row", "run_attempt", True),
            ("wrong_repo", "row", "repository", {"id": 8, "full_name": REPO}),
            ("fork", "row", "head_repository", {"id": 8, "full_name": "other/work"}),
            ("invalid_id", "row", "id", True),
            ("changed_id", "detail", "id", 124),
            ("changed_workflow_id", "detail", "workflow_id", 10),
            ("changed_attempt", "detail", "run_attempt", 2),
        )

        def check(ctx, target, field, value):
            from work.libs.github import PushRunKey, find_push_run

            run = {"id": 123, "workflow_id": 9, "repository": {"id": 7, "full_name": REPO},
                   "head_repository": {"id": 7, "full_name": REPO}, "head_sha": "a" * 40,
                   "head_branch": "run/single/request-7", "event": "push", "run_attempt": 1,
                   "path": ".github/workflows/single_run.yml"}
            listing = {"total_count": 1, "workflow_runs": [run]}
            detail = dict(run)
            if target == "listing":
                listing = {"total_count": 2, "workflow_runs": [run, dict(run, **{field: value})]}
            elif target == "count":
                listing[field] = value
            elif target == "row":
                listing["workflow_runs"] = [dict(run, **{field: value})]
            else:
                detail[field] = value
            api = Mock(side_effect=[listing, detail])
            key = PushRunKey(REPO, 7, "single_run.yml", "run/single/request-7", "a" * 40)
            self.assert_rejected(find_push_run, api, key)
            self.assertEqual(api.call_count, 2 if target == "detail" else 1)

        self.run_cases(cases, check)

    def test_find_push_run_rejects_multiple_pages(self):
        def check(ctx):
            from work.libs.github import PushRunKey, find_push_run

            run = {"workflow_id": 9, "repository": {"id": 7, "full_name": REPO},
                   "head_repository": {"id": 7, "full_name": REPO}, "head_sha": "a" * 40,
                   "head_branch": "run/single/request-7", "event": "push", "run_attempt": 1,
                   "path": ".github/workflows/single_run.yml"}
            api = Mock(side_effect=[
                {"total_count": 101, "workflow_runs": [dict(run, id=i) for i in range(1, 101)]},
                {"total_count": 101, "workflow_runs": [dict(run, id=101)]},
            ])
            key = PushRunKey(REPO, 7, "single_run.yml", "run/single/request-7", "a" * 40)
            self.assert_rejected(find_push_run, api, key)
            self.assertEqual(api.call_count, 2)
            self.assertTrue(api.call_args_list[1].args[1].endswith("page=2"))

        self.run_contract(check=check)


    def test_push_apply_authorization_preserves_queue_approval(self):
        cases = (
            ("probe", "87-probe", "valid", False),
            ("manual", "apply-manual-reviewed", "valid", True),
            ("queue", "apply-queue-12", "valid", True),
            ("wrong_prefix", "apply-unknown", "valid", None),
            ("queue_edited", "apply-queue-12", "edited", None),
            ("queue_wrong_author", "apply-queue-12", "author", None),
            ("queue_wrong_pr", "apply-queue-12", "pr", None),
            ("queue_wrong_execution", "apply-queue-12", "execution", None),
            ("queue_wrong_sha", "apply-queue-12", "sha", None),
        )

        def check(ctx, identifier, variant, expected):
            import json
            from work.github.push import authorize_apply
            from work.libs.workflow import Context, PushRequest

            request = PushRequest(identifier, "b" * 40, ("pr_merge.py",),
                                  json.dumps({"pr_number": 7, "expected_head_sha": "a" * 40}),
                                  "single_run.yml")
            context = Context({"GITHUB_REPOSITORY": REPO})
            repo = {"owner": {"id": 1}}
            comment = {"id": 12, "user": {"id": 1}, "author_association": "OWNER",
                       "created_at": "t", "updated_at": "t",
                       "issue_url": "https://api.github.com/repos/example/work/issues/7",
                       "body": "/queue " + json.dumps({"execution": "pr_merge.py",
                                                        "expected_head_sha": "a" * 40})}
            if variant == "edited":
                comment["updated_at"] = "later"
            elif variant == "author":
                comment["user"]["id"] = 2
            elif variant == "pr":
                comment["issue_url"] = "https://api.github.com/repos/example/work/issues/8"
            elif variant == "execution":
                comment["body"] = comment["body"].replace("pr_merge.py", "branch_delete.py")
            elif variant == "sha":
                comment["body"] = comment["body"].replace("a" * 40, "b" * 40)
            api = Mock(return_value=comment)
            if expected is None:
                self.assert_rejected(authorize_apply, context, repo, request, api)
            else:
                self.assertIs(authorize_apply(context, repo, request, api), expected)
            if identifier.startswith("apply-queue-"):
                api.assert_called_once_with("GET", "repos/example/work/issues/comments/12")
            else:
                api.assert_not_called()

        self.run_cases(cases, check)

    def test_push_stage_reuses_existing_actions_and_rejects_wrong_stage(self):
        cases = (
            ("merge", True, ("pr_merge.py",), "pr_merge.py", "merge"),
            ("delete", True, ("branch_delete.py",), "branch_delete.py", "delete"),
            ("serial_merge", True, ("pr_merge.py", "branch_delete.py"), "pr_merge.py", "merge"),
            ("serial_delete", True, ("pr_merge.py", "branch_delete.py"), "branch_delete.py", "delete"),
            ("probe", False, ("pr_merge.py",), "pr_merge.py", None),
            ("wrong_stage", True, ("pr_merge.py",), "branch_delete.py", None),
        )

        def check(ctx, apply, chain, stage, expected):
            import json
            from work.app.commands import execute, merge, delete
            from work.libs.workflow import PushRequest

            request = PushRequest("apply-manual-test", "b" * 40, chain,
                                  json.dumps({"pr_number": 7, "expected_head_sha": "a" * 40}),
                                  "single_run.yml")
            with patch("work.github.push.validate_request", return_value=(request, apply)) as validate, \
                    patch.object(merge, "action", return_value="merged") as merge_action, \
                    patch.object(merge, "report") as merge_report, \
                    patch.object(delete, "branch_action", return_value="deleted") as delete_action, \
                    patch.object(delete, "branch_report") as delete_report:
                if expected is None:
                    self.assert_rejected(execute.run_push_stage, stage)
                else:
                    execute.run_push_stage(stage)
                    action = merge_action if expected == "merge" else delete_action
                    self.assertEqual(action.call_args.args[0].number, "7")
                    self.assertEqual(action.call_args.args[0].sha, "a" * 40)
                validate.assert_called_once()
                self.assertEqual(merge_action.call_count, int(expected == "merge"))
                self.assertEqual(merge_report.call_count, int(expected == "merge"))
                self.assertEqual(delete_action.call_count, int(expected == "delete"))
                self.assertEqual(delete_report.call_count, int(expected == "delete"))

        self.run_cases(cases, check)
