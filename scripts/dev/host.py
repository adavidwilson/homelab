"""Local or rootless-SSH host abstraction.

A builder host only needs a Linux user reachable over SSH with permission to
run commands without sudo. All host-side scripts are POSIX bash/coreutils so
no Python installation is required on the host.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

from common import eprint


class HostError(RuntimeError):
    pass


SSH_BASE_OPTIONS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=accept-new",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ServerAliveInterval=15",
]


def validate_target(target: str) -> str:
    target = target.strip()
    if not target:
        raise HostError("empty host target")
    if target.startswith("-"):
        raise HostError(f"invalid host target: {target!r}")
    if any(c in target for c in "\n\r\x00 "):
        raise HostError(f"invalid host target: {target!r}")
    return target


class Host:
    """A local machine (`local`) or a rootless SSH destination."""

    def __init__(self, target: str = "local"):
        self.target = validate_target(target)

    @property
    def is_local(self) -> bool:
        return self.target == "local"

    def _ssh_cmd(self) -> list[str]:
        return ["ssh", *SSH_BASE_OPTIONS, self.target]

    def run_script(
        self,
        script: str,
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
        capture: bool = True,
        timeout: float | None = None,
        stream: bool = False,
    ) -> subprocess.CompletedProcess:
        prefix = ["set -euo pipefail"]
        if env:
            for key, value in env.items():
                prefix.append(f"export {key}={shlex.quote(str(value))}")
        payload = ("\n".join(prefix) + "\n" + script + "\n").encode()
        if self.is_local:
            cmd = ["bash", "-s"]
        else:
            cmd = self._ssh_cmd() + ["bash -s"]
        try:
            if stream:
                proc = subprocess.run(cmd, input=payload, check=False, timeout=timeout)
            else:
                proc = subprocess.run(
                    cmd,
                    input=payload,
                    stdout=subprocess.PIPE if capture else None,
                    stderr=subprocess.PIPE if capture else None,
                    check=False,
                    timeout=timeout,
                )
        except subprocess.TimeoutExpired as exc:
            raise HostError(f"command timed out on {self.target}") from exc
        if check and proc.returncode != 0:
            err = ""
            if not stream and proc.stderr:
                err = proc.stderr.decode(errors="replace").strip()
            raise HostError(
                f"host {self.target} command failed (rc={proc.returncode})"
                + (f": {err[-2000:]}" if err else "")
            )
        return proc

    def run_capture(self, script: str, **kwargs) -> str:
        proc = self.run_script(script, check=True, capture=True, **kwargs)
        return proc.stdout.decode(errors="replace")

    def put_file_bytes(self, data: bytes, remote_path: str, mode: int = 0o600) -> None:
        """Upload binary data without assuming scp or rsync on the host."""
        remote_path = os.path.expanduser(remote_path)
        parent = os.path.dirname(remote_path)
        if self.is_local:
            path = Path(remote_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(data)
            os.chmod(tmp, mode)
            tmp.replace(path)
            return
        tmp = remote_path + ".tmp"
        cmd = self._ssh_cmd() + [
            (
                f"mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(tmp)} "
                f"&& chmod {mode:o} {shlex.quote(tmp)} "
                f"&& mv -f {shlex.quote(tmp)} {shlex.quote(remote_path)}"
            )
        ]
        proc = subprocess.run(
            cmd,
            input=data,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise HostError(
                f"failed to upload {remote_path} to {self.target}: "
                f"{proc.stderr.decode(errors='replace').strip()}"
            )

    def stream_cmd_stdout(self, script: str) -> subprocess.Popen:
        """Run a script and return a Popen whose stdout is binary stream data."""
        if self.is_local:
            cmd = ["bash", "-s"]
        else:
            cmd = self._ssh_cmd() + ["bash -s"]
        payload = ("set -euo pipefail\n" + script + "\n").encode()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None
        proc.stdin.write(payload)
        proc.stdin.close()
        return proc

    def put_bytes(self, data: bytes, remote_path: str, mode: int = 0o600) -> None:
        self.put_file_bytes(data, remote_path, mode=mode)


def print_host_error(exc: Exception) -> None:
    eprint(f"ERROR: {exc}")
