"""The ``fitt`` CLI — operator tooling for the gateway.

Three subcommands in Phase 1:

* ``fitt cost`` — parse the gateway's structured log, sum month-to-date
  USD by model, and print a table.
* ``fitt status`` — hit the local gateway's ``/v1/models`` endpoint and
  print a reachability summary.
* ``fitt config check`` — load and validate ``config.yaml`` and
  ``secrets.yaml`` without starting the server.

All three intentionally avoid touching the gateway process. Run them
from any shell on the machine where the gateway is installed.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC
from decimal import Decimal
from pathlib import Path
from typing import Any

import click
import httpx
from rich.console import Console
from rich.table import Table

from .config import (
    Config,
    default_config_path,
    default_secrets_path,
    fitt_home,
    load_config,
)
from .errors import ConfigError
from .memory import MemoryStore
from .projects import (
    DuplicateProject,
    InvalidProjectName,
    InvalidProjectPath,
    Project,
    ProjectRegistry,
    UnknownProject,
)
from .scenarios import daily_news_summary, topic_brief
from .sessions import (
    DuplicateSessionId,
    InvalidSessionId,
    ProtectedSession,
    SessionRegistry,
)
from .stdio_encoding import make_output_encoding_safe

# Force a wide console width so long model names aren't truncated in
# narrow terminals (and in CI/pytest runners where width is tiny).
_console = Console(width=140, soft_wrap=False)


@click.group()
def main() -> None:
    """FITT Gateway CLI."""
    make_output_encoding_safe()


# --------------------------------------------------------------- fitt cost


@main.command()
@click.option(
    "--log-dir",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Directory containing gateway.log (default: ~/.fitt/logs)",
)
@click.option(
    "--month",
    type=str,
    default=None,
    help="YYYY-MM filter (default: current month)",
)
def cost(log_dir: Path | None, month: str | None) -> None:
    """Month-to-date spend aggregated from gateway logs."""
    log_dir = log_dir or fitt_home() / "logs"
    if not log_dir.exists():
        _console.print(f"[yellow]No log dir at {log_dir}. Has the gateway run?[/yellow]")
        sys.exit(0)

    from .cost import aggregate_monthly_spend

    totals, prefix = aggregate_monthly_spend(log_dir, month_prefix=month)
    if not totals:
        _console.print(f"[yellow]No chat.completion events found for {prefix}.[/yellow]")
        sys.exit(0)

    table = Table(title=f"FITT spend — {prefix}")
    table.add_column("Model", style="cyan")
    table.add_column("Requests", justify="right")
    table.add_column("Input tokens", justify="right")
    table.add_column("Output tokens", justify="right")
    table.add_column("Cost (USD)", justify="right", style="green")

    grand_total = Decimal("0")
    for model in sorted(totals.keys()):
        row = totals[model]
        grand_total += row["cost_usd"]
        table.add_row(
            model,
            str(row["requests"]),
            f"{row['input_tokens']:,}",
            f"{row['output_tokens']:,}",
            f"${row['cost_usd']:.4f}",
        )
    table.add_section()
    table.add_row("[bold]TOTAL[/bold]", "", "", "", f"[bold]${grand_total:.4f}[/bold]")
    _console.print(table)


# --------------------------------------------------------------- fitt status


@main.command()
@click.option("--url", default="http://localhost:8080", help="Gateway base URL")
def status(url: str) -> None:
    """Print aliases and their current reachability."""
    try:
        # /v1/models doesn't require auth.
        models = httpx.get(f"{url.rstrip('/')}/v1/models", timeout=5).json()
        ready = httpx.get(f"{url.rstrip('/')}/ready", timeout=10).json()
    except httpx.HTTPError as e:
        _console.print(f"[red]Could not reach gateway at {url}: {e}[/red]")
        sys.exit(1)

    table = Table(title="FITT aliases")
    table.add_column("Alias", style="cyan")
    table.add_column("Backend")
    table.add_column("Model")
    table.add_column("Reachable", justify="center")

    reach_info = ready.get("aliases", {})
    for m in models.get("data", []):
        alias = m["id"]
        info = reach_info.get(alias, {})
        is_ready = info.get("reachable", "?")
        table.add_row(
            alias,
            m.get("fitt_backend", "?"),
            m.get("fitt_resolved_model", "?"),
            "[green]yes[/green]"
            if is_ready is True
            else "[red]no[/red]"
            if is_ready is False
            else "?",
        )
    _console.print(table)


# --------------------------------------------------------------- fitt config


@main.group("config")
def config_group() -> None:
    """Configuration helpers."""


@config_group.command("check")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
@click.option("--secrets-file", type=click.Path(path_type=Path), default=None)
def config_check(config_file: Path | None, secrets_file: Path | None) -> None:
    """Validate config.yaml and secrets.yaml without starting the server."""
    cp = config_file or default_config_path()
    sp = secrets_file or default_secrets_path()
    try:
        cfg = load_config(cp, sp)
    except ConfigError as e:
        _console.print(f"[red]Configuration invalid:[/red] {e}")
        sys.exit(1)

    _console.print("[green]Configuration OK.[/green]")
    _console.print(f"  config:  {cp}")
    _console.print(f"  secrets: {sp}")
    _console.print(f"  aliases: {', '.join(cfg.alias_names())}")
    _console.print(f"  models:  {', '.join(m.id for m in cfg.models)}")


# --------------------------------------------------------------- fitt memory


def _open_memory(config_path: Path | None, secrets_path: Path | None) -> tuple[Config, MemoryStore]:
    cp = config_path or default_config_path()
    sp = secrets_path or default_secrets_path()
    cfg = load_config(cp, sp, load_secrets_too=False)
    store = MemoryStore(
        identity_dir=cfg.memory.identity_dir,
        sessions_dir=cfg.memory.sessions_dir,
        max_history_chars=cfg.memory.max_history_chars,
        enabled=cfg.memory.enabled,
    )
    return cfg, store


@main.group("memory")
def memory_group() -> None:
    """Inspect and manipulate FITT's persistent memory."""


@memory_group.command("show")
@click.option("--session", default="main", help="Session id (default: main)")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def memory_show(session: str, config_file: Path | None) -> None:
    """Print the identity + history that would be injected on the
    next chat request for this session."""
    _, store = _open_memory(config_file, None)
    if not store.enabled:
        _console.print("[yellow]Memory is disabled in config.[/yellow]")
        sys.exit(0)
    ctx = store.load_context(session)

    if ctx.system_prefix:
        _console.print("[bold]-- System prefix (identity) --[/bold]")
        _console.print(ctx.system_prefix)
        _console.print("")

    if ctx.history_messages:
        _console.print("[bold]-- History messages --[/bold]")
        for msg in ctx.history_messages:
            role = msg["role"]
            colour = "cyan" if role == "user" else "green"
            _console.print(f"[{colour}]{role}[/{colour}]: {msg['content']}")
        _console.print("")
    else:
        _console.print("[dim]No history for today.[/dim]")

    if ctx.truncated_bytes:
        _console.print(
            f"[yellow]{ctx.truncated_bytes} bytes truncated (budget: {store._max} chars).[/yellow]"
        )


@memory_group.command("append")
@click.option("--session", default="main", help="Session id (default: main)")
@click.option("--user", "user_msg", required=True, help="User content")
@click.option("--assistant", "assistant_msg", required=True, help="Assistant content")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def memory_append(
    session: str,
    user_msg: str,
    assistant_msg: str,
    config_file: Path | None,
) -> None:
    """Manually append a user/assistant turn to today's history.

    Useful for seeding context or writing regression tests.
    """
    _, store = _open_memory(config_file, None)
    if not store.enabled:
        _console.print("[red]Memory is disabled in config.[/red]")
        sys.exit(1)
    store.append_turn(session, user_msg, assistant_msg)
    _console.print(f"[green]Appended to {store.history_path(session)}.[/green]")


@memory_group.command("path")
@click.option("--session", default="main", help="Session id (default: main)")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def memory_path(session: str, config_file: Path | None) -> None:
    """Print the on-disk path of today's history file for this session."""
    _, store = _open_memory(config_file, None)
    _console.print(str(store.history_path(session)))


@memory_group.command("status")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def memory_status(config_file: Path | None) -> None:
    """Show the cross-session retrieval index status (Phase 9)."""
    import asyncio

    from .retrieval.wiring import build_retrieval_provider

    cfg = load_config(config_file or default_config_path(), default_secrets_path())
    try:
        provider = build_retrieval_provider(cfg)
    except Exception as e:
        _console.print(f"[red]retrieval misconfigured[/red]: {e}")
        sys.exit(2)
    if provider is None:
        _console.print(
            "[yellow]Retrieval is off[/yellow] (set memory.embedding_alias in config.yaml)."
        )
        return
    st = asyncio.run(provider.status())
    _console.print("[bold]Retrieval index[/bold]")
    _console.print(f"  docs indexed : {st.doc_count}")
    _console.print(f"  embedding    : {st.embedding_model or '(none yet)'}")
    _console.print(f"  dim          : {st.dim if st.dim is not None else '(none)'}")
    last = st.last_indexed_at.isoformat() if st.last_indexed_at else "(never)"
    _console.print(f"  last indexed : {last}")
    _console.print(f"  backend up   : {st.backend_reachable}")
    for n in st.notes:
        _console.print(f"  [yellow]note[/yellow]: {n}")


@memory_group.command("reindex")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def memory_reindex(config_file: Path | None) -> None:
    """Rebuild the retrieval index from the markdown history (Phase 9).

    Offline + idempotent: re-runs upsert by ``(session, turn_anchor)``,
    so it's safe to run after hand-editing history or swapping the
    embedding model. Embeds each changed turn — needs the embedding
    backend reachable."""
    import asyncio

    from .retrieval.reindex import reindex_from_markdown
    from .retrieval.wiring import build_retrieval_provider

    cfg = load_config(config_file or default_config_path(), default_secrets_path())
    try:
        provider = build_retrieval_provider(cfg)
    except Exception as e:
        _console.print(f"[red]retrieval misconfigured[/red]: {e}")
        sys.exit(2)
    if provider is None:
        _console.print(
            "[yellow]Retrieval is off[/yellow] (set memory.embedding_alias in config.yaml)."
        )
        return
    _console.print("[cyan]Reindexing from markdown history...[/cyan]")
    stats = asyncio.run(reindex_from_markdown(provider, cfg.memory.sessions_dir))
    _console.print(
        f"[green]indexed {stats.indexed}, skipped {stats.skipped}, errors {stats.errors}[/green]"
    )


# --------------------------------------------------------------- fitt session


def _open_registry(config_path: Path | None) -> SessionRegistry:
    cp = config_path or default_config_path()
    cfg = load_config(cp, None, load_secrets_too=False)
    reg = SessionRegistry(cfg.memory.sessions_dir)
    reg.ensure_main()
    return reg


@main.group("session")
def session_group() -> None:
    """List and manage named conversation sessions."""


@session_group.command("list")
@click.option(
    "--include-archived",
    is_flag=True,
    default=False,
    help="Include archived sessions in the listing.",
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def session_list(include_archived: bool, config_file: Path | None) -> None:
    """Print every configured session."""
    reg = _open_registry(config_file)
    sessions = reg.all(include_archived=include_archived)

    table = Table(title="FITT sessions")
    table.add_column("Id", style="cyan")
    table.add_column("Name")
    table.add_column("Created (UTC)")
    table.add_column("Archived", justify="center")
    for s in sessions:
        table.add_row(
            s.id,
            s.name,
            s.created_at.isoformat().replace("+00:00", "Z"),
            "[red]yes[/red]" if s.archived else "",
        )
    _console.print(table)


@session_group.command("new")
@click.argument("session_id")
@click.option("--name", default=None, help="Human-readable display name.")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def session_new(session_id: str, name: str | None, config_file: Path | None) -> None:
    """Create a new session."""
    reg = _open_registry(config_file)
    try:
        s = reg.create(session_id, name)
    except (InvalidSessionId, DuplicateSessionId) as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[green]Created session {s.id!r} (name={s.name!r}).[/green]")


@session_group.command("rename")
@click.argument("session_id")
@click.option("--name", required=True, help="New display name.")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def session_rename(session_id: str, name: str, config_file: Path | None) -> None:
    """Rename an existing session."""
    reg = _open_registry(config_file)
    try:
        s = reg.rename(session_id, name)
    except ProtectedSession as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[green]Renamed {s.id!r} to {s.name!r}.[/green]")


@session_group.command("archive")
@click.argument("session_id")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def session_archive(session_id: str, config_file: Path | None) -> None:
    """Archive a session. History stays on disk; chat requests are rejected."""
    reg = _open_registry(config_file)
    try:
        s = reg.archive(session_id)
    except ProtectedSession as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[yellow]Archived {s.id!r}.[/yellow]")


@session_group.command("unarchive")
@click.argument("session_id")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def session_unarchive(session_id: str, config_file: Path | None) -> None:
    """Re-activate an archived session."""
    reg = _open_registry(config_file)
    s = reg.unarchive(session_id)
    _console.print(f"[green]Unarchived {s.id!r}.[/green]")


@session_group.command("path")
@click.argument("session_id")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def session_path(session_id: str, config_file: Path | None) -> None:
    """Print the on-disk history directory for this session."""
    cfg = load_config(config_file or default_config_path(), None, load_secrets_too=False)
    _console.print(str(cfg.memory.sessions_dir / session_id / "history"))


# --------------------------------------------------------------- fitt project


@main.group("project")
def project_group() -> None:
    """Register and manage projects FITT can operate on.

    A project is a logical code workspace: a name, a path, optionally
    an SSH host where the path lives. Tools that touch files (read,
    edit, grep, run tests, commit) take a `project` argument and
    dispatch to the registered host.
    """


def _open_project_registry() -> ProjectRegistry:
    reg = ProjectRegistry()
    reg.ensure_exists()
    return reg


@project_group.command("list")
def project_list() -> None:
    """Show every registered project."""
    reg = _open_project_registry()
    projects = reg.all()
    if not projects:
        _console.print(
            "[dim]No projects registered. Use `fitt project add <name>` to add one.[/dim]"
        )
        return

    table = Table(title="FITT projects")
    table.add_column("Name", style="cyan")
    table.add_column("Location")
    table.add_column("Path")
    table.add_column("Test command")
    for p in projects:
        loc = p.ssh_host or "(local)"
        table.add_row(p.name, loc, p.path, p.test_command or "-")
    _console.print(table)


@project_group.command("add")
@click.argument("name")
@click.option(
    "--path",
    required=True,
    help="Filesystem path on the execution host where the project lives.",
)
@click.option(
    "--ssh-host",
    default="",
    help="SSH host (e.g. laptop.tailnet). Empty = hub-local.",
)
@click.option(
    "--test-command",
    default="",
    help='Shell command to run tests (e.g. "uv run pytest -q").',
)
@click.option(
    "--build-command",
    default="",
    help='Shell command to build or lint (e.g. "uv run ruff check src tests").',
)
def project_add(
    name: str,
    path: str,
    ssh_host: str,
    test_command: str,
    build_command: str,
) -> None:
    """Register a new project."""
    reg = _open_project_registry()
    project = Project(
        name=name,
        path=path,
        ssh_host=ssh_host,
        test_command=test_command,
        build_command=build_command,
    )
    try:
        reg.add(project)
    except (DuplicateProject, InvalidProjectName, InvalidProjectPath) as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    loc = ssh_host or "(local)"
    _console.print(f"[green]Registered project {name!r} at {loc}:{path}.[/green]")


@project_group.command("update")
@click.argument("name")
@click.option("--path", default=None)
@click.option("--ssh-host", default=None)
@click.option("--test-command", default=None)
@click.option("--build-command", default=None)
def project_update(
    name: str,
    path: str | None,
    ssh_host: str | None,
    test_command: str | None,
    build_command: str | None,
) -> None:
    """Update one or more fields on an existing project.

    Only fields you pass are changed; others keep their current value.
    """
    reg = _open_project_registry()
    changes: dict[str, str] = {}
    if path is not None:
        changes["path"] = path
    if ssh_host is not None:
        changes["ssh_host"] = ssh_host
    if test_command is not None:
        changes["test_command"] = test_command
    if build_command is not None:
        changes["build_command"] = build_command

    if not changes:
        _console.print("[yellow]No fields to update. Pass at least one option.[/yellow]")
        sys.exit(1)

    try:
        updated = reg.update(name, **changes)
    except (UnknownProject, InvalidProjectPath) as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[green]Updated {updated.name!r}.[/green]")


@project_group.command("remove")
@click.argument("name")
def project_remove(name: str) -> None:
    """Remove a project from the registry.

    Does not touch the project's files on disk; just forgets about
    them in FITT's registry.
    """
    reg = _open_project_registry()
    try:
        reg.remove(name)
    except UnknownProject as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[yellow]Removed project {name!r}.[/yellow]")


@project_group.command("show")
@click.argument("name")
def project_show(name: str) -> None:
    """Print details of a single project."""
    reg = _open_project_registry()
    try:
        p = reg.get(name)
    except UnknownProject as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[bold cyan]{p.name}[/bold cyan]")
    _console.print(f"  location:      {p.ssh_host or '(local)'}")
    _console.print(f"  path:          {p.path}")
    _console.print(f"  test command:  {p.test_command or '-'}")
    _console.print(f"  build command: {p.build_command or '-'}")


# --------------------------------------------------------------- fitt ssh


@main.group("ssh")
def ssh_group() -> None:
    """Manage the gateway's SSH identity and test reachability."""


@ssh_group.command("pubkey")
def ssh_pubkey() -> None:
    """Print the gateway's public SSH key.

    Generates the key pair on first use if it doesn't exist yet,
    matching the startup behaviour so running this command in a
    fresh container is enough to bootstrap. Paste the output into
    the satellite's authorized_keys file.
    """
    import asyncio

    from .ssh_identity import default_key_path, ensure_key, read_public_key

    key_path = default_key_path()
    try:
        asyncio.run(ensure_key(key_path))
        _console.print(read_public_key(key_path))
    except FileNotFoundError as e:
        _console.print(
            f"[red]ssh-keygen not available: {e}[/red]\n"
            f"Install it (on a Linux host: `apt install openssh-client`), "
            f"or run this CLI from inside the gateway container where "
            f"the image bundles openssh-client."
        )
        sys.exit(1)
    except RuntimeError as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)


@ssh_group.command("test")
@click.argument("ssh_host")
@click.option(
    "--command",
    default="uname -a && pwd",
    help="Command to run on the remote (default: uname -a && pwd).",
)
@click.option(
    "--timeout",
    type=int,
    default=15,
    help="Seconds to wait for the probe (default: 15).",
)
def ssh_test(ssh_host: str, command: str, timeout: int) -> None:
    """Probe an ssh host with the gateway's identity.

    Runs a harmless command (``uname -a && pwd`` by default) using
    the same key + options the ExecutionBackend uses at runtime. A
    success here means tools targeting a project with this
    ``ssh_host`` will work.

    The output shows the exact argv being dispatched so the user can
    copy/paste it into a shell for further debugging. On success it
    also classifies the remote shell (Git Bash, WSL, Linux, macOS,
    cmd.exe, ...) — useful when "SSH worked but what did I land in?"
    is the actual question.
    """
    import asyncio

    from .projects import Project
    from .ssh_identity import default_key_path, ensure_key
    from .ssh_probe import detect_shell
    from .tools import ExecutionBackend

    async def run() -> int:
        key_path = await ensure_key(default_key_path())
        backend = ExecutionBackend(ssh_key_path=key_path)
        # A throwaway Project: the backend only needs ssh_host + path,
        # and cd {path} without a valid path just surfaces as stderr.
        # We use "~" so the remote shell lands somewhere sane across
        # Linux / macOS / Git Bash.
        project = Project(
            name="ssh-test",
            ssh_host=ssh_host,
            path="~",
        )
        remote_cmd = ["sh", "-c", command]

        # Show the argv we're about to run. Users can paste this
        # into a terminal to debug without going through fitt.
        argv, _cwd = backend.build_ssh_argv(project, remote_cmd)
        _console.print("[dim]→[/dim] " + " ".join(_quote_argv(argv)))

        result = await backend.run_shell(
            project,
            remote_cmd,
            timeout_secs=timeout,
        )
        if result.timed_out:
            _console.print(
                f"[red]timed out after {timeout}s — host unreachable or sshd not responding[/red]"
            )
            return 1
        if result.exit != 0:
            _console.print(f"[red]exit={result.exit}[/red]\n{result.stderr.strip()}")
            return 1

        # Success path — print stdout, then the detection verdict.
        if result.stdout:
            _console.print(result.stdout.strip())
        detection = detect_shell(result.stdout)
        _console.print(f"[dim]detected:[/dim] {detection.label}")
        _console.print("[green]ok[/green]")
        return 0

    sys.exit(asyncio.run(run()))


def _quote_argv(argv: list[str]) -> list[str]:
    """Shell-quote an argv for display only. Not used for execution."""
    import shlex

    out = []
    for a in argv:
        # Double-quote args that contain spaces or shell metacharacters
        # so the line is copy-paste-safe in a POSIX shell.
        if any(c in a for c in " \t\"'$`\\;&|><*?[](){}#"):
            out.append(shlex.quote(a))
        else:
            out.append(a)
    return out


# --------------------------------------------------------------- audit


@main.group("audit")
def audit_group() -> None:
    """Verify and inspect the HMAC-chained audit log.

    The log at ``$FITT_HOME/audit.jsonl`` records every tool call
    the gateway processed (including rejected ones). Each entry
    chains to the previous via an HMAC keyed off
    ``$FITT_HOME/audit.key``; ``fitt audit verify`` walks the
    chain and reports the first inconsistency if any, and
    ``fitt audit tail`` prints recent entries."""


@audit_group.command("verify")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def audit_verify(config_file: Path | None) -> None:
    """Walk the audit log, re-compute every HMAC, and report.

    Exits 0 when the chain is intact, 1 when something's amiss.
    On failure, prints the first bad line number and the reason
    (malformed JSON, prev_hmac mismatch, HMAC mismatch). Use
    that line number to narrow inspection with
    ``sed -n '<n>p' audit.jsonl``."""
    from .audit import AuditLog, default_audit_paths
    from .config import fitt_home

    cfg = load_config(
        config_file or default_config_path(),
        default_secrets_path(),
        load_secrets_too=False,
    )
    _ = cfg  # currently unused; loaded for validation side effects
    log_path, key_path = default_audit_paths(fitt_home())
    audit_log = AuditLog(path=log_path, key_path=key_path)
    result = audit_log.verify()
    if result.ok:
        _console.print(f"[green]ok[/green] — {result.total_lines} entries verified")
        sys.exit(0)
    _console.print(f"[red]chain broken at line {result.bad_line}[/red]: {result.reason}")
    sys.exit(1)


@audit_group.command("tail")
@click.option(
    "-n",
    "--limit",
    type=int,
    default=20,
    help="Number of most-recent entries to show (default: 20).",
)
@click.option(
    "--tool",
    default=None,
    help="Filter by tool name (exact match).",
)
@click.option(
    "--session",
    default=None,
    help="Filter by session_key (exact match).",
)
@click.option(
    "--since",
    default=None,
    help=(
        "Only show entries newer than this. Accepts unix epoch "
        "(1730000000), ISO date (2026-05-06), or relative "
        "duration (1h, 30m, 7d)."
    ),
)
@click.option(
    "-f",
    "--follow",
    is_flag=True,
    help=(
        "After printing the initial window, keep watching the "
        "audit file for new entries. Filters apply to follow "
        "output too. Ctrl-C exits cleanly."
    ),
)
@click.option(
    "--poll-interval",
    type=float,
    default=0.5,
    help="Seconds between file-stat polls in follow mode (default: 0.5).",
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def audit_tail(
    limit: int,
    tool: str | None,
    session: str | None,
    since: str | None,
    follow: bool,
    poll_interval: float,
    config_file: Path | None,
) -> None:
    """Print recent audit entries as a compact table.

    With ``-f`` / ``--follow``, after printing the initial
    window the command keeps watching the audit file and
    streams new entries as they appear. The filters (``--tool``,
    ``--session``, ``--since``) apply to streamed output too, so
    ``fitt audit tail -f --tool project_shell`` is a live view
    of shell calls running on the hub.
    """
    from .audit import AuditLog, default_audit_paths
    from .config import fitt_home

    cfg = load_config(
        config_file or default_config_path(),
        default_secrets_path(),
        load_secrets_too=False,
    )
    _ = cfg
    log_path, key_path = default_audit_paths(fitt_home())
    audit_log = AuditLog(path=log_path, key_path=key_path)
    entries = audit_log.iter_entries()

    since_ts = _parse_since(since) if since else None

    def matches(entry: dict[str, Any]) -> bool:
        if tool is not None and entry.get("tool") != tool:
            return False
        if session is not None and entry.get("session_key") != session:
            return False
        if since_ts is not None and entry.get("ts", 0) < since_ts:
            return False
        return True

    filtered = [e for e in entries if matches(e)]
    tail = filtered[-limit:]
    if not tail and not follow:
        _console.print(
            f"[dim](no entries match; log has {len(entries)} total, "
            f"{len(filtered)} after filters)[/dim]"
        )
        return
    for entry in tail:
        _print_audit_entry(entry)

    if not follow:
        return

    # Follow mode. Track the total count we've printed; poll the
    # log for new entries and emit whichever new ones pass the
    # filter. Ctrl-C is caught so the user gets a clean exit.
    seen_count = len(entries)
    try:
        while True:
            import time as _time

            _time.sleep(poll_interval)
            fresh = audit_log.iter_entries()
            if len(fresh) <= seen_count:
                continue
            new = fresh[seen_count:]
            seen_count = len(fresh)
            for entry in new:
                if matches(entry):
                    _print_audit_entry(entry)
    except KeyboardInterrupt:
        _console.print("[dim]interrupted.[/dim]")


def _print_audit_entry(entry: dict[str, Any]) -> None:
    """Render one audit entry to the console in the compact
    ``fitt audit tail`` shape. Factored out so both initial
    and follow paths use the same formatter."""
    from datetime import datetime
    from time import time as _now

    ts_str = datetime.fromtimestamp(entry.get("ts", _now()), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    decision = entry.get("decision", "?")
    colour = "green" if entry.get("ok") else "red"
    _console.print(
        f"[dim]{ts_str}[/dim] "
        f"[bold]{entry.get('tool', '?'):<20}[/bold] "
        f"[{colour}]{decision:<18}[/{colour}] "
        f"client={entry.get('client', '?')} "
        f"session={entry.get('session_key', '?')} "
        f"duration_ms={entry.get('duration_ms', 0)}"
    )
    if entry.get("error"):
        _console.print(f"  [red]error:[/red] {entry['error'][:200]}")


def _parse_since(s: str) -> float:
    """Parse --since into a unix-epoch float. Accepts:
    - a raw epoch ``1730000000`` or ``1730000000.5``
    - an ISO date ``2026-05-06`` (UTC midnight)
    - a relative duration ``30m`` / ``2h`` / ``7d`` (from now, backwards)
    """
    from datetime import date, datetime
    from time import time as _now

    s = s.strip()
    # epoch?
    try:
        return float(s)
    except ValueError:
        pass
    # relative?
    if s and s[-1] in "smhd" and s[:-1].isdigit():
        n = int(s[:-1])
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[s[-1]]
        return _now() - n * mult
    # ISO date?
    try:
        d = date.fromisoformat(s)
        return datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()
    except ValueError:
        pass
    raise click.BadParameter(
        f"could not parse --since={s!r}. "
        "Use an epoch, an ISO date (YYYY-MM-DD), or a duration (30m, 2h, 7d)."
    )


# --------------------------------------------------------------- mcp


@main.group("mcp")
def mcp_group() -> None:
    """Inspect and manage MCP servers the gateway spawns.

    FITT runs MCP servers as subprocesses configured under
    ``mcp_servers:`` in config.yaml. These commands talk to the
    running gateway's ``/v1/mcp`` endpoint — you need the gateway
    up."""


def _mcp_gateway_url() -> str:
    (
        """Default to the gateway's local port. Override via
    ``FITT_GATEWAY_URL`` for remote management."""
        ""
    )
    import os as _os

    return _os.environ.get("FITT_GATEWAY_URL", "http://127.0.0.1:8421").rstrip("/")


def _mcp_bearer_token() -> str:
    """Read the first allowed_tokens entry from secrets.yaml for CLI auth."""
    cfg = load_config(default_config_path(), default_secrets_path())
    if cfg.secrets is None or not cfg.secrets.allowed_tokens:
        raise click.ClickException(
            "no allowed_tokens in secrets.yaml; cannot authenticate to the gateway."
        )
    return cfg.secrets.allowed_tokens[0].token


@mcp_group.command("list")
def mcp_list() -> None:
    """Show configured MCP servers and their running state."""
    import httpx

    try:
        r = httpx.get(
            f"{_mcp_gateway_url()}/v1/mcp",
            headers={
                "Authorization": f"Bearer {_mcp_bearer_token()}",
                "X-FITT-Client": "cli",
            },
            timeout=10.0,
        )
    except httpx.HTTPError as e:
        raise click.ClickException(f"gateway unreachable: {e}") from None
    if r.status_code != 200:
        raise click.ClickException(f"HTTP {r.status_code}: {r.text}")

    servers = r.json().get("servers", [])
    if not servers:
        _console.print("[dim](no MCP servers configured)[/dim]")
        return
    for s in servers:
        status = "[green]running[/green]" if s.get("running") else "[red]stopped[/red]"
        _console.print(
            f"{s.get('name'):<20} {status}  "
            f"tools: {len(s.get('tools', []))}  "
            f"command: {' '.join(s.get('command', []))}"
        )


@mcp_group.command("restart")
@click.argument("name")
def mcp_restart(name: str) -> None:
    """Stop and re-spawn the named MCP server."""
    import httpx

    try:
        r = httpx.post(
            f"{_mcp_gateway_url()}/v1/mcp/{name}/restart",
            headers={
                "Authorization": f"Bearer {_mcp_bearer_token()}",
                "X-FITT-Client": "cli",
            },
            timeout=30.0,
        )
    except httpx.HTTPError as e:
        raise click.ClickException(f"gateway unreachable: {e}") from None
    if r.status_code == 404:
        raise click.ClickException(f"no MCP server named {name!r}")
    if r.status_code != 200:
        raise click.ClickException(f"HTTP {r.status_code}: {r.text}")
    _console.print(f"[green]restarted[/green] {name}")


# --------------------------------------------------------------- capability gaps


@main.command("capability-gaps")
@click.option(
    "-n",
    "--limit",
    type=int,
    default=30,
    help="Number of top entries to print (default: 30).",
)
@click.option(
    "--since",
    default=None,
    help=(
        "Only show gaps newer than this. Accepts unix epoch, "
        "ISO date (YYYY-MM-DD), or relative duration (1h, 7d)."
    ),
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def capability_gaps_cmd(
    limit: int,
    since: str | None,
    config_file: Path | None,
) -> None:
    """Print capability-gap entries ranked by frequency.

    Each time the model replies with \"I'd need a tool to X\", one
    line lands in $FITT_HOME/capability_gaps.log. This command
    groups by canonical action text and shows the most-asked-for
    tools first — the natural backlog for 'what should I build
    next'."""
    from datetime import datetime

    from .capabilities import CapabilityGapLog, default_gap_log_path
    from .config import fitt_home

    cfg = load_config(
        config_file or default_config_path(),
        default_secrets_path(),
        load_secrets_too=False,
    )
    _ = cfg
    log = CapabilityGapLog(default_gap_log_path(fitt_home()))

    since_ts = _parse_since(since) if since else None
    gaps = log.read(since=since_ts)
    if not gaps:
        _console.print(
            "[dim](no capability gaps recorded" + (f" since {since}" if since else "") + ")[/dim]"
        )
        return
    from .capabilities import rank_gaps

    ranked = rank_gaps(gaps)[:limit]
    for action, count, most_recent in ranked:
        ts_str = datetime.fromtimestamp(most_recent.ts, UTC).strftime("%Y-%m-%d %H:%M")
        suggestion = (
            f" — model suggested: {most_recent.suggestion!r}" if most_recent.suggestion else ""
        )
        _console.print(f"[bold]{count}x[/bold] [dim]({ts_str})[/dim] {action}{suggestion}")


# --------------------------------------------------------------- fitt cron


def _open_cron_service() -> Any:
    """Open the CronService against the operator's ``$FITT_HOME``.

    CLI and gateway share the same file; mtime-based reload
    picks up the CLI's mutations on the gateway's next tick.
    """
    from .config import fitt_home
    from .cron import CronService, default_cron_path

    return CronService(default_cron_path(fitt_home()))


def _format_schedule_cli(schedule: Any) -> str:
    """Mirror of ``tools.cron_tools._format_schedule`` — the
    CLI output matches what the agent sees so operators can
    compare the two without mental re-mapping."""
    from datetime import UTC as _UTC
    from datetime import datetime as _dt

    if schedule.kind == "every":
        n = schedule.every_secs or 0
        if n % 3600 == 0:
            return f"every {n // 3600}h"
        if n % 60 == 0:
            return f"every {n // 60}m"
        return f"every {n}s"
    if schedule.kind == "at":
        if schedule.at_ts is None:
            return "at <unset>"
        return f"at {_dt.fromtimestamp(schedule.at_ts, tz=_UTC).isoformat()}"
    if schedule.kind == "cron":
        tz_suffix = (
            f" [{schedule.timezone}]" if schedule.timezone and schedule.timezone != "UTC" else ""
        )
        return f"cron {schedule.cron_expr}{tz_suffix}"
    return f"<unknown kind: {schedule.kind}>"


@main.group("cron")
def cron_group() -> None:
    """List, add, and remove scheduled crons.

    Crons live in ``$FITT_HOME/cron.json``. The running gateway
    picks up changes on its next poll (see ``cron.poll_interval_secs``
    in config.yaml) via mtime-based reload — no restart needed.
    """


@cron_group.command("list")
@click.option("--all", "all_", is_flag=True, help="Include disabled crons.")
def cron_list(all_: bool) -> None:
    """Show every cron, with id / state / schedule / name."""
    svc = _open_cron_service()
    jobs = svc.list(include_disabled=all_)
    if not jobs:
        _console.print(
            "[dim]No crons. Use `fitt cron add` or have the agent "
            "create one via the `cron_add` tool.[/dim]"
        )
        return

    table = Table(title="FITT crons")
    table.add_column("Id", style="cyan")
    table.add_column("State")
    table.add_column("Schedule")
    table.add_column("Name")
    table.add_column("Alias")
    # "What can this unattended job reach" is the audit question, and it is
    # otherwise invisible without opening cron.json.
    table.add_column("Grants")
    table.add_column("Last run", justify="right")
    for j in jobs:
        state = "active" if j.enabled else "[yellow]paused[/yellow]"
        if j.silent:
            state += " (silent)"
        if j.approval_mode == "auto":
            state += " (auto-approve)"
        last = (
            f"{j.last_status or '?'}"
            if j.last_run_ts is None
            else _format_last_run(j.last_run_ts, j.last_status)
        )
        table.add_row(
            j.id,
            state,
            _format_schedule_cli(j.schedule),
            j.name,
            j.agent_alias or "(default)",
            ", ".join(sorted(j.extra_tools)) if j.extra_tools else "[dim]none[/dim]",
            last,
        )
    _console.print(table)


def _format_last_run(ts: float, status: str) -> str:
    """Relative-time summary for the last-run column."""
    from datetime import UTC as _UTC
    from datetime import datetime as _dt
    from time import time as _now

    delta = _now() - ts
    if delta < 60:
        ago = f"{int(delta)}s ago"
    elif delta < 3600:
        ago = f"{int(delta // 60)}m ago"
    elif delta < 86400:
        ago = f"{int(delta // 3600)}h ago"
    else:
        ago = _dt.fromtimestamp(ts, _UTC).strftime("%Y-%m-%d")
    colour = "green" if status == "ok" else "red" if status == "error" else "dim"
    return f"[{colour}]{status or 'n/a'}[/{colour}] {ago}"


@cron_group.command("add")
@click.option("--name", required=True, help="Human label for the cron.")
@click.option(
    "--schedule",
    "schedule_spec",
    required=True,
    help=(
        "Schedule spec: 'every 60s', 'every 5m', 'in 30 minutes', "
        "'at <iso|epoch>', 'cron <5-field>'."
    ),
)
@click.option(
    "--message",
    required=True,
    help="Prompt handed to the agent when the cron fires.",
)
@click.option("--silent", is_flag=True, help="Suppress auto-delivery of the reply.")
@click.option(
    "--auto-approve",
    is_flag=True,
    help="Auto-approve ask-bucket tools inside this cron's firings.",
)
@click.option(
    "--alias",
    "agent_alias",
    default="",
    help="Model alias (e.g. fitt-smart). Empty = fitt-default.",
)
@click.option("--timezone", "tz", default="UTC", help="IANA tz for cron exprs (default UTC).")
@click.option(
    "--grant-tool",
    "grant_tools",
    multiple=True,
    metavar="TOOL",
    help=(
        "Let this cron's firings use TOOL (repeatable). Firings run "
        "unattended on a reduced surface — notify, read, todos — so "
        "anything that runs commands, writes, or reaches the network "
        "must be granted here."
    ),
)
def cron_add(
    name: str,
    schedule_spec: str,
    message: str,
    silent: bool,
    auto_approve: bool,
    agent_alias: str,
    tz: str,
    grant_tools: tuple[str, ...],
) -> None:
    """Register a new cron.

    Goes straight to disk — CLI mutations skip the approval
    middleware because the operator IS the human. The gateway
    picks up the change on its next poll.
    """
    from .cron import CronError, CronJob, parse_schedule_spec

    try:
        schedule = parse_schedule_spec(schedule_spec, tz=tz)
    except CronError as e:
        _console.print(f"[red]invalid schedule:[/red] {e}")
        sys.exit(1)

    svc = _open_cron_service()
    approval_mode = "auto" if auto_approve else ""
    job = svc.add(
        CronJob(
            id="",
            name=name,
            message=message,
            schedule=schedule,
            silent=silent,
            approval_mode=approval_mode,  # type: ignore[arg-type]
            extra_tools=list(grant_tools),
            agent_alias=agent_alias,
            created_by_client="cli",
        )
    )
    _console.print(
        f"[green]Created[/green] {job.id} [{_format_schedule_cli(job.schedule)}] {job.name!r}"
    )
    if job.extra_tools:
        _console.print(f"  granted: {', '.join(sorted(job.extra_tools))}")


@cron_group.command("remove")
@click.argument("cron_id")
def cron_remove(cron_id: str) -> None:
    """Delete a cron by id."""
    svc = _open_cron_service()
    if not svc.remove(cron_id):
        _console.print(f"[red]no cron with id {cron_id!r}[/red]")
        sys.exit(1)
    _console.print(f"[yellow]Removed[/yellow] {cron_id}")


@cron_group.command("pause")
@click.argument("cron_id")
def cron_pause(cron_id: str) -> None:
    """Pause a cron — stays in cron.json, scheduler skips it."""
    from .cron import UnknownCron

    svc = _open_cron_service()
    try:
        svc.set_enabled(cron_id, False)
    except UnknownCron as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[yellow]Paused[/yellow] {cron_id}")


@cron_group.command("resume")
@click.argument("cron_id")
def cron_resume(cron_id: str) -> None:
    """Resume a paused cron."""
    from .cron import UnknownCron

    svc = _open_cron_service()
    try:
        svc.set_enabled(cron_id, True)
    except UnknownCron as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[green]Resumed[/green] {cron_id}")


# `fitt cron run <id>` (fire once immediately) is deferred. It
# requires a ``POST /v1/cron/<id>/run`` endpoint that doesn't
# exist yet; shipping the CLI command without the server-side
# half would just be a broken button. The workaround today is
# ``fitt cron add --schedule "in 5 seconds" --message "..."``
# which fires once and self-cleans (one-shot at schedules are
# removed by the scheduler after firing).


# --------------------------------------------------------------- fitt inbox


@main.command("inbox")
@click.option(
    "--since",
    default="24h",
    help=(
        "Only show events newer than this. Accepts unix epoch, "
        "ISO date (YYYY-MM-DD), or relative duration (30m, 24h, 7d). "
        "Default: 24h."
    ),
)
@click.option(
    "--kind",
    default=None,
    help="Filter by event kind (cron_fired, cron_completed, agent_message, ...).",
)
@click.option(
    "--session",
    default=None,
    help="Filter by session_key (e.g. 'main' or 'cron:<id>:<ts>').",
)
@click.option(
    "-n",
    "--limit",
    type=int,
    default=50,
    help="Max entries to show (default: 50, most recent).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON lines for scripts.")
def inbox_cmd(
    since: str,
    kind: str | None,
    session: str | None,
    limit: int,
    as_json: bool,
) -> None:
    """Scroll through the event log.

    Same data the Telegram bot pushes — cron firings, detached
    tool results, agent messages. Source of truth lives at
    ``$FITT_HOME/events.jsonl``; this is the operator-side
    reader.
    """
    import json as _json
    from datetime import UTC as _UTC
    from datetime import datetime as _dt

    from .config import fitt_home
    from .events import EventLog, default_events_path

    since_ts = _parse_since(since) if since else None
    log = EventLog(default_events_path(fitt_home()))
    entries = log.read(
        since=since_ts,
        kind=kind,
        session=session,
        limit=limit,
    )

    if as_json:
        for e in entries:
            click.echo(
                _json.dumps(
                    {
                        "ts": e.ts,
                        "kind": e.kind,
                        "session_key": e.session_key,
                        "title": e.title,
                        "body": e.body,
                        "meta": e.meta,
                    },
                    ensure_ascii=False,
                )
            )
        return

    if not entries:
        _console.print(
            f"[dim](no events since {since}"
            + (f", kind={kind!r}" if kind else "")
            + (f", session={session!r}" if session else "")
            + ")[/dim]"
        )
        return

    for e in entries:
        ts_str = _dt.fromtimestamp(e.ts, _UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        colour = _kind_colour(e.kind)
        title = e.title or e.kind
        _console.print(
            f"[dim]{ts_str}[/dim] [{colour}]{e.kind:<20}[/{colour}] "
            f"[bold]{title}[/bold] "
            f"[dim]session={e.session_key}[/dim]"
        )
        if e.body:
            body = e.body.replace("\n", "\n  ")
            if len(body) > 400:
                body = body[:397] + "..."
            _console.print(f"  {body}")


def _kind_colour(kind: str) -> str:
    if kind in ("cron_failed", "late_tool_rejected"):
        return "red"
    if kind in ("cron_completed", "late_tool_result", "agent_message"):
        return "green"
    if kind in ("cron_fired", "approval_requested"):
        return "yellow"
    return "cyan"


# --------------------------------------------------------------- fitt learn (Phase 5)


def _open_lessons_store() -> Any:
    """Open the LessonsStore against ``$FITT_HOME/identity/lessons.md``.

    CLI mutations go straight to disk; the running gateway
    picks up the change on the next request via the lessons
    store's mtime-based reload."""
    from .config import fitt_home
    from .lessons import LessonsStore, default_lessons_path

    identity_dir = fitt_home() / "identity"
    return LessonsStore(default_lessons_path(identity_dir))


@main.group("learn")
def learn_group() -> None:
    """List, add, and remove learned corrections (lessons).

    Lessons live in ``$FITT_HOME/identity/lessons.md``. They
    get injected into every request's system prompt as the
    ``[Learned corrections]`` block. Edit the file directly
    with your ``$EDITOR`` or use these commands; either way
    the running gateway sees the change on the next request.
    """


@learn_group.command("list")
def learn_list_cmd() -> None:
    """Print every current lesson."""
    store = _open_lessons_store()
    lessons = store.read()
    if not lessons:
        _console.print(
            "[dim]No lessons recorded. Add one with `fitt learn "
            'add "always use uv"` or let the agent record one '
            "via `learn_add`.[/dim]"
        )
        return

    table = Table(title="FITT lessons")
    table.add_column("Category", style="cyan")
    table.add_column("Text")
    for lsn in lessons:
        table.add_row(lsn.category or "-", lsn.text)
    _console.print(table)


@learn_group.command("add")
@click.argument("text")
@click.option(
    "--category",
    default=None,
    help="Optional tag (e.g. 'tooling', 'style').",
)
def learn_add_cmd(text: str, category: str | None) -> None:
    """Record a new lesson.

    Bypasses approval middleware — the CLI operator IS the
    human, same posture as ``fitt cron add``.
    """
    store = _open_lessons_store()
    try:
        lesson = store.add(text, category=category)
    except ValueError as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(1)
    _console.print(f"[green]Recorded[/green] {lesson.render()}")


@learn_group.command("remove")
@click.argument("substring")
def learn_remove_cmd(substring: str) -> None:
    """Remove lessons whose text contains ``substring``."""
    store = _open_lessons_store()
    removed = store.remove(substring)
    if removed == 0:
        _console.print(f"[yellow]No lessons matched {substring!r}.[/yellow]")
        return
    _console.print(f"[yellow]Removed {removed} lesson(s) matching {substring!r}.[/yellow]")


@learn_group.command("path")
def learn_path_cmd() -> None:
    """Print the on-disk path of ``lessons.md``.

    Useful for piping to ``$EDITOR`` or for scripts that want
    to inspect the file directly."""
    store = _open_lessons_store()
    _console.print(str(store.path))


# --------------------------------------------------------------- eval


@main.group("eval")
def eval_group() -> None:
    """Run the alias eval harness.

    Dispatches a curated set of tool-use prompts against an
    alias and scores whether the model emits the expected
    tool_calls. Richer coverage than the boot-time
    ``alias_probe`` single canary. Reports land in
    ``$FITT_HOME/eval/`` as markdown.

    Use before swapping a model (sanity-check the new binding
    without committing it) and after (make sure the behaviour
    didn't drift). See docs/choosing-a-model.md for when to
    re-run."""


@eval_group.command("alias")
@click.argument("alias")
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=15.0,
    help="Per-case dispatch timeout in seconds (default: 15).",
)
@click.option(
    "--min-pass-rate",
    type=float,
    default=None,
    help=(
        "If set, exit with code 1 when the pass rate falls "
        "below this fraction (0.0-1.0). Useful for CI / "
        "pre-swap gates."
    ),
)
@click.option(
    "--suite",
    type=click.Choice(["default", "coding"]),
    default="default",
    help=(
        "Which suite to run. ``default`` (FITT's own tool "
        "shape) is the conservative bind check. ``coding`` "
        "tests the binding under a coding-agent system "
        "prompt + read/edit/glob/shell tools, useful for "
        "router-mode (X-FITT-Client: coding-agent) work."
    ),
)
@click.option(
    "--record",
    "record_path",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        "Capture every model dispatch this run makes to a replay "
        "cassette at the given path (Phase 12 record/replay). Run "
        "against a real backend once; the cassette then drives "
        "deterministic CI / fast local tests with no live model."
    ),
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def eval_alias_cmd(
    alias: str,
    timeout_s: float,
    min_pass_rate: float | None,
    suite: str,
    record_path: Path | None,
    config_file: Path | None,
) -> None:
    """Run an eval suite against one alias.

    Writes a markdown report to ``$FITT_HOME/eval/<alias>-<ts>.md``
    (or ``<alias>-coding-<ts>.md`` for the coding suite) and a
    rolling ``-latest.md`` that gets overwritten on every run.
    Prints a one-line summary to stdout."""
    import asyncio

    from .alias_eval import run_eval_suite, write_report
    from .alias_eval_coding import default_coding_cases
    from .config import fitt_home
    from .router import AliasRouter
    from .tools import build_core_tool_registry

    cfg = load_config(
        config_file or default_config_path(),
        default_secrets_path(),
    )
    if alias not in cfg.aliases:
        _console.print(
            f"[red]unknown alias[/red] {alias!r}. Configured aliases: {sorted(cfg.aliases)}"
        )
        sys.exit(2)

    cases = default_coding_cases() if suite == "coding" else None
    # Real tool schemas for the suites' named tools (Phase 12.6) — the
    # same core registry the gateway builds, so the CLI eval measures the
    # shipped tools, not lookalikes.
    registry = build_core_tool_registry(cfg)
    base_router = AliasRouter(cfg)
    recording: Any = None
    eval_router: Any = base_router
    if record_path is not None:
        from .record_replay import RecordingRouter

        recording = RecordingRouter(base_router)
        eval_router = recording
    report = asyncio.run(
        run_eval_suite(alias, eval_router, cases=cases, timeout_s=timeout_s, registry=registry)
    )
    if recording is not None:
        recording.save(record_path)
        _console.print(
            f"[cyan]recorded {len(recording.cassette.interactions)} dispatch(es)[/cyan] "
            f"to {record_path}"
        )
    ts_path, latest_path = write_report(report, fitt_home(), suite=suite)

    colour = "green" if report.passed == report.total else "yellow"
    _console.print(
        f"[{colour}]{report.passed}/{report.total} passed[/{colour}] "
        f"({report.pass_rate * 100:.0f}%) — "
        f"suite={suite}, model=`{report.model_id or 'unknown'}`, "
        f"latest={latest_path}, audit={ts_path}"
    )

    if min_pass_rate is not None and report.pass_rate < min_pass_rate:
        _console.print(
            f"[red]pass rate below threshold[/red] "
            f"{report.pass_rate * 100:.0f}% < "
            f"{min_pass_rate * 100:.0f}%"
        )
        sys.exit(1)


@eval_group.command("all")
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=15.0,
    help="Per-case dispatch timeout in seconds (default: 15).",
)
@click.option(
    "--suite",
    type=click.Choice(["default", "coding"]),
    default="default",
    help="Which suite to run for every alias (default or coding).",
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def eval_all_cmd(timeout_s: float, suite: str, config_file: Path | None) -> None:
    """Run a suite against every configured alias.

    Sequential across aliases (same rate-limit posture as the
    per-alias run). One summary line per alias; reports land
    in the same ``$FITT_HOME/eval/`` directory as the
    per-alias command."""
    import asyncio

    from .alias_eval import run_eval_suite, write_report
    from .alias_eval_coding import default_coding_cases
    from .config import fitt_home
    from .router import AliasRouter
    from .tools import build_core_tool_registry

    cfg = load_config(
        config_file or default_config_path(),
        default_secrets_path(),
    )
    router = AliasRouter(cfg)
    registry = build_core_tool_registry(cfg)
    any_failed = False

    cases = default_coding_cases() if suite == "coding" else None

    async def _run_all() -> None:
        nonlocal any_failed
        for alias in cfg.alias_names():
            report = await run_eval_suite(
                alias, router, cases=cases, timeout_s=timeout_s, registry=registry
            )
            write_report(report, fitt_home(), suite=suite)
            colour = "green" if report.passed == report.total else "yellow"
            if report.passed != report.total:
                any_failed = True
            _console.print(
                f"[{colour}]{alias}: {report.passed}/{report.total} "
                f"passed[/{colour}] ({report.pass_rate * 100:.0f}%) — "
                f"suite={suite}, model=`{report.model_id or 'unknown'}`"
            )

    asyncio.run(_run_all())
    if any_failed:
        sys.exit(1)


@eval_group.command("e2e")
@click.option("--dut", required=True, help="Alias of the model under test (the DUT).")
@click.option(
    "--judge/--no-judge",
    "use_judge",
    default=False,
    help=(
        "Also score reply *quality* with a frontier judge (off by "
        "default; the objective side-effect checks always run). "
        "Requires --judge-command."
    ),
)
@click.option(
    "--judge-command",
    default=None,
    help=(
        "Headless judge command (argv, shell-split). The judge prompt is "
        "fed on stdin; a JSON verdict is read from stdout. PIN THE MODEL "
        "— a judge on 'auto' can silently change between runs, which "
        "invalidates any before/after comparison. Recommended: "
        '"kiro-cli chat --no-interactive --model claude-sonnet-5" '
        "(strong reasoning for root-cause work, reliable JSON, and it "
        "out-classes a local 8-14B DUT). Check `kiro-cli chat "
        "--list-models` before pinning: sonnet-5 costs the same 1.30x as "
        "the older sonnet-4.5, so an inherited pin goes stale rather than "
        "cheap. Use --model claude-haiku-4.5 (0.40x) for high-volume "
        "sweeps, or claude-opus-5 (2.20x) when a verdict needs to be "
        "trusted over the harness. Changing the judge invalidates "
        "comparison with earlier runs, so re-measure every DUT after a "
        "switch — the sidecar records the judge command so a mixed "
        "matrix is at least detectable."
    ),
)
@click.option(
    "--judge-alias",
    default="cli-judge",
    help=(
        "Label for the judge, used only for the self-judge guard: it "
        "must differ from --dut (a model can't grade its own output)."
    ),
)
@click.option(
    "--judge-blind/--no-judge-blind",
    "judge_blind",
    default=False,
    help=(
        "Withhold the harness's own PASS/FAIL from the judge prompt and "
        "frame the captured internals as fallible evidence rather than "
        "ground truth. The judge still sees everything else — tool args "
        "and results, the timeline, the sent messages — so this removes "
        "the anchor, not the evidence. Use it when you suspect the "
        "HARNESS: an anchored judge has agreed with a wrong objective "
        "verdict every time it was handed one, twice while the prompt "
        "showed it the contradicting evidence verbatim. Off by default "
        "(anchored agrees more often, which is cheap and usually right). "
        "Recorded in the sidecar: blind and anchored verdicts are not "
        "comparable across runs."
    ),
)
@click.option(
    "--samples",
    type=int,
    default=1,
    help="Runs of the full scenario set (>1 for a pass-rate on a noisy DUT).",
)
@click.option(
    "--tunnel-url",
    default=None,
    help=(
        "If set, ensure this health URL is reachable before running, "
        "starting the tunnel via $FITT_TUNNEL_CMD when it isn't (e.g. "
        "http://localhost:11435 for an EC2-tunnelled Ollama)."
    ),
)
@click.option(
    "--min-objective-rate",
    type=float,
    default=None,
    help="Exit 1 if the objective pass-rate falls below this fraction (0.0-1.0).",
)
@click.option(
    "--fail-on-disagreement",
    is_flag=True,
    default=False,
    help=(
        "Exit 1 when the code check and the judge disagree on any "
        "scenario. Off by default: a split is a smell to read, not "
        "necessarily a failure. Turn it on for unattended runs — the "
        "2026-08-26 run printed two splits, both real bugs in the code "
        "checks, and still exited 0."
    ),
)
@click.option(
    "--out",
    type=click.Path(path_type=Path),
    default=None,
    help="Write the full report to this path (default: $FITT_HOME/eval/e2e-<ts>.md).",
)
@click.option(
    "--judge-detail",
    type=click.Choice(["standard", "verbose", "max"]),
    default="standard",
    help=(
        "How much of the turn's internals the judge sees; each level adds "
        "to the previous. 'standard' (Tier 1) = tools with args/results + "
        "side-effect snapshot. 'verbose' (Tier 2) adds the per-iteration "
        "turn timeline and requires a root-cause hypothesis. 'max' "
        "(Tier 3) additionally records the conversation FITT SENDS each "
        "iteration — the timeline shows what the loop did, never what the "
        "model was given, so a malformed replay is only visible here. "
        "Higher levels cost prompt tokens (and can degrade the judge), so "
        "reach for them when a cause isn't obvious."
    ),
)
@click.option(
    "--exclusive/--no-exclusive",
    default=True,
    help=(
        "For an ollama DUT: evict other models from the endpoint's VRAM "
        "and warm the DUT before running, so co-resident models can't "
        "cause CPU offload that silently pollutes results. On by default."
    ),
)
@click.option(
    "--tunnel-wait",
    type=float,
    default=120.0,
    help=(
        "Seconds to wait for --tunnel-url to become reachable after "
        "starting $FITT_TUNNEL_CMD. The old hardcoded 20s aborted whole "
        "batches: an SSM session that has to fetch credentials first was "
        "measured taking over 60s from cold (~4s when they're warm). "
        "Costs nothing when the tunnel is already up, so prefer a "
        "generous value. Each failed attempt also leaves a session "
        "process holding the local port, so retrying is worse than "
        "waiting."
    ),
)
@click.option(
    "--mode",
    type=click.Choice(["flat", "planned"]),
    default="flat",
    help=(
        "Which agent loop to measure. 'flat' pins the current loop; "
        "'planned' pins the Phase 12 plan->execute orchestrator. This is "
        "PINNED, not inherited: before it existed the loop was decided by "
        "whatever `orchestration:` the operator's config happened to have, "
        "so every recorded run was the flat loop and nothing said so. The "
        "mode is written to the sidecar."
    ),
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def eval_e2e_cmd(
    dut: str,
    use_judge: bool,
    judge_command: str | None,
    judge_alias: str,
    judge_blind: bool,
    samples: int,
    tunnel_url: str | None,
    min_objective_rate: float | None,
    fail_on_disagreement: bool,
    out: Path | None,
    judge_detail: str,
    exclusive: bool,
    tunnel_wait: float,
    mode: str,
    config_file: Path | None,
) -> None:
    """Run the judged end-to-end scenarios against a live DUT.

    Drives each seed scenario (reminder / news / memory-recall / todo)
    through the real chat pipeline over the in-process ASGI app, then
    verifies the *objective* side effect (a cron got set, the todo
    landed, memory_search fired and recalled the fact). With --judge, a
    frontier CLI additionally scores reply quality; the two pass-rates
    are reported separately. Objective is primary; the judge is the
    fuzzy remainder.

    Non-deterministic by nature (a live model + optionally a tunnel) —
    this is a dev/debug driver, not a CI gate."""
    import asyncio
    import re
    import shlex
    from datetime import UTC, datetime
    from functools import partial

    from .config import fitt_home
    from .e2e_driver import (
        WARM_SESSION,
        auto_approve_for_eval,
        build_http_dispatch,
        isolate_run_paths,
        model_calls_in_run,
        snapshot_app,
    )
    from .e2e_eval import (
        SetupContext,
        aggregate,
        ensure_distinct_judge,
        judge_inputs_to_dict,
        objective_label,
        report_to_dict,
        run_scenario,
        summarise_model_calls,
    )
    from .e2e_judge import CliJudge
    from .e2e_scenarios import seed_scenarios
    from .tunnel import ensure_tunnel

    cfg = load_config(config_file or default_config_path(), default_secrets_path())
    if dut not in cfg.aliases:
        _console.print(
            f"[red]unknown DUT alias[/red] {dut!r}. Configured aliases: {sorted(cfg.aliases)}"
        )
        sys.exit(2)
    if samples < 1:
        _console.print("[red]--samples must be >= 1[/red]")
        sys.exit(2)

    judge = None
    if use_judge:
        if not judge_command:
            _console.print("[red]--judge requires --judge-command[/red]")
            sys.exit(2)
        try:
            ensure_distinct_judge(dut, judge_alias)
        except ValueError as e:
            _console.print(f"[red]{e}[/red]")
            sys.exit(2)
        judge = CliJudge(shlex.split(judge_command), blind=judge_blind)

    if not cfg.secrets or not cfg.secrets.allowed_tokens:
        _console.print("[red]no allowed_tokens in secrets.yaml[/red] — cannot drive the app")
        sys.exit(2)
    token = cfg.secrets.allowed_tokens[0].token

    if tunnel_url:
        status = ensure_tunnel(tunnel_url, wait_s=tunnel_wait)
        colour = "green" if status.reachable else "red"
        _console.print(f"[{colour}]tunnel {status.action}[/{colour}]: {status.detail}")
        if not status.reachable:
            _console.print("[red]DUT endpoint unreachable — aborting[/red]")
            sys.exit(2)

    # Isolate ALL agent-mutable state under a scratch home so a live run
    # never touches the operator's real todos / cron / sessions (and so
    # objective checks can't false-positive on stale data). State splits
    # across FITT_HOME (todos, cron, audit, events) and config.memory
    # dirs (sessions, identity, lessons) — redirect both. The DUT
    # endpoint + aliases come from the real config, so the run still hits
    # the real model.
    import os
    import tempfile

    # The report belongs to the operator, not to the scratch home: resolve
    # its default location before FITT_HOME is pointed away. Computed after
    # the switch, a run without --out wrote its report into the temp
    # folder (inside the hub's container, one that vanishes with it).
    report_home = fitt_home()
    iso_home = Path(tempfile.mkdtemp(prefix="fitt-e2e-"))
    os.environ["FITT_HOME"] = str(iso_home)
    if judge_detail == "max":
        # Tier 3: capture the outgoing conversation per iteration. Safe
        # here because this run is fully isolated under a scratch home.
        cfg.record_llm_requests = True
    # Any session FITT starts on its own — a cron job firing, for
    # instance — resolves an empty agent_alias to `fitt-default`, or to
    # the first alias in the map when that's absent. In a measurement run
    # that silently sends the model-initiated half of the work to a
    # different model than the DUT: the cron_fires scenario failed with
    # "No reachable backend for alias 'fitt-local-qwen3'" while
    # ostensibly measuring gemma4. Point the default at the DUT so the
    # whole run measures one model.
    # Unknown-alias validation already happened above, so this index is safe.
    cfg.aliases = {**cfg.aliases, "fitt-default": cfg.aliases[dut]}

    # Pin the loop rather than inheriting it. `is_orchestrated` keys on the
    # ALIAS NAME, and the line above only repointed fitt-default's *model
    # id* — so a config that orchestrated one of the two names would give a
    # half-orchestrated run: graded turns on one loop, cron firings on the
    # other. Set both names explicitly, in both directions.
    from .config import AliasOrchestrationConfig

    orchestrated = mode == "planned"
    cfg.orchestration = {
        **cfg.orchestration,
        dut: AliasOrchestrationConfig(enabled=orchestrated),
        "fitt-default": AliasOrchestrationConfig(enabled=orchestrated),
    }
    _console.print(f"[dim]loop: {mode} (pinned for {dut} and fitt-default)[/dim]")

    # Scenario fixtures land BEFORE create_app: some state is only read at
    # boot. Skills are the case in point — SkillsLoader scans once at
    # startup and never re-reads (prompt-cache stability), so a skill
    # planted by a post-boot setup hook would be invisible.
    scenarios = seed_scenarios()
    planted = 0
    for scen in scenarios:
        for rel, content in scen.fixture_files:
            target = iso_home / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            planted += 1
    if planted:
        _console.print(f"[dim]planted {planted} scenario fixture file(s) pre-boot[/dim]")

    # One place for every FITT_HOME-derived path, and it asserts. Two
    # separate leaks (the retrieval index, then the skills dir) came from
    # redirecting these ad hoc and forgetting one.
    isolate_run_paths(cfg, iso_home)
    _console.print(f"[dim]isolated run home: {iso_home}[/dim]")

    from .app import create_app

    app = create_app(cfg)
    # No human is here to tap approvals. Wrapping app.state.approval
    # alone is insufficient — the cron runner captured the middleware at
    # construction; see auto_approve_for_eval.
    auto_approve_for_eval(app)

    # VRAM hygiene (Principle: clean measurement). On an ollama DUT,
    # evict any other models resident on its endpoint and warm the DUT,
    # so a co-resident model can't force CPU offload that silently
    # pollutes latency (gemma4 looked terrible only because it was
    # sharing VRAM with qwen3). Report the warm state so the run is
    # auditable. --no-exclusive skips this (e.g. a shared box you don't
    # want to disturb).
    dut_model = next((m for m in cfg.models if m.id == cfg.aliases.get(dut)), None)

    # Template metadata note. NB (2026-08-10): a stub template does NOT
    # predict tool-loop failure. Verified experimentally — ollama stores a
    # model's template but does NOT use it for /api/chat (a model built
    # with a template hard-coding "reply BANANA" answered the real
    # question instead), so it renders messages/tools itself. An earlier
    # version of this check claimed a stub template meant "tool results
    # never reach the model"; that was wrong and sent us chasing a red
    # herring. Kept only as a low-key packaging observation.
    if dut_model is not None and dut_model.backend == "ollama" and dut_model.endpoint:
        from .warm_status import check_template

        tc = asyncio.run(check_template(dut_model.endpoint, dut_model.model))
        if tc.mismatch:
            _console.print(
                f"[dim]note: {tc.model} advertises tool support but its stored chat template "
                f"({tc.template_len} chars) doesn't render messages/tools. Cosmetic only — "
                f"ollama does its own rendering for /api/chat, so this does NOT predict "
                f"tool-call failure.[/dim]"
            )
        elif tc.detail:
            _console.print(f"[dim]template check unavailable: {tc.detail}[/dim]")

    if exclusive and dut_model is not None and dut_model.backend == "ollama" and dut_model.endpoint:
        from .warm_status import evict_others, list_loaded

        endpoint = dut_model.endpoint
        model_name = dut_model.model

        async def _warm() -> tuple[list[str], Any]:
            evicted = await evict_others(endpoint, model_name)
            # Warm the DUT via one real turn so it loads at the
            # configured num_ctx (build_http_dispatch registers the
            # throwaway session for us).
            warm_dispatch = build_http_dispatch(
                app, alias=dut, token=token, session_id=WARM_SESSION
            )
            await warm_dispatch([{"role": "user", "content": "hi"}])
            return evicted, await list_loaded(endpoint)

        evicted, loaded = asyncio.run(_warm())
        if evicted:
            _console.print(f"[dim]evicted from VRAM: {', '.join(evicted)}[/dim]")
        warm = next((m for m in loaded if m.name == model_name), None)
        if warm is not None:
            vram_gb = warm.size_vram / 1e9
            offloaded = warm.size_vram == 0
            colour = "red" if offloaded else "green"
            _console.print(
                f"[{colour}]warm:[/{colour}] {model_name} "
                f"ctx={warm.context_length} vram={vram_gb:.1f}GB"
                + ("  [red](CPU-offloaded — results may be slow)[/red]" if offloaded else "")
            )
            others = [m.name for m in loaded if m.name != model_name]
            if others:
                _console.print(f"[yellow]still co-resident: {', '.join(others)}[/yellow]")
        else:
            _console.print(f"[yellow]DUT {model_name} not reported warm after warmup[/yellow]")

    scenarios = seed_scenarios()

    # What the model will actually be offered. A scenario that needs a
    # tool this deployment doesn't register is reported as unsupported
    # rather than scored — otherwise a switched-off feature reads as a
    # model failure (which is how memory_recall misled us for three
    # models in a row).
    available_tools = app.state.tool_registry.list_names()
    registered = set(available_tools)
    # Non-tool capabilities, so a scenario for a feature with no tool
    # (skills) can declare a prerequisite too.
    available_features: list[str] = []
    if getattr(cfg.memory, "skills_enabled", False):
        available_features.append("skills")
    if getattr(cfg.memory, "embedding_alias", None):
        available_features.append("retrieval")
    if orchestrated:
        # Fail loud rather than silently running flat (Principle 11). The
        # chat handler's gate needs all three, and a missing collaborator
        # would otherwise degrade to the flat loop while the report said
        # "planned" — the exact confusion --mode exists to remove.
        missing_deps = [
            name
            for name, obj in (
                ("prompt_resolver", getattr(app.state, "prompt_resolver", None)),
                ("plan_store", getattr(app.state, "plan_store", None)),
            )
            if obj is None
        ]
        if missing_deps:
            _console.print(
                f"[red]--mode planned needs {', '.join(missing_deps)} on app.state[/red] — "
                "the chat handler would silently fall back to the flat loop"
            )
            sys.exit(2)
        available_features.append("planning")
    features = set(available_features)
    unsupported_names = [
        scen.name
        for scen in scenarios
        if any(t not in registered for t in scen.requires_tools)
        or any(f not in features for f in scen.requires_features)
    ]
    if unsupported_names:
        _console.print(
            f"[yellow]unsupported on this deployment (not run, not scored): "
            f"{', '.join(unsupported_names)}[/yellow]"
        )

    async def _run() -> Any:
        results = []
        for s in range(samples):
            for scen in scenarios:
                # Session ids must match ^[a-z0-9][a-z0-9-]*$ — scenario
                # names can carry underscores (news_summary), so map any
                # non-conforming char to a hyphen.
                safe = re.sub(r"[^a-z0-9-]", "-", scen.name.lower())
                session_id = f"e2e-{safe}-{s}"
                dispatch = build_http_dispatch(app, alias=dut, token=token, session_id=session_id)
                results.append(
                    await run_scenario(
                        scen,
                        dispatch=dispatch,
                        # Bind the session per scenario: the plan store is
                        # keyed by session, so the default "main" would
                        # make every plan look un-elected.
                        snapshot=partial(snapshot_app, app, session_id=session_id),
                        judge=judge,
                        judge_timeline=(judge_detail in ("verbose", "max")),
                        available_tools=available_tools,
                        available_features=available_features,
                        setup_context=SetupContext(app=app, session_id=session_id),
                    )
                )
        return aggregate(results)

    report = asyncio.run(_run())
    # Speed next to quality: every model call of the run, from the turn
    # log, so two engines serving one model can be compared on the same
    # report (the 2026-12-22 llama-server vs Strata comparison needed a
    # scratch script for this).
    timing = summarise_model_calls(model_calls_in_run(getattr(app.state, "turns", None)))
    rendered = report.render() + "\n" + timing.render()
    _console.print(rendered)

    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out_path = out or (report_home / "eval" / f"e2e-{ts}.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Judged e2e report — dut=`{dut}` mode=`{mode}` samples={samples} judge={use_judge}",
        "",
        "## Summary",
        "",
        "```",
        rendered,
        "```",
        "",
        "## Per-scenario detail",
        "",
    ]
    # Diagnostics the summary render drops — the point of a live run is
    # debugging, so surface loop_status / error / reply / tools per run.
    for r in report.results:
        run = r.trajectory.run
        reply = run.reply.strip().replace("\n", " ")
        if len(reply) > 300:
            reply = reply[:300] + "…"
        lines += [
            f"### {r.scenario}",
            "",
            f"- objective: {objective_label(r)} — {r.outcome.reason}",
        ]
        if r.verdict.judged:
            score = f"{r.verdict.score:.2f}" if r.verdict.score is not None else "n/a"
            lines.append(
                f"- judge: **{'PASS' if r.verdict.passed else 'FAIL'}** "
                f"(score {score}) — {r.verdict.reasoning}"
            )
        lines += [
            f"- loop_status: `{run.loop_status}`" + (f" — {run.error}" if run.error else ""),
            f"- tools: {', '.join(run.tool_sequence) or '(none)'}",
        ]
        # Args + results per call. The judge has had these since Tier 1
        # while the human-readable report showed only "name:err" — so
        # diagnosing a failing tool call meant re-running the whole set
        # just to see what was sent. That cost a full evening once
        # (hermes3's todowrite erroring on 6 of 9 plan elections).
        for c in run.tool_calls:
            call_status = "ok" if c.get("ok", True) else "ERROR"
            call_args = json.dumps(c.get("args", {}), ensure_ascii=False, default=str)
            if len(call_args) > 400:
                call_args = call_args[:400] + "…"
            call_result = str(c.get("result", "")).replace("\n", " ")
            if len(call_result) > 300:
                call_result = call_result[:300] + "…"
            lines.append(
                f"    - `{c.get('name', '?')}` {call_status} — args={call_args} "
                f"-> {call_result or '(no result)'}"
            )
        lines += [
            f"- reply: {reply or '(empty)'}",
            "",
        ]
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _console.print(f"[cyan]report[/cyan] → {out_path}")

    # Structured sidecar next to the markdown: `fitt eval matrix` folds
    # these into the tracked feature/model standing. The markdown is for
    # reading; regex-parsing it back would drift.
    sidecar = out_path.with_suffix(".json")
    sidecar.write_text(
        json.dumps(
            report_to_dict(
                report,
                dut=dut,
                model=getattr(cfg.resolve_alias(dut)[0], "model", None),
                samples=samples,
                judge_command=judge_command if use_judge else None,
                judge_blind=judge_blind if use_judge else False,
                mode=mode,
                model_calls=timing,
            ),
            indent=2,
        ),
        encoding="utf-8",
    )
    _console.print(f"[cyan]sidecar[/cyan] → {sidecar}")

    # The evidence bundle, kept so a verdict can be revisited without
    # re-driving the DUT (`fitt eval rejudge`). Written even for a
    # judge-free run: capture is free, a live re-run is not.
    inputs_path = out_path.with_name(out_path.stem + "-judge-inputs.json")
    payload = judge_inputs_to_dict(
        report,
        dut=dut,
        model=getattr(cfg.resolve_alias(dut)[0], "model", None),
        mode=mode,
        judge_detail=judge_detail,
    )
    inputs_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    _console.print(
        f"[cyan]judge inputs[/cyan] → {inputs_path} "
        f"({len(payload['inputs'])} gradeable scenario(s); "
        f"re-judge with `fitt eval rejudge`)"
    )

    if min_objective_rate is not None and report.objective_rate < min_objective_rate:
        _console.print(
            f"[red]objective pass-rate below threshold[/red] "
            f"{report.objective_rate * 100:.0f}% < {min_objective_rate * 100:.0f}%"
        )
        sys.exit(1)

    # A split between the code check and the judge is the one signal that
    # reliably catches a code check testing less than its scenario claims —
    # it caught all three found on 2026-08-26/27. Until now it printed and
    # the run still exited 0, so nothing unattended could act on it.
    if fail_on_disagreement and report.disagreements:
        names = ", ".join(r.scenario for r in report.disagreements)
        _console.print(
            f"[red]code check and judge disagree on {len(report.disagreements)} "
            f"scenario(s)[/red]: {names} — suspect the scenario as readily as "
            f"the model"
        )
        sys.exit(1)


@eval_group.command("rejudge")
@click.option(
    "--inputs",
    "inputs_path",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="A *-judge-inputs.json written by `fitt eval e2e`.",
)
@click.option(
    "--judge-command",
    required=True,
    help=(
        "Headless judge command (argv, shell-split), same contract as "
        "`fitt eval e2e --judge-command`. PIN THE MODEL: on 'auto' the "
        "grader drifts between runs, which is fatal here because the "
        "whole point is comparing two gradings."
    ),
)
@click.option(
    "--judge-alias",
    default="cli-judge",
    help="Label for the judge; must differ from the recorded DUT.",
)
@click.option(
    "--mode",
    type=click.Choice(["anchored", "blind", "both"]),
    default="both",
    help=(
        "Which framing to grade under. 'both' is the experiment: grade "
        "each case twice on byte-identical evidence, once handed the "
        "harness's verdict and once not, and report where the two differ."
    ),
)
@click.option(
    "--scenario",
    "only",
    multiple=True,
    help="Re-judge only these scenarios (repeatable). Default: all.",
)
def eval_rejudge_cmd(
    inputs_path: Path,
    judge_command: str,
    judge_alias: str,
    mode: str,
    only: tuple[str, ...],
) -> None:
    """Re-grade a saved run's evidence without touching the DUT.

    The judged e2e harness used to hand each evidence bundle to the judge
    and drop it, so a verdict was a one-shot: revisiting it meant
    re-driving a non-deterministic model, which confounds a judge-side
    change with model variance. `fitt eval e2e` now persists the bundles,
    and this command grades them again — no model, no tunnel, no VRAM.

    With `--mode both` this answers the question un-anchoring was built
    for: does withholding the harness's own PASS/FAIL change the verdict?
    An anchored judge has agreed with a wrong objective verdict every time
    it was handed one, so any case where blind and anchored disagree is a
    place the anchor was doing the deciding.

    Note the tier ceiling: a bundle captured at `--judge-detail standard`
    holds no timeline, so no rejudge of it can see one. The recorded
    `judge_detail` says which tier you have.
    """
    import asyncio
    import shlex

    from .e2e_eval import JUDGE_INPUTS_SCHEMA, JudgeInput, ensure_distinct_judge
    from .e2e_judge import CliJudge

    payload = json.loads(inputs_path.read_text(encoding="utf-8"))
    schema = payload.get("schema")
    if schema != JUDGE_INPUTS_SCHEMA:
        _console.print(
            f"[red]judge-inputs schema {schema!r} != expected "
            f"{JUDGE_INPUTS_SCHEMA}[/red] — written by a different build; "
            "re-run `fitt eval e2e` rather than risk grading against a "
            "changed contract"
        )
        sys.exit(2)

    recorded_dut = str(payload.get("dut", "(unknown)"))
    try:
        ensure_distinct_judge(recorded_dut, judge_alias)
    except ValueError as e:
        _console.print(f"[red]{e}[/red]")
        sys.exit(2)

    inputs = [JudgeInput.from_dict(d) for d in payload.get("inputs", [])]
    if only:
        wanted = set(only)
        inputs = [ji for ji in inputs if ji.intent in wanted]
    if not inputs:
        _console.print("[yellow]no judge inputs to re-judge[/yellow]")
        return

    detail = payload.get("judge_detail")
    has_timeline = any(ji.timeline for ji in inputs)
    _console.print(
        f"re-judging [cyan]{len(inputs)}[/cyan] case(s) from "
        f"{inputs_path.name} — DUT {recorded_dut}, captured at detail "
        f"{detail!r}, timeline {'present' if has_timeline else 'absent'}"
    )

    modes = ["anchored", "blind"] if mode == "both" else [mode]
    judges = {m: CliJudge(shlex.split(judge_command), blind=(m == "blind")) for m in modes}

    async def _run() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for ji in inputs:
            row: dict[str, Any] = {"scenario": ji.intent, "objective": ji.outcome_passed}
            for m in modes:
                row[m] = await judges[m](ji)
            rows.append(row)
        return rows

    rows = asyncio.run(_run())

    def _cell(v: Any) -> str:
        if not v.judged:
            return "[dim]unjudged[/dim]"
        return "[green]pass[/green]" if v.passed else "[red]fail[/red]"

    table = Table(title=f"Re-judged — {recorded_dut}")
    table.add_column("Scenario", style="cyan")
    table.add_column("Objective", justify="center")
    for m in modes:
        table.add_column(m.capitalize(), justify="center")
    if mode == "both":
        table.add_column("Flipped", justify="center")

    flips: list[str] = []
    for row in rows:
        cells = [row["scenario"], "pass" if row["objective"] else "fail"]
        cells += [_cell(row[m]) for m in modes]
        if mode == "both":
            a, b = row["anchored"], row["blind"]
            flipped = a.judged and b.judged and a.passed != b.passed
            if flipped:
                flips.append(row["scenario"])
            cells.append("[yellow]yes[/yellow]" if flipped else "-")
        table.add_row(*cells)
    _console.print(table)

    if mode == "both":
        if flips:
            _console.print(
                f"[yellow]{len(flips)} verdict(s) changed when the anchor was "
                f"removed:[/yellow] {', '.join(flips)} — the anchor was "
                "deciding these, so treat the anchored verdict as suspect"
            )
            for row in rows:
                if row["scenario"] in flips:
                    _console.print(
                        f"  [cyan]{row['scenario']}[/cyan] blind reasoning: "
                        f"{row['blind'].reasoning[:300]}"
                    )
        else:
            _console.print(
                "no verdict changed when the anchor was removed. On this "
                "sample the anchor wasn't doing the deciding — note it is a "
                "sample, so this is weak evidence of absence, not proof"
            )


@eval_group.command("contracts")
@click.option("--project", default=None, help="Registered project to run file/git checks against.")
@click.option(
    "--allow-project-writes",
    is_flag=True,
    default=False,
    help=(
        "Run the checks that MUTATE the named project: write_file and "
        "edit_file create files in it, and git_commit makes a real commit. "
        "Off by default — this command runs against an operator-registered "
        "project, not a throwaway fixture, so pointing it at a working "
        "repository would write history in the thing you're diagnosing. "
        "Only pass this against a scratch checkout."
    ),
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def eval_contracts(
    project: str | None, allow_project_writes: bool, config_file: Path | None
) -> None:
    """Check every registered tool's contract — no model, no tunnel.

    The judged scenarios measure whether a *model* picks the right tool.
    This measures whether the tools themselves work: valid arguments
    succeed with the declared side effect, and invalid arguments come
    back as a structured error rather than an exception (a raising tool
    escapes the agent loop's error handling and kills the turn).

    Deterministic and offline, so it can gate CI while the judged
    scenarios stay a dev/debug driver. Exits 1 on a real failure;
    known-broken entries are reported but don't fail the run.

    The project-mutating checks are OFF unless you pass
    --allow-project-writes; see that flag's help for why.
    """
    import asyncio

    from .tool_contract_suite import EXEMPT, default_checks
    from .tool_contracts import run_contract_checks
    from .tools import ToolContext

    cfg = load_config(config_file or default_config_path(), default_secrets_path())
    from .app import create_app

    app = create_app(cfg)

    target = project or ""
    if not target:
        registered = [p.name for p in app.state.project_registry.all()]
        if not registered:
            _console.print(
                "[yellow]no projects registered — file and git checks will be "
                "skipped. Register one with `fitt project add`.[/yellow]"
            )
        else:
            target = registered[0]
            _console.print(f"[dim]using project {target!r} for file/git checks[/dim]")

    ctx = ToolContext(
        client="cli",
        session_key="main",
        projects=app.state.project_registry,
        backend=app.state.execution_backend,
        policy=app.state.tool_registry.policy,
        audit=getattr(app.state, "audit", None),
        cron=getattr(app.state, "cron", None),
        events=getattr(app.state, "events", None),
        local_shell=getattr(app.state, "local_shell", None),
        lessons=getattr(app.state, "lessons", None),
        turns=getattr(app.state, "turns", None),
        plan_store=getattr(app.state, "plan_store", None),
        retrieval=getattr(app.state, "retrieval_provider", None),
        todos=getattr(app.state, "todos", None),
    )

    from .tool_contract_suite import stub_http_server

    with stub_http_server() as base_url:
        report = asyncio.run(
            run_contract_checks(
                app.state.tool_registry,
                ctx,
                default_checks(
                    target,
                    http_base_url=base_url,
                    allow_project_writes=allow_project_writes,
                ),
                exempt=EXEMPT,
            )
        )
    _console.print(report.render())

    if report.unexpectedly_fixed:
        fixed = ", ".join(r.tool for r in report.unexpectedly_fixed)
        _console.print(
            f"[green]these were marked known-broken but passed: {fixed} — drop the marker[/green]"
        )
    if report.failed:
        sys.exit(1)


@eval_group.command("matrix")
@click.option(
    "--eval-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Where the e2e sidecars live (default: $FITT_HOME/eval).",
)
@click.option(
    "--out",
    type=click.Path(path_type=Path),
    default=None,
    help="Also write the table to this path, for tracking it in the repo.",
)
def eval_matrix(eval_dir: Path | None, out: Path | None) -> None:
    """Show which models can drive which features.

    Folds the latest `fitt eval e2e` run per DUT into a grid: scenarios
    down the side, models across the top. This is the standing view —
    what works today, per model — regenerated from stored runs rather
    than retyped.

    Cells distinguish four non-pass states on purpose: FAIL (the model
    got it wrong), n/a (the feature isn't available on this deployment),
    ? (the run didn't exercise what it tests), and - (never measured for
    this model). Collapsing those into "fail" is how a switched-off
    feature and a leaked lesson previously got recorded as model
    defects.
    """
    from .config import fitt_home
    from .e2e_matrix import build_standing, load_sidecars, render_standing

    directory = eval_dir or (fitt_home() / "eval")
    standing = build_standing(load_sidecars(directory))
    rendered = render_standing(standing)
    # markup=False: the table is data, and a column label like
    # "fitt-ec2-gemma4 [planned]" is otherwise eaten as a Rich style tag —
    # the console showed a trailing space where the loop mode should be
    # while the written file was correct.
    _console.print(rendered, markup=False)

    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        # No absolute path in the body: this file is meant to be
        # committed, and $FITT_HOME differs per machine (Principle 10,
        # shareable by construction).
        header = [
            "# FITT feature/model standing",
            "",
            "Generated by `fitt eval matrix` from the e2e sidecars in",
            "`$FITT_HOME/eval`. Re-run the eval and regenerate rather than",
            "hand-editing this file.",
            "",
            "",
        ]
        out.write_text("\n".join(header) + rendered, encoding="utf-8")
        _console.print(f"[cyan]written[/cyan] -> {out}")


@eval_group.command("coverage")
def eval_coverage() -> None:
    """Which registered tools have a check, and of which kind.

    Offline and deterministic — no model, no tunnel. Derived from the
    live registry, so registering a tool makes it show up here as
    UNCOVERED with no edit anywhere else. That's the point: coverage
    counted by hand in a document goes stale silently.

    Two axes, not one score. `contract` means a deterministic offline
    check calls the tool (`fitt eval contracts`); `judged` means a
    scenario declares it means to drive the tool. They answer different
    questions, and the judged column is INTENT — see `fitt eval matrix`
    for what a model actually did.

    Exits 1 when a tool has neither, so this can gate a change that adds
    a tool without any check.
    """
    import sys

    from .config import load_config
    from .e2e_scenarios import seed_scenarios
    from .tool_contract_suite import EXEMPT, default_checks
    from .tool_coverage import build_coverage
    from .tools import build_core_tool_registry
    from .tools.send_message import build_send_message_tool

    config = load_config()
    registered = set(build_core_tool_registry(config).list_names())
    # create_app registers these two on top of the core set: they need
    # runtime handles (the rate limiter + push probe, the per-client
    # approval defaults), so a headless build can't produce them. Named
    # here rather than dropped, or they'd read as orphaned checks.
    registered |= {build_send_message_tool().name, "project_shell"}

    # Fixture arguments are irrelevant here — only which tools the checks
    # NAME matters, not whether they can run.
    checks = default_checks("coverage-probe", http_base_url="http://localhost")

    scenarios = seed_scenarios()
    report = build_coverage(
        registered,
        contract_checked={c.tool for c in checks},
        judged_intent={t for s in scenarios for t in s.exercises_tools},
        exempt=EXEMPT,
        # A scenario declaring requires_tools has already said "this may
        # not exist here", so that's the conditional list — no second
        # hand-maintained copy to drift.
        conditional={t for s in scenarios for t in s.requires_tools},
    )
    _console.print(report.render())

    if report.uncovered:
        names = ", ".join(e.tool for e in report.uncovered)
        _console.print(f"[red]uncovered:[/red] {names}")
        sys.exit(1)


# --------------------------------------------------------------- scenario


@main.group("scenario")
def scenario_group() -> None:
    """Run a multi-step scenario through the flat or planned loop.

    Phase 12 tasks 4 + 22: drive a whole multi-step turn (the
    ``daily_news_summary`` case — fetch live news, then summarize and
    deliver) against a real model and read the *structural* outcome.
    ``--mode flat`` runs the current flat loop (the task-4 baseline);
    ``--mode planned`` runs the plan -> execute orchestrator. Multi-
    sampled for a capability pass-rate (the task-2 conventions), since
    one run reads a non-deterministic loop as fact.

    Unlike ``fitt eval`` (single-shot tool-shape checks), this runs the
    real tool path: the gateway's actual registry, approval policy
    (auto-approved here so it doesn't block on a Telegram tap), and
    injected capability prompt."""


_SCENARIOS = {"daily_news_summary": daily_news_summary, "topic_brief": topic_brief}


@scenario_group.command("run")
@click.argument("alias")
@click.option(
    "--mode",
    type=click.Choice(["flat", "planned"]),
    default="flat",
    help="flat = current loop (task-4 baseline); planned = plan->execute.",
)
@click.option("--samples", type=int, default=5, help="How many runs to multi-sample (default: 5).")
@click.option(
    "--scenario",
    "scenario_name",
    type=click.Choice(sorted(_SCENARIOS)),
    default="daily_news_summary",
)
@click.option(
    "--planner-alias",
    default="",
    help="planned mode only: run the plan pass on this alias (defaults to the executor alias).",
)
@click.option(
    "--preview-chars",
    type=int,
    default=200,
    help="How many chars of each reply to print (default: 200; raise to read full replies and judge synthesis vs relay).",
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def scenario_run_cmd(
    alias: str,
    mode: str,
    samples: int,
    scenario_name: str,
    planner_alias: str,
    preview_chars: int,
    config_file: Path | None,
) -> None:
    """Run a scenario against ALIAS and print the per-sample outcomes
    plus the aggregate pass-rate."""
    import asyncio
    import os

    from .app import create_app
    from .capabilities import build_capability_block
    from .cron_runner import _AutoApproveWrapper
    from .router import AliasRouter
    from .scenario_eval import run_scenario_multi
    from .tools import ToolContext

    cfg = load_config(config_file or default_config_path(), default_secrets_path())
    if alias not in cfg.aliases:
        _console.print(
            f"[red]unknown alias[/red] {alias!r}. Configured aliases: {sorted(cfg.aliases)}"
        )
        sys.exit(2)
    if planner_alias and planner_alias not in cfg.aliases:
        _console.print(
            f"[red]unknown planner alias[/red] {planner_alias!r}. "
            f"Configured aliases: {sorted(cfg.aliases)}"
        )
        sys.exit(2)

    # The news scenario never calls project_shell; skip the ~2s boot
    # shell probe so the command starts promptly.
    os.environ.setdefault("FITT_SKIP_SHELL_PROBE", "1")
    app = create_app(cfg)
    state = app.state
    registry = state.tool_registry
    router = AliasRouter(cfg)
    # Auto-approve so an ASK-bucket tool (send_message) doesn't block on
    # a Telegram tap that won't come in this headless run. The deny list
    # is still enforced.
    approval = _AutoApproveWrapper(state.approval)
    system_prompt = build_capability_block(registry) if registry.list_names() else ""
    scenario = _SCENARIOS[scenario_name]()

    def make_ctx(session_key: str) -> ToolContext:
        return ToolContext(
            client="cli",
            session_key=session_key,
            projects=state.project_registry,
            backend=state.execution_backend,
            policy=registry.policy,
            audit=state.audit,
            cron=state.cron,
            events=state.events,
            local_shell=state.local_shell,
            lessons=state.lessons,
            turns=None,
            turn_id=None,
            web_search_backend=cfg.web.search_backend,
            plan_store=state.plan_store,
        )

    result = asyncio.run(
        run_scenario_multi(
            scenario,
            alias,
            mode,  # type: ignore[arg-type]
            samples=samples,
            alias_router=router,
            tool_registry=registry,
            approval=approval,
            make_tool_ctx=make_ctx,
            system_prompt=system_prompt,
            prompt_resolver=state.prompt_resolver,
            planner_alias=planner_alias,
            preview_chars=preview_chars,
        )
    )

    rate = result.pass_rate
    rate_str = f"{rate * 100:.0f}%" if rate is not None else "n/a (all transient)"
    _console.print(
        f"\n[bold]{result.scenario_name}[/bold] via [cyan]{mode}[/cyan] "
        f"on [cyan]{alias}[/cyan]"
        + (f" (planner=[cyan]{planner_alias}[/cyan])" if planner_alias else "")
    )
    _console.print(
        f"pass rate: [bold]{result.passes}/{result.valid}[/bold] = {rate_str}  "
        f"(transient excluded: {result.transient})"
    )
    election = result.plan_election_rate
    if election is not None:
        _console.print(f"plan election: {election * 100:.0f}%")
    _console.print(f"outcomes: {result.outcome_counts}")
    for i, s in enumerate(result.samples, 1):
        seq = " -> ".join(s.tool_sequence) or "(no tool calls)"
        colour = "green" if s.outcome == "completed" else "yellow"
        plan_tag = ""
        if s.plan_produced is True:
            plan_tag = " [green]planned[/green]"
        elif s.plan_produced is False:
            plan_tag = " [red]no-plan[/red]"
        _console.print(
            f"  [{i}] [{colour}]{s.outcome}[/{colour}]  status={s.loop_status} "
            f"iters={s.iterations} tokens={s.in_tokens}/{s.out_tokens}{plan_tag}"
        )
        _console.print(f"      tools: {seq}")
        if s.assistant_preview:
            _console.print(f"      reply: {s.assistant_preview!r}")


# --------------------------------------------------------------- profile


@main.group("profile")
def profile_group() -> None:
    """Build a per-alias capability profile (Phase 12 task 24).

    Runs the existing eval suites + reads declared model metadata into a
    per-dimension profile (declared facts + measured grades carrying
    capability AND cost), writes it to
    ``$FITT_HOME/eval/<alias>-profile.md``, and diffs against the stored
    baseline — the regression-catcher for a model swap.

    Declared facts (context window, thinking/vision/tools, size) come free
    from Ollama ``/api/tags``; measured grades come from the realistic
    (tool-calling) and coding suites. VRAM / token cost are backlogged
    (the data model has the fields; the probes aren't wired)."""


@profile_group.command("alias")
@click.argument("alias")
@click.option("--samples", type=int, default=5, help="Multi-sample count per case (default: 5).")
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=30.0,
    help="Per-case dispatch timeout in seconds (default: 30).",
)
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def profile_alias_cmd(
    alias: str,
    samples: int,
    timeout_s: float,
    config_file: Path | None,
) -> None:
    """Profile ALIAS: declared facts + measured tool-calling/coding grades,
    written + diffed against the stored baseline."""
    import asyncio
    import os

    from .app import create_app
    from .capability_profile import (
        load_baseline,
        render_diff_markdown,
        render_profile_markdown,
        write_profile,
    )
    from .config import fitt_home
    from .profile_runner import run_profile

    cfg = load_config(config_file or default_config_path(), default_secrets_path())
    if alias not in cfg.aliases:
        _console.print(
            f"[red]unknown alias[/red] {alias!r}. Configured aliases: {sorted(cfg.aliases)}"
        )
        sys.exit(2)

    os.environ.setdefault("FITT_SKIP_SHELL_PROBE", "1")
    app = create_app(cfg)

    _console.print(
        f"[cyan]profiling[/cyan] {alias}, {samples} samples/case — this runs the "
        f"suites + planner pass live, give it a minute..."
    )

    # Load the baseline BEFORE the run writes (write overwrites it).
    baseline = load_baseline(alias, fitt_home())
    profile = asyncio.run(
        run_profile(alias=alias, cfg=cfg, state=app.state, samples=samples, timeout_s=timeout_s)
    )
    md_path, _json_path = write_profile(profile, fitt_home())

    _console.print("")
    _console.print(render_profile_markdown(profile))
    if baseline is not None:
        _console.print("")
        _console.print(render_diff_markdown(profile.diff(baseline)))
    else:
        _console.print("\n[dim](no baseline yet — this run becomes the baseline)[/dim]")
    _console.print(f"\n[cyan]profile written[/cyan] {md_path}")


# --------------------------------------------------------------- fitt watch


@main.command("watch")
@click.argument("session_id", default="main")
@click.option("--config-file", type=click.Path(path_type=Path), default=None)
def watch_cmd(session_id: str, config_file: Path | None) -> None:
    """Tail a session's per-turn event stream.

    Prints one line per turn event with color-coded severity.
    Ctrl-C exits. The last hour of history is printed on
    startup before the tailing loop begins so the operator
    sees the context of the current turn immediately."""
    from .cli_watch import run_watch

    cfg = load_config(
        config_file or default_config_path(),
        default_secrets_path(),
        load_secrets_too=False,
    )
    sys.exit(run_watch(session_id, cfg.memory.sessions_dir))


# --------------------------------------------------------------- fitt tasks


@main.command("tasks")
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    help="Also list at-home/manual, deferred, and done tasks (not just ready open work).",
)
@click.option(
    "--specs-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to .kiro/specs (default: found by walking up from the cwd).",
)
def tasks_cmd(show_all: bool, specs_dir: Path | None) -> None:
    """Cross-phase rollup of the spec task lists - what's open everywhere.

    Reads .kiro/specs/<phase>/tasks.md (the single source of truth) and
    prints the genuinely-open `[ ]` tasks grouped by phase. At-home /
    manual runtime steps and deferred/reshaped items are counted but not
    listed (they aren't pickable dev work); pass --all to see them too.

    Run it from anywhere in the repo. This is a derived view - it never
    edits the specs, so it can't drift out of sync with them."""
    from .task_rollup import collect_statuses, collect_tasks, find_specs_dir, roll_up

    base = Path(specs_dir) if specs_dir else find_specs_dir(Path.cwd())
    if base is None or not base.is_dir():
        _console.print(
            "[red]could not find .kiro/specs[/red] - run from inside the repo, or pass --specs-dir."
        )
        sys.exit(2)

    tasks = collect_tasks(base)
    statuses = collect_statuses(base)
    rollups = roll_up(tasks, statuses)
    by_phase: dict[str, list[Any]] = {}
    for t in tasks:
        by_phase.setdefault(t.phase, []).append(t)

    actionable = sum(r.actionable_open for r in rollups)
    phases_actionable = sum(1 for r in rollups if r.actionable_open)
    collapsed = sum(1 for r in rollups if r.collapsed)

    _console.print(
        f"\n[bold]{actionable} open[/bold] in {phases_actionable} active/blocked "
        f"phase(s)  [dim]({collapsed} shipped/shelved phase(s) collapsed)[/dim]\n"
    )

    for r in rollups:
        if r.collapsed:
            if show_all:
                _console.print(
                    f"[dim]{r.phase} [{r.status}] - {r.done} done, "
                    f"{len(r.open_tasks)} unticked box(es) (historical)[/dim]"
                )
            continue
        # active / blocked: enumerate the open work.
        flag = " [yellow](blocked)[/yellow]" if r.status == "blocked" else ""
        extras: list[str] = []
        if r.done:
            extras.append(f"{r.done} done")
        if r.at_home:
            extras.append(f"{r.at_home} at-home")
        if r.deferred:
            extras.append(f"{r.deferred} deferred")
        extra_str = f"  [dim]({', '.join(extras)})[/dim]" if extras else ""
        _console.print(f"[cyan]{r.phase}[/cyan]{flag} - {len(r.open_tasks)} open{extra_str}")
        for t in r.open_tasks:
            title = t.title if len(t.title) <= 88 else t.title[:85] + "..."
            _console.print(f"    [ ] {t.id}. {title}")
        if show_all:
            for t in by_phase.get(r.phase, []):
                if t.kind == "open":
                    continue
                title = t.title if len(t.title) <= 80 else t.title[:77] + "..."
                box = "[x]" if t.kind == "done" else "[ ]"
                tag = "" if t.kind == "done" else f" [dim]({t.kind.replace('_', '-')})[/dim]"
                _console.print(f"    [dim]{box} {t.id}. {title}[/dim]{tag}")
        _console.print("")

    if actionable == 0 and not show_all:
        _console.print(
            "[dim]No actionable open tasks in active/blocked phases. Run with "
            "--all to see shipped/shelved phases, or see BACKLOG.md for "
            "cross-cutting work.[/dim]\n"
        )


# --------------------------------------------------------------- fitt context


@main.group("context")
def context_group() -> None:
    """Inspect and refresh per-binding context windows.

    Phase 7 Slice 7.1: the gateway discovers each model's
    effective context window at boot. These commands surface
    the cache and re-run discovery without a process restart
    (e.g. after raising Ollama's ``OLLAMA_CONTEXT_LENGTH`` on
    a satellite)."""


@context_group.command("list")
def context_list() -> None:
    """Print the discovered context window for every binding."""
    import httpx

    try:
        r = httpx.get(
            f"{_mcp_gateway_url()}/v1/aliases",
            headers={
                "Authorization": f"Bearer {_mcp_bearer_token()}",
                "X-FITT-Client": "cli",
            },
            timeout=10.0,
        )
        r.raise_for_status()
    except httpx.HTTPError as e:
        _console.print(f"[red]Could not reach gateway: {e}[/red]")
        sys.exit(1)

    body = r.json()
    table = Table(title="Per-binding context windows")
    table.add_column("Alias", style="cyan")
    table.add_column("Model")
    table.add_column("Backend")
    table.add_column("Context", justify="right")
    table.add_column("Source")

    for entry in body.get("aliases", []):
        primary = entry.get("primary", {})
        cw = entry.get("context_window")
        if cw is None:
            tokens = "[dim](unknown)[/dim]"
            source = "[dim]—[/dim]"
        elif cw.get("tokens") is None:
            tokens = "[red](failed)[/red]"
            source = cw.get("source", "?")
        else:
            tokens = f"{cw['tokens']:,}"
            source = cw.get("source", "?")
            # Highlight ollama's 2048 default — that's the
            # granite-style "operator forgot to raise it" case.
            if source == "default":
                tokens = f"[yellow]{tokens}[/yellow]"
        table.add_row(
            entry.get("id", "?"),
            primary.get("model", "?"),
            primary.get("backend", "?"),
            tokens,
            source,
        )

    _console.print(table)


@context_group.command("refresh")
@click.option(
    "--alias",
    default=None,
    help=(
        "Refresh only the given alias's primary model. Without this flag, refreshes every binding."
    ),
)
def context_refresh(alias: str | None) -> None:
    """Re-run context-window discovery against the live gateway.

    Use this after changing a backend's config (Ollama
    ``OLLAMA_CONTEXT_LENGTH``, OpenRouter context_length
    metadata change) when you want the gateway to pick up the
    new value without restarting."""
    import httpx

    cfg = load_config(default_config_path(), default_secrets_path())
    body: dict[str, str] = {}
    if alias is not None:
        # CLI takes an alias for the operator-friendly UX;
        # internally the cache keys by model_id, so resolve.
        try:
            chain = cfg.resolve_alias(alias)
        except KeyError:
            _console.print(f"[red]Unknown alias: {alias}[/red]")
            sys.exit(1)
        body["model_id"] = chain[0].id

    try:
        r = httpx.post(
            f"{_mcp_gateway_url()}/v1/internal/context-refresh",
            json=body,
            headers={
                "Authorization": f"Bearer {_mcp_bearer_token()}",
                "X-FITT-Client": "cli",
            },
            timeout=30.0,  # discovery can take a moment
        )
        r.raise_for_status()
    except httpx.HTTPError as e:
        _console.print(f"[red]Could not reach gateway: {e}[/red]")
        sys.exit(1)

    payload = r.json()
    if "error" in payload:
        err = payload["error"]
        _console.print(f"[red]{err.get('type', 'error')}:[/red] {err.get('message', '?')}")
        sys.exit(1)

    refreshed = payload.get("refreshed", [])
    table = Table(title="Refreshed context windows")
    table.add_column("Model id", style="cyan")
    table.add_column("Tokens", justify="right")
    table.add_column("Source")
    table.add_column("Detail")
    for entry in refreshed:
        tokens = (
            f"{entry['tokens']:,}" if entry.get("tokens") is not None else "[red](unknown)[/red]"
        )
        table.add_row(
            entry.get("model_id", "?"),
            tokens,
            entry.get("source", "?"),
            entry.get("detail", ""),
        )
    _console.print(table)


# --------------------------------------------------------------- fitt turn


@main.group("turn")
def turn_group() -> None:
    """Inspect captured turns (Phase 7 Slice 7.2).

    Each tool-using turn writes a sidecar JSON capturing the
    dispatched message list, the upstream response, the tool-
    call chain, and prompt-fill metrics. ``fitt turn list``
    shows the recent ones for a session; ``fitt turn show``
    pulls up the full body for one turn id."""


@turn_group.command("list")
@click.argument("session", default="main")
@click.option(
    "--limit",
    "-n",
    type=int,
    default=20,
    help="Number of recent turns to show (default 20).",
)
def turn_list(session: str, limit: int) -> None:
    """Print recent captured turns for SESSION."""
    import httpx

    try:
        r = httpx.get(
            f"{_mcp_gateway_url()}/v1/sessions/{session}/captures",
            params={"limit": limit},
            headers={
                "Authorization": f"Bearer {_mcp_bearer_token()}",
                "X-FITT-Client": "cli",
            },
            timeout=10.0,
        )
        r.raise_for_status()
    except httpx.HTTPError as e:
        _console.print(f"[red]Could not reach gateway: {e}[/red]")
        sys.exit(1)

    captures = r.json().get("captures", [])
    if not captures:
        _console.print(
            f"[dim]No captured turns for session {session!r}. "
            f"Either traceability is disabled, the session is new, "
            f"or all turns came from a coding-agent client (which "
            f"doesn't capture by default).[/dim]"
        )
        return

    table = Table(title=f"Recent captures in session {session}")
    table.add_column("Turn id", style="cyan")
    table.add_column("When", style="dim")
    table.add_column("Model")
    table.add_column("Prompt", justify="right")
    table.add_column("Window %", justify="right")
    table.add_column("Tools", justify="right")
    table.add_column("Status")
    for entry in captures:
        from datetime import datetime as _dt

        ts = entry.get("started_at")
        when = _dt.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "?"
        pct = entry.get("prompt_pct_of_window")
        pct_str = f"{pct:.0f}%" if isinstance(pct, (int, float)) else "—"
        if isinstance(pct, (int, float)) and pct > 80:
            pct_str = f"[yellow]{pct_str}[/yellow]"
        warn = "⚠" if entry.get("narration_warning") else ""
        status = entry.get("status", "?")
        status_styled = f"[red]{status}[/red]" if status != "ok" else f"[green]{status}[/green]"
        table.add_row(
            entry.get("turn_id", "?")[:12],
            when,
            entry.get("model_used", "?"),
            f"{entry.get('prompt_tokens', 0):,}",
            pct_str,
            f"{entry.get('tool_calls_count', 0)}{warn}",
            status_styled,
        )
    _console.print(table)


@turn_group.command("show")
@click.argument("turn_id")
@click.option(
    "--session",
    default="main",
    help="Session containing the turn (default: main).",
)
def turn_show(turn_id: str, session: str) -> None:
    """Print the full capture for TURN_ID, including the
    dispatched messages, response, and tool calls.

    Use ``fitt turn list`` to find a turn id; the X-FITT-Turn-Id
    header on chat responses also carries it."""
    import json as _json

    import httpx

    try:
        r = httpx.get(
            f"{_mcp_gateway_url()}/v1/sessions/{session}/captures/{turn_id}",
            headers={
                "Authorization": f"Bearer {_mcp_bearer_token()}",
                "X-FITT-Client": "cli",
            },
            timeout=10.0,
        )
        if r.status_code == 404:
            _console.print(
                f"[red]Capture not found:[/red] turn {turn_id!r} in session {session!r}.\n"
                f"[dim]The turn may not exist, may be too old to be retained, "
                f"or capture may have been disabled for the originating client.[/dim]"
            )
            sys.exit(1)
        r.raise_for_status()
    except httpx.HTTPError as e:
        _console.print(f"[red]Could not reach gateway: {e}[/red]")
        sys.exit(1)

    cap = r.json()
    _console.print(f"[bold cyan]Turn {cap.get('turn_id')}[/bold cyan]")
    _console.print(
        f"  alias={cap.get('alias')} → model={cap.get('model_used')} ({cap.get('backend')})"
    )
    cw = cap.get("context_window") or 0
    pct = cap.get("prompt_pct_of_window") or 0
    _console.print(f"  prompt={cap.get('prompt_tokens'):,} / window={cw:,} ({pct:.1f}%)")
    _console.print(
        f"  finish_reason={cap.get('finish_reason')} "
        f"iterations={cap.get('iterations')} "
        f"status={cap.get('status')}"
    )
    if cap.get("narration_warning"):
        _console.print(
            "  [yellow]⚠ narration warning: shape suggests model narrated "
            "a tool call instead of emitting one[/yellow]"
        )
    _console.print()

    tool_calls = cap.get("tool_calls", [])
    if tool_calls:
        _console.print(f"[bold]Tool calls ({len(tool_calls)}):[/bold]")
        for tc in tool_calls:
            ok = tc.get("ok")
            icon = "✅" if ok else "❌"
            args_str = _json.dumps(tc.get("args", {}))[:120]
            summary = (tc.get("result_summary", "") or "")[:80]
            _console.print(f"  {icon} {tc.get('tool_name')}({args_str}) → {summary}")
        _console.print()

    _console.print("[bold]Dispatched messages:[/bold]")
    for msg in cap.get("dispatched_messages", []):
        role = msg.get("role", "?")
        content = msg.get("content")
        if isinstance(content, str):
            preview = content[:200] + ("..." if len(content) > 200 else "")
        else:
            preview = "(non-text content)"
        # Escape role brackets so Rich doesn't interpret them as
        # markup tags.
        _console.print(f"  \\[{role}] {preview}")
    _console.print()

    response = cap.get("response", {})
    choices = response.get("choices", [])
    if choices:
        msg = choices[0].get("message", {})
        content = msg.get("content") or ""
        _console.print("[bold]Final response:[/bold]")
        _console.print(f"  {content[:500]}")


if __name__ == "__main__":
    main()
