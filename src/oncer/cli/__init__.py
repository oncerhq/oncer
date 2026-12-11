"""Inspect and settle the Oncer ledger (the `oncer` command).

Every command reads the ledger from --store, else ONCER_STORE, else ./oncer.db.
"""

import argparse
import asyncio
import importlib.util
import logging
import sys
import traceback
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

from oncer import __version__
from oncer.cli.bench import run_bench
from oncer.cli.commands import (
    LAST,
    list_actions,
    print_json,
    recover_actions,
    resolve_action,
    show_timeline,
)
from oncer.cli.durations import Since, parse_since
from oncer.cli.probing import import_modules
from oncer.cli.shadow_report import build_report, render_report
from oncer.cli.stores import CliError, open_store
from oncer.core.status import Status
from oncer.demo import add_mode_arguments, demo_ledger_path, run_demo
from oncer.store.base import LedgerStore
from oncer.store.errors import StoreError

_EPILOG = """\
The ledger is read from --store, else ONCER_STORE, else ./oncer.db.
Examples: oncer list --status UNKNOWN; oncer timeline act_...;
oncer shadow-report --since 7d

Docs: https://docs.oncer.dev
Oncer is open source (Apache-2.0). Running agents in production? jay@oncer.dev"""


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; return the exit code (0 ok, 1 error, 2 bad usage)."""
    arguments = sys.argv[1:] if argv is None else list(argv)
    if arguments[:1] == ["bench"]:
        # Everything after `bench` is the benchmark's own, options included.
        return run_bench(arguments[1:])
    args = _parser().parse_args(arguments)
    missing = _missing_mcp_extra(args)
    if missing:
        # Before the config is read: without the extra nothing past here can run.
        print(missing, file=sys.stderr)
        return 1
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
    try:
        asyncio.run(_dispatch(args))
    except Exception as error:
        if args.debug:
            traceback.print_exc()
        print(f"oncer: {_one_line(_innermost(error))}", file=sys.stderr)
        return 1
    return 0


def _innermost(error: BaseException) -> BaseException:
    # Task groups wrap a single failure in an ExceptionGroup; show the failure.
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


def _one_line(error: BaseException) -> str:
    if isinstance(error, _EXPLAINED):
        text = " ".join(str(error).split())
        return text or type(error).__name__
    # Other messages may quote stored values; --debug shows them.
    return (
        f"unexpected error ({type(error).__name__}); run again with --debug for"
        " the details"
    )


# Errors whose messages are written to be read: no payloads, passwords masked.
_EXPLAINED: tuple[type[BaseException], ...] = (
    CliError,
    StoreError,
    ValueError,
    OSError,
)


def run() -> None:
    """Console-script entry point."""
    raise SystemExit(main())


async def _dispatch(args: argparse.Namespace) -> None:
    now = datetime.now(UTC)
    since = _since(args, now)
    if args.command == "mcp-proxy":
        await _serve_mcp_proxy(args)
        return
    if args.command == "demo":
        await run_demo(args.mode)
        return
    if args.command == "timeline" and args.demo:
        if args.store:
            raise CliError("--demo reads the demo's ledger; leave out --store")
        if not await asyncio.to_thread(demo_ledger_path().is_file):
            raise CliError("no demo ledger yet: run oncer demo first")
        args.store = str(demo_ledger_path())
    if args.command == "shadow-report":
        if args.apply and not args.probe:
            raise CliError("--apply needs --probe: it applies what the probes found")
        if args.probe and not (args.imports or args.mcp_config):
            raise CliError(
                "--probe needs --import MODULE (the module(s) that declare your"
                " actions) or --mcp-config FILE (the MCP proxy's config), so the"
                " probes can run"
            )
        if args.imports:
            import_modules(args.imports)
    async with open_store(args.store) as opened, AsyncExitStack() as probes:
        store = opened.store
        if args.command == "list":
            await list_actions(
                store,
                status=args.status,
                action_type=args.type,
                since=since,
                limit=args.limit,
                as_json=args.json,
            )
        elif args.command == "timeline":
            await show_timeline(
                store, args.action_id, as_json=args.json, brief=args.demo
            )
        elif args.command == "resolve":
            await resolve_action(
                store,
                args.action_id,
                committed=args.committed,
                by=args.by,
                note=args.note,
                external_ref=args.ref,
            )
        elif args.command == "recover":
            await recover_actions(store)
        else:
            assert since is not None  # shadow-report defaults to 7d
            if args.probe and args.mcp_config:
                await probes.enter_async_context(
                    _mcp_probes(Path(args.mcp_config), store)
                )
            report = await build_report(
                store,
                ledger=opened.label,
                since=since,
                now=now,
                probe=args.probe,
                apply=args.apply,
            )
            if args.json:
                print_json(report.model_dump(mode="json"))
            else:
                print("\n".join(render_report(report)))


async def _serve_mcp_proxy(args: argparse.Namespace) -> None:
    run = _mcp_proxy_module()
    from oncer.mcp_proxy.config import ConfigError
    from oncer.mcp_proxy.upstream import UpstreamStartError

    try:
        await run.serve(Path(args.config), store=args.store, shadow=args.shadow)
    except Exception as error:
        # Raised inside the server's task group, they arrive wrapped.
        problem = _innermost(error)
        if isinstance(problem, ConfigError | UpstreamStartError):
            raise CliError(str(problem)) from error
        raise


@asynccontextmanager
async def _mcp_probes(path: Path, store: LedgerStore) -> AsyncIterator[None]:
    """Declare the proxy's write tools, with probes over a read-only session."""
    run = _mcp_proxy_module()
    from oncer.mcp_proxy.config import ConfigError, load_config
    from oncer.mcp_proxy.upstream import UpstreamStartError

    try:
        config = load_config(path)
        # Bound for the whole report: it finds them through a weak registry.
        async with run.open_probes(config, store) as _declared:
            yield
    except (ConfigError, UpstreamStartError) as error:
        raise CliError(str(error)) from error


def _missing_mcp_extra(args: argparse.Namespace) -> str | None:
    """What to say when a command needs `oncer[mcp]` and it isn't installed."""
    if args.command == "mcp-proxy":
        command = "oncer mcp-proxy"
    elif args.command == "shadow-report" and args.probe and args.mcp_config:
        command = "oncer shadow-report --mcp-config"
    else:
        return None
    if importlib.util.find_spec("mcp") is not None:
        return None
    return f"{command} needs the mcp extra: pip install 'oncer[mcp]'"


def _mcp_proxy_module() -> ModuleType:
    try:
        from oncer.mcp_proxy import run
    except ImportError as error:
        if (error.name or "").split(".")[0] in ("mcp", "mcp_types", "httpx2"):
            raise CliError(
                "the MCP proxy needs the mcp extra: pip install 'oncer[mcp]'"
            ) from None
        raise
    return run


def _since(args: argparse.Namespace, now: datetime) -> Since | None:
    text = getattr(args, "since", None)
    if text is None:
        return None
    try:
        return parse_since(text, now)
    except ValueError as error:
        raise CliError(str(error)) from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oncer",
        description="Inspect and settle the Oncer ledger.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _debug(parser, default=False)
    parser.add_argument("--version", action="version", version=f"oncer {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    listing = _command(commands, "list", "List actions, newest first.")
    listing.add_argument("--status", type=Status, choices=list(Status))
    listing.add_argument("--type", help="action type, e.g. crm.create_contact")
    listing.add_argument("--since", help="30m, 12h, 7d, 2w or a date")
    listing.add_argument("--limit", type=_positive, default=50)
    _json(listing)

    timeline = _command(commands, "timeline", "Show what happened to one action.")
    timeline.add_argument(
        "action_id", help=f"an action ID, or {LAST} for the newest action"
    )
    timeline.add_argument(
        "--demo", action="store_true", help="read the ledger of the last oncer demo"
    )
    _json(timeline)

    resolve = _command(
        commands,
        "resolve",
        "Settle an UNKNOWN action after checking the real system.",
    )
    resolve.add_argument("action_id")
    outcome = resolve.add_mutually_exclusive_group(required=True)
    outcome.add_argument(
        "--committed", action="store_true", help="it happened in the system"
    )
    outcome.add_argument(
        "--failed",
        dest="committed",
        action="store_false",
        help="it didn't happen; the next run may try again",
    )
    resolve.add_argument("--by", required=True, help="who checked (kept as evidence)")
    resolve.add_argument("--note", help="what you saw (kept as evidence)")
    resolve.add_argument(
        "--ref",
        metavar="VALUE",
        help="with --committed: the record it produced (its ID in the system)",
    )

    report = _command(
        commands,
        "shadow-report",
        "What Oncer would have caught in shadow mode.",
    )
    report.add_argument("--since", default="7d", help="30m, 12h, 7d (default), 2w")
    report.add_argument(
        "--probe",
        action="store_true",
        help="run each flagged action's probe to see what actually happened"
        " (records evidence, changes no status)",
    )
    report.add_argument(
        "--import",
        dest="imports",
        action="append",
        metavar="MODULE",
        help="module that declares your actions (repeatable); needed by --probe",
    )
    report.add_argument(
        "--apply",
        action="store_true",
        help="with --probe: move UNKNOWN actions as enforce mode would",
    )
    report.add_argument(
        "--mcp-config",
        metavar="FILE",
        help="the MCP proxy's config: --probe runs its probe tools (never writes)",
    )
    _json(report)

    proxy = _command(
        commands,
        "mcp-proxy",
        "Run the local MCP proxy: writes in --config go through the ledger.",
        store_help="ledger URL (default: the config's store, else ONCER_STORE,"
        " else ./oncer.db; created if missing)",
    )
    proxy.add_argument("--config", required=True, help="the proxy's TOML config")
    proxy.add_argument(
        "--shadow",
        action="store_true",
        help="record what Oncer would do, but forward every call unchanged",
    )

    _command(commands, "recover", "Move actions stuck by a dead worker to UNKNOWN.")

    demo = commands.add_parser(
        "demo",
        help="See Oncer stop a duplicate after a timeout (a few seconds, offline).",
        description="A CRM saves, then times out. Without --naive or"
        " --check-then-retry, Oncer makes the call.",
    )
    add_mode_arguments(demo)
    _debug(demo, default=argparse.SUPPRESS)

    bench = commands.add_parser(
        "bench",
        help="Run the published benchmark (needs a checkout of the repository).",
        description="Naive retries, check-then-retry and Oncer against the demo"
        " CRM; the arguments go to python -m apps.bench (try --help after bench).",
        add_help=False,
    )
    _debug(bench, default=argparse.SUPPRESS)
    return parser


def _command(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",
    name: str,
    summary: str,
    store_help: str = "ledger URL (default: ONCER_STORE, else ./oncer.db)",
) -> argparse.ArgumentParser:
    command = commands.add_parser(name, help=summary, description=summary)
    command.add_argument("--store", help=store_help)
    _debug(command, default=argparse.SUPPRESS)
    return command


def _debug(parser: argparse.ArgumentParser, *, default: object) -> None:
    # SUPPRESS on subcommands: `oncer --debug list` must not be reset by `list`.
    parser.add_argument(
        "--debug",
        action="store_true",
        default=default,
        help="on an error, show the full traceback",
    )


def _json(command: argparse.ArgumentParser) -> None:
    command.add_argument("--json", action="store_true", help="print JSON")


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value
