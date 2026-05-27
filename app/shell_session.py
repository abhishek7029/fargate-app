"""
Bridge browser WebSocket to `aws ecs execute-command` via a PTY.

Requires AWS CLI v2 and session-manager-plugin in PATH (see Dockerfile).
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import os
import pty
import struct
import termios
import tty
from collections.abc import Awaitable, Callable


_READ_CHUNK = 65536


def _set_pty_size(master_fd: int, rows: int, cols: int) -> None:
    if rows <= 0 or cols <= 0:
        return
    try:
        winsz = struct.pack("HHHH", rows, cols, 0, 0)
        TIOCSWINSZ = getattr(termios, "TIOCSWINSZ", 0x5414)
        fcntl.ioctl(master_fd, TIOCSWINSZ, winsz)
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

    try:
        attrs = termios.tcgetattr(slave_fd)
        tty.setraw(slave_fd, termios.TCSANOW)
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
    except termios.error:
        pass

    _set_pty_size(master_fd, initial_rows, initial_cols)

    cmd = [
        "aws",
        "ecs",
        "execute-command",
        "--cluster",
        cluster,
        "--task",
        task_arn,
        "--container",
        container,
        "--command",
        shell_command,
        "--interactive",
    ]

    pid = os.fork()
    if pid == 0:
        os.close(master_fd)
        os.setsid()
        os.dup2(slave_fd, 0)
        os.dup2(slave_fd, 1)
        os.dup2(slave_fd, 2)
        if slave_fd > 2:
            os.close(slave_fd)
        os.execvp(cmd[0], cmd)
        os._exit(127)

    os.close(slave_fd)
    loop = asyncio.get_running_loop()
    exit_code: int | None = None

    async def read_loop() -> None:
        nonlocal exit_code
        while True:
            try:
                data = await loop.run_in_executor(
                    None, lambda: os.read(master_fd, _READ_CHUNK)
                )
            except OSError as e:
                if e.errno in (errno.EIO, errno.EAGAIN, errno.EBADF):
                    data = b""
                else:
                    raise
            if not data:
                try:
                    _, status = os.waitpid(pid, os.WNOHANG)
                    if status:
                        if os.WIFEXITED(status):
                            exit_code = os.WEXITSTATUS(status)
                        elif os.WIFSIGNALED(status):
                            exit_code = 128 + os.WTERMSIG(status)
                except ChildProcessError:
                    pass
                await on_stdout(b"")
                return
            await on_stdout(data)

    read_task = asyncio.create_task(read_loop())

    try:
        while True:
            item = await stdin_queue.get()
            if item is None:
                break
            if item.startswith(b"\x1b[[WINSIZE:"):
                try:
                    rest = item.decode("utf-8", errors="ignore")
                    inner = rest.split("WINSIZE:", 1)[1]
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
            os.kill(pid, 15)
        except OSError:
            pass
        try:
            waited = os.waitpid(pid, os.WNOHANG)
            if waited == (0, 0):
                await loop.run_in_executor(None, lambda: os.waitpid(pid, 0))
        except ChildProcessError:
            pass
        on_exit(exit_code)
