"""Command line interface for ChromeCaster."""

from __future__ import annotations

import argparse
import json
import logging
import ssl
import sys
import time
from typing import Any, Sequence

from . import __version__, mirroring
from .cast_channel import NS_RECEIVER, RECEIVER_ID, CastChannel
from .discovery import DEFAULT_CAST_PORT, Device, DiscoveryError, discover, select_device
from .mirroring import (
    MIRRORING_APP_ID,
    MirrorRejected,
    MirroringError,
    build_offers,
    describe_session,
    negotiate,
    stop_mirroring,
)

log = logging.getLogger("chromecaster")


class CliError(Exception):
    """User-facing error that should end the command with exit code 1."""


def _add_device_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("device selection")
    group.add_argument(
        "-d",
        "--device",
        metavar="QUERY",
        help="pick a device by name, model, id or address (case-insensitive substring)",
    )
    group.add_argument("--host", metavar="IP", help="skip mDNS discovery and connect to this address")
    group.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help=f"Cast port for --host (default {DEFAULT_CAST_PORT})",
    )
    group.add_argument(
        "--discover-timeout",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="mDNS discovery timeout (default 5)",
    )


def _add_verbose_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="enable debug logging on stderr",
    )


def _resolve_device(args: argparse.Namespace) -> Device:
    if args.host:
        return Device(
            id=f"host:{args.host}",
            name=args.host,
            model="",
            host=args.host,
            port=args.port or DEFAULT_CAST_PORT,
        )
    try:
        devices = discover(timeout=args.discover_timeout)
        return select_device(devices, args.device)
    except (DiscoveryError, LookupError) as exc:
        raise CliError(str(exc)) from exc


def cmd_list(args: argparse.Namespace) -> int:
    try:
        devices = discover(timeout=args.discover_timeout)
    except DiscoveryError as exc:
        raise CliError(str(exc)) from exc
    if args.json:
        print(json.dumps([d.to_dict() for d in devices], indent=2))
        return 0 if devices else 1
    if not devices:
        print("No Google Cast devices found on the local network.", file=sys.stderr)
        return 1
    rows = [("Name", "Model", "Address", "Port", "ID")]
    rows += [(d.name, d.model or "-", d.host, str(d.port), d.id) for d in devices]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    device = _resolve_device(args)
    try:
        with CastChannel(device.host, device.port) as channel:
            channel.send(RECEIVER_ID, NS_RECEIVER, {"type": "GET_STATUS"}, request_id=True)
            message = channel.wait_for(
                lambda m: m.namespace == NS_RECEIVER and m.type == "RECEIVER_STATUS",
                timeout=10.0,
            )
    except ConnectionError as exc:
        raise CliError(str(exc)) from exc
    if message is None:
        raise CliError("the device did not answer GET_STATUS")
    if args.json:
        print(json.dumps(message.payload, indent=2))
        return 0
    status = message.payload.get("status") or {}
    print(f"Device: {device.name} ({device.host}:{device.port})")
    volume = status.get("volume") or {}
    print(f"Volume: {volume.get('level', '?')} (muted={volume.get('muted', False)})")
    apps = status.get("applications") or []
    if not apps:
        print("Running apps: none")
    for app in apps:
        print(
            f"Running app: {app.get('displayName', '?')} "
            f"(appId={app.get('appId')}, sessionId={app.get('sessionId')}, "
            f"transportId={app.get('transportId')})"
        )
    return 0


def _pump_until_interrupt(channel: CastChannel, verbose: bool) -> None:
    """Keep a mirroring session alive until Ctrl+C or until the TV closes it."""
    print("Mirroring session is open. Press Ctrl+C to stop.", flush=True)
    try:
        while True:
            message = channel.recv(1.0)
            if message is not None and verbose:
                print(
                    f"TV -> {message.source_id} [{message.namespace}] "
                    f"{json.dumps(message.payload, sort_keys=True)}",
                    file=sys.stderr,
                )
    except KeyboardInterrupt:
        print()
    except ConnectionError as exc:
        print(f"\n{exc}")


def cmd_handshake(args: argparse.Namespace) -> int:
    """Milestone 1: launch the mirroring receiver, OFFER, print and validate ANSWER."""
    device = _resolve_device(args)
    codecs = ("h264", "vp8") if args.codec == "auto" else (args.codec,)
    offers = build_offers(
        fps=args.fps,
        width=args.width,
        height=args.height,
        bitrate_kbps=args.bitrate,
        delay_ms=args.delay,
        codecs=codecs,
        include_audio=not args.no_audio,
    )
    print(f"Target: {device.name} ({device.host}:{device.port})")

    channel = CastChannel(device.host, device.port)
    session: mirroring.MirrorSession | None = None
    try:
        channel.connect()
        session = negotiate(channel, offers, timeout=args.timeout)
        print(
            f"Mirroring receiver launched: appId={MIRRORING_APP_ID}, "
            f"sessionId={session.session_id}, transportId={session.transport_id}"
        )
        print("\nANSWER:")
        print(json.dumps(session.response, indent=2))
        print()
        print(describe_session(session, offers))
        if args.keep:
            _pump_until_interrupt(channel, args.verbose)
        else:
            time.sleep(args.linger)
        return 0
    except MirrorRejected as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ConnectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except MirroringError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if session is not None:
            try:
                confirmed = stop_mirroring(channel, session.session_id, timeout=5.0)
            except (ConnectionError, OSError, ssl.SSLError) as exc:
                log.debug("Could not stop mirroring app cleanly: %s", exc)
            else:
                if confirmed:
                    print("Mirroring receiver stopped on TV.")
                else:
                    print("Sent STOP to the TV, but it did not confirm before the timeout.")
        channel.close()


def cmd_mirror(args: argparse.Namespace) -> int:
    """Milestone 2: video-only desktop mirroring over Cast Streaming."""
    from .mirror import MirrorOptions, run_mirror

    device = _resolve_device(args)
    options = MirrorOptions(
        fps=args.fps,
        width=args.width,
        height=args.height,
        bitrate_kbps=args.bitrate,
        delay_ms=args.delay,
        encoder=args.encoder,
        source=args.source,
        include_audio=not args.no_audio,
        audio_codec=args.audio_codec,
        audio_bitrate_kbps=args.audio_bitrate,
        audio_monitor=args.audio_monitor,
        test_pattern=args.test,
        show_stats=args.stats,
        stats_interval=args.stats_interval,
        duration=args.duration,
        timeout=args.timeout,
        verbose=bool(getattr(args, "verbose", False)),
    )
    return run_mirror(device, options)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chromecaster",
        description="Low-latency Linux desktop mirroring to Google Cast devices.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_verbose_option(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="list Google Cast devices on the local network")
    p_list.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p_list.add_argument(
        "--discover-timeout",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="mDNS discovery timeout (default 5)",
    )
    _add_verbose_option(p_list)
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="show the receiver status of a Cast device")
    _add_device_options(p_status)
    p_status.add_argument("--json", action="store_true", help="print the raw RECEIVER_STATUS JSON")
    _add_verbose_option(p_status)
    p_status.set_defaults(func=cmd_status)

    p_handshake = sub.add_parser(
        "handshake",
        help="launch the mirroring receiver and negotiate a Cast Streaming OFFER (milestone 1)",
    )
    _add_device_options(p_handshake)
    p_handshake.add_argument("--fps", type=int, default=30, help="offered frame rate (default 30)")
    p_handshake.add_argument("--width", type=int, default=1920, help="offered video width (default 1920)")
    p_handshake.add_argument("--height", type=int, default=1080, help="offered video height (default 1080)")
    p_handshake.add_argument("--bitrate", type=int, default=6000, metavar="KBPS", help="offered max bitrate (default 6000)")
    p_handshake.add_argument("--delay", type=int, default=150, metavar="MS", help="target playout delay (default 150)")
    p_handshake.add_argument(
        "--codec",
        choices=("auto", "h264", "vp8"),
        default="auto",
        help="video codec(s) to offer (default: h264 and vp8)",
    )
    p_handshake.add_argument("--no-audio", action="store_true", help="offer video only")
    p_handshake.add_argument(
        "--keep",
        action="store_true",
        help="leave the mirroring session open until Ctrl+C instead of stopping it",
    )
    p_handshake.add_argument(
        "--linger",
        type=float,
        default=0.5,
        metavar="SECONDS",
        help="how long to leave the mirroring screen up before stopping it (default 0.5)",
    )
    p_handshake.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        metavar="SECONDS",
        help="negotiation timeout (default 20)",
    )
    _add_verbose_option(p_handshake)
    p_handshake.set_defaults(func=cmd_handshake)

    p_mirror = sub.add_parser(
        "mirror",
        help="mirror the desktop with system audio using Cast Streaming",
        description=(
            "Mirror the desktop to a Cast device. Opens the desktop's screen sharing "
            "dialog, then streams H.264 video and the selected audio codec (captured "
            "from the default output monitor) over Cast Streaming."
        ),
    )
    _add_device_options(p_mirror)
    p_mirror.add_argument("--fps", type=int, default=30, help="frame rate (default 30)")
    p_mirror.add_argument(
        "--height",
        type=int,
        default=None,
        help=(
            "encoded video height (default 1080; width follows source aspect ratio; "
            "if only --width is given, height follows the source aspect ratio)"
        ),
    )
    p_mirror.add_argument(
        "--width",
        type=int,
        default=0,
        help="encoded video width (default 0 = automatic from source aspect ratio)",
    )
    p_mirror.add_argument(
        "--bitrate",
        type=int,
        default=12000,
        metavar="KBPS",
        help="maximum video bitrate in kbps (default 12000)",
    )
    p_mirror.add_argument(
        "--delay",
        type=int,
        default=150,
        metavar="MS",
        help="target playout delay in ms; lower is faster (default 150)",
    )
    p_mirror.add_argument(
        "--encoder",
        choices=("auto", "openh264", "x264"),
        default="auto",
        help="H.264 encoder (default: auto, prefers x264enc)",
    )
    p_mirror.add_argument(
        "--source",
        choices=("monitor", "window", "any"),
        default="monitor",
        help="what the portal picker offers (default: monitor)",
    )
    p_mirror.add_argument(
        "--no-audio",
        action="store_true",
        help="stream video only (no system audio)",
    )
    p_mirror.add_argument(
        "--audio-codec",
        choices=("opus", "aac"),
        default="opus",
        help="audio codec (default opus; use aac as a compatibility fallback)",
    )
    p_mirror.add_argument(
        "--audio-bitrate",
        type=int,
        default=128,
        metavar="KBPS",
        help="audio bitrate in kbps (default 128)",
    )
    p_mirror.add_argument(
        "--audio-monitor",
        default=None,
        metavar="DEVICE",
        help=(
            "PulseAudio/PipeWire monitor source to capture audio from "
            "(default: monitor of the default output sink)"
        ),
    )
    p_mirror.add_argument(
        "--test",
        action="store_true",
        help=(
            "stream a synthetic test pattern with a clock and continuous 440 Hz audio tone "
            "instead of the desktop and system audio"
        ),
    )
    p_mirror.add_argument(
        "--stats",
        action="store_true",
        help="print transfer statistics every --stats-interval seconds",
    )
    p_mirror.add_argument(
        "--stats-interval",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="interval between statistics lines (default 5)",
    )
    p_mirror.add_argument(
        "--duration",
        type=float,
        default=None,
        metavar="SECONDS",
        help="stop automatically after this many seconds (mainly for testing)",
    )
    p_mirror.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        metavar="SECONDS",
        help="Cast negotiation timeout (default 20)",
    )
    _add_verbose_option(p_mirror)
    p_mirror.set_defaults(func=cmd_mirror)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if getattr(args, "verbose", False) else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
