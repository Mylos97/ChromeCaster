"""Screen capture through the xdg-desktop-portal ScreenCast API.

On GNOME Wayland the compositor only hands out screen content via PipeWire, and only
after an explicit user confirmation. The flow is:

    CreateSession -> SelectSources -> Start (picker dialog) -> OpenPipeWireRemote

``Start`` returns one or more stream descriptions (PipeWire node ids);
``OpenPipeWireRemote`` returns a PipeWire remote file descriptor that, together with the
node id, lets ``pipewiresrc`` consume the stream.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gi

gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_INTERFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_INTERFACE = "org.freedesktop.portal.Request"
SESSION_INTERFACE = "org.freedesktop.portal.Session"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"

SOURCE_MONITOR = 1
SOURCE_WINDOW = 2
SOURCE_VIRTUAL = 4
CURSOR_HIDDEN = 1
CURSOR_EMBEDDED = 2
CURSOR_METADATA = 4
PERSIST_UNTIL_REVOKED = 2

# Response codes of org.freedesktop.portal.Request.Response.
RESPONSE_SUCCESS = 0
RESPONSE_CANCELLED = 1

_SOURCE_MASKS = {
    "monitor": SOURCE_MONITOR,
    "window": SOURCE_WINDOW,
    "any": SOURCE_MONITOR | SOURCE_WINDOW,
}


class PortalError(RuntimeError):
    """The ScreenCast portal could not provide a stream."""


class PortalCancelled(PortalError):
    """The user dismissed the screen-sharing dialog."""


@dataclass(frozen=True)
class PortalStream:
    """One PipeWire stream returned by the portal."""

    node_id: int
    size: tuple[int, int] | None = None
    position: tuple[int, int] | None = None
    source_type: int | None = None


def default_token_file() -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "chromecaster" / "portal_restore_token"


def _load_restore_token(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def _save_restore_token(path: Path | None, token: str) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n", encoding="utf-8")
    except OSError as exc:
        log.debug("Could not save portal restore token: %s", exc)


def _request_path(sender: str, token: str) -> str:
    return f"/org/freedesktop/portal/desktop/request/{sender}/{token}"


def parse_streams(results: dict[str, Any]) -> list[PortalStream]:
    """Convert the unpacked ``Start`` results into PortalStream objects."""
    streams: list[PortalStream] = []

    def pair(value: Any) -> tuple[int, int] | None:
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None
        try:
            return int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return None

    for entry in results.get("streams") or []:
        try:
            node_id, props = entry
            node_id = int(node_id)
        except (TypeError, ValueError):
            continue
        props = props if isinstance(props, dict) else {}
        try:
            source_type = int(props["source_type"]) if "source_type" in props else None
        except (TypeError, ValueError):
            source_type = None
        streams.append(
            PortalStream(
                node_id=node_id,
                size=pair(props.get("size")),
                position=pair(props.get("position")),
                source_type=source_type,
            )
        )
    return streams


class ScreenCastSession:
    """An open portal ScreenCast session holding a PipeWire remote fd.

    Keep this object (and its ``fd``) alive for as long as the capture pipeline runs;
    close it to release the PipeWire fd and end the portal session.
    """

    def __init__(self, bus: Gio.DBusConnection) -> None:
        self._bus: Gio.DBusConnection | None = bus
        self.session_handle: str | None = None
        self.streams: list[PortalStream] = []
        self.fd: int | None = None

    @property
    def primary_stream(self) -> PortalStream:
        if not self.streams:
            raise PortalError("portal session has no streams")
        return self.streams[0]

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        bus, self._bus = self._bus, None
        handle, self.session_handle = self.session_handle, None
        if bus is not None and handle:
            try:
                bus.call_sync(
                    PORTAL_BUS_NAME,
                    handle,
                    SESSION_INTERFACE,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
            except GLib.Error as exc:
                log.debug("Closing portal session failed: %s", exc.message)

    def __enter__(self) -> ScreenCastSession:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class ScreenCastPortal:
    """Thin D-Bus client for ``org.freedesktop.portal.ScreenCast``."""

    def __init__(self) -> None:
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            raise PortalError(f"cannot connect to the D-Bus session bus: {exc.message}") from exc
        self._sender = self._bus.get_unique_name().lstrip(":").replace(".", "_")
        self._counter = 0

    def property(self, name: str) -> Any:
        """Read a ScreenCast portal property (e.g. ``version``)."""
        try:
            reply = self._bus.call_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJECT_PATH,
                PROPERTIES_INTERFACE,
                "Get",
                GLib.Variant("(ss)", (SCREENCAST_INTERFACE, name)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
        except GLib.Error as exc:
            raise PortalError(f"ScreenCast portal property {name!r} unavailable: {exc.message}") from exc
        return reply.unpack()[0]

    def _next_token(self, prefix: str = "chromecaster") -> str:
        self._counter += 1
        return f"{prefix}{os.getpid()}_{self._counter}"

    def _request(self, method: str, build_parameters: Any, *, timeout: float) -> dict[str, Any]:
        """Call a portal request method and wait for its ``Response`` signal."""
        token = self._next_token()
        request_path = _request_path(self._sender, token)
        state: dict[str, Any] = {}
        loop = GLib.MainLoop()

        def on_response(_conn: Any, _sender: str, _path: str, _iface: str, _signal: str, params: GLib.Variant) -> None:
            code, results = params.unpack()
            state["code"] = code
            state["results"] = results
            loop.quit()

        def on_timeout() -> bool:
            state["timeout"] = True
            state["timed_out"] = True
            loop.quit()
            return GLib.SOURCE_REMOVE

        subscription = self._bus.signal_subscribe(
            PORTAL_BUS_NAME,
            REQUEST_INTERFACE,
            "Response",
            request_path,
            None,
            Gio.DBusSignalFlags.NONE,
            on_response,
        )
        timeout_id = GLib.timeout_add(int(timeout * 1000), on_timeout)
        try:
            parameters = build_parameters(token)
            self._bus.call_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJECT_PATH,
                SCREENCAST_INTERFACE,
                method,
                parameters,
                None,
                Gio.DBusCallFlags.NONE,
                int(timeout * 1000),
                None,
            )
            if "code" not in state and not state.get("timeout"):
                loop.run()
        except GLib.Error as exc:
            raise PortalError(f"portal call {method} failed: {exc.message}") from exc
        finally:
            if not state.get("timed_out"):
                GLib.source_remove(timeout_id)
            self._bus.signal_unsubscribe(subscription)

        if state.get("timeout"):
            raise PortalError(f"timed out waiting for the portal to answer {method}")
        code = state.get("code")
        if code == RESPONSE_CANCELLED:
            raise PortalCancelled("screen sharing was cancelled")
        if code != RESPONSE_SUCCESS:
            raise PortalError(f"portal request {method} failed with response code {code}")
        results = state.get("results") or {}
        return results if isinstance(results, dict) else {}

    def create_session(self) -> str:
        session_token = self._next_token("chromecaster_session") + "s"

        def parameters(token: str) -> GLib.Variant:
            return GLib.Variant(
                "(a{sv})",
                (
                    {
                        "handle_token": GLib.Variant("s", token),
                        "session_handle_token": GLib.Variant("s", session_token),
                    },
                ),
            )

        results = self._request("CreateSession", parameters, timeout=30.0)
        session_handle = results.get("session_handle")
        if not isinstance(session_handle, str):
            raise PortalError("portal did not return a session handle")
        return session_handle

    def select_sources(
        self,
        session_handle: str,
        *,
        types: int,
        cursor_mode: int,
        persist_mode: int = 0,
        restore_token: str | None = None,
    ) -> None:
        options: dict[str, GLib.Variant] = {
            "types": GLib.Variant("u", types),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", cursor_mode),
        }
        if persist_mode:
            options["persist_mode"] = GLib.Variant("u", persist_mode)
        if restore_token:
            options["restore_token"] = GLib.Variant("s", restore_token)

        def parameters(token: str) -> GLib.Variant:
            return GLib.Variant("(oa{sv})", (session_handle, {**options, "handle_token": GLib.Variant("s", token)}))

        self._request("SelectSources", parameters, timeout=30.0)

    def start(self, session_handle: str, *, timeout: float = 300.0) -> dict[str, Any]:
        def parameters(token: str) -> GLib.Variant:
            return GLib.Variant("(osa{sv})", (session_handle, "", {"handle_token": GLib.Variant("s", token)}))

        return self._request("Start", parameters, timeout=timeout)

    def open_pipewire_remote(self, session_handle: str) -> int:
        try:
            reply, fd_list = self._bus.call_with_unix_fd_list_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJECT_PATH,
                SCREENCAST_INTERFACE,
                "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (session_handle, {})),
                GLib.VariantType("(h)"),
                Gio.DBusCallFlags.NONE,
                10000,
                None,
                None,
            )
        except GLib.Error as exc:
            raise PortalError(f"OpenPipeWireRemote failed: {exc.message}") from exc
        index = reply.unpack()[0]
        fd = fd_list.get(index)  # returns a dup'ed descriptor owned by us
        return int(fd)


def open_screencast(
    *,
    source: str = "monitor",
    remember: bool = True,
    token_file: Path | None = None,
    timeout: float = 300.0,
) -> ScreenCastSession:
    """Open a ScreenCast session; ``Start`` shows the desktop's share dialog."""
    requested = _SOURCE_MASKS.get(source)
    if requested is None:
        raise ValueError(f"unknown source kind {source!r}")

    portal = ScreenCastPortal()
    version = int(portal.property("version") or 0)
    available_types = int(portal.property("AvailableSourceTypes") or 0)
    available_cursors = int(portal.property("AvailableCursorModes") or 0)
    log.debug(
        "ScreenCast portal version=%s types=0x%x cursor_modes=0x%x",
        version,
        available_types,
        available_cursors,
    )
    types = requested & available_types
    if types == 0:
        raise PortalError(
            f"requested source {source!r} is not supported by the portal "
            f"(available source types mask: 0x{available_types:x})"
        )
    cursor_mode = CURSOR_EMBEDDED if available_cursors & CURSOR_EMBEDDED else CURSOR_HIDDEN

    token_path = token_file if token_file is not None else default_token_file()
    persist_mode = 0
    restore_token = None
    if remember and version >= 4:
        persist_mode = PERSIST_UNTIL_REVOKED
        restore_token = _load_restore_token(token_path)

    session = ScreenCastSession(portal._bus)
    try:
        session.session_handle = portal.create_session()
        portal.select_sources(
            session.session_handle,
            types=types,
            cursor_mode=cursor_mode,
            persist_mode=persist_mode,
            restore_token=restore_token,
        )
        results = portal.start(session.session_handle, timeout=timeout)
        streams = parse_streams(results)
        if not streams:
            raise PortalError("the portal returned no streams")
        session.streams = streams
        new_token = results.get("restore_token")
        if remember and isinstance(new_token, str) and new_token:
            _save_restore_token(token_path, new_token)
        session.fd = portal.open_pipewire_remote(session.session_handle)
        return session
    except Exception:
        session.close()
        raise
