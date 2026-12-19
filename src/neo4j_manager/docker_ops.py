"""Thin subprocess wrappers around the `colima` and `docker` CLIs.

No Docker SDK dependency -- shells out, same as the reference workflow this tool
is based on. One shared Colima VM; each instance is an independently named/ported
`docker run` container.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass

from neo4j_manager.config import Instance


STOP_TIMEOUT = 60  # seconds `docker stop` waits before SIGKILL


class DockerOpsError(RuntimeError):
    pass


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, **kwargs)


def require_tools() -> None:
    missing = [t for t in ("colima", "docker") if shutil.which(t) is None]
    if missing:
        raise SystemExit(
            f"Missing required tool(s): {', '.join(missing)}. Install with `brew install colima docker`."
        )


def colima_running(profile: str = "default") -> bool:
    result = _run(["colima", "status", "--profile", profile], capture_output=True)
    return result.returncode == 0 and "Running" in (result.stdout + result.stderr)


def docker_reachable(timeout: float = 15.0) -> bool:
    """True if the Docker daemon answers. A wedged VM can hang the socket, hence the timeout."""
    try:
        result = _run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def colima_start(profile: str = "default") -> None:
    if not colima_running(profile):
        result = _run(["colima", "start", "--profile", profile], capture_output=True)
        if result.returncode != 0:
            raise DockerOpsError(f"colima start failed:\n{result.stdout}\n{result.stderr}")
    # Colima can report the VM as running while its Docker socket is dead
    # (e.g. after sleep/wake), so confirm the daemon actually answers.
    if not docker_reachable():
        raise DockerOpsError(
            f"Colima VM '{profile}' is up but the Docker daemon is not responding.\n\n"
            f"Restart it with:\n  colima stop --force --profile {profile}\n  colima start --profile {profile}"
        )


def colima_vm_info(profile: str = "default") -> dict | None:
    """`colima list` entry for the profile: status, cpus, memory (bytes), ... or None."""
    result = _run(["colima", "list", "--json"], capture_output=True)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.strip():
            entry = json.loads(line)
            if entry.get("name") == profile:
                return entry
    return None


def vm_meminfo(profile: str = "default") -> dict[str, int]:
    """/proc/meminfo inside the Colima VM, in bytes (e.g. MemTotal, MemAvailable); {} on failure."""
    result = _run(["colima", "ssh", "--profile", profile, "--", "cat", "/proc/meminfo"], capture_output=True)
    if result.returncode != 0:
        return {}
    info = {}
    for line in result.stdout.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields and fields[0].isdigit():
            info[key] = int(fields[0]) * (1024 if fields[1:] == ["kB"] else 1)
    return info


def container_mem_usage() -> dict[str, str]:
    """{container_name: "687.6MiB / 7.738GiB"} for running containers (~1s: docker samples)."""
    result = _run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"], capture_output=True)
    if result.returncode != 0:
        return {}
    return dict(line.split("\t", 1) for line in result.stdout.splitlines() if "\t" in line)


def container_status(container_name: str) -> str | None:
    """Returns 'running', 'exited', etc, or None if the container doesn't exist."""
    result = _run(
        ["docker", "ps", "-a", "--filter", f"name=^{container_name}$", "--format", "{{json .}}"],
        capture_output=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    data = json.loads(result.stdout.strip().splitlines()[0])
    return data.get("State")


def docker_run(instance: Instance) -> None:
    for attr in ("data_dir", "logs_dir", "import_dir", "plugins_dir"):
        instance.expanded(attr).mkdir(parents=True, exist_ok=True)

    env = [
        "-e", f"NEO4J_AUTH={instance.auth_user}/{instance.auth_password}",
    ]
    if "apoc" in instance.plugins:
        env += [
            "-e", "NEO4J_PLUGINS=[\"apoc\"]",
            "-e", "NEO4J_dbms_security_procedures_unrestricted=apoc.*",
            "-e", "NEO4J_apoc_export_file_enabled=true",
        ]
    if instance.heap_size:
        env += [
            "-e", f"NEO4J_server_memory_heap_initial__size={instance.heap_size}",
            "-e", f"NEO4J_server_memory_heap_max__size={instance.heap_size}",
        ]
    if instance.pagecache_size:
        env += ["-e", f"NEO4J_server_memory_pagecache_size={instance.pagecache_size}"]
    limits = ["--memory", instance.memory_limit] if instance.memory_limit else []

    cmd = [
        "docker", "run",
        "--name", instance.container_name,
        *limits,
        # Bind to loopback explicitly: a bare host port means 0.0.0.0, which
        # exposes Neo4j to the LAN whenever the Docker runtime forwards it there.
        "-p", f"127.0.0.1:{instance.http_port}:7474",
        "-p", f"127.0.0.1:{instance.bolt_port}:7687",
        "-d",
        "-v", f"{instance.expanded('data_dir')}:/data",
        "-v", f"{instance.expanded('logs_dir')}:/logs",
        "-v", f"{instance.expanded('import_dir')}:/var/lib/neo4j/import",
        "-v", f"{instance.expanded('plugins_dir')}:/plugins",
        *env,
        instance.image,
    ]
    result = _run(cmd, capture_output=True)
    if result.returncode != 0:
        raise DockerOpsError(f"docker run failed:\n{result.stdout}\n{result.stderr}")


def docker_start(container_name: str) -> None:
    result = _run(["docker", "start", container_name], capture_output=True)
    if result.returncode != 0:
        raise DockerOpsError(f"docker start failed:\n{result.stdout}\n{result.stderr}")


def docker_stop(container_name: str) -> None:
    # Neo4j checkpoints on shutdown; docker's default 10s grace period can SIGKILL it
    # mid-checkpoint (exit 137), forcing store recovery on the next start.
    result = _run(["docker", "stop", "-t", str(STOP_TIMEOUT), container_name], capture_output=True)
    if result.returncode != 0:
        raise DockerOpsError(f"docker stop failed:\n{result.stdout}\n{result.stderr}")


def docker_rm(container_name: str) -> None:
    result = _run(["docker", "rm", "-f", container_name], capture_output=True)
    if result.returncode != 0 and "No such container" not in result.stderr:
        raise DockerOpsError(f"docker rm failed:\n{result.stdout}\n{result.stderr}")


def cypher_shell(instance: Instance, cypher: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return _run(
        [
            "docker", "exec", "-i", instance.container_name,
            "cypher-shell", "-u", instance.auth_user, "-p", instance.auth_password,
        ],
        input=cypher,
        capture_output=True,
        timeout=timeout,
    )


def cypher_shell_interactive(instance: Instance) -> None:
    subprocess.run(
        [
            "docker", "exec", "-it", instance.container_name,
            "cypher-shell", "-u", instance.auth_user, "-p", instance.auth_password,
        ]
    )


def wait_ready(instance: Instance, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        try:
            result = cypher_shell(instance, "RETURN 1;", timeout=10)
        except subprocess.TimeoutExpired:
            result = None
        if result is not None and result.returncode == 0:
            return
        last_err = result.stderr if result else "timed out"
        time.sleep(2)
    raise DockerOpsError(f"Neo4j did not become ready within {timeout}s: {last_err}")
