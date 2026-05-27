"""
Bridge a browser WebSocket to `aws ecs execute-command` running in a PTY.

Uses asyncio.create_subprocess_exec with a pty master/slave pair so the
AWS CLI gets a proper TTY (required for --interactive mode) without os.fork().
Requires AWS CLI v2 and session-manager-plugin in PATH (see Dockerfile).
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


def _set_pty_size(fd: int, rows: int, cols: int) -> None:
    if rows <= 0 or cols <= 0:
        return
    try:
        TIOCSWINSZ = getattr(termios, "TIOCSWINSZ", 0x5414)
        fcntl.ioctl(fd, TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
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
    """
    Spawn `aws ecs execute-command` attached to a PTY and bridge
    stdin/stdout with the caller's callbacks / queue.
    """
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

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            # Give the child its own session so the slave becomes its controlling TTY
            start_new_session=True,
        )
    except FileNotFoundError:
        os.close(master_fd)
        os.close(slave_fd)
        await on_stdout(b"\r\n\x1b[31mERROR: 'aws' CLI not found in PATH.\x1b[0m\r\n")
        await on_stdout(b"")
        on_exit(127)
        return
    except Exception as exc:
        os.close(master_fd)
        os.close(slave_fd)
        msg = f"\r\n\x1b[31mERROR: failed to start aws ecs execute-command: {exc}\x1b[0m\r\n"
        await on_stdout(msg.encode())
        await on_stdout(b"")
        on_exit(1)
        return

    # slave_fd is inherited by the child; close our copy
    os.close(slave_fd)

    # ---------- read loop: master_fd -> on_stdout ----------
    async def read_loop() -> None:
        while True:
            try:
                data = await loop.run_in_executor(
                    None, lambda: os.read(master_fd, _READ_CHUNK)
                )
            except OSError:
                # EIO = child closed its end (exited)
                data = b""
            if not data:
                await on_stdout(b"")
                return
            await on_stdout(data)

    read_task = asyncio.create_task(read_loop())

    # ---------- write loop: stdin_queue -> master_fd ----------
    try:
        while True:
            item = await stdin_queue.get()
            if item is None:
                break
            # Resize control message from WebSocket handler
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
        # Close master so read_loop unblocks with EIO
        try:
            os.close(master_fd)
        except OSError:
            pass

        read_task.cancel()
        try:
            await read_task
        except asyncio.CancelledError:
            pass

        # Terminate the process if still running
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
