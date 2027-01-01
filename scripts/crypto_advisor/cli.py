"""Packaged public/fixture research entry point; private CLI remains source-only."""
import argparse

from advisor.public_cli import add_public_arguments, dispatch_public, write_json, report_error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    add_public_arguments(parser, mode)
    mode.add_argument("--research-demo", action="store_true", help="Offline V2.2a synthetic evidence and mock model")
    mode.add_argument("--agent-demo", choices=("single", "team"), help="Offline V2.2b synthetic agent runner")
    mode.add_argument("--evaluation-demo", action="store_true", help="Offline paired synthetic agent evaluation")
    mode.add_argument("--shadow-demo", action="store_true", help="Offline synthetic V2.3 historical simulation")
    mode.add_argument("--forward-demo", action="store_true", help="Offline synthetic V2.4 forward capture protocol")
    mode.add_argument("--scheduler-demo", action="store_true", help="Offline temporary V2.5a queue demo")
    mode.add_argument("--scheduler-init", metavar="PRIVATE_DIR", help="Explicitly initialize private offline queue")
    mode.add_argument("--scheduler-tick", metavar="PRIVATE_DIR", help="Execute one offline scheduler tick")
    args = parser.parse_args(argv)
    if args.scheduler_demo or args.scheduler_init is not None or args.scheduler_tick is not None:
        try:
            if args.scheduler_demo:
                from .scheduler_demo import scheduler_demo
                output = scheduler_demo()
            else:
                from .scheduler import Scheduler
                if args.scheduler_init is not None:
                    output = Scheduler(args.scheduler_init, create=True).status()
                else:
                    output = Scheduler(args.scheduler_tick).run_once()
            write_json(output)
            return 0
        except (ValueError, OSError, RuntimeError):
            return report_error()
    if args.forward_demo:
        from .forward_demo import forward_demo
        try:
            write_json(forward_demo())
            return 0
        except (ValueError, OSError):
            return report_error()
    if args.shadow_demo:
        from .shadow_demo import shadow_demo
        try:
            write_json(shadow_demo())
            return 0
        except (ValueError, OSError):
            return report_error()
    if args.evaluation_demo:
        from .evaluation import evaluate_fixture
        try:
            write_json(evaluate_fixture())
            return 0
        except (ValueError, OSError):
            return report_error()
    if args.agent_demo:
        from .agents import run_agents
        from .research_demo import demo_ledger
        try:
            write_json(run_agents(demo_ledger(), mode=args.agent_demo))
            return 0
        except (ValueError, OSError):
            return report_error()
    if args.research_demo:
        from .research_demo import demo_report
        try:
            write_json(demo_report())
            return 0
        except (ValueError, OSError):
            return report_error()
    return dispatch_public(args, parser)
