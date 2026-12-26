"""上传前素材规格自动修复测试：时长 <4s、码率 <516kbps、分辨率/比例、超长裁剪。"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.workers_py import upload_plan as up  # noqa: E402

FFMPEG = up._ffmpeg_lookup()


def _gen(dst: Path, args: list[str]) -> None:
    r = subprocess.run([FFMPEG, "-y", *args, str(dst)], capture_output=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", "ignore")[-300:])


@unittest.skipUnless(FFMPEG, "本机未安装 ffmpeg，跳过真实转码测试")
class UploadSpecPreprocessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="jl_spec_test_"))
        # 540x960(低分辨率) + 2s(时长不足) + 极低码率
        cls.short_lowres = cls.tmp / "short_lowres.mp4"
        _gen(cls.short_lowres, [
            "-f", "lavfi", "-i", "testsrc=size=540x960:rate=12:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-crf", "35",
        ])
        # 720x1280(分辨率合规) + 5s + 极低码率
        cls.lowbitrate = cls.tmp / "lowbitrate.mp4"
        _gen(cls.lowbitrate, [
            "-f", "lavfi", "-i", "color=c=black:size=720x1280:rate=12:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-crf", "40",
        ])
        # 720x1280 + 7s(用于裁剪)
        cls.long_video = cls.tmp / "long.mp4"
        _gen(cls.long_video, [
            "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=12:duration=7",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-b:v", "3000k",
        ])
        # 720x1280 + 2s + 音频：时长不足时需同时补齐音轨，避免平台判时长不合规
        cls.short_audio = cls.tmp / "short_audio.mp4"
        _gen(cls.short_audio, [
            "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=12:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-b:v", "1200k",
            "-c:a", "aac", "-b:a", "128k", "-shortest",
        ])
        # 720x1280 + 6s + 约 600kbps：高于平台硬性 516kbps 但低于安全阈值，也要重编码
        cls.mid_bitrate = cls.tmp / "mid_bitrate.mp4"
        _gen(cls.mid_bitrate, [
            "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=12:duration=6",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-b:v", "600k",
        ])

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_short_and_lowres_fixed_resolution_duration_bitrate(self) -> None:
        out, note, err = up._prepare_upload_source(self.short_lowres)
        self.assertEqual(err, "")
        self.assertIsNotNone(out)
        self.assertNotEqual(str(out), str(self.short_lowres))
        self.assertEqual(up._mp4_frame_size(str(out)), (720, 1280))
        dur = up._mp4_duration(str(out))
        self.assertGreaterEqual(dur, 4.0)
        self.assertLessEqual(dur, 300.0)
        self.assertGreaterEqual(up._effective_bitrate_kbps(out, dur), up.SPEC_MIN_KBPS)
        self.assertIn("时长", note)

    def test_low_bitrate_reencoded_above_minimum(self) -> None:
        before = up._effective_bitrate_kbps(
            self.lowbitrate, up._mp4_duration(str(self.lowbitrate)))
        self.assertLess(before, up.SPEC_MIN_KBPS)
        out, note, err = up._prepare_upload_source(self.lowbitrate)
        self.assertEqual(err, "")
        self.assertIsNotNone(out)
        self.assertEqual(up._mp4_frame_size(str(out)), (720, 1280))
        dur = up._mp4_duration(str(out))
        self.assertGreaterEqual(up._effective_bitrate_kbps(out, dur), up.SPEC_MIN_KBPS)
        self.assertIn("码率", note)
        # 产物已合规：二次处理不应重复转码
        out2, note2, err2 = up._prepare_upload_source(out)
        self.assertEqual(err2, "")
        self.assertEqual(str(out2), str(out))
        self.assertEqual(note2, "")

    def test_mid_bitrate_below_safety_threshold_reenconded(self) -> None:
        # 安全阈值高于平台下限：临界码率视频也要重编码到 1500kbps CBR
        out, note, err = up._prepare_upload_source(self.mid_bitrate)
        self.assertEqual(err, "")
        self.assertIsNotNone(out)
        self.assertNotEqual(str(out), str(self.mid_bitrate))
        meta = up._probe_media_meta(out)
        self.assertGreaterEqual(float(meta.get("video_kbps") or 0), up.SPEC_SAFE_MIN_KBPS)
        self.assertIn("码率", note)

    def test_unknown_bitrate_triggers_reencode(self) -> None:
        from unittest import mock
        orig = up._probe_media_meta

        def fake(path):
            m = orig(path)
            if str(path) == str(self.long_video):
                m = dict(m)
                m["video_kbps"] = 0  # 模拟 ffmpeg 读不到视频流码率
            return m

        with mock.patch.object(up, "_probe_media_meta", side_effect=fake):
            out, note, err = up._prepare_upload_source(self.long_video)
        self.assertEqual(err, "")
        self.assertIsNotNone(out)
        self.assertNotEqual(str(out), str(self.long_video))
        self.assertIn("码率", note)

    def test_short_with_audio_pads_audio_too(self) -> None:
        out, note, err = up._prepare_upload_source(self.short_audio)
        self.assertEqual(err, "")
        self.assertIsNotNone(out)
        meta = up._probe_media_meta(out)
        self.assertGreaterEqual(float(meta.get("duration") or 0), 4.0)
        self.assertTrue(meta.get("has_audio"))
        self.assertIn("时长", note)
        # 产物保持原文件名，平台侧素材名不变
        self.assertEqual(out.name, self.short_audio.name)

    def test_overlong_trimmed_to_limit(self) -> None:
        old = up.SPEC_MAX_SECONDS
        up.SPEC_MAX_SECONDS = 6.5  # 临时上限 6.5s → 裁剪到 4.5s（仍满足 ≥4s）
        try:
            out, note, err = up._prepare_upload_source(self.long_video)
        finally:
            up.SPEC_MAX_SECONDS = old
        self.assertEqual(err, "")
        self.assertIsNotNone(out)
        dur = up._mp4_duration(str(out))
        self.assertLessEqual(dur, 6.6)
        self.assertGreaterEqual(dur, 4.0)
        self.assertIn("裁剪", note)


if __name__ == "__main__":
    unittest.main()
