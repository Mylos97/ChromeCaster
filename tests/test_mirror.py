import time
import unittest

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

from unittest import mock

from chromecaster.cli import build_parser, cmd_mirror
from chromecaster.mirror import (
    MirrorOptions,
    MirrorRunError,
    apply_audio_limits,
    apply_receiver_limits,
    choose_output_size,
    format_stats_line,
)
from chromecaster.pipeline import (
    MirrorPipeline,
    MirrorPipelineConfig,
    PipelineError,
    build_pipeline_description,
    default_monitor_source,
    find_h264_encoder,
    has_h264_idr,
    is_keyframe,
)
from chromecaster.streaming import SenderStats


def has_element(name: str) -> bool:
    return Gst.Registry.get().find_feature(name, Gst.ElementFactory.__gtype__) is not None


class OutputSizeTests(unittest.TestCase):
    def test_default_uses_1080p_and_respects_explicit_height(self) -> None:
        self.assertEqual(choose_output_size((3840, 2160)), (1920, 1080))
        self.assertEqual(choose_output_size((3840, 2160), height=2160), (3840, 2160))
        self.assertEqual(choose_output_size(None), (1920, 1080))

    def test_height_follows_source_aspect_ratio(self) -> None:
        self.assertEqual(choose_output_size((1920, 1080), height=1080), (1920, 1080))
        self.assertEqual(choose_output_size((2560, 1440), height=720), (1280, 720))
        self.assertEqual(choose_output_size((1600, 900), height=1080), (1920, 1080))
        self.assertEqual(choose_output_size((1920, 1200), height=1080), (1728, 1080))
        self.assertEqual(choose_output_size((1080, 1920), height=1080), (608, 1080))

    def test_unknown_source_size_assumes_16_9(self) -> None:
        self.assertEqual(choose_output_size(None, height=1080), (1920, 1080))
        self.assertEqual(choose_output_size((0, 0), height=720), (1280, 720))

    def test_explicit_width(self) -> None:
        self.assertEqual(choose_output_size((1920, 1200), width=1280), (1280, 800))
        self.assertEqual(choose_output_size((1920, 1080), width=1280, height=720), (1280, 720))
        # Both given: used as-is (videoscale adds borders if proportions differ).
        self.assertEqual(choose_output_size((1080, 1920), width=1280, height=720), (1280, 720))

    def test_rounds_to_even_numbers(self) -> None:
        self.assertEqual(choose_output_size((1920, 1080), height=1079), (1920, 1080))
        self.assertEqual(choose_output_size((1000, 1001), width=641), (642, 642))
        width, height = choose_output_size((1366, 768), height=1080)
        self.assertEqual(width % 2, 0)
        self.assertEqual(height % 2, 0)

    def test_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            choose_output_size((1920, 1080), height=0)
        with self.assertRaises(ValueError):
            choose_output_size((1920, 1080), width=-1, height=1080)


class ReceiverLimitTests(unittest.TestCase):
    def test_no_constraints_or_unrelated_kinds(self) -> None:
        self.assertEqual(apply_receiver_limits(1920, 1080, 6000, None), (1920, 1080, 6000))
        self.assertEqual(apply_receiver_limits(1920, 1080, 6000, {}), (1920, 1080, 6000))
        self.assertEqual(
            apply_receiver_limits(1920, 1080, 6000, {"audio": {"maxBitRate": 128000}}),
            (1920, 1080, 6000),
        )

    def test_caps_bitrate_and_dimensions(self) -> None:
        constraints = {"video": {"maxBitRate": 4_500_000, "maxDimensions": {"width": 1280, "height": 720}}}
        self.assertEqual(apply_receiver_limits(1920, 1080, 6000, constraints), (1280, 720, 4500))

    def test_dimension_cap_preserves_aspect_ratio(self) -> None:
        constraints = {"video": {"maxDimensions": {"width": 1600, "height": 1200}}}
        width, height, bitrate = apply_receiver_limits(1920, 1080, 6000, constraints)
        self.assertEqual(width, 1600)
        self.assertEqual(height, 900)
        self.assertEqual(bitrate, 6000)

    def test_limits_never_increase_values(self) -> None:
        constraints = {"video": {"maxBitRate": 20_000_000, "maxDimensions": {"width": 3840, "height": 2160}}}
        self.assertEqual(apply_receiver_limits(1920, 1080, 6000, constraints), (1920, 1080, 6000))

    def test_audio_limit(self) -> None:
        self.assertEqual(apply_audio_limits(128, None), 128)
        self.assertEqual(apply_audio_limits(128, {}), 128)
        self.assertEqual(apply_audio_limits(128, {"video": {"maxBitRate": 1_000_000}}), 128)
        self.assertEqual(apply_audio_limits(128, {"audio": {"maxBitRate": 96_000}}), 96)
        self.assertEqual(apply_audio_limits(64, {"audio": {"maxBitRate": 256_000}}), 64)


class OptionsTests(unittest.TestCase):
    def test_defaults_validate(self) -> None:
        options = MirrorOptions()
        options.validate()
        self.assertEqual(options.bitrate_kbps, 12000)
        self.assertTrue(options.include_audio)
        self.assertEqual(options.audio_bitrate_kbps, 128)
        self.assertEqual(options.audio_codec, "opus")
        self.assertIsNone(options.audio_monitor)

    def test_invalid_values(self) -> None:
        for kwargs in (
            {"fps": 0},
            {"width": -1},
            {"height": 0},
            {"bitrate_kbps": 0},
            {"audio_bitrate_kbps": 0},
            {"audio_codec": "unknown"},
            {"delay_ms": 10},
            {"delay_ms": 10000},
            {"stats_interval": 0},
            {"duration": 0},
            {"timeout": 0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(MirrorRunError):
                    MirrorOptions(**kwargs).validate()

    def test_format_stats_line(self) -> None:
        line = format_stats_line(SenderStats(frames_sent=30, keyframes_sent=2, packets_sent=99))
        self.assertTrue(line.startswith("[stats] frames=30 keyframes=2"))
        self.assertIn("packets=99", line)
        audio_line = format_stats_line(
            SenderStats(frames_sent=100, packets_sent=100), prefix="[stats audio]", show_keyframes=False
        )
        self.assertTrue(audio_line.startswith("[stats audio] frames=100 dropped="))
        self.assertNotIn("keyframes=", audio_line)


class KeyframeDetectionTests(unittest.TestCase):
    IDR_FRAME = (
        b"\x00\x00\x00\x01\x09\xf0"  # AUD
        b"\x00\x00\x00\x01\x67\x42\xc0\x1f"  # SPS
        b"\x00\x00\x00\x01\x68\xce\x3c\x80"  # PPS
        b"\x00\x00\x00\x01\x65\x88\x84"  # IDR slice
    )
    DELTA_FRAME = b"\x00\x00\x00\x01\x09\xf0\x00\x00\x00\x01\x61\xe0\x00\x40"

    def test_has_h264_idr(self) -> None:
        self.assertTrue(has_h264_idr(self.IDR_FRAME))
        self.assertFalse(has_h264_idr(self.DELTA_FRAME))
        self.assertFalse(has_h264_idr(b"\x00\x00\x01"))
        self.assertFalse(has_h264_idr(b""))
        # Three-byte start codes are recognised too.
        self.assertTrue(has_h264_idr(b"\x00\x00\x01\x65\x88"))

    def test_is_keyframe(self) -> None:
        self.assertTrue(is_keyframe(self.IDR_FRAME, delta_unit_flag=False))
        self.assertFalse(is_keyframe(self.IDR_FRAME, delta_unit_flag=True))
        self.assertFalse(is_keyframe(self.DELTA_FRAME, delta_unit_flag=False))
        self.assertFalse(is_keyframe(self.DELTA_FRAME, delta_unit_flag=True))
        # Without Annex B start codes the GStreamer flag is the only signal available.
        self.assertTrue(is_keyframe(b"not-annex-b", delta_unit_flag=False))
        self.assertFalse(is_keyframe(b"not-annex-b", delta_unit_flag=True))


class PipelineConfigTests(unittest.TestCase):
    def test_quality_focused_defaults(self) -> None:
        config = MirrorPipelineConfig(width=1280, height=720, test_pattern=True)
        self.assertEqual(config.bitrate_kbps, 12000)
        description = build_pipeline_description(config, "openh264enc")
        self.assertIn("openh264enc bitrate=12000000", description)
        self.assertIn("complexity=medium", description)

    def test_odd_dimensions_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MirrorPipelineConfig(width=1921, height=1080, test_pattern=True)
        with self.assertRaises(ValueError):
            MirrorPipelineConfig(width=1920, height=1079, test_pattern=True)

    def test_portal_source_requires_fd_and_node(self) -> None:
        with self.assertRaises(ValueError):
            MirrorPipelineConfig(width=1280, height=720, test_pattern=False)
        config = MirrorPipelineConfig(width=1280, height=720, portal_fd=7, portal_node=42)
        description = build_pipeline_description(config, "openh264enc")
        self.assertIn("pipewiresrc fd=7 path=42", description)
        self.assertIn("openh264enc", description)
        self.assertNotIn("opusenc", description)

    def test_audio_requires_source_or_test_pattern(self) -> None:
        with self.assertRaises(ValueError):
            MirrorPipelineConfig(width=1280, height=720, portal_fd=7, portal_node=42, audio=True)
        with self.assertRaises(ValueError):
            MirrorPipelineConfig(
                width=1280, height=720, test_pattern=True, audio=True, audio_bitrate_kbps=0
            )
        config = MirrorPipelineConfig(width=1280, height=720, portal_fd=7, portal_node=42, audio=True, audio_source="mon")
        self.assertIn("pulsesrc device=\"mon\"", build_pipeline_description(config, "openh264enc"))

    def test_audio_test_source_description(self) -> None:
        config = MirrorPipelineConfig(
            width=640,
            height=360,
            test_pattern=True,
            audio=True,
            audio_bitrate_kbps=96,
        )
        description = build_pipeline_description(config, "openh264enc")
        for fragment in (
            "audiotestsrc is-live=true do-timestamp=true wave=sine freq=440 volume=0.8",
            "audioconvert ! audioresample",
            "audio/x-raw,format=S16LE,rate=48000,channels=2",
            "opusenc bitrate=96000 frame-size=20",
            "queue leaky=downstream max-size-buffers=8 max-size-bytes=0 max-size-time=0",
            "appsink name=asink sync=false emit-signals=true max-buffers=50 drop=true",
        ):
            self.assertIn(fragment, description)
        # Both branches are separate chains of the same pipeline description.
        self.assertIn("name=vsink", description)
        self.assertIn("name=asink", description)

    def test_aac_pipeline_uses_adts_output(self) -> None:
        if not has_element("voaacenc"):
            self.skipTest("voaacenc is not installed")
        config = MirrorPipelineConfig(
            width=640,
            height=360,
            test_pattern=True,
            audio=True,
            audio_codec="aac",
        )
        description = build_pipeline_description(config, "openh264enc")
        self.assertIn("voaacenc bitrate=128000", description)
        self.assertIn("stream-format=adts", description)

    @unittest.skipUnless(has_element("voaacenc"), "voaacenc is not installed")
    def test_aac_pipeline_emits_adts_audio_frames(self) -> None:
        config = MirrorPipelineConfig(
            width=640,
            height=360,
            test_pattern=True,
            audio=True,
            audio_codec="aac",
        )
        audio: list[tuple[int, bytes]] = []
        pipeline = MirrorPipeline(
            config,
            on_frame=lambda _data, _pts, _key: None,
            on_audio_frame=lambda data, pts: audio.append((pts, data)),
        )
        try:
            pipeline.start()
            deadline = time.monotonic() + 5.0
            while len(audio) < 3 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(len(audio), 3)
            for _pts, data in audio[:3]:
                self.assertEqual(data[0], 0xFF)
                self.assertEqual(data[1] & 0xF6, 0xF0)
                self.assertEqual((data[2] >> 6) & 0x3, 1)
                self.assertEqual((data[2] >> 2) & 0xF, 3)
                channels = ((data[2] & 0x1) << 2) | (data[3] >> 6)
                self.assertEqual(channels, 2)
                frame_length = ((data[3] & 0x3) << 11) | (data[4] << 3) | (data[5] >> 5)
                self.assertEqual(frame_length, len(data))
        finally:
            pipeline.stop()

    def test_audio_source_device_is_quoted(self) -> None:
        config = MirrorPipelineConfig(
            width=640,
            height=360,
            portal_fd=3,
            portal_node=9,
            audio=True,
            audio_source='odd "sink" name\\with',
        )
        description = build_pipeline_description(config, "openh264enc")
        self.assertIn('pulsesrc device="odd \\"sink\\" name\\\\with" do-timestamp=true', description)
        self.assertIn("buffer-time=40000 latency-time=10000", description)

    def test_description_contains_required_elements(self) -> None:
        config = MirrorPipelineConfig(width=1280, height=720, fps=30, bitrate_kbps=4000, test_pattern=True)
        description = build_pipeline_description(config, "openh264enc")
        for fragment in (
            "videotestsrc is-live=true do-timestamp=true",
            "clockoverlay",
            "queue leaky=downstream",
            "videoscale add-borders=true",
            "width=1280,height=720",
            "videorate ! video/x-raw,framerate=30/1",
            "openh264enc bitrate=4000000",
            "usage-type=screen complexity=medium",
            "h264parse config-interval=-1",
            "appsink name=vsink",
        ):
            self.assertIn(fragment, description)

    @unittest.skipUnless(has_element("x264enc"), "x264enc not installed")
    def test_x264_description(self) -> None:
        config = MirrorPipelineConfig(width=640, height=360, bitrate_kbps=1500, test_pattern=True)
        self.assertEqual(find_h264_encoder("x264"), "x264enc")
        description = build_pipeline_description(config, "x264enc")
        self.assertIn("x264enc tune=zerolatency speed-preset=veryfast", description)
        self.assertIn("bitrate=1500", description)

    def test_unknown_or_missing_encoder(self) -> None:
        with self.assertRaises(PipelineError):
            find_h264_encoder("nvenc")
        with self.assertRaises(PipelineError):
            build_pipeline_description(
                MirrorPipelineConfig(width=640, height=360, test_pattern=True), "bogusenc"
            )


class MonitorSourceTests(unittest.TestCase):
    class Result:
        def __init__(self, returncode: int, stdout: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout

    def test_get_default_sink(self) -> None:
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            return self.Result(0, "alsa_output.pci.analog-stereo\n")

        self.assertEqual(
            default_monitor_source(run=run), "alsa_output.pci.analog-stereo.monitor"
        )
        self.assertEqual(calls, [["pactl", "get-default-sink"]])

    def test_falls_back_to_pactl_info(self) -> None:
        def run(args, **kwargs):
            if args == ["pactl", "get-default-sink"]:
                return self.Result(1)
            return self.Result(0, "Server Name: pulseaudio\nDefault Sink: bluez_output.headset\nDefault Source: x\n")

        self.assertEqual(default_monitor_source(run=run), "bluez_output.headset.monitor")

    def test_already_monitor_and_failures(self) -> None:
        self.assertEqual(
            default_monitor_source(run=lambda args, **kw: self.Result(0, "foo.monitor\n")),
            "foo.monitor",
        )
        self.assertIsNone(default_monitor_source(run=lambda args, **kw: self.Result(1)))
        self.assertIsNone(default_monitor_source(run=lambda args, **kw: self.Result(0, "Default Source: mic\n")))

        def missing(args, **kwargs):
            raise FileNotFoundError("pactl")

        self.assertIsNone(default_monitor_source(run=missing))

        def timeout(args, **kwargs):
            raise __import__("subprocess").SubprocessError("timeout")

        self.assertIsNone(default_monitor_source(run=timeout))


class PipelineTests(unittest.TestCase):
    def test_encoder_resolution_matches_installed_elements(self) -> None:
        if has_element("x264enc"):
            self.assertEqual(find_h264_encoder("x264"), "x264enc")
            self.assertEqual(find_h264_encoder("auto"), "x264enc")
        elif has_element("openh264enc"):
            self.assertEqual(find_h264_encoder("auto"), "openh264enc")
        if has_element("openh264enc"):
            self.assertEqual(find_h264_encoder("openh264"), "openh264enc")

    @unittest.skipUnless(has_element("openh264enc"), "openh264enc not installed")
    def test_synthetic_pipeline_delivers_keyframes_and_respects_keyframe_request(self) -> None:
        config = MirrorPipelineConfig(
            width=320,
            height=180,
            fps=30,
            bitrate_kbps=400,
            encoder="openh264",
            test_pattern=True,
            gop_seconds=10.0,
        )
        frames: list[tuple[bytes, int, bool]] = []
        pipeline = MirrorPipeline(config, on_frame=lambda data, pts, key: frames.append((data, pts, key)))
        try:
            pipeline.start()

            def wait_for(count: int, timeout: float = 5.0) -> bool:
                deadline = time.monotonic() + timeout
                while len(frames) < count and time.monotonic() < deadline:
                    time.sleep(0.02)
                return len(frames) >= count

            self.assertTrue(wait_for(15), f"only got {len(frames)} frames")
            first_data, first_pts, first_key = frames[0]
            self.assertTrue(first_key)
            self.assertTrue(has_h264_idr(first_data))
            self.assertGreaterEqual(first_pts, 0)
            self.assertTrue(any(not key for _data, _pts, key in frames[1:]))
            self.assertEqual([key for _data, _pts, key in frames[1:15]], [False] * 14)
            pts_values = [pts for _data, pts, _key in frames]
            self.assertEqual(pts_values, sorted(pts_values))

            # With a 10 s GOP, the only way to get another keyframe is our request.
            before = len(frames)
            self.assertTrue(pipeline.request_keyframe())
            self.assertTrue(wait_for(before + 5), "pipeline stalled after keyframe request")
            new_frames = frames[before:]
            self.assertTrue(any(key for _data, _pts, key in new_frames))
            key_index = next(i for i, (_d, _p, key) in enumerate(new_frames) if key)
            self.assertLess(key_index, 3, "keyframe should arrive promptly after the request")

            # Rate limiting: a second immediate request is ignored.
            self.assertFalse(pipeline.request_keyframe())

            running_ns, wall = pipeline.clock()
            self.assertGreater(running_ns, 0)
            self.assertGreater(wall, 1_600_000_000)
        finally:
            pipeline.stop()

    @unittest.skipUnless(has_element("openh264enc") and has_element("opusenc"), "encoders not installed")
    def test_synthetic_pipeline_delivers_audio_and_video_on_one_clock(self) -> None:
        config = MirrorPipelineConfig(
            width=320,
            height=180,
            fps=30,
            bitrate_kbps=400,
            encoder="openh264",
            test_pattern=True,
            gop_seconds=10.0,
            audio=True,
            audio_bitrate_kbps=64,
        )
        video: list[tuple[int, bool]] = []
        audio: list[tuple[int, bytes]] = []
        pipeline = MirrorPipeline(
            config,
            on_frame=lambda data, pts, key: video.append((pts, key)),
            on_audio_frame=lambda data, pts: audio.append((pts, data)),
        )
        try:
            pipeline.start()
            deadline = time.monotonic() + 5.0
            while (len(video) < 15 or len(audio) < 50) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(len(video), 15, f"only got {len(video)} video frames")
            self.assertGreaterEqual(len(audio), 50, f"only got {len(audio)} audio frames")
            self.assertIsNotNone(pipeline.audio_sink)

            # 20 ms Opus frames: audio arrives faster than 30 fps video.
            self.assertGreater(len(audio), len(video))
            audio_pts = [pts for pts, _data in audio]
            self.assertEqual(audio_pts, sorted(audio_pts))
            deltas = [b - a for a, b in zip(audio_pts, audio_pts[1:])]
            self.assertTrue(all(0 < delta <= 40_000_000 for delta in deltas), deltas[:10])
            self.assertTrue(all(len(data) > 0 for _pts, data in audio))
            # Typical 64 kbps 20 ms Opus packets are ~160 bytes; allow generous headroom.
            self.assertTrue(all(len(data) <= 400 for _pts, data in audio))

            # Both branches share the pipeline running-time timeline.
            self.assertLess(abs(audio_pts[0] - video[0][0]), 200_000_000)
            self.assertGreater(max(audio_pts), max(pts for pts, _key in video))

            # Video keyframe requests still work alongside the audio branch.
            before = len(video)
            self.assertTrue(pipeline.request_keyframe())
            deadline = time.monotonic() + 3.0
            while len(video) < before + 5 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(any(key for _pts, key in video[before:]))
        finally:
            pipeline.stop()


class CliParserTests(unittest.TestCase):
    def test_mirror_defaults(self) -> None:
        args = build_parser().parse_args(["mirror", "-d", "Living Room"])
        self.assertEqual(args.command, "mirror")
        self.assertEqual(args.device, "Living Room")
        self.assertEqual(args.fps, 30)
        self.assertIsNone(args.height)
        self.assertEqual(args.width, 0)
        self.assertEqual(args.bitrate, 12000)
        self.assertEqual(args.delay, 150)
        self.assertEqual(args.encoder, "auto")
        self.assertEqual(args.source, "monitor")
        self.assertFalse(args.no_audio)
        self.assertEqual(args.audio_bitrate, 128)
        self.assertIsNone(args.audio_monitor)
        self.assertFalse(args.test)
        self.assertFalse(args.stats)
        self.assertIsNone(args.duration)
        self.assertFalse(getattr(args, "verbose", False))

    def test_mirror_options_and_global_verbose(self) -> None:
        args = build_parser().parse_args(
            [
                "-v",
                "mirror",
                "--host",
                "192.168.1.50",
                "--test",
                "--duration",
                "5",
                "--fps",
                "60",
                "--height",
                "720",
                "--bitrate",
                "3000",
                "--delay",
                "80",
                "--encoder",
                "x264",
                "--stats",
                "--stats-interval",
                "1",
                "--no-audio",
                "--audio-bitrate",
                "96",
                "--audio-codec",
                "aac",
                "--audio-monitor",
                "custom.monitor",
            ]
        )
        self.assertTrue(args.verbose)
        self.assertEqual(args.host, "192.168.1.50")
        self.assertTrue(args.test)
        self.assertEqual(args.duration, 5.0)
        self.assertEqual((args.fps, args.height, args.bitrate, args.delay), (60, 720, 3000, 80))
        self.assertEqual(args.encoder, "x264")
        self.assertTrue(args.stats)
        self.assertEqual(args.stats_interval, 1.0)
        self.assertTrue(args.no_audio)
        self.assertEqual(args.audio_bitrate, 96)
        self.assertEqual(args.audio_codec, "aac")
        self.assertEqual(args.audio_monitor, "custom.monitor")

    def test_verbose_after_subcommand(self) -> None:
        args = build_parser().parse_args(["mirror", "--host", "10.0.0.1", "-v"])
        self.assertTrue(args.verbose)

    def test_cmd_mirror_maps_audio_options(self) -> None:
        args = build_parser().parse_args(
            [
                "mirror",
                "--host",
                "192.0.2.10",
                "--no-audio",
                "--audio-bitrate",
                "96",
                "--audio-codec",
                "aac",
                "--audio-monitor",
                "sink.monitor",
                "--test",
            ]
        )
        with mock.patch("chromecaster.mirror.run_mirror", return_value=0) as run:
            self.assertEqual(cmd_mirror(args), 0)
        device, options = run.call_args.args
        self.assertEqual(device.host, "192.0.2.10")
        self.assertFalse(options.include_audio)
        self.assertEqual(options.audio_bitrate_kbps, 96)
        self.assertEqual(options.audio_codec, "aac")
        self.assertEqual(options.audio_monitor, "sink.monitor")
        self.assertTrue(options.test_pattern)


if __name__ == "__main__":
    unittest.main()
