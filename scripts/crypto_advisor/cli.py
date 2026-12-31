"""Packaged public/fixture research entry point; private CLI remains source-only."""
import argparse

from advisor.public_cli import add_public_arguments, dispatch_public, write_json, report_error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    add_public_arguments(parser, mode)
    mode.add_argument("--research-demo", action="store_true", help="Offline V2.2a synthetic evidence and mock model")
    args = parser.parse_args(argv)
    if args.research_demo:
        from .research_demo import demo_report
        try:
            write_json(demo_report())
            return 0
        except (ValueError, OSError):
            return report_error()
    return dispatch_public(args, parser)
