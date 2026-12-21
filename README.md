# ChromeCaster

Low-latency mirroring of a Linux desktop to Google Cast devices (Chromecast, Google TV,
Android TV), using the **Cast Streaming** protocol — the same one Chrome's "Cast screen"
uses — instead of the buffered Default Media Receiver (HLS), which adds several seconds of
delay.

Status: **milestone 3 in progress** — video mirroring works and the receiver acknowledges
audio packets, but audible playback has not been verified and is currently reported silent.
The implementation uses xdg-desktop-portal ScreenCast → PipeWire video + PulseAudio/PipeWire
sink monitor → one GStreamer pipeline (H.264 video, Opus by default or optional AAC-LC audio
on a shared running-time clock) → Cast RTP packetization + AES-128-CTR → UDP, with per-stream RTCP feedback,
retransmission, Sender Reports and clean STOP.

## How it works

```
GNOME Shell / compositor                    default audio output sink
        │  xdg-desktop-portal ScreenCast            │  monitor source
        │  (D-Bus) → PipeWire fd + node             │  (pactl / PulseAudio)
        ▼                                           ▼
pipewiresrc → scale/convert → videorate     pulsesrc → audioconvert/resample
        → openh264enc (or x264enc)                  → opusenc (20 ms frames)
        │  Annex B access units, PTS                │  Opus packets, PTS
        └─────────────── same pipeline, shared running-time clock ───────────────┘
                                │
                                ▼
video CastStreamSender (SSRC #1, 90 kHz)   audio CastStreamSender (SSRC #2, 48 kHz)
        │  Cast RTP header + negotiated playout-delay extension + AES-128-CTR payload → UDP to TV:udpPort
        ▲
        └── RTCP receiver feedback per SSRC (CAST checkpoint/NACK, PLI)
            + Sender Reports for both streams every 100 ms
        │
mDNS (_googlecast._tcp)
        │
        ▼
Cast v2 over TLS :8009  ──►  LAUNCH app 0F5096E8 (mirroring receiver)
                             OFFER  (audio + H.264 video, keys, target delay)
                             ANSWER (chosen streams, UDP port, display info)
```

Cast Streaming keeps latency low and audio/video in sync: both branches live in one
GStreamer pipeline and timestamp their buffers on the same running-time clock. RTCP
Sender Reports map each stream's RTP clock (90 kHz video, 48 kHz audio) to the same
wall-clock time, so the receiver can play frames and encoded audio packets at the negotiated
target delay. The adaptive playout-delay extension is offered per stream and included in
packets only when the receiver confirms support in its ANSWER. Lost packets reported by the TV are retransmitted from a short history;
keyframe requests (PLI) and startup go through the encoder's force-key-unit event. Audio
frames are independent Opus packets: they are marked as keyframes, never wait for an
acknowledgement or keyframe, and use the same Cast packet path as video.
Chrome's Cast mirroring sender uses the legacy RTP payload types on every receiver:
audio 127 and video 96.

## Requirements

- Linux with `avahi-browse` (`sudo apt install avahi-utils`)
- PulseAudio or PipeWire-Pulse with `pactl` (`pulseaudio-utils`) to find the monitor
  source of the default output sink
- Python 3.10+ with PyGObject (`python3-gi`) and `cryptography` (`python3-cryptography`)
- GStreamer 1.20+ (`gir1.2-gstreamer-1.0`, `gstreamer1.0-tools`,
  `gstreamer1.0-plugins-base` for `opusenc`, `gstreamer1.0-plugins-good` for `pulsesrc`,
  `gstreamer1.0-plugins-bad` for `openh264enc`; `gstreamer1.0-plugins-ugly` for `x264enc`)
- Wayland desktop with `xdg-desktop-portal` + a ScreenCast backend (tested with GNOME 42
  and `xdg-desktop-portal-gnome`) and PipeWire; the first mirror run shows the desktop's
  share dialog

The venv is built from `/usr/bin/python3` with `--system-site-packages` so PyGObject and
the GStreamer bindings come from the distribution:

```sh
/usr/bin/python3 -m venv --system-site-packages .venv
.venv/bin/pip install -U "setuptools>=68" wheel
.venv/bin/pip install -e . --no-build-isolation --no-deps
```

## Usage

```sh
.venv/bin/chromecaster list                          # find Cast devices on the LAN
.venv/bin/chromecaster status -d "Living Room"       # receiver status (volume, running apps)
.venv/bin/chromecaster handshake -d "Living Room"    # OFFER → ANSWER check (no media)
.venv/bin/chromecaster mirror -d "Living Room"       # mirror the desktop + system audio
```

`mirror` opens a ScreenCast session (approve the dialog on first use; the selection is
remembered via a restore token in `~/.config/chromecaster/portal_restore_token`), locates
the monitor source of the default audio output sink (`pactl get-default-sink`), launches
the TV's mirroring receiver, negotiates the selected audio codec + H.264 video, and streams until
Ctrl+C. Audio is captured from the default sink monitor, so whatever plays on the
default audio output is what the TV receives. If the TV rejects the selected codec or no monitor source
is found, it warns and continues video-only. It stops the app on the TV, closes the
portal session and stops the pipeline on exit. If the mirroring app is closed on the TV,
the local session ends too.

```sh
# synthetic test pattern with clock overlays and a continuous 440 Hz audio tone
# (no portal dialog; use this to verify that the TV actually plays stream audio)
.venv/bin/chromecaster mirror -d "Living Room" --test

# live stats (separate [video] / [audio] lines) every 2 s, stop automatically after 10 s
.venv/bin/chromecaster mirror -d "Living Room" --stats --stats-interval 2 --duration 10

# force AAC-LC ADTS if Opus is accepted but not audible (requires voaacenc)
.venv/bin/chromecaster mirror -d "Living Room" --audio-codec aac

# video only
.venv/bin/chromecaster mirror -d "Living Room" --no-audio

# 720p30, 3 Mbps, software x264, lower target delay, 96 kbps audio
.venv/bin/chromecaster mirror -d "Living Room" --height 720 --fps 30 --bitrate 3000 --delay 100 --encoder x264 --audio-bitrate 96

# 720p30 with audio captured from a specific monitor source
.venv/bin/chromecaster mirror -d "Living Room" --height 720 --audio-monitor alsa_output.pci-0000_00_1f.3.analog-stereo.monitor

# debug logging incl. every RTCP feedback message, skip discovery
.venv/bin/chromecaster -v mirror --host 192.168.1.50
```

Selected options for `mirror`:

| Option | Default | Meaning |
|---|---|---|
| `--fps N` | `30` | capture/encode frame rate |
| `--height N` / `--width N` | `1080` / auto | encoded size; with only `--width` the height follows the source aspect ratio; odd sizes round up to even |
| `--bitrate KBPS` | `12000` | maximum video bitrate |
| `--delay MS` | `150` | target playout delay sent in the OFFER |
| `--encoder auto\|openh264\|x264` | `auto` | H.264 encoder (auto prefers `x264enc`, falls back to `openh264enc`) |
| `--source monitor\|window\|any` | `monitor` | what the portal offers to share |
| `--no-audio` | audio on | stream video only |
| `--audio-codec opus\|aac` | `opus` | audio codec; AAC-LC uses ADTS framing |
| `--audio-bitrate KBPS` | `128` | audio stereo bitrate (clamped to receiver constraints) |
| `--audio-monitor DEVICE` | default sink monitor | PulseAudio/PipeWire monitor source to capture |
| `--test` | off | use a synthetic video pattern and continuous 440 Hz audio tone instead of desktop + system audio |
| `--stats` / `--stats-interval SECONDS` | off / `5` | periodic transfer statistics (video and audio) |
| `--duration SECONDS` | unlimited | stop automatically (useful for tests) |
| `--timeout SECONDS` | `20` | Cast launch/OFFER timeout |
| `-v` / `--verbose` | off | debug logging (pipeline description, RTCP feedback, TV messages) |

The mirror defaults balance desktop sharpness and Wi-Fi reliability: 1080p, up to 12 Mbps,
and x264's `veryfast` preset when available (OpenH264 medium-complexity fallback). To try
higher resolution on a capable TV/network, set `--height` explicitly, e.g.
`--height 2160 --bitrate 20000`; this can increase packet loss and make audio stutter.
Repeated packet loss is now capped at two retransmissions per packet to prevent retries
from overwhelming a congested receiver. Use `--stats` to see the negotiated resolution,
bitrate and retransmission counts.

`handshake` remains available for inspecting negotiation without sending media
(`--codec`, `--width`/`--height`, `--no-audio`, `--keep`, ...).

## Verified on the development machine

Ubuntu 22.04, GNOME 42 on Wayland, Intel i7-8550U, `Living Room TV` (Chromecast, display
reported as 3840×2160 @ 60 fps, H.264 accepted, VP8 rejected):

- **Portal capture, 1080p30, 20 s:** 599 frames at 30 fps, 2.08 MB payload, receiver
  checkpoint 598 (every frame acknowledged), 0 frames dropped, 10 keyframes (2 s GOP),
  8 NACK entries retransmitted, 0 PLIs, 786 RTCP feedback packets. TV returned to idle
  after STOP.
- **Test pattern, 1080p30, 6 s:** 29.8 fps, 582 kbps, receiver feedback echoed
  `delay=150ms`, checkpoint 177 of 179 frames sent, no PLIs.
- Receiver feedback arrives roughly every 25 ms and includes NACKs for Wi-Fi packet loss;
  the sender retransmits from its frame history and the stream recovers without keyframe
  requests.
- **Test pattern with audio, 1080p30, 8 s:** TV accepted Opus 128 kbps stereo +
  H.264 (`sendIndexes=[0, 1]`); video 239 frames (29.9 fps), 526 kbps, checkpoint
  237/239; audio 800 frames (100.0 frames/s for 10 ms Opus packets), 128 kbps, checkpoint
  795/800; audio receiver feedback worked (864 Cast feedback messages, 37 NACK entries,
  16 retransmits) with 0 frames dropped and 0 PLIs on either stream. These transport
  acknowledgements do not establish that the receiver decoded or played the audio.
- **Portal capture + real system audio, 1080p30, 10 s:** audio captured from
  `alsa_output.pci-0000_00_1f.3.analog-stereo.monitor` while playing audible test beeps
  into the default sink; video 298 frames (29.8 fps), 1.03 MB payload (867 kbps), 0
  dropped, 4 retransmits, checkpoint 297/298; audio 993 frames (127 kbps, 0.15 MB), 0
  dropped, 14 retransmits, checkpoint 992/993, 1075 feedback messages; 0 PLIs on either
  stream; TV returned to idle after STOP.
- **Test-mode audio:** the audio branch emits a continuous 440 Hz sine tone, making
  playback easy to hear during Cast audio diagnostics; both branches are timestamped on
  the same running-time clock and each stream sends Sender Reports on the shared wall-clock
  timeline.
- **Latency:** the receiver plays out at the negotiated `targetDelay` (150 ms default).
  A short 80 ms test-pattern run also echoed `delay=80ms` and held 29.7 fps with 2 NACKs
  retransmitted and no PLIs. End-to-end glass-to-glass latency has not been measured with
  a camera yet; the `--test` clock overlay/tone and `--delay` allow eyeballing and tuning
  (expect the target delay plus encode, network and TV decode/render time, in the
  ~150–300 ms range; lowering `--delay` too far risks stutter on lossy Wi-Fi).

Current limitations: audio is captured from the monitor of the default output sink (so
system audio must be playing on that sink, and the laptop's own speakers are not muted);
software encoders only (VA-API/hardware encode is M4); and the ScreenCast portal choice
is a single stream.

## Tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```

103 tests cover the CastMessage protobuf codec, `avahi-browse` parsing, device selection,
offer construction and the OFFER/ANSWER state machine, AES-128-CTR vectors and frame IVs,
RTP/Cast packetization, fragmentation, ACK/NACK/PLI handling, RTCP parsing, UDP loopback
transport and multi-stream feedback dispatch, video and audio sender framing (48 kHz
audio clock, audio keyframes/reference IDs, audio framing never gated on ACKs, NACK
retransmission), H.264 keyframe detection, default-sink monitor discovery, GStreamer
pipeline descriptions, a live synthetic video+audio pipeline on one shared clock
(including keyframe requests), portal result parsing, restore tokens, size/bitrate limit
selection and the CLI parser.

## Layout

```
chromecaster/
  cli.py           list / status / handshake / mirror commands
  discovery.py     mDNS discovery via avahi-browse
  cast_channel.py  TLS Cast v2 channel, CastMessage codec, heartbeat
  mirroring.py     Cast Streaming offers, OFFER/ANSWER negotiation, receiver limits
  portal.py        xdg-desktop-portal ScreenCast client (PipeWire fd + node)
  pipeline.py      combined H.264 + Opus GStreamer pipeline, monitor discovery, shared clock
  mirror.py        mirror session orchestration (CLI mirror → video+audio streaming)
  streaming/
    crypto.py      AES-128-CTR frame cipher, NTP timestamps
    sender.py      RTP/Cast packetizer for video/audio, sender reports, retransmit history
    transport.py   UDP transport, RTCP feedback/PLI parser, per-SSRC dispatch thread
tests/
```

## Roadmap

- **M1 — Handshake spike (done):** discover device, launch mirroring receiver, OFFER/ANSWER.
- **M2 — Video-only mirror (done):** ScreenCast portal → PipeWire → GStreamer H.264 →
  Cast RTP + AES-CTR + UDP; RTCP ACK/NACK/PLI, retransmission and keyframe restart.
- **M3 — Audio + A/V sync (in progress):** Opus capture from the default sink monitor in the same
  GStreamer pipeline, shared running-time clock, per-stream Sender Reports, audio RTCP
  feedback dispatch, playout-delay tuning, synthetic audio/video test pattern.
- **M4 — Robustness:** hardware encoders (VA-API), wider NACK/PLI/CST2 handling, Wi-Fi
  loss tuning, latency measurement tooling, CLI polish.
