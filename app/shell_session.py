"""
Bridge a browser WebSocket to `aws ecs execute-command` running in a PTY.

Requires AWS CLI v2 + session-manager-plugin in PATH (Dockerfile installs both).
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import pty
import struct
import termios
from collections.abc import Awaitable, Callable

_READ_CHUNK = 65536

# Linux ioctl to set the controlling terminal
_TIOCSCTTY = getattr(termios, "TIOCSCTTY", 0x540E)
_TIOCSWINSZ = getattr(termios, "TIOCSWINSZ", 0x5414)


def _set_pty_size(fd: int, rows: int, cols: int) -> None:
    if rows <= 0 or cols <= 0:
        return
    try:
        fcntl.ioctl(fd, _TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


def _child_preexec(slave_fd: int) -> None:
    """
    Called inside the child process (after fork, before exec).
    Sets slave_fd as the controlling terminal so the AWS CLI and
    session-manager-plugin see a real TTY on stdin.
    """
    try:
        fcntl.ioctl(slave_fd, _TIOCSCTTY, 0)
    except OSError:
        pass


async def run_exec_bridge(
    *,
    cluster: str,
    task_arn: str,
    container: str,
    shell_command: str,
    on_stdout: Callable[[bytes], Awaitable[None]],
    on_exit: Callable[[int | None], None],
    stdin_queue: asyncio.Queue[bytes | None],
    initial_rows: int = 24,
    initial_cols: int = 80,
) -> None:
    master_fd, slave_fd = pty.openpty()
    _set_pty_size(master_fd, initial_rows, initial_cols)

    cmd = [
        "aws", "ecs", "execute-command",
        "--cluster", cluster,
        "--task", task_arn,
        "--container", container,
        "--command", shell_command,
        "--interactive",
    ]

    loop = asyncio.get_running_loop()

    async def _bail(message: str, code: int = 1) -> None:
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            os.close(slave_fd)
        except OSError:
            pass
        await on_stdout(f"\r\n\x1b[31m{message}\x1b[0m\r\n".encode())
        await on_stdout(b"")
        on_exit(code)

    # Spawn the AWS CLI with the slave PTY as its stdin/stdout/stderr.
    # start_new_session=True → setsid() in child (new session, no controlling tty yet).
    # preexec_fn → TIOCSCTTY makes slave_fd the controlling terminal.
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            preexec_fn=lambda: _child_preexec(slave_fd),
        )
    except FileNotFoundError:
        await _bail("ERROR: 'aws' CLI not found in PATH. Ensure the image is built correctly.", 127)
        return
    except Exception as exc:
        await _bail(f"ERROR launching aws ecs execute-command: {exc}", 1)
        return

    # Parent no longer needs the slave end.
    try:
        os.close(slave_fd)
    except OSError:
        pass

    # ── read loop: master_fd → WebSocket ──────────────────────────────────────
    async def read_loop() -> None:
        while True:
            try:
                data = await loop.run_in_executor(
                    None, lambda: os.read(master_fd, _READ_CHUNK)
                )
            except OSError:
                # EIO / EBADF → child exited and closed its side of the PTY
                data = b""
            if not data:
                await on_stdout(b"")
                return
            await on_stdout(data)

    read_task = asyncio.create_task(read_loop())

    # ── write loop: WebSocket → master_fd ────────────────────────────────────
    try:
        while True:
            item = await stdin_queue.get()
            if item is None:
                break
            if item.startswith(b"\x1b[[WINSIZE:"):
                try:
                    inner = item.decode("utf-8", errors="ignore").split("WINSIZE:", 1)[1]
                    r_s, c_s = inner.split(";", 1)
                    _set_pty_size(master_fd, int(r_s), int(c_s))
                except (ValueError, IndexError):
                    pass
                continue
            try:
                os.write(master_fd, item)
            except OSError:
                break
    finally:
        # Closing master signals EOF/EIO to the child and unblocks read_loop.
        try:
            os.close(master_fd)
        except OSError:
            pass

        read_task.cancel()
        try:
            await read_task
        except asyncio.CancelledError:
            pass

        try:
            proc.terminate()
        except ProcessLookupError:
            pass

        try:
            code = await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            code = await proc.wait()

        on_exit(code)
