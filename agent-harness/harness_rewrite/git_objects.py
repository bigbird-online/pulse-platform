"""Bounded Git object streams; no checkout or durable projection."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
from typing import Callable, Iterator

from .model import Rejected
from .git_environment import repository_environment

READ_TIMEOUT = 60.0


def selected_objects(mapping: dict[str, str]) -> dict[str, str]:
    """Path -> object ID of regular blobs; anything else is refused."""
    selected = {path: sha.removeprefix("100755:blob:") for path, sha in mapping.items()}
    if any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) for sha in selected.values()):
        raise Rejected("ledger_invalid", "A consumed production record is not a regular Git blob")
    return selected


class ObjectStream:
    """One `git cat-file --batch` process answering verified blob reads.

    Requests are written only while waiting for a response, so neither side
    ever blocks on a full pipe while the other waits. After any failure the
    stream's framing is unknown: the owner discards it (`kill`).
    """

    def __init__(self, repository: Path) -> None:
        self.process: subprocess.Popen[bytes] | None = None
        self.selector = selectors.DefaultSelector()
        try:
            self.process = subprocess.Popen(
                ["git", "-C", str(repository), "cat-file", "--batch"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, env=repository_environment(),
            )
            assert self.process.stdin is not None and self.process.stdout is not None
            self.incoming, self.outgoing = self.process.stdout, self.process.stdin
            os.set_blocking(self.outgoing.fileno(), False)
            self.selector.register(self.incoming, selectors.EVENT_READ)
        except OSError as exc:
            self.kill()
            raise Rejected("ledger_unavailable", "Production authority could not be observed") from exc
        self.pending = bytearray()
        self.unsent = memoryview(b"")

    def send(self, requests: bytes) -> None:
        if not requests:
            return
        if not self.unsent:
            self.selector.register(self.outgoing, selectors.EVENT_WRITE)
        self.unsent = memoryview(bytes(self.unsent) + requests)

    def receive(self, deadline: float) -> bytes:
        try:
            while True:
                remaining = deadline - time.monotonic()
                ready = self.selector.select(remaining) if remaining > 0 else []
                if not ready:
                    raise Rejected("ledger_unavailable", "Production object read timed out")
                if any(key.fileobj is self.incoming for key, _ in ready):
                    return os.read(self.incoming.fileno(), 65536)
                try:
                    self.unsent = self.unsent[os.write(self.outgoing.fileno(), self.unsent):]
                except BlockingIOError:
                    continue
                if not self.unsent:
                    self.selector.unregister(self.outgoing)
        except OSError as exc:
            raise Rejected("ledger_unavailable", "Production authority could not be observed") from exc

    def response(self, expected: str, *, more: bool) -> bytes:
        """The next response, verified as blob `expected`. Only with `more` (later
        requests already sent) may the next response follow in the same read."""
        deadline = time.monotonic() + READ_TIMEOUT
        pending = self.pending
        while b"\n" not in pending:
            if len(pending) >= 256:
                raise Rejected("ledger_invalid", "Invalid production record header")
            chunk = self.receive(deadline)
            if not chunk:
                raise Rejected("ledger_invalid", "Truncated production record")
            pending.extend(chunk)
        end = pending.index(b"\n") + 1
        header = bytes(pending[:end])
        del pending[:end]
        try:
            sha, kind, size = header.decode("ascii").rstrip("\n").split()
            length = int(size)
        except (ValueError, UnicodeError) as exc:
            raise Rejected("ledger_invalid", "Invalid production record header") from exc
        if end > 256 or sha != expected or kind != "blob" or length < 0 or str(length) != size:
            raise Rejected("ledger_invalid", "Invalid production record framing")
        content = bytearray()
        # Never allocate a claimed length before receiving its bytes.
        # Large original records remain readable without an aggregate cap.
        while len(content) < length:
            if not pending:
                chunk = self.receive(deadline)
                if not chunk:
                    raise Rejected("ledger_invalid", "Truncated production record")
                pending.extend(chunk)
            take = min(length - len(content), len(pending))
            content.extend(pending[:take])
            del pending[:take]
        if not pending:
            pending.extend(self.receive(deadline))
        if pending[:1] != b"\n" or not more and len(pending) != 1:
            raise Rejected("ledger_invalid", "Ambiguous production read")
        del pending[:1]
        checksum = hashlib.new("sha1" if len(expected) == 40 else "sha256")
        checksum.update(b"blob " + str(length).encode() + b"\0")
        checksum.update(content)
        if checksum.hexdigest() != expected:
            raise Rejected("ledger_invalid", "Invalid production record identity")
        return bytes(content)

    def blobs(self, mapping: dict[str, str]) -> dict[str, bytes]:
        """Every selected blob, requests pipelined; the stream stays open for the next batch."""
        selected = selected_objects(mapping)
        self.send(b"".join((sha + "\n").encode() for sha in selected.values()))
        found = {path: self.response(sha, more=True) for path, sha in selected.items()}
        if self.pending or self.unsent:
            raise Rejected("ledger_invalid", "Ambiguous production read")
        return found

    def close(self) -> None:
        """End the stream: EOF and exit status belong to its reads, including none.
        Do not accept delayed trailing bytes or a failed Git subprocess."""
        assert self.process is not None
        try:
            self.outgoing.close()
            if self.receive(time.monotonic() + READ_TIMEOUT):
                raise Rejected("ledger_invalid", "Ambiguous production read")
            if self.process.wait(timeout=5):
                raise Rejected("ledger_unavailable", "Production Git operation failed")
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Rejected("ledger_unavailable", "Production authority could not be observed") from exc

    def kill(self) -> None:
        """Release the process whatever state it is in; never raises for a read."""
        self.selector.close()
        process = self.process
        if process is None:
            return
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@contextmanager
def object_reader(
    repository: Path, mapping: dict[str, str], *, ordered: bool = False
) -> Iterator[Callable[[str], bytes]]:
    """Read selected blobs; `ordered` streams every request while reading the
    responses, and accepts reads only in `mapping` order."""
    selected = selected_objects(mapping)
    order = list(selected) if ordered else []
    stream = ObjectStream(repository)
    try:
        stream.send(b"".join((selected[path] + "\n").encode() for path in order))
        consumed = 0

        def read(path: str) -> bytes:
            nonlocal consumed
            expected = selected.get(path)
            if expected is None:
                raise Rejected("ledger_invalid", "Production object was not selected")
            if ordered:
                if consumed == len(order) or order[consumed] != path:
                    raise Rejected("ledger_invalid", "Production object read out of order")
                consumed += 1
            else:
                # A response is fully consumed before the next short request, so
                # neither pipe can fill while waiting on the other pipe.
                stream.send((expected + "\n").encode())
            # Only an ordered read may already hold the next response.
            return stream.response(expected, more=ordered)

        yield read
        if consumed != len(order) or ordered and stream.pending:
            raise Rejected("ledger_invalid", "Production objects were left unread")
        stream.close()
    finally:
        stream.kill()
