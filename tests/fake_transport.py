"""Scripted transport for driver unit tests: records writes, answers queries from a dict."""

from __future__ import annotations

import re
from typing import Callable, Union

Answer = Union[str, bytes, Callable[[str], Union[str, bytes]]]


class FakeTransport:
    def __init__(self, idn: str, answers: dict[str, Answer] | None = None):
        self.resource = "fake"
        self.idn = idn
        self.answers: dict[str, Answer] = {"*IDN?": idn, "*OPC?": "1", **(answers or {})}
        self.log: list[str] = []  # every write and query, in order
        self.closed = False

    def _answer(self, cmd: str):
        if cmd in self.answers:
            a = self.answers[cmd]
        else:
            # regex keys, e.g. r"re:CH\d:SCA\?"
            for k, a in self.answers.items():
                if k.startswith("re:") and re.fullmatch(k[3:], cmd):
                    break
            else:
                raise KeyError(f"FakeTransport: no scripted answer for {cmd!r}")
        return a(cmd) if callable(a) else a

    def write(self, cmd: str) -> None:
        self.log.append(cmd)

    def query(self, cmd: str) -> str:
        self.log.append(cmd)
        a = self._answer(cmd)
        return a.decode() if isinstance(a, bytes) else str(a)

    def query_binary(self, cmd: str) -> bytes:
        self.log.append(cmd)
        a = self._answer(cmd)
        return a if isinstance(a, bytes) else a.encode()

    def read_raw(self) -> bytes:
        """Raw read: answered from ``answers`` keyed by the last command written."""
        last = self.log[-1] if self.log else ""
        self.log.append("<read_raw>")
        a = self._answer(last)
        return a if isinstance(a, bytes) else a.encode()

    def set_timeout(self, seconds: float) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def writes(self) -> list[str]:
        return [c for c in self.log if not c.rstrip().endswith("?")]
