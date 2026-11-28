# FileRank: C
"""Execution command and its workflow adapter."""

import subprocess
import sys
from pathlib import Path

from work.app.wiring import register, resolve_execution, workflow_commands
from work.libs.command import Command
from work.libs.workflow import workflow_plan, require_execution_membership


def run_execution(executions, run=subprocess.run):
    """Run in input order; never start a later command after failure."""
    routes = workflow_commands()
    executions = tuple(executions)
    require_execution_membership(executions, routes, unknown="Unknown execution binding.")
    for name in executions:
        print(f"Executing {name}", flush=True)
        result = run(
            [sys.executable, "-E", "-s", "-m", "work", *routes[name]],
            cwd=Path(__file__).resolve().parents[3], check=False,
        )
        if result.returncode != 0:
            print(f"Stopped at {name} (exit {result.returncode}).",
                  file=sys.stderr, flush=True)
            return result.returncode if result.returncode > 0 else 1
    return 0


def run_stage(executions, stage, run=subprocess.run):
    """Run exactly one slot of a validated two-command serial request."""
    if len(executions) != 2 or stage not in (1, 2):
        raise ValueError("Serial execution requires exactly two commands.")
    return run_execution([executions[stage - 1]], run=run)


def validate(ctx, args):
    executions = resolve_execution(ctx.execution, ctx.parameters)
    if args.single:
        if len(executions) != 1:
            raise ValueError("Single execution requires exactly one command.")
    elif len(executions) != 2 or args.serial_stage not in (1, 2):
        raise ValueError("Serial execution requires exactly two commands.")
    return executions


def action(executions, args):
    if args.single:
        return run_execution(executions)
    return run_stage(executions, args.serial_stage)

@register("execute")
class ExecuteCommand(Command):
    help = "Run validated execution stages"
    workflow_execution = ()
    plan = workflow_plan("workflow_dispatch", action, validate=validate, returns_status=True)

    @staticmethod
    def configure(parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--single", action="store_true")
        mode.add_argument("--serial-stage", type=int, choices=(1, 2))


# Push workers reuse the same domain action/report functions without pretending
# the workflow_run event is a workflow_dispatch event.
def validate_push():
    import os
    from work.app.wiring import route_registry
    from work.github.push import validate_request
    from work.libs.workflow import Context

    ctx = Context()
    request, apply = validate_request(ctx, route_registry)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write("merge=" + str(apply and "pr_merge.py" in request.execution).lower() + "\n")
        output.write("delete=" + str(apply and "branch_delete.py" in request.execution).lower() + "\n")
        output.write("actions_delete=" + str(apply and request.execution == ("delete actions",)).lower() + "\n")


def run_push_stage(stage):
    from work.app.wiring import route_registry
    from work.app.commands import merge, delete
    from work.github.push import validate_request
    from work.libs.github import parse_pr_parameters
    from work.libs.workflow import Context

    ctx = Context()
    request, apply = validate_request(ctx, route_registry)
    if not apply or stage not in request.execution:
        raise ValueError("Stage was not explicitly requested.")
    if stage == "delete actions":
        from work.github.push import actions_push_inputs
        _, ctx.targets, _ = actions_push_inputs(request.parameters)
        delete.actions_action(ctx, None)
        return
    ctx.number, ctx.sha = parse_pr_parameters(request.parameters)
    if stage == "pr_merge.py":
        merge.report(ctx, merge.action(ctx, None))
    elif stage == "branch_delete.py":
        delete.branch_report(ctx, delete.branch_action(ctx, None))
    else:
        raise ValueError("Unknown push worker stage.")
