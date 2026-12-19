"""Trusted method policy and bounded worker lifecycle."""
import math
import queue
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .access import _name
from ._worker import receive, send, remaining


class MethodFailure(RuntimeError):
    """A remote method failed or lost its worker. Never retry it implicitly."""


@dataclass(frozen=True)
class ExecutionGrant:
    """An external approval and execute ACL for one location-bound revision."""
    digest: str
    users: tuple = ()
    groups: tuple = ()
    readonly: bool = True
    execute_as: str | None = None

    def __post_init__(self):
        if not re.fullmatch("[a-f0-9]{64}", self.digest) or type(self.readonly) is not bool:
            raise ValueError("Expected a method digest and a boolean readonly flag")
        if self.execute_as is not None:
            _name(self.execute_as)
        for field in ("users", "groups"):
            names = getattr(self, field)
            if not isinstance(names, (tuple, list)) or any(
                type(name) is not str or not name.strip() for name in names
            ):
                raise ValueError("Expected a sequence of principal names")
            object.__setattr__(self, field, tuple(names))
        if not (self.users or self.groups):
            raise ValueError("An execution grant requires a user or group")

    def authorize(self, batch):
        if batch.user in self.users:
            return
        teams = batch.db._db.execute("SELECT team FROM members WHERE user=?", (batch.user,))
        if not any(team in self.groups for team, in teams):
            raise PermissionError


@dataclass(frozen=True)
class Invocation:
    job: dict
    operate: Callable


class _Worker:
    def __init__(self):
        self.channel, child = socket.socketpair()
        try:
            with child:
                self.process = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-B", str(Path(__file__).with_name("_worker.py")),
                     str(child.fileno())],
                    pass_fds=(child.fileno(),), cwd="/", env={},
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
        except BaseException:
            self.channel.close()
            raise

    def close(self):
        self.channel.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()

    def run(self, invocation, deadline):
        # The service owns the callback stack. A child never checks out a
        # second worker or gets a fresh operation budget or deadline.
        frames = [invocation]
        budget = 128
        send(self.channel, invocation.job, deadline)
        while True:
            reply = receive(self.channel, deadline)
            if (type(reply) is not dict or
                    not (set(reply) in ({"result"}, {"failed"}, {"op"}, {"op", "guard"}))):
                raise MethodFailure("Invalid worker response")
            if "result" in reply:
                frames.pop()
                if not frames:
                    return reply["result"]
                response = {"value": reply["result"]}
            elif "op" in reply and budget:
                budget -= 1
                response = frames[-1].operate(reply["op"], reply.get("guard"))
                if isinstance(response, Invocation):
                    if len(frames) >= 16:
                        raise MethodFailure("Method nesting limit exceeded")
                    frames.append(response)
                    response = {"invoke": response.job}
            else:
                raise MethodFailure("Remote method failed")
            send(self.channel, response, deadline)


class WorkerPool:
    def __init__(self, grants, count, timeout):
        if type(count) is not int or not 1 <= count <= 8 or not math.isfinite(timeout) or not 0 < timeout <= 8:
            raise ValueError("Use 1–8 workers and a timeout of at most eight seconds")
        self.timeout = timeout
        self.grants = {}
        for grant in grants:
            if grant.digest in self.grants:
                raise ValueError("Duplicate method approval")
            self.grants[grant.digest] = grant
        self.idle = queue.LifoQueue()
        for _ in range(count):
            self.idle.put(None)

    def run(self, invocation):
        deadline = time.monotonic() + self.timeout
        try:
            worker = self.idle.get(timeout=self.timeout)
        except queue.Empty:
            raise MethodFailure("No available worker") from None
        successful = False
        try:
            if worker is None:
                worker = _Worker()
            result = worker.run(invocation, deadline)
            remaining(deadline)
            successful = True
            return result
        except PermissionError:
            raise
        except (OSError, EOFError, ValueError, RecursionError) as error:
            raise MethodFailure("Remote method failed") from error
        finally:
            if not successful and worker is not None:
                worker.close()
                worker = None
            self.idle.put(worker)

    def close(self):
        while not self.idle.empty():
            worker = self.idle.get_nowait()
            if worker is not None:
                worker.close()
