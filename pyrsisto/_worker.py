"""Dedicated interpreter entry point. No database, ACL store or client credentials."""
import json
import socket
import sys
import time

MAX_FRAME = 512 * 1024


def check_json(value):
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise TypeError("Worker JSON mappings require string keys")
        for item in value.values():
            check_json(item)
    elif type(value) is list:
        for item in value:
            check_json(item)


def send(channel, data, deadline=None):
    check_json(data)
    payload = json.dumps(data, allow_nan=False, separators=(",", ":")).encode()
    if len(payload) > MAX_FRAME:
        raise ValueError("Worker message too large")
    if deadline is not None:
        channel.settimeout(remaining(deadline))
    channel.sendall(len(payload).to_bytes(4, "big") + payload)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def receive(channel, deadline=None):
    def read(size):
        buf = bytearray()
        while len(buf) < size:
            if deadline is not None:
                channel.settimeout(remaining(deadline))
            block = channel.recv(size - len(buf))
            if not block:
                raise EOFError
            buf.extend(block)
        return buf

    size = int.from_bytes(read(4), "big")
    if not 0 < size <= MAX_FRAME:
        raise ValueError("Invalid worker frame")
    return json.loads(read(size))


class Receiver:
    """Relative paths only. All reads and mutations go back to the service."""
    __slots__ = ("_channel", "_path", "_guard")

    def __init__(self, channel, path=(), guard=None):
        object.__setattr__(self, "_channel", channel)
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_guard", guard)

    def _request(self, action, path, *args):
        message = {"op": [action, path, *args]}
        if self._guard is not None:
            message["guard"] = self._guard
        send(self._channel, message)
        reply = receive(self._channel)
        if "invoke" in reply:
            invoke(self._channel, reply["invoke"])
            reply = receive(self._channel)
        if "missing" in reply:
            raise KeyError(path[-1])
        return reply["value"]

    def __getitem__(self, key):
        path = (*self._path, key)
        result = self._request("get", path)
        if isinstance(result, dict) and result.get("type") in ("mapping", "list"):
            return Receiver(self._channel, path, {"path": list(path), "id": result["id"]})
        if isinstance(result, dict) and result.get("type") == "method":
            def call(*args, **kwargs):
                return self._request("call", path, result["digest"], list(args), kwargs)
            return call
        return result

    def __setitem__(self, key, value):
        self._request("set", (*self._path, key), value)

    def __delitem__(self, key):
        self._request("delete", (*self._path, key))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        self[name] = value

    def __delattr__(self, name):
        del self[name]

    def append(self, value):
        self._request("append", self._path, value)


def invoke(channel, job):
    try:
        # Only administrator-approved Python. Fresh globals are not a sandbox.
        namespace = {"__name__": "pyrsist_remote_method"}
        code = compile(job["source"], "<Pyrsisto worker>", "exec", dont_inherit=True)
        exec(code, namespace)
        result = namespace[job["name"]](Receiver(channel), *job["args"], **job["kwargs"])
        send(channel, {"result": result})
    except BaseException:
        # Report failure before the enclosing method can catch an exception.
        send(channel, {"failed": True})
        raise


def main(channel):
    while True:
        try:
            job = receive(channel)
        except EOFError:
            return
        invoke(channel, job)


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as channel:
        main(channel)
