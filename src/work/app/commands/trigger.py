# FileRank: C
"""Trigger command and its workflow adapter."""

from functools import partial

from work.app.wiring import register, route_registry, resolve_execution
from work.libs.command import Command
from work.libs.workflow import workflow_plan
from work.github import trigger


# Trusted composition root: preserve eager route validation on CLI module loading.
dispatch_request = partial(trigger.dispatch_request, routes=route_registry,
                           resolve=resolve_execution)


def action(ctx, args):
    return dispatch_request(ctx.read_event(), ctx.repository, ctx.ref)


def report(ctx, result):
    workflow, request_id = result
    ctx.report(f"Submitted {workflow}: {request_id}",
               f"Submitted `{workflow}` for `{request_id}`.\n\n"
               "Execution result is reported by the dispatched run.\n")


@register("trigger")
class TriggerCommand(Command):
    help = "Validate a PR comment and route it"
    workflow_execution = ()
    plan = workflow_plan("issue_comment", action, report=report)
