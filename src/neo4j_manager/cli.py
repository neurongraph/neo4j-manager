"""neo4j-manager: manage local Colima/Docker Neo4j instances and sync their data via git."""

from __future__ import annotations

import json
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from neo4j_manager import config as cfg_mod
from neo4j_manager import docker_ops
from neo4j_manager import instance as inst
from neo4j_manager import sync as sync_mod
from neo4j_manager.docker_ops import DockerOpsError
from neo4j_manager.sync import SyncError

app = typer.Typer(help="Manage local Colima/Docker Neo4j instances and sync their data via git.")
sync_app = typer.Typer(help="Push/pull a database's data to/from its linked GitHub repo.")
app.add_typer(sync_app, name="sync")

console = Console()


def _fail(exc: Exception) -> None:
    console.print(f"[red]Error:[/red] {exc}")
    raise typer.Exit(1)


def _json_fail(msg: str) -> None:
    typer.echo(json.dumps({"error": msg}), err=True)
    raise typer.Exit(1)


def _instance_payload(instance: cfg_mod.Instance, state: str) -> dict:
    return {
        "name": instance.name,
        "container_name": instance.container_name,
        "state": state,
        "bolt_url": f"bolt://127.0.0.1:{instance.bolt_port}",
        "http_url": f"http://127.0.0.1:{instance.http_port}",
        "bolt_port": instance.bolt_port,
        "http_port": instance.http_port,
        "user": instance.auth_user,
        "password": instance.auth_password,
        "image": instance.image,
        "data_dir": instance.data_dir,
        "heap_size": instance.heap_size,
        "pagecache_size": instance.pagecache_size,
        "memory_limit": instance.memory_limit,
    }


@app.command()
def create(
    name: str,
    http_port: Optional[int] = typer.Option(None, help="Host port for the Neo4j browser/HTTP API (bound to 127.0.0.1 only)."),
    bolt_port: Optional[int] = typer.Option(None, help="Host port for the Bolt protocol (bound to 127.0.0.1 only)."),
    data_dir: Optional[str] = typer.Option(None, help="Base dir for data/logs/import/plugins (default: ~/neo4j-data/<name>)."),
    image: str = typer.Option("neo4j:latest", help="Neo4j docker image tag."),
    plugins: str = typer.Option("apoc", help="Comma-separated plugin list."),
    repo: str = typer.Option("", help="GitHub repo URL to link for sync (optional, can be set later via `sync init`)."),
    start: bool = typer.Option(True, help="Start the container immediately after creating it."),
    heap: str = typer.Option("", "--heap", help="Neo4j heap size, e.g. 1g (initial = max). Default: Neo4j's own heuristic."),
    pagecache: str = typer.Option("", "--pagecache", help="Neo4j page cache size, e.g. 512m. Default: image default (512M)."),
    memory_limit: str = typer.Option("", "--memory-limit", help="Hard container memory cap (docker --memory), e.g. 2g. Default: none."),
    json_output: bool = typer.Option(False, "--json", help="Print result as JSON to stdout (suppresses rich output)."),
    wait: bool = typer.Option(False, "--wait", help="Block until Neo4j accepts bolt connections (requires --start)."),
    timeout: int = typer.Option(60, "--timeout", help="Seconds to wait for readiness (used with --wait)."),
):
    """Register and (by default) start a new named Neo4j instance."""
    if wait and not start:
        if json_output:
            _json_fail("--wait requires --start; cannot wait for a container that is not started")
        else:
            _fail(ValueError("--wait requires --start; cannot wait for a container that is not started"))
        return

    try:
        instance = inst.create(
            name,
            http_port=http_port,
            bolt_port=bolt_port,
            data_dir=data_dir,
            plugins=[p.strip() for p in plugins.split(",") if p.strip()],
            image=image,
            repo=repo,
            start=start,
            heap_size=heap,
            pagecache_size=pagecache,
            memory_limit=memory_limit,
        )
    except (DockerOpsError, SyncError, ValueError) as e:
        if json_output:
            _json_fail(str(e))
        else:
            _fail(e)
        return

    if wait:
        try:
            docker_ops.wait_ready(instance, timeout=float(timeout))
        except DockerOpsError as e:
            if json_output:
                _json_fail(str(e))
            else:
                _fail(e)
            return

    state = docker_ops.container_status(instance.container_name) or "not created"
    if json_output:
        typer.echo(json.dumps(_instance_payload(instance, state)))
    else:
        console.print(
            f"[green]Created[/green] {name!r}: http://127.0.0.1:{instance.http_port} "
            f"bolt://127.0.0.1:{instance.bolt_port}  user=neo4j password={instance.auth_password}"
        )


@app.command()
def start(name: str):
    """Start a stopped (or not-yet-created) instance's container."""
    try:
        inst.start(name)
    except DockerOpsError as e:
        _fail(e)
        return
    console.print(f"[green]Started[/green] {name!r}")


@app.command()
def stop(name: str):
    """Stop an instance's container."""
    try:
        inst.stop(name)
    except DockerOpsError as e:
        _fail(e)
        return
    console.print(f"[yellow]Stopped[/yellow] {name!r}")


@app.command()
def restart(name: str):
    """Stop then start an instance's container."""
    try:
        inst.restart(name)
    except DockerOpsError as e:
        _fail(e)
        return
    console.print(f"[green]Restarted[/green] {name!r}")


@app.command(name="list")
def list_cmd(
    json_output: bool = typer.Option(False, "--json", help="Print result as a JSON array to stdout."),
):
    """List all known instances and their status."""
    if json_output:
        config = cfg_mod.load()
        payload = [
            _instance_payload(instance, docker_ops.container_status(instance.container_name) or "not created")
            for instance in config.instances.values()
        ]
        typer.echo(json.dumps(payload))
    else:
        _print_status(inst.list_status())


@app.command()
def status(
    name: Optional[str] = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Print result as JSON to stdout."),
):
    """Show status for one instance, or all instances if no name is given."""
    if json_output:
        config = cfg_mod.load()
        if name is not None:
            if name not in config.instances:
                _json_fail(f"No such instance: {name!r}")
                return
            instance = config.instances[name]
            state = docker_ops.container_status(instance.container_name) or "not created"
            typer.echo(json.dumps(_instance_payload(instance, state)))
        else:
            payload = [
                _instance_payload(instance, docker_ops.container_status(instance.container_name) or "not created")
                for instance in config.instances.values()
            ]
            typer.echo(json.dumps(payload))
    else:
        rows = inst.list_status()
        if name:
            rows = [r for r in rows if r["name"] == name]
            if not rows:
                _fail(SystemExit(f"No such instance: {name!r}"))
                return
        _print_status(rows)


def _print_status(rows: list[dict]) -> None:
    cols = ("name", "state", "http_port", "bolt_port", "heap_size", "pagecache_size", "memory_limit", "image", "data_dir")
    table = Table()
    for col in cols:
        table.add_column(col)
    for r in rows:
        table.add_row(*(str(r[c]) if r[c] != "" else "default" for c in cols))
    console.print(table)


@app.command()
def remove(
    name: str,
    purge_data: bool = typer.Option(False, "--purge-data", help="Also delete local data/logs/import/plugins folders."),
):
    """Stop and remove an instance's container (and optionally its local data)."""
    if purge_data:
        confirm = typer.confirm(f"This will permanently delete local data for {name!r}. Continue?")
        if not confirm:
            raise typer.Abort()
    try:
        inst.remove(name, purge_data=purge_data)
    except DockerOpsError as e:
        _fail(e)
        return
    console.print(f"[yellow]Removed[/yellow] {name!r}")


@app.command()
def shell(name: str):
    """Open an interactive cypher-shell session in the instance's container."""
    inst.shell(name)


@app.command()
def tui():
    """Launch the interactive TUI dashboard (browse/create/edit instances, sync push/pull)."""
    from neo4j_manager import tui as tui_mod

    tui_mod.run()


@sync_app.command("init")
def sync_init(
    name: str,
    repo: str = typer.Option(..., "--repo", help="GitHub repo URL to link for this instance's data."),
    create: bool = typer.Option(False, "--create", help="Create the GitHub repo via `gh repo create` first."),
):
    """Link an instance to a GitHub repo for data sync (clones or initializes the local working copy)."""
    if create:
        confirm = typer.confirm(f"This will create a new GitHub repo at {repo!r}. Continue?")
        if not confirm:
            raise typer.Abort()
    try:
        sync_mod.init_repo(name, repo, create=create)
    except SyncError as e:
        _fail(e)
        return
    console.print(f"[green]Linked[/green] {name!r} to {repo}")


@sync_app.command("push")
def sync_push(
    name: str,
    message: str = typer.Option("", "-m", "--message", help="Commit message (default: 'Sync <name>')."),
):
    """Export the instance's full graph and push it to its linked GitHub repo."""
    try:
        sync_mod.push(name, message=message)
    except SyncError as e:
        _fail(e)
        return
    console.print(f"[green]Pushed[/green] {name!r} data to its linked repo")


@sync_app.command("pull")
def sync_pull(
    name: str,
    repo: Optional[str] = typer.Option(None, "--repo", help="Repo URL (needed the first time on a new machine)."),
    force: bool = typer.Option(False, "--force", help="Discard any unpushed local changes before pulling."),
):
    """Pull the latest snapshot from the linked repo and replace the instance's data with it."""
    try:
        sync_mod.pull(name, repo_url=repo, force=force)
    except SyncError as e:
        _fail(e)
        return
    console.print(f"[green]Pulled[/green] latest data into {name!r}")


@sync_app.command("status")
def sync_status(name: str):
    """Show whether the instance's data repo has unpushed or unpulled changes."""
    st = sync_mod.status(name)
    if not st.get("configured"):
        console.print(f"[yellow]{name!r} has no data repo configured yet.[/yellow] Run `sync init` first.")
        return
    console.print(
        f"ahead={st['ahead']} behind={st['behind']} dirty={'yes' if st['dirty'] else 'no'}"
    )
    if st["dirty"]:
        console.print(st["dirty_files"])


if __name__ == "__main__":
    app()
