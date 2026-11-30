# FileRank: C
"""Explicit controller CLI; no workflow execution registration."""

import json
import os

from work.app.wiring import register, route_registry
from work.github.controller_plan import ControllerSession
from work.libs.command import Command, local_plan


def action(ctx, args):
    if os.environ.get("GITHUB_API_URL") != "https://api.github.com":
        raise ValueError("Controller requires GITHUB_API_URL=https://api.github.com.")
    result = ControllerSession(args.plan, args.sha256, route_registry).run(args.operation)
    print(json.dumps(result, sort_keys=True))
    return 1 if result["phase"] == "blocked" else 0


@register("controller")
class ControllerCommand(Command):
    help = "Initialize, inspect or advance a pinned controller plan"
    workflow_execution = ()
    plan = local_plan(action)

    @staticmethod
    def configure(parser):
        parser.add_argument("operation", choices=("init", "status", "step", "prepare"))
        parser.add_argument("--plan", required=True, help="Trusted JSON plan file")
        parser.add_argument("--sha256", required=True, help="Reviewed plan SHA-256")


def receive_controller():
    from work.github.controller_receive import receive
    from work.libs.workflow import Context
    return receive(Context(), route_registry)
