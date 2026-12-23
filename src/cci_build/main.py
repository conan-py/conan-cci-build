"""
    Entrypoint for the cci-build (called from the conan extension command)
"""
import argparse
import sys
from pathlib import Path

from conan.api.conan_api import ConanAPI
from conan.api.output import ConanOutput

from cci_build.model.context import Context
from cci_build.workflow import Workflow


def cci_build_command(_conan_api: ConanAPI, parser, *args):
    """
        Build Conan Center Index packages using a custom utility pipeline.
    """
    # Conan provides its own pre-configured argparse instance via 'parser'
    parser.add_argument(
        "--conan-config", "-c",
        dest="conan_config",
        action="append",
        default=[],
        metavar="path",
        help="An optional conan configuration to load")
    parser.add_argument("--cci-root", required=True, help="Path to the CCI root directory.")
    parser.add_argument("--remote", required=True, help="Conan remote target.")
    parser.add_argument("--host-profile", required=True, help="Host profile name or path.")
    parser.add_argument("--build-profile", required=True, help="Build profile name or path.")
    parser.add_argument("packages_filename", metavar="file", help="The packages file to process.")
    parser.add_argument(
        '--force-build',
        action=argparse.BooleanOptionalAction,
        dest="force_build",
        default=False,
        help="Force building all packages regardless of whether they are in the remote (default: %(default)s)")
    parser.add_argument(
        '--html-graph',
        action=argparse.BooleanOptionalAction,
        dest="html_graph",
        default=True,
        help="Enable or disable HTML graph generation (default: %(default)s)"
    )

    # Parse the arguments forwarded from Conan's command line interface
    parsed_args = parser.parse_args(*args)
    filtered_args = {k: v for k, v in vars(parsed_args).items() if k in Context.__dataclass_fields__.keys()}
    config = Context(**filtered_args)
    workflow = Workflow(ConanAPI(), ConanOutput())
    sys.exit(workflow.run(config))
