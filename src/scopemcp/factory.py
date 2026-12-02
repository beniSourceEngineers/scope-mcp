"""Open a scope by resource string and pick the right driver from ``*IDN?``."""

from __future__ import annotations

from typing import Callable, Optional

from .base import Scope, ScopeError
from .transport import Transport, open_transport

# (predicate on upper-case IDN, driver class loader). First match wins.
_REGISTRY: list[tuple[Callable[[str], bool], Callable[[], type]]] = []


def register_driver(match: Callable[[str], bool], loader: Callable[[], type]) -> None:
    """Register a driver. ``match`` gets the upper-cased ``*IDN?`` string."""
    _REGISTRY.append((match, loader))


def _tek():
    from .drivers.tektronix import TektronixScope

    return TektronixScope


def _tds3000():
    from .drivers.tektronix_tds3000 import TDS3000Scope

    return TDS3000Scope


def _is_tds3000(idn: str) -> bool:
    from .drivers.tektronix_tds3000 import is_tds3000

    parts = idn.split(",")
    return parts[0].strip().startswith("TEKTRONIX") and len(parts) > 1 and is_tds3000(parts[1])


def _lecroy():
    from .drivers.lecroy import LeCroyScope

    return LeCroyScope


def _rigol():
    from .drivers.rigol import RigolScope

    return RigolScope


register_driver(_is_tds3000, _tds3000)  # before the generic Tektronix entry
register_driver(lambda idn: idn.startswith("TEKTRONIX"), _tek)
register_driver(lambda idn: "LECROY" in idn.split(",")[0], _lecroy)
register_driver(lambda idn: idn.split(",")[0].strip().startswith("RIGOL"), _rigol)


def driver_for_idn(idn: str) -> type:
    up = idn.upper()
    for match, loader in _REGISTRY:
        if match(up):
            return loader()
    raise ScopeError(f"no driver for instrument '{idn}'")


def connect(
    resource: str,
    timeout: float = 10.0,
    driver: Optional[str] = None,
    transport: Optional[Transport] = None,
) -> Scope:
    """Connect to a scope.

    ``resource`` examples::

        "sim://"                                   simulator, 4 channels
        "USB0::0x0699::0x0522::C012345::INSTR"     Tektronix over USB-TMC
        "TCPIP0::192.168.1.50::inst0::INSTR"       VXI-11 / LXI
        "TCPIP0::192.168.1.50::hislip0::INSTR"     HiSLIP (Tek 4/5/6 series)
        "192.168.1.50:4000"                        Tektronix raw socket
        "http://192.168.1.55"                      Tektronix TDS3000 e*Scope web interface
        "TCPIP0::192.168.1.60::inst0::INSTR"       LeCroy MAUI (VXI-11/LXI mode)
        "192.168.1.70:5555"                        Rigol raw socket

    ``driver`` forces "tektronix", "lecroy", "rigol" or "simulated" instead of auto-detect.
    """
    if resource.startswith("sim://"):
        from .drivers.simulated import SimulatedScope

        rest = resource[len("sim://") :]
        return SimulatedScope(resource, channels=int(rest) if rest.isdigit() else 4)

    t = transport or open_transport(resource, timeout)
    try:
        idn = t.query("*IDN?")
        if driver:
            name = driver.lower()
            if name == "tektronix" and _is_tds3000(idn.upper()):
                cls = _tds3000()  # same vendor driver name, TDS3000 command dialect
            else:
                cls = {"tektronix": _tek, "lecroy": _lecroy, "rigol": _rigol}[name]()
        else:
            cls = driver_for_idn(idn)
        return cls(t, idn=idn)
    except Exception:
        t.close()
        raise


def list_resources() -> list[str]:
    """VISA resources visible on this PC (needs pyvisa)."""
    try:
        import pyvisa
    except ImportError as exc:
        raise ScopeError("pyvisa is not installed: run `uv sync --extra pyvisa-py`") from exc
    return list(pyvisa.ResourceManager().list_resources())
