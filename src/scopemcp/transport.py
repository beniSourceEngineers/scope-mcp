"""Byte-level connections to an instrument.

Two implementations:

* :class:`VisaTransport` - anything PyVISA can open: USB-TMC (``USB0::...::INSTR``),
  VXI-11 (``TCPIP0::1.2.3.4::inst0::INSTR``), HiSLIP (``TCPIP0::1.2.3.4::hislip0::INSTR``),
  raw sockets (``TCPIP0::1.2.3.4::5025::SOCKET``). Needs ``pyvisa`` (+ ``pyvisa-py``
  if no NI/Keysight/Tek VISA is installed).
* :class:`SocketTransport` - plain TCP SCPI socket, no dependencies. Useful for
  Tektronix (port 4000) and LeCroy MAUI scopes in "TCPIP (VXI-11)"/LXI or socket mode.

Drivers only talk to the :class:`Transport` protocol, so tests use a fake.
"""

from __future__ import annotations

import re
import socket
from typing import Optional, Protocol, runtime_checkable


class TransportError(IOError):
    pass


@runtime_checkable
class Transport(Protocol):
    resource: str

    def write(self, cmd: str) -> None: ...

    def query(self, cmd: str) -> str: ...

    def query_binary(self, cmd: str) -> bytes:
        """Send ``cmd`` and return the payload of an IEEE 488.2 definite-length block."""
        ...

    def set_timeout(self, seconds: float) -> None: ...

    def close(self) -> None: ...


def parse_ieee_block(data: bytes) -> bytes:
    """Strip an IEEE 488.2 ``#<n><len><payload>`` header (tolerates leading junk)."""
    idx = data.find(b"#")
    if idx < 0:
        raise TransportError("no IEEE 488.2 block header in response")
    n = int(chr(data[idx + 1]))
    if n == 0:  # indefinite length: payload runs to the terminator
        return data[idx + 2 :].rstrip(b"\n")
    length = int(data[idx + 2 : idx + 2 + n])
    start = idx + 2 + n
    payload = data[start : start + length]
    if len(payload) != length:
        raise TransportError(f"block truncated: expected {length} bytes, got {len(payload)}")
    return payload


class VisaTransport:
    def __init__(self, resource: str, timeout: float = 10.0, backend: Optional[str] = None):
        try:
            import pyvisa
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise TransportError(
                "pyvisa is not installed: run `uv sync --extra pyvisa-py`"
            ) from exc
        self.resource = resource
        self.timeout = timeout
        rm = pyvisa.ResourceManager(backend) if backend else pyvisa.ResourceManager()
        self._inst = rm.open_resource(resource)
        self._inst.timeout = int(timeout * 1000)
        self._inst.read_termination = "\n"
        self._inst.write_termination = "\n"
        if resource.upper().endswith("::SOCKET"):
            # raw sockets need explicit termination handling
            self._inst.read_termination = "\n"

    def write(self, cmd: str) -> None:
        self._inst.write(cmd)

    def query(self, cmd: str) -> str:
        return self._inst.query(cmd).strip()

    def query_binary(self, cmd: str) -> bytes:
        # read without termination char: binary payloads may contain 0x0A
        self._inst.write(cmd)
        return parse_ieee_block(self.read_raw())

    def read_raw(self) -> bytes:
        """Read one complete raw response (up to the END indicator), no block parsing.

        Optional extension of the :class:`Transport` protocol, used for instruments
        that send files as raw bytes (e.g. Tektronix ``FILESystem:READFile``). The
        termination character is disabled for this read so binary data containing
        ``\\n`` is not cut short.
        """
        rt = self._inst.read_termination
        self._inst.read_termination = None
        try:
            return bytes(self._inst.read_raw())
        finally:
            self._inst.read_termination = rt

    def write_raw(self, data: bytes) -> None:
        """Send raw bytes (e.g. a command with a binary IEEE block), no termination added."""
        self._inst.write_raw(data)

    def set_timeout(self, seconds: float) -> None:
        self.timeout = seconds
        self._inst.timeout = int(seconds * 1000)

    def close(self) -> None:
        self._inst.close()


class SocketTransport:
    """Raw TCP SCPI socket (``host:port``)."""

    def __init__(self, host: str, port: int, timeout: float = 10.0):
        self.resource = f"{host}:{port}"
        self.timeout = timeout
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._buf = b""
        # a binary block is followed by a terminator that may arrive in a later TCP
        # segment than the payload; drop it before the next response is read
        self._skip_term = False

    def _drop_pending_term(self) -> None:
        if not self._skip_term:
            return
        if not self._buf:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise TransportError("connection closed by instrument")
            self._buf = chunk
        self._skip_term = False
        if self._buf.startswith(b"\r\n"):
            self._buf = self._buf[2:]
        elif self._buf.startswith(b"\n"):
            self._buf = self._buf[1:]

    def write(self, cmd: str) -> None:
        self._sock.sendall(cmd.encode("ascii") + b"\n")

    def _read_line(self) -> bytes:
        while b"\n" not in self._buf:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise TransportError("connection closed by instrument")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise TransportError("connection closed by instrument")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def query(self, cmd: str) -> str:
        self.write(cmd)
        self._drop_pending_term()
        return self._read_line().decode("ascii", errors="replace").strip()

    def query_binary(self, cmd: str) -> bytes:
        self.write(cmd)
        self._skip_term = False  # a stray terminator is skipped by the '#' search below
        # find '#'
        while True:
            c = self._read_exact(1)
            if c == b"#":
                break
        n = int(self._read_exact(1).decode())
        if n == 0:
            return self._read_line()
        length = int(self._read_exact(n).decode())
        payload = self._read_exact(length)
        # swallow the trailing terminator: now if it is already buffered, otherwise
        # before the next line read (it may still be in flight)
        if self._buf.startswith(b"\n"):
            self._buf = self._buf[1:]
        else:
            self._skip_term = True
        return payload

    def read_raw(self, idle: float = 0.5) -> bytes:
        """Read a raw response with no length header (optional protocol extension).

        A raw socket has no end-of-message marker, so this blocks for the first data
        (normal timeout) and then reads until the instrument has been silent for
        ``idle`` seconds. Callers should validate/trim the payload themselves.
        """
        self._skip_term = False
        data = self._buf
        self._buf = b""
        old = self._sock.gettimeout()
        try:
            if not data:
                chunk = self._sock.recv(65536)
                if not chunk:
                    raise TransportError("connection closed by instrument")
                data += chunk
            self._sock.settimeout(idle)
            while True:
                try:
                    chunk = self._sock.recv(65536)
                except (socket.timeout, TimeoutError):
                    break
                if not chunk:
                    break
                data += chunk
        finally:
            self._sock.settimeout(old)
        return data

    def write_raw(self, data: bytes) -> None:
        """Send raw bytes (e.g. a command with a binary IEEE block), no termination added."""
        self._sock.sendall(data)

    def set_timeout(self, seconds: float) -> None:
        self.timeout = seconds
        self._sock.settimeout(seconds)

    def close(self) -> None:
        self._sock.close()


def open_transport(resource: str, timeout: float = 10.0) -> Transport:
    """Open a transport from a resource string.

    * ``"192.168.1.20:4000"`` or ``"socket://192.168.1.20:4000"`` -> :class:`SocketTransport`
    * ``"TCPIP0::192.168.1.20::4000::SOCKET"`` -> :class:`SocketTransport` as well: a VISA
      SOCKET session has no END indicator, so raw (termination-less) reads of binary
      data through VISA only stop at the timeout and fail
    * anything else (``USB0::...``, ``TCPIP0::...``) -> :class:`VisaTransport`
    """
    r = resource.strip()
    if r.lower().startswith("socket://"):
        r = r[len("socket://") :]
        host, _, port = r.rpartition(":")
        return SocketTransport(host, int(port), timeout)
    m = re.fullmatch(r"TCPIP\d*::([^:]+)::(\d+)::SOCKET", r, re.IGNORECASE)
    if m:
        return SocketTransport(m.group(1), int(m.group(2)), timeout)
    if "::" not in r and r.count(":") == 1:
        host, _, port = r.partition(":")
        if port.isdigit():
            return SocketTransport(host, int(port), timeout)
    return VisaTransport(r, timeout)
