"""Find Google Cast receivers on the local network via mDNS (avahi-browse)."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field

SERVICE_TYPE = "_googlecast._tcp"
DEFAULT_CAST_PORT = 8009


class DiscoveryError(RuntimeError):
    """Raised when discovery cannot be performed at all."""


@dataclass(frozen=True)
class Device:
    """A Cast receiver discovered on the LAN."""

    id: str
    name: str
    model: str
    host: str
    port: int = DEFAULT_CAST_PORT
    txt: dict[str, str] = field(default_factory=dict, compare=False, hash=False)

    def matches(self, query: str) -> bool:
        """Case-insensitive substring match against the fields a user might type."""
        q = query.strip().lower()
        if not q:
            return True
        return any(q in value.lower() for value in (self.name, self.model, self.id, self.host))

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "model": self.model,
            "host": self.host,
            "port": self.port,
        }


def unescape_avahi(text: str) -> str:
    """Decode avahi's escaped label format (``\\032`` -> space, ``\\`` escapes the next char)."""
    out = bytearray()
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            if i + 4 <= n and text[i + 1 : i + 4].isdigit():
                out.append(int(text[i + 1 : i + 4]) & 0xFF)
                i += 4
                continue
            out.extend(text[i + 1].encode("utf-8"))
            i += 2
            continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", "replace")


def parse_txt_field(raw: str) -> dict[str, str]:
    """Parse the quoted TXT field of an ``avahi-browse -p`` line into a dict."""
    txt: dict[str, str] = {}
    for token in raw.strip().strip('"').split('" "'):
        key, sep, value = token.partition("=")
        if sep:
            txt[key] = value
    return txt


def parse_avahi_line(line: str) -> Device | None:
    """Parse one ``avahi-browse -rp`` resolve line (``=;...``) for a Cast device."""
    line = line.strip()
    if not line.startswith("="):
        return None
    fields = line.split(";")
    if len(fields) < 10 or fields[2] != "IPv4" or fields[4] != SERVICE_TYPE:
        return None
    txt = parse_txt_field(fields[9])
    try:
        port = int(fields[8])
    except ValueError:
        port = DEFAULT_CAST_PORT
    service_name = unescape_avahi(fields[3])
    return Device(
        id=txt.get("id") or txt.get("deviceid") or service_name,
        name=txt.get("fn") or service_name,
        model=txt.get("md", ""),
        host=fields[7],
        port=port,
        txt=txt,
    )


def discover(timeout: float = 5.0) -> list[Device]:
    """Return Cast devices currently visible via mDNS, sorted by name.

    ``avahi-browse -rpt`` resolves cached records and exits by itself; ``timeout`` is
    only a safety net in case avahi stalls (e.g. daemon not running).
    """
    exe = shutil.which("avahi-browse")
    if exe is None:
        raise DiscoveryError("avahi-browse not found; install avahi-utils or pass --host")
    try:
        proc = subprocess.run(
            [exe, "-rpt", SERVICE_TYPE],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = proc.stdout or ""
        if not output.strip() and proc.returncode not in (0, 1):
            detail = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
            raise DiscoveryError(f"avahi-browse failed: {detail}")
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
    devices: dict[str, Device] = {}
    for line in output.splitlines():
        device = parse_avahi_line(line)
        if device is not None:
            devices.setdefault(device.id, device)
    return sorted(devices.values(), key=lambda d: d.name.lower())


def select_device(devices: list[Device], query: str | None = None) -> Device:
    """Pick one device by optional substring query; raises LookupError with a helpful message."""
    if not devices:
        raise LookupError("no Google Cast devices found on the local network")
    if query:
        matches = [d for d in devices if d.matches(query)]
        if not matches:
            available = ", ".join(f"{d.name!r} ({d.host})" for d in devices)
            raise LookupError(f"no Cast device matches {query!r}; available: {available}")
        exact = [
            d
            for d in matches
            if query.strip().lower() in (d.name.lower(), d.id.lower(), d.host.lower())
        ]
        if len(exact) == 1:
            return exact[0]
        if len(matches) == 1:
            return matches[0]
        listing = ", ".join(f"{d.name!r} ({d.host})" for d in matches)
        raise LookupError(f"{query!r} matches several Cast devices: {listing}; be more specific")
    if len(devices) == 1:
        return devices[0]
    listing = ", ".join(f"{d.name!r} ({d.host})" for d in devices)
    raise LookupError(f"several Cast devices found: {listing}; choose one with --device NAME or --host IP")
