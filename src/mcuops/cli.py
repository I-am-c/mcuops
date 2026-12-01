"""CLI and JSON rendering for MCUOps."""

import argparse
import json
import sys
from time import monotonic

from . import __version__
from .doctor import doctor_command
from .flash import flash_command
from .keil import DEFAULT_TIMEOUT, build_command
from .result import ExitCode, Status, envelope
from .serial_io import add_serial_arguments, serial_command
from .verify import verify_command

COMMANDS = {
    "doctor": "Inspect configured tools and workspace readiness.",
    "build": "Build firmware and record the resulting artifact.",
    "flash": "Program and verify firmware on an authorized target.",
    "serial": "Operate a configured serial port.",
    "verify": "Build, flash, and verify a fresh UART challenge response.",
}


class UsageError(Exception):
    def __init__(self, command, message):
        super().__init__(message)
        self.command = command


class InfoRequested(Exception):
    def __init__(self, command, message):
        self.command = command
        self.message = message


class Parser(argparse.ArgumentParser):
    command = None

    def error(self, message):
        raise UsageError(self.command, message)


class ShowInfo(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        message = (
            f"mcuops {__version__}" if self.dest == "version"
            else parser.format_help().rstrip()
        )
        raise InfoRequested(parser.command or self.dest, message)


def make_parser():
    parser = Parser(
        prog="mcuops", add_help=False, allow_abbrev=False,
        description="MCUOps - Build. Flash. Verify.",
    )
    parser.add_argument("-h", "--help", action=ShowInfo, nargs=0, help="show this help")
    parser.add_argument("--version", action=ShowInfo, nargs=0, help="show the package version")
    parser.add_argument("--json", action="store_true", help="emit a JSON result")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")
    for command, description in COMMANDS.items():
        subparser = subparsers.add_parser(
            command, help=description, description=description,
            add_help=False, allow_abbrev=False,
        )
        subparser.command = command
        subparser.add_argument("-h", "--help", action=ShowInfo, nargs=0, help="show command help")
        subparser.add_argument(
            "--json", action="store_true", default=argparse.SUPPRESS, help="emit a JSON result",
        )
        if command in ("build", "flash", "verify"):
            subparser.add_argument("--workspace", default=".", help="workspace root (default: current directory)")
            subparser.add_argument("--project", help="Keil project path, relative to workspace or absolute")
            subparser.add_argument("--target", help="exact Keil Target name")
        if command == "doctor":
            subparser.add_argument("--workspace", help="optional workspace to inspect")
            subparser.add_argument("--project", help="Keil project, used with --workspace")
            subparser.add_argument("--target", help="Keil Target, used with --workspace")
            subparser.add_argument("--mdk-uv4", help="absolute MDK ARM UV4 path")
            subparser.add_argument("--c51-uv4", help="absolute C51 UV4 path")
        if command == "build":
            subparser.add_argument("--list-targets", action="store_true", help="inspect Target names without building")
            subparser.add_argument("--uv4", help="path to the trusted UV4 executable (otherwise use PATH)")
            subparser.add_argument("--rebuild", action="store_true", help="rebuild the Target instead of incremental build")
            subparser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="UV4 timeout in seconds")
            subparser.add_argument("--warnings-as-errors", action="store_true", help="block artifacts when UV4 reports warnings")
            subparser.add_argument("--allow-hooks", metavar="PROJECT_SHA256", help="authorize this project's reviewed build hooks once")
        if command == "flash":
            subparser.add_argument("--openocd", help="absolute path to the user-approved OpenOCD executable")
            subparser.add_argument("--timeout", type=float, default=60, help="OpenOCD session timeout in seconds")
            subparser.add_argument("--probe", action="store_true", help="inspect an exact USB probe without reset, halt or flash")
            subparser.add_argument("--probe-serial", help="case-sensitive raw CMSIS-DAP USB serial for --probe only")
        if command == "verify":
            subparser.add_argument("--uv4", help="path to the trusted UV4 executable")
            subparser.add_argument("--openocd", help="absolute path to the user-approved OpenOCD executable")
            subparser.add_argument("--port", required=True, help="explicit UART port from serial --list")
            subparser.add_argument("--baudrate", required=True, type=int, help="UART baud rate (8N1)")
            subparser.add_argument("--timeout", type=float, default=300, help="total time budget in seconds (default: 300)")
            subparser.add_argument("--response-timeout", type=float, default=5, help="response budget in seconds (default: 5)")
            subparser.add_argument("--max-bytes", type=int, default=4096, help="maximum RX bytes (default: 4096)")
            subparser.add_argument("--warnings-as-errors", action="store_true", help="reject builds with warnings")
        if command == "serial":
            add_serial_arguments(subparser)
    return parser


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    end = args.index("--") if "--" in args else len(args)
    options, literals = args[:end], args[end + 1:]
    # Early help, version and parse errors can exit before argparse returns a namespace.
    json_mode = "--json" in options
    started = monotonic()
    command = None
    info = None
    error = None
    result = None
    try:
        parser = make_parser()
        parsed, extra = parser.parse_known_args(options)
        if parsed.command is None and literals and literals[0] in COMMANDS:
            # argparse 3.10 treats a root-level "--" as the subcommand name.
            parsed, extra = parser.parse_known_args([*options, literals[0]])
            literals = literals[1:]
        json_mode = parsed.json
        command = parsed.command
        extra.extend(literals)
        if extra:
            raise UsageError(command, f"unrecognized arguments: {' '.join(extra)}")
        if command is None:
            raise InfoRequested("help", parser.format_help().rstrip())
        handler = {"doctor": doctor_command, "build": build_command, "flash": flash_command,
                   "serial": serial_command, "verify": verify_command}[command]
        code, result = handler(parsed, started)
        error, info = result["error"], result.get("message")
    except InfoRequested as exc:
        code, status = ExitCode.SUCCESS, Status.OK
        command, info = exc.command, exc.message
    except UsageError as exc:
        code, status = ExitCode.INVALID_INPUT, Status.FAILED
        command = exc.command
        error = {"code": "invalid_arguments", "message": str(exc)}
    except Exception as exc:
        code, status = ExitCode.INTERNAL, Status.FAILED
        error = {"code": "internal_error", "message": str(exc)}

    if json_mode:
        if result is None:
            result = envelope(command, status, started, error=error)
        if info is not None:
            result["message"] = info
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    elif error is not None:
        print(f"mcuops: {error['message']}", file=sys.stderr)
        if result is not None and command == "doctor":
            print(info, file=sys.stderr)
    else:
        print(info)
    if result is not None and not json_mode:
        stream = sys.stderr if error is not None else sys.stdout
        if receipt := result.get("receipt"):
            print(f"Receipt: {receipt}", file=stream)
        if build := result.get("build"):
            print(f"UV4 log: {build['log']}", file=stream)
            if firmware := build.get("firmware"):
                print(f"HEX: {firmware['path']}", file=stream)
        if serial := result.get("serial"):
            if raw := serial["raw"]:
                print(f"Raw RX: {raw['path']}", file=stream)
            decoded = serial["decode"]["text"]
            if decoded is not None:
                # Device-provided data must not be interpreted as terminal control sequences.
                suffix = " ..." if len(decoded) > 256 else ""
                print(f"RX text: {ascii(decoded[:256])}{suffix}", file=stream)
        if flash := result.get("flash"):
            if chip := flash["chip"]:
                print(f"{chip['device_id']} {chip['core']} {chip['flash_kib']} KiB UID {chip['uid']}", file=stream)
    return code
