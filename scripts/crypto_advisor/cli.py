"""Packaged public/fixture research entry point; private CLI remains source-only."""
import argparse

from advisor.public_cli import add_public_arguments, dispatch_public


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    add_public_arguments(parser, mode)
    return dispatch_public(parser.parse_args(argv), parser)
