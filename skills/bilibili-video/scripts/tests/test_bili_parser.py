"""Offline & synthetic-FFmpeg unit tests for bilibili-parser."""

from __future__ import annotations

import argparse
import io
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
import zlib

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bili_api  # noqa: E402
from bili_api import (  # noqa: E402
    BiliAPIError,
    BiliClient,
    _SafeRedirectHandler,
    format_subtitle_lines,
    format_timestamp,
    get_mixin_key,
    parse_danmaku_xml,
    parse_timestamp,
    resolve_input,
    sign_wbi,
    validate_url_target,
)
import bili_parser  # noqa: E402
import media_tools  # noqa: E402
from media_tools import extract_keyframes, find_ffmpeg, prepare_audio, prepare_video  # noqa: E402


class DummyClient:
    """Offline stub client to test guardrails without hitting network."""

    def get_playurl_dash(self, *args, **kwargs):
        raise AssertionError("Network should not be called when guardrail trips")

    def get_playurl_html5(self, *args, **kwargs):
        raise AssertionError("Network should not be called when guardrail trips")


def _make_synthetic_media(ffmpeg_exe: str, out_video: Path, out_audio: Path, dur_sec: int = 5) -> None:
    subprocess.run(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={dur_sec}:size=320x240:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(out_video),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    subprocess.run(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={dur_sec}",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(out_audio),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )


class TestBiliParserOffline(unittest.TestCase):
    def test_resolve_input_variants(self) -> None:
        r1 = resolve_input("BV1GJ411x7h7", follow_redirect=False)
        self.assertEqual(r1["media_type"], "video")
        self.assertEqual(r1["bvid"], "BV1GJ411x7h7")
        self.assertEqual(r1["page"], 1)

        r2 = resolve_input("av170001", follow_redirect=False)
        self.assertEqual(r2["media_type"], "video")
        self.assertEqual(r2["aid"], 170001)

        r3 = resolve_input(
            "https://www.bilibili.com/video/BV1GJ411x7h7/?p=3&spm_id_from=333.999",
            follow_redirect=False,
        )
        self.assertEqual(r3["bvid"], "BV1GJ411x7h7")
        self.assertEqual(r3["page"], 3)

        r4 = resolve_input(
            "【超棒的视频！】 https://www.bilibili.com/video/BV1xx411c7mX?p=2 快来看看",
            follow_redirect=False,
        )
        self.assertEqual(r4["bvid"], "BV1xx411c7mX")
        self.assertEqual(r4["page"], 2)

        r5 = resolve_input("https://www.bilibili.com/bangumi/play/ep123456", follow_redirect=False)
        self.assertEqual(r5["media_type"], "bangumi")
        self.assertEqual(r5["bangumi_id"], "ep123456")

        with self.assertRaises(ValueError):
            resolve_input("not a bilibili link at all", follow_redirect=False)

    def test_wbi_signing_official_vector(self) -> None:
        img_key = "7cd084941338484aae1ad9425b84077c"
        sub_key = "4932caff0ff746eab6f01bf08b70ac45"
        mixin = get_mixin_key(img_key, sub_key)
        self.assertEqual(mixin, "ea1db124af3c7062474693fa704f4ff8")

        qs = sign_wbi(
            {"foo": "114", "bar": "514", "baz": 1919810},
            img_key=img_key,
            sub_key=sub_key,
            wts=1702204169,
        )
        self.assertEqual(
            qs,
            "bar=514&baz=1919810&foo=114&wts=1702204169&w_rid=6149fdadf571698ca7e6a567265cd0ee",
        )

        qs_special = sign_wbi(
            {"q": "hello (world)!*"},
            img_key=img_key,
            sub_key=sub_key,
            wts=1702204169,
        )
        self.assertTrue(qs_special.startswith("q=hello%20world&wts=1702204169&w_rid="))

    def test_timestamp_helpers(self) -> None:
        self.assertEqual(parse_timestamp("90"), 90.0)
        self.assertEqual(parse_timestamp("01:30"), 90.0)
        self.assertEqual(parse_timestamp("1:02:03"), 3723.0)
        self.assertEqual(format_timestamp(90), "01:30")
        self.assertEqual(format_timestamp(3723), "01:02:03")

        with self.assertRaises(ValueError):
            parse_timestamp("1:2:3:4")
        with self.assertRaises(ValueError):
            parse_timestamp("-5")

    def test_subtitle_formatting_and_danmaku_xml(self) -> None:
        sub_text = format_subtitle_lines(
            [
                {"from": 1.2, "to": 3.5, "content": "大家好"},
                {"from": 4.0, "to": 6.0, "content": ""},
                {"from": 65.4, "to": 68.0, "content": "这是第二段"},
            ]
        )
        self.assertEqual(sub_text, "[00:01] 大家好\n[01:05] 这是第二段")

        xml_str = (
            '<?xml version="1.0" encoding="UTF-8"?><i>'
            '<d p="12.5,1,25,16777215,1700000000,0,abc,1">高能预警</d>'
            '<d p="14.0,1,25,16777215,1700000000,0,def,2">高能预警</d>'
            '<d p="45.0,1,25,16777215,1700000000,0,ghi,3">打卡</d>'
            "</i>"
        )
        compressor = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
        raw_deflate = compressor.compress(xml_str.encode("utf-8")) + compressor.flush()
        dm = parse_danmaku_xml(raw_deflate, duration=60)
        self.assertEqual(dm["total_count"], 3)
        self.assertTrue(any("高能预警" in w["samples"] for w in dm["windows"]))

    def test_video_too_long_guardrail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = prepare_video(
                DummyClient(),
                {"bvid": "BV1GJ411x7h7", "duration": 1800},
                {"page": 1, "cid": 123, "duration": 1800},
                Path(tmp),
                max_video_sec=600,
                force=False,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "VIDEO_TOO_LONG")
            self.assertEqual(res["clip_duration_sec"], 1800)

    def test_extract_keyframes_zero_scene_fallback(self) -> None:
        class _DashClient:
            def get_playurl_dash(self, *args, **kwargs):
                return {
                    "is_preview": False,
                    "timelength": 60000,
                    "videos": [
                        {
                            "height": 480,
                            "codecs": "avc1",
                            "bandwidth": 500000,
                            "urls": ["https://example.com/v.m4s"],
                        }
                    ],
                }

        calls: list[tuple[list[str], bool]] = []

        def _fake_run_ffmpeg(ffmpeg_exe: str, args: list[str], check: bool = True):
            calls.append((args, check))
            out_pattern = Path(args[-1])
            if len(calls) == 1:
                return subprocess.CompletedProcess(args, 234, "", "No filtered frames")
            for idx in range(1, 4):
                (out_pattern.parent / f"raw_{idx:05d}.jpg").write_bytes(b"\xff\xd8\xff\xe0dummy")
            stderr = "pts_time:1.0\npts_time:15.0\npts_time:30.0\n"
            return subprocess.CompletedProcess(args, 0, "", stderr)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(media_tools, "find_ffmpeg", return_value="ffmpeg"),
                mock.patch.object(media_tools, "download_stream", side_effect=lambda urls, dest, **kw: dest),
                mock.patch.object(media_tools, "_probe_duration_with_ffmpeg", return_value=60.0),
                mock.patch.object(media_tools, "_run_ffmpeg", side_effect=_fake_run_ffmpeg),
            ):
                res = extract_keyframes(
                    _DashClient(),
                    {"bvid": "BV1GJ411x7h7", "duration": 60},
                    {"page": 1, "cid": 123, "duration": 60},
                    Path(tmp),
                    max_frames=8,
                )

        self.assertTrue(res["ok"])
        self.assertEqual(res["frame_count"], 3)
        self.assertEqual(res["coverage_status"], "sampled")
        self.assertEqual(res["window_coverage_status"], "full")
        self.assertEqual(res["coverage_mode"], "sampled_keyframes")
        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[0][1])
        self.assertFalse(calls[1][1])
        for args, _ in calls:
            vf = args[args.index("-vf") + 1]
            self.assertIn("format=yuvj420p", vf)
            self.assertIn("select=", vf)
            self.assertIn("-strict", args)
            self.assertEqual(args[args.index("-strict") + 1], "unofficial")

    def test_max_frames_one_no_zero_division(self) -> None:
        class _DashClient:
            def get_playurl_dash(self, *args, **kwargs):
                return {
                    "is_preview": False,
                    "timelength": 60000,
                    "videos": [{"height": 480, "codecs": "avc1", "bandwidth": 500000, "urls": ["https://example.com/v.m4s"]}],
                }

        def _fake_run_ffmpeg(ffmpeg_exe: str, args: list[str], check: bool = True):
            out_pattern = Path(args[-1])
            for idx in range(1, 5):
                (out_pattern.parent / f"raw_{idx:05d}.jpg").write_bytes(b"\xff\xd8\xff\xe0dummy")
            stderr = "pts_time:1.0\npts_time:12.0\npts_time:24.0\npts_time:36.0\n"
            return subprocess.CompletedProcess(args, 0, "", stderr)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(media_tools, "find_ffmpeg", return_value="ffmpeg"),
                mock.patch.object(media_tools, "download_stream", side_effect=lambda urls, dest, **kw: dest),
                mock.patch.object(media_tools, "_probe_duration_with_ffmpeg", return_value=60.0),
                mock.patch.object(media_tools, "_run_ffmpeg", side_effect=_fake_run_ffmpeg),
            ):
                res = extract_keyframes(
                    _DashClient(),
                    {"bvid": "BV1GJ411x7h7", "duration": 60},
                    {"page": 1, "cid": 123, "duration": 60},
                    Path(tmp),
                    max_frames=1,
                )

        self.assertTrue(res["ok"])
        self.assertEqual(res["frame_count"], 1)

    def test_subsecond_cache_keys_and_html5_multisegment(self) -> None:
        class _Html5MultiClient:
            def get_playurl_html5(self, *args, **kwargs):
                return {
                    "is_preview": False,
                    "timelength": 60000,
                    "durl": [
                        {"size": 1000, "length_ms": 30000, "urls": ["https://example.com/1.mp4"]},
                        {"size": 1000, "length_ms": 30000, "urls": ["https://example.com/2.mp4"]},
                    ],
                }

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(media_tools, "find_ffmpeg", return_value=None):
                res = prepare_video(
                    _Html5MultiClient(),
                    {"bvid": "BV1GJ411x7h7", "duration": 60},
                    {"page": 1, "cid": 123, "duration": 60},
                    Path(tmp),
                )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "FFMPEG_REQUIRED")
        self.assertEqual(res["segment_count"], 2)

        # Verify distinct sub-second cache filenames for 0.1-4.1 vs 0.9-4.9
        self.assertNotEqual(
            f"clip_{media_tools._sec_to_ms(0.1)}ms_{media_tools._sec_to_ms(4.1)}ms",
            f"clip_{media_tools._sec_to_ms(0.9)}ms_{media_tools._sec_to_ms(4.9)}ms",
        )

    def test_preview_and_real_ffmpeg_coverage(self) -> None:
        ffmpeg_exe = find_ffmpeg()
        if not ffmpeg_exe:
            self.skipTest("ffmpeg binary not installed")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_video = tmp_path / "src_5s.mp4"
            src_audio = tmp_path / "src_5s.m4a"
            _make_synthetic_media(ffmpeg_exe, src_video, src_audio, dur_sec=5)

            class _PreviewClient:
                def get_playurl_dash(self, *args, **kwargs):
                    return {
                        "is_preview": True,
                        "timelength": 0,
                        "videos": [{"height": 360, "codecs": "avc1", "bandwidth": 300000, "urls": ["https://cdn.bilivideo.com/v.m4s"]}],
                        "audios": [{"id": 30216, "bandwidth": 44000, "urls": ["https://cdn.bilivideo.com/a.m4a"]}],
                    }

            def _fake_download(urls, dest_path: Path, referer: str, timeout: int = 30) -> Path:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_audio if dest_path.suffix == ".m4a" else src_video, dest_path)
                return dest_path

            vcache = tmp_path / "cache_vid"
            with (
                mock.patch.object(media_tools, "download_stream", side_effect=_fake_download),
                mock.patch.object(media_tools, "_should_try_remote_slice", return_value=False),
            ):
                # 1. Request 20-30s on 5s preview stream -> fails cleanly
                res_oob_vid = prepare_video(
                    _PreviewClient(),
                    {"bvid": "BV1preview", "duration": 60},
                    {"page": 1, "cid": 999, "duration": 60},
                    vcache,
                    start="20",
                    end="30",
                )
                self.assertFalse(res_oob_vid["ok"])
                self.assertEqual(res_oob_vid["error_code"], "RANGE_OUT_OF_BOUNDS")
                self.assertTrue(res_oob_vid["is_preview_only"])

                res_oob_frm = extract_keyframes(
                    _PreviewClient(),
                    {"bvid": "BV1preview", "duration": 60},
                    {"page": 1, "cid": 999, "duration": 60},
                    vcache,
                    start="20",
                    end="30",
                )
                self.assertFalse(res_oob_frm["ok"])
                self.assertEqual(res_oob_frm["error_code"], "RANGE_OUT_OF_BOUNDS")

                # 2. Request 1-9s on 5s preview stream -> ok: True, coverage_status: partial
                res_partial = prepare_video(
                    _PreviewClient(),
                    {"bvid": "BV1preview", "duration": 60},
                    {"page": 1, "cid": 999, "duration": 60},
                    vcache,
                    start="1",
                    end="9",
                )
                self.assertTrue(res_partial["ok"])
                self.assertEqual(res_partial["coverage_status"], "partial")
                self.assertTrue(res_partial["is_preview_only"])
                self.assertEqual(res_partial["requested_end_sec"], 9.0)
                self.assertLessEqual(res_partial["actual_end_sec"], 5.5)
                self.assertIn("preview", Path(res_partial["path"]).parts)

                # 3. Subsecond keys 0.1-4.1 vs 0.9-4.9 produce distinct paths
                r_a = prepare_video(
                    _PreviewClient(),
                    {"bvid": "BV1preview", "duration": 60},
                    {"page": 1, "cid": 999, "duration": 60},
                    vcache,
                    start="0.1",
                    end="4.1",
                )
                r_b = prepare_video(
                    _PreviewClient(),
                    {"bvid": "BV1preview", "duration": 60},
                    {"page": 1, "cid": 999, "duration": 60},
                    vcache,
                    start="0.9",
                    end="4.9",
                )
                self.assertNotEqual(r_a["path"], r_b["path"])

                # 4. Partial audio slice 1-3s on 5s stream
                res_aud = prepare_audio(
                    _PreviewClient(),
                    {"bvid": "BV1preview", "duration": 60},
                    {"page": 1, "cid": 999, "duration": 60},
                    vcache,
                    start="1",
                    end="3",
                )
                self.assertTrue(res_aud["ok"])
                self.assertEqual(res_aud["coverage_status"], "full")
                self.assertEqual(res_aud["chunks"][0]["start_sec"], 1)
                self.assertEqual(res_aud["chunks"][0]["end_sec"], 3)

    def test_remote_slice_fallback_to_local(self) -> None:
        ffmpeg_exe = find_ffmpeg()
        if not ffmpeg_exe:
            self.skipTest("ffmpeg binary not installed")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_video = tmp_path / "src_5s.mp4"
            src_audio = tmp_path / "src_5s.m4a"
            _make_synthetic_media(ffmpeg_exe, src_video, src_audio, dur_sec=5)

            class _DashClient:
                def get_playurl_dash(self, *args, **kwargs):
                    return {
                        "is_preview": False,
                        "timelength": 5000,
                        "videos": [{"height": 480, "codecs": "avc1", "bandwidth": 500000, "urls": ["https://cdn.bilivideo.com/v.m4s"]}],
                        "audios": [{"id": 30216, "bandwidth": 44000, "urls": ["https://cdn.bilivideo.com/a.m4a"]}],
                    }

            dl_calls = {"count": 0}

            def _fake_download(urls, dest_path: Path, referer: str, timeout: int = 30) -> Path:
                dl_calls["count"] += 1
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_audio if dest_path.suffix == ".m4a" else src_video, dest_path)
                return dest_path

            real_run = media_tools._run_ffmpeg

            def _fail_remote_then_real(ff_exe: str, args: list[str], check: bool = True):
                if any(isinstance(a, str) and a.startswith("https://") for a in args):
                    raise RuntimeError("Simulated CDN HTTP 403 on range seek")
                return real_run(ff_exe, args, check=check)

            with (
                mock.patch.object(media_tools, "download_stream", side_effect=_fake_download),
                mock.patch.object(media_tools, "_should_try_remote_slice", return_value=True),
                mock.patch.object(media_tools, "_run_ffmpeg", side_effect=_fail_remote_then_real),
            ):
                res = prepare_video(
                    _DashClient(),
                    {"bvid": "BV1fallback", "duration": 5},
                    {"page": 1, "cid": 777, "duration": 5},
                    tmp_path / "vcache",
                    start="00:01",
                    end="00:04",
                    allow_remote_slice=True,
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["download_mode"], "local_cached_track")
            self.assertGreaterEqual(dl_calls["count"], 1)

    def test_inspect_cache_isolation_invalidation_and_source_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_dir = tmp_path / "auth"
            cache_dir = tmp_path / "cache"
            cookies_file = auth_dir / "cookies.json"
            pending_qr = auth_dir / "pending_qr.json"
            session_meta = cache_dir / "session_meta.json"

            with (
                mock.patch.object(bili_api, "AUTH_DIR", auth_dir),
                mock.patch.object(bili_api, "COOKIES_FILE", cookies_file),
                mock.patch.object(bili_api, "PENDING_QR_FILE", pending_qr),
                mock.patch.object(bili_api, "CACHE_DIR", cache_dir),
                mock.patch.object(bili_api, "SESSION_META_FILE", session_meta),
                mock.patch.object(bili_parser, "CACHE_DIR", cache_dir),
                mock.patch.object(bili_parser, "PENDING_QR_FILE", pending_qr),
            ):
                def _fake_video_info(self_client, bvid=None, aid=None):
                    return {
                        "bvid": "BV1testCache",
                        "aid": 1001,
                        "cid": 2002,
                        "title": "Cache Isolation Test",
                        "desc": "desc",
                        "duration": 120,
                        "duration_ts": "02:00",
                        "pubdate": 0,
                        "pic": "",
                        "tname": "Tech",
                        "owner": {"mid": 55, "name": "Tester"},
                        "stat": {"view": 10, "danmaku": 1, "reply": 1, "favorite": 1, "coin": 1, "like": 1},
                        "rights": {"is_stein_gate": False, "is_cooperation": False, "ugc_pay": False, "elec": False},
                        "is_upower_exclusive": False,
                        "pages": [{"page": 1, "cid": 2002, "part": "P1", "duration": 120, "duration_ts": "02:00"}],
                    }

                def _fake_subtitles(self_client, bvid, cid):
                    if not self_client.has_login_cookie():
                        return {
                            "status": "login_required",
                            "available": False,
                            "need_login_subtitle": True,
                            "track_count": 0,
                            "tracks": [],
                            "language": None,
                            "text": "",
                        }
                    return {
                        "status": "available",
                        "available": True,
                        "need_login_subtitle": True,
                        "track_count": 1,
                        "tracks": [{"lan": "zh-CN", "lan_doc": "中文"}],
                        "language": "zh-CN",
                        "language_doc": "中文",
                        "text": "[00:01] 登录成功字幕",
                    }

                def _fake_ai(self_client, bvid, cid, up_mid):
                    return {"status": "absent", "available": False, "summary": "", "outline": []}

                def _fake_comments(self_client, aid, bvid, limit=10):
                    if limit <= 0:
                        return {"status": "skipped", "available": False, "items": []}
                    return {
                        "status": "available",
                        "available": True,
                        "items": [{"is_pinned": False, "author": f"u{i}", "like": 1, "message": "ok"} for i in range(limit)],
                    }

                with (
                    mock.patch.object(BiliClient, "get_video_info", _fake_video_info),
                    mock.patch.object(BiliClient, "get_subtitles", _fake_subtitles),
                    mock.patch.object(BiliClient, "get_ai_conclusion", _fake_ai),
                    mock.patch.object(BiliClient, "get_top_comments_result", _fake_comments),
                ):
                    def _run_inspect(comments: int = 10, with_danmaku: bool = False, no_cache: bool = False) -> dict:
                        buf = io.StringIO()
                        args = argparse.Namespace(
                            input="BV1testCache",
                            page=None,
                            with_danmaku=with_danmaku,
                            comments=comments,
                            no_cache=no_cache,
                        )
                        with redirect_stdout(buf):
                            bili_parser.cmd_inspect(args)
                        return json.loads(buf.getvalue())

                    # 1. Anonymous inspect cached
                    r_anon = _run_inspect(comments=0)
                    self.assertFalse(r_anon["auth"]["logged_in"])
                    self.assertEqual(r_anon["sources_status"]["subtitles"], "login_required")
                    self.assertEqual(r_anon["top_comments"], [])

                    # 2. Comments=2 does NOT hit comments=0 cache
                    r_c2 = _run_inspect(comments=2)
                    self.assertFalse(r_c2["cached"])
                    self.assertEqual(len(r_c2["top_comments"]), 2)

                    # 3. Log in -> save_cookies invalidates old inspect cache & switches scope
                    BiliClient().save_cookies({"SESSDATA": "secret_token_abc", "DedeUserID": "12345"})
                    r_logged = _run_inspect(comments=2)
                    self.assertTrue(r_logged["auth"]["logged_in"])
                    self.assertFalse(r_logged["cached"])
                    self.assertEqual(r_logged["sources_status"]["subtitles"], "available")
                    self.assertNotIn("secret_token_abc", json.dumps(r_logged))

                    # 4. Logout invalidates auth cache and returns anonymous view cleanly
                    BiliClient().logout()
                    r_after_logout = _run_inspect(comments=2)
                    self.assertFalse(r_after_logout["auth"]["logged_in"])
                    self.assertEqual(r_after_logout["sources_status"]["subtitles"], "login_required")

                # 5. Danmaku error degrades gracefully & subtitle -352 is not cached
                with (
                    mock.patch.object(BiliClient, "get_video_info", _fake_video_info),
                    mock.patch.object(BiliClient, "get_ai_conclusion", _fake_ai),
                    mock.patch.object(BiliClient, "get_top_comments_result", _fake_comments),
                    mock.patch.object(BiliClient, "_get_json_wbi", return_value={"code": -352, "message": "risk"}),
                    mock.patch.object(BiliClient, "get_danmaku_highlights", side_effect=BiliAPIError(412, "rate limit")),
                ):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        bili_parser.cmd_inspect(
                            argparse.Namespace(
                                input="BV1testCache", page=None, with_danmaku=True, comments=1, no_cache=True
                            )
                        )
                    r_err = json.loads(buf.getvalue())
                    self.assertTrue(r_err["ok"])
                    self.assertEqual(r_err["subtitles"]["status"], "upstream_error")
                    self.assertEqual(r_err["recommended_next_step"], "retry_inspect_or_check_auth")
                    self.assertEqual(r_err["danmaku_highlights"]["status"], "upstream_error")
                    self.assertGreaterEqual(len(r_err["warnings"]), 2)
                    # upstream_error responses must NOT be written to 1h cache
                    self.assertEqual(list(cache_dir.glob("*/inspect_*_c1_dm1.json")), [])

    def test_network_security_and_cookie_boundary(self) -> None:
        import os

        # 1. Blocked schemes & literal local/private/Fake-IP addresses (even if proxy exists)
        blocked_urls = [
            "file:///C:/Windows/win.ini",
            "ftp://example.com/a",
            "http://localhost/api",
            "http://127.0.0.1/api",
            "http://[::1]/api",
            "http://169.254.169.254/latest/meta-data",
            "http://192.168.1.1/",
            "http://[::ffff:127.0.0.1]/",
            "http://198.18.0.1/",
        ]
        with mock.patch.object(urllib.request, "getproxies", return_value={"https": "http://127.0.0.1:7897"}):
            for bad in blocked_urls:
                with self.assertRaises(BiliAPIError, msg=f"Should block {bad}"):
                    validate_url_target(bad)

        # 2. Domain resolving to loopback is blocked
        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]),
        ):
            with self.assertRaises(BiliAPIError):
                validate_url_target("https://evil.example.com/path")

        # 3. Cross-host redirect strips Cookie & Authorization headers and rejects untrusted redirect hosts
        handler = _SafeRedirectHandler(
            allowed_schemes=("http", "https"),
            allowed_hosts=None,
            allowed_host_suffixes=(".bilibili.com", ".bilivideo.com"),
        )
        orig_req = urllib.request.Request(
            "https://api.bilibili.com/test",
            headers={"Cookie": "SESSDATA=secret", "Authorization": "Bearer abc"},
        )
        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.dict(os.environ, {"BILIBILI_ALLOW_PROXY_FAKE_IP": ""}, clear=False),
            mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]),
        ):
            new_req = handler.redirect_request(orig_req, None, 302, "Found", {}, "https://cdn.bilivideo.com/media.m4s")
            self.assertIsNotNone(new_req)
            self.assertNotIn("Cookie", {k.title() for k in new_req.headers})
            self.assertNotIn("Cookie", {k.title() for k in new_req.unredirected_hdrs})
            self.assertNotIn("Authorization", {k.title() for k in new_req.headers})

            with self.assertRaises(BiliAPIError):
                handler.redirect_request(orig_req, None, 302, "Found", {}, "https://evil.attacker.com/steal")

    def test_dns_failure_and_strategy_b_fake_ip(self) -> None:
        import os

        # No proxy & no env override: DNS failure fails closed AND 198.18.0.0/15 is blocked
        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.dict(os.environ, {"BILIBILI_ALLOW_PROXY_FAKE_IP": ""}, clear=False),
        ):
            with mock.patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("DNS failed")):
                with self.assertRaises(BiliAPIError):
                    validate_url_target("https://api.bilibili.com/x/web-interface/nav")

            with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.2", 443))]):
                with self.assertRaises(BiliAPIError):
                    validate_url_target("https://api.bilibili.com/x/web-interface/nav")

        # Proxy present (Strategy B): domain resolved to 198.18.x.x is allowed, literal IP & loopback still blocked
        with (
            mock.patch.object(urllib.request, "getproxies", return_value={"https": "http://127.0.0.1:7897"}),
            mock.patch.dict(os.environ, {"BILIBILI_ALLOW_PROXY_FAKE_IP": ""}, clear=False),
        ):
            with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.2", 443))]):
                parsed = validate_url_target("https://api.bilibili.com/x/web-interface/nav")
                self.assertEqual(parsed.hostname, "api.bilibili.com")

            with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]):
                with self.assertRaises(BiliAPIError):
                    validate_url_target("https://api.bilibili.com/x/web-interface/nav")

            with self.assertRaises(BiliAPIError):
                validate_url_target("https://198.18.0.2/test")

        # Explicit env override allows Fake-IP DNS even without proxy vars, still blocks DNS OSError
        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.dict(os.environ, {"BILIBILI_ALLOW_PROXY_FAKE_IP": "1"}, clear=False),
        ):
            with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.10", 443))]):
                parsed = validate_url_target("https://api.bilibili.com/x/web-interface/nav")
                self.assertEqual(parsed.hostname, "api.bilibili.com")
            with mock.patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("DNS failed")):
                with self.assertRaises(BiliAPIError):
                    validate_url_target("https://api.bilibili.com/x/web-interface/nav")

    def test_safe_urlopen_redirects_and_http_errors_integration(self) -> None:
        import email.message
        import os
        import urllib.response

        seen_requests: list[tuple[str, dict[str, str]]] = []

        def _make_resp(req: urllib.request.Request, code: int, msg: str, body: bytes, hdrs: dict[str, str] | None = None):
            seen_requests.append((req.full_url, {**{k.lower(): v for k, v in req.unredirected_hdrs.items()}, **{k.lower(): v for k, v in req.headers.items()}}))
            headers_obj = email.message.Message()
            for k, v in (hdrs or {}).items():
                headers_obj[k] = v
            resp = urllib.response.addinfourl(io.BytesIO(body), headers_obj, req.full_url, code=code)
            resp.msg = msg
            return resp

        # 1. b23.tv 302 -> www.bilibili.com BV link (exercises real safe_urlopen OpenerDirector chain)
        def _fake_open_short(self_handler, req: urllib.request.Request):
            if "b23.tv" in req.full_url:
                return _make_resp(req, 302, "Found", b"", {"Location": "https://www.bilibili.com/video/BV1GJ411x7h7/?p=2"})
            return _make_resp(req, 200, "OK", b"<html>ok</html>")

        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.dict(os.environ, {"BILIBILI_ALLOW_PROXY_FAKE_IP": ""}, clear=False),
            mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]),
            mock.patch.object(urllib.request.HTTPSHandler, "https_open", _fake_open_short),
        ):
            resolved = resolve_input("https://b23.tv/abc123", follow_redirect=True)
        self.assertEqual(resolved["bvid"], "BV1GJ411x7h7")
        self.assertEqual(resolved["page"], 2)
        self.assertEqual(len(seen_requests), 2)

        # 2. Cross-host redirect strips Cookie & Authorization; untrusted redirect blocked
        seen_requests.clear()

        def _fake_open_cookie_redirect(self_handler, req: urllib.request.Request):
            if req.full_url.startswith("https://api.bilibili.com/start"):
                return _make_resp(req, 302, "Found", b"", {"Location": "https://cdn.bilivideo.com/chunk.m4s"})
            return _make_resp(req, 200, "OK", b"media-bytes")

        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]),
            mock.patch.object(urllib.request.HTTPSHandler, "https_open", _fake_open_cookie_redirect),
        ):
            with bili_api.safe_urlopen(
                "https://api.bilibili.com/start",
                headers={"Cookie": "SESSDATA=secret", "Authorization": "Bearer tok"},
                allow_cookies=True,
                allowed_host_suffixes=(".bilibili.com", ".bilivideo.com"),
            ) as resp:
                self.assertEqual(resp.read(), b"media-bytes")
        self.assertEqual(len(seen_requests), 2)
        self.assertIn("cookie", seen_requests[0][1])
        self.assertNotIn("cookie", seen_requests[1][1])
        self.assertNotIn("authorization", seen_requests[1][1])

        def _fake_open_bad_redirect(self_handler, req: urllib.request.Request):
            return _make_resp(req, 302, "Found", b"", {"Location": "http://127.0.0.1/evil"})

        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]),
            mock.patch.object(urllib.request.HTTPSHandler, "https_open", _fake_open_bad_redirect),
        ):
            with self.assertRaises(BiliAPIError):
                bili_api.safe_urlopen("https://b23.tv/abc123", allowed_host_suffixes=bili_api.TRUSTED_SHORTLINK_SUFFIXES)

        # 3. CDN 404 Not Found must fail in download_stream and leave NO .m4s or .part file
        def _fake_open_404(self_handler, req: urllib.request.Request):
            return _make_resp(req, 404, "Not Found", b"Not Found")

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "raw_audio.m4a"
            with (
                mock.patch.object(urllib.request, "getproxies", return_value={}),
                mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]),
                mock.patch.object(urllib.request.HTTPSHandler, "https_open", _fake_open_404),
                mock.patch.object(media_tools.time, "sleep", return_value=None),
            ):
                with self.assertRaises(RuntimeError):
                    media_tools.download_stream(["https://cdn.bilivideo.com/bad.m4a"], dest, referer="https://www.bilibili.com/")
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_suffix(".m4a.part").exists())

        # 4. 412 surfaces as BiliAPIError(412) through safe_urlopen
        def _fake_open_412(self_handler, req: urllib.request.Request):
            return _make_resp(req, 412, "Precondition Failed", b"blocked")

        with (
            mock.patch.object(urllib.request, "getproxies", return_value={}),
            mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]),
            mock.patch.object(urllib.request.HTTPSHandler, "https_open", _fake_open_412),
        ):
            with self.assertRaises(BiliAPIError) as ctx:
                BiliClient()._request_bytes("https://api.bilibili.com/x/web-interface/view?bvid=BV1GJ411x7h7", include_cookies=False)
            self.assertEqual(ctx.exception.code, 412)

    def test_subtitle_body_error_payload_not_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_dir = tmp_path / "auth"
            cache_dir = tmp_path / "cache"
            cookies_file = auth_dir / "cookies.json"
            pending_qr = auth_dir / "pending_qr.json"
            session_meta = cache_dir / "session_meta.json"

            with (
                mock.patch.object(bili_api, "AUTH_DIR", auth_dir),
                mock.patch.object(bili_api, "COOKIES_FILE", cookies_file),
                mock.patch.object(bili_api, "PENDING_QR_FILE", pending_qr),
                mock.patch.object(bili_api, "CACHE_DIR", cache_dir),
                mock.patch.object(bili_api, "SESSION_META_FILE", session_meta),
                mock.patch.object(bili_parser, "CACHE_DIR", cache_dir),
                mock.patch.object(bili_parser, "PENDING_QR_FILE", pending_qr),
            ):
                def _fake_video_info(self_client, bvid=None, aid=None):
                    return {
                        "bvid": "BV1subErr123",
                        "aid": 10,
                        "cid": 20,
                        "title": "Subtitle Payload Test",
                        "desc": "",
                        "duration": 60,
                        "duration_ts": "01:00",
                        "pubdate": 0,
                        "pic": "",
                        "tname": "Tech",
                        "owner": {"mid": 1, "name": "UP"},
                        "stat": {"view": 1, "danmaku": 0, "reply": 0, "favorite": 0, "coin": 0, "like": 0},
                        "rights": {"is_stein_gate": False, "is_cooperation": False, "ugc_pay": False, "elec": False},
                        "is_upower_exclusive": False,
                        "pages": [{"page": 1, "cid": 20, "part": "P1", "duration": 60, "duration_ts": "01:00"}],
                    }

                sub_responses = iter([
                    {"code": -404, "message": "track expired"},
                    {"unexpected": "schema"},
                    {"body": "not_a_list"},
                    {"body": [{"from": 1.0, "to": 3.0, "content": "恢复后的正常字幕"}]},
                    {"body": []},
                ])

                def _fake_get_json_wbi(self_client, base_url, params, referer="https://www.bilibili.com/"):
                    return {
                        "code": 0,
                        "data": {
                            "need_login_subtitle": False,
                            "subtitle": {"subtitles": [{"lan": "zh-CN", "lan_doc": "中文", "subtitle_url": "//aisubtitle.hdslb.com/sub.json"}]},
                        },
                    }

                def _fake_request_json(self_client, url, **kwargs):
                    return next(sub_responses)

                with (
                    mock.patch.object(BiliClient, "get_video_info", _fake_video_info),
                    mock.patch.object(BiliClient, "get_ai_conclusion", return_value={"status": "absent", "available": False, "summary": "", "outline": []}),
                    mock.patch.object(BiliClient, "get_top_comments_result", return_value={"status": "absent", "available": False, "items": []}),
                    mock.patch.object(BiliClient, "_get_json_wbi", _fake_get_json_wbi),
                    mock.patch.object(BiliClient, "_request_json", _fake_request_json),
                ):
                    def _run():
                        buf = io.StringIO()
                        with redirect_stdout(buf):
                            bili_parser.cmd_inspect(argparse.Namespace(input="BV1subErr123", page=None, with_danmaku=False, comments=1, no_cache=False))
                        return json.loads(buf.getvalue())

                    for _ in range(3):
                        r_bad = _run()
                        self.assertEqual(r_bad["subtitles"]["status"], "upstream_error")
                        self.assertEqual(r_bad["recommended_next_step"], "retry_inspect_or_check_auth")
                        self.assertEqual(list(cache_dir.glob("*/inspect_*.json")), [])

                    r_recovered = _run()
                    self.assertFalse(r_recovered["cached"])
                    self.assertEqual(r_recovered["subtitles"]["status"], "available")
                    self.assertEqual(len(list(cache_dir.glob("*/inspect_*.json"))), 1)

                    # Direct unit check: valid empty body list -> absent
                    r_empty = BiliClient().get_subtitles("BV1subErr123", 20)
                    self.assertEqual(r_empty["status"], "absent")

    def test_unequal_av_tracks_and_keyframe_coverage_real_ffmpeg(self) -> None:
        ffmpeg_exe = find_ffmpeg()
        if not ffmpeg_exe:
            self.skipTest("ffmpeg binary not installed")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_video = tmp_path / "v5.mp4"
            src_audio = tmp_path / "a12.m4a"
            subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-y", "-f", "lavfi", "-i", "testsrc=duration=5:size=320x240:rate=10", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src_video)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            )
            subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:a", "aac", "-b:a", "64k", str(src_audio)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            )

            class _UnequalClient:
                def get_playurl_dash(self, *args, **kwargs):
                    return {
                        "is_preview": False,
                        "timelength": 12000,
                        "videos": [{"height": 360, "codecs": "avc1", "bandwidth": 300000, "urls": ["https://cdn.bilivideo.com/v.m4s"]}],
                        "audios": [{"id": 30216, "bandwidth": 44000, "urls": ["https://cdn.bilivideo.com/a.m4a"]}],
                    }

            def _fake_download(urls, dest_path: Path, referer: str, timeout: int = 30) -> Path:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_audio if dest_path.suffix == ".m4a" else src_video, dest_path)
                return dest_path

            with mock.patch.object(media_tools, "download_stream", side_effect=_fake_download):
                # 1. Default local path on 5s video + 12s audio requesting 1..9s -> bounded to 1..5s (partial)
                res_local = prepare_video(
                    _UnequalClient(),
                    {"bvid": "BV1unequal", "duration": 12},
                    {"page": 1, "cid": 101, "duration": 12},
                    tmp_path / "cache_local",
                    start="1",
                    end="9",
                )
                self.assertTrue(res_local["ok"])
                self.assertEqual(res_local["download_mode"], "local_cached_track")
                self.assertEqual(res_local["video_coverage_status"], "partial")
                self.assertEqual(res_local["coverage_status"], "partial")
                self.assertLessEqual(res_local["video_actual_end_sec"], 5.5)

                # 2. Simulate opt-in remote branch where container/audio reaches 8s but video track stops at 5s
                def _fake_remote_args(url: str, referer: str, start_sec: float, clip_dur: float) -> list[str]:
                    src = src_audio if "a.m4a" in url else src_video
                    return ["-ss", f"{start_sec:.3f}", "-t", f"{clip_dur:.3f}", "-i", str(src)]

                with (
                    mock.patch.object(media_tools, "_should_try_remote_slice", return_value=True),
                    mock.patch.object(media_tools, "_remote_input_args", side_effect=_fake_remote_args),
                ):
                    res_remote = prepare_video(
                        _UnequalClient(),
                        {"bvid": "BV1unequal", "duration": 12},
                        {"page": 1, "cid": 101, "duration": 12},
                        tmp_path / "cache_remote",
                        start="1",
                        end="9",
                        allow_remote_slice=True,
                    )
                    self.assertTrue(res_remote["ok"])
                    self.assertEqual(res_remote["download_mode"], "remote_range_slice")
                    self.assertGreaterEqual(res_remote["container_duration_sec"], 7.5)
                    self.assertGreaterEqual(res_remote["audio_duration_sec"], 7.5)
                    self.assertEqual(res_remote["audio_coverage_status"], "full")
                    self.assertEqual(res_remote["video_coverage_status"], "partial")
                    self.assertEqual(res_remote["coverage_status"], "partial")
                    self.assertLessEqual(res_remote["video_actual_end_sec"], 5.5)
                    self.assertLessEqual(res_remote["actual_end_sec"], 5.5)

                # 3. extract_keyframes requesting 1..9s on 5s video -> partial sampled window
                res_frm = extract_keyframes(
                    _UnequalClient(),
                    {"bvid": "BV1unequal", "duration": 12},
                    {"page": 1, "cid": 101, "duration": 12},
                    tmp_path / "cache_frames",
                    start="1",
                    end="9",
                )
                self.assertTrue(res_frm["ok"])
                self.assertEqual(res_frm["coverage_mode"], "sampled_keyframes")
                self.assertEqual(res_frm["window_coverage_status"], "partial")
                self.assertEqual(res_frm["coverage_status"], "partial")

    def test_uniform_keyframe_source_timestamps_black_white_and_luma(self) -> None:
        ffmpeg_exe = find_ffmpeg()
        if not ffmpeg_exe:
            self.skipTest("ffmpeg binary not installed")

        def _jpeg_luma(jpg_path: Path) -> int:
            proc = subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-i", str(jpg_path), "-vf", "showinfo", "-f", "null", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
            )
            import re
            m = re.search(r"mean:\[(\d+)", proc.stderr)
            self.assertIsNotNone(m, f"Failed to inspect luma of {jpg_path}: {proc.stderr}")
            return int(m.group(1))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bw_vid = tmp_path / "bw_10s.mp4"
            subprocess.run(
                [
                    ffmpeg_exe, "-hide_banner", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=160x120:r=10:d=5",
                    "-f", "lavfi", "-i", "color=c=white:s=160x120:r=10:d=5",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                    "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(bw_vid),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            )

            class _LocalClient:
                def get_playurl_dash(self, *args, **kwargs):
                    return {
                        "is_preview": False,
                        "timelength": 10000,
                        "videos": [{"height": 360, "codecs": "avc1", "bandwidth": 300000, "urls": ["https://cdn.bilivideo.com/v.m4s"]}],
                        "audios": [],
                    }

            with mock.patch.object(media_tools, "download_stream", side_effect=lambda urls, dest, **kw: (dest.parent.mkdir(parents=True, exist_ok=True), shutil.copyfile(bw_vid, dest))[1]):
                res_bw = extract_keyframes(
                    _LocalClient(),
                    {"bvid": "BV1bw", "duration": 10},
                    {"page": 1, "cid": 1, "duration": 10},
                    tmp_path / "cache_bw",
                    start="0",
                    end="10",
                    threshold=0.95,
                    max_frames=8,
                )
            self.assertTrue(res_bw["ok"])
            self.assertGreaterEqual(res_bw["frame_count"], 2)
            # Frame tagged 00:00 MUST be dark (<40), NOT white
            self.assertEqual(res_bw["frames"][0]["timestamp"], "00:00")
            self.assertLess(_jpeg_luma(Path(res_bw["frames"][0]["path"])), 40)
            for fr in res_bw["frames"]:
                luma = _jpeg_luma(Path(fr["path"]))
                if fr["seconds"] < 4.9:
                    self.assertLess(luma, 40, msg=f"Expected dark before 5s: {fr}")
                elif fr["seconds"] >= 5.1:
                    self.assertGreater(luma, 200, msg=f"Expected bright after 5s: {fr}")

            # 10s per-second monotonic brightness staircase (grayscale 20, 44, ..., 236)
            ramp_vid = tmp_path / "ramp_10s.mp4"
            ramp_inputs: list[str] = []
            concat_parts: list[str] = []
            luma_levels = [20 + i * 24 for i in range(10)]
            for idx, lv in enumerate(luma_levels):
                ramp_inputs.extend(["-f", "lavfi", "-i", f"color=c=#{lv:02x}{lv:02x}{lv:02x}:s=160x120:r=10:d=1"])
                concat_parts.append(f"[{idx}:v]")
            subprocess.run(
                [
                    ffmpeg_exe, "-hide_banner", "-y",
                    *ramp_inputs,
                    "-filter_complex", "".join(concat_parts) + "concat=n=10:v=1:a=0[v]",
                    "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(ramp_vid),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            )
            with mock.patch.object(media_tools, "download_stream", side_effect=lambda urls, dest, **kw: (dest.parent.mkdir(parents=True, exist_ok=True), shutil.copyfile(ramp_vid, dest))[1]):
                res_ramp = extract_keyframes(
                    _LocalClient(),
                    {"bvid": "BV1ramp", "duration": 10},
                    {"page": 1, "cid": 2, "duration": 10},
                    tmp_path / "cache_ramp",
                    start="0",
                    end="10",
                    threshold=0.99,
                    max_frames=8,
                )
            self.assertTrue(res_ramp["ok"])
            self.assertGreaterEqual(res_ramp["frame_count"], 3)
            for fr in res_ramp["frames"]:
                sec_idx = min(9, int(fr["seconds"]))
                expected_luma = luma_levels[sec_idx]
                actual_luma = _jpeg_luma(Path(fr["path"]))
                self.assertLess(abs(actual_luma - expected_luma), 28, msg=f"Timestamp drift on {fr}: got {actual_luma}, expected ~{expected_luma}")

    def test_from_sessdata_preserves_existing_login_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            auth_dir = tmp_path / "auth"
            cache_dir = tmp_path / "cache"
            cookies_file = auth_dir / "cookies.json"
            pending_qr = auth_dir / "pending_qr.json"
            session_meta = cache_dir / "session_meta.json"
            inspect_file = cache_dir / "BV1abc_p1_100" / "inspect_uid111_c10_dm0.json"

            auth_dir.mkdir(parents=True, exist_ok=True)
            inspect_file.parent.mkdir(parents=True, exist_ok=True)
            cookies_file.write_text(
                json.dumps(
                    {
                        "updated_at": 1700000000,
                        "cookies": {"SESSDATA": "sess_A", "bili_jct": "jct_A", "DedeUserID": "111"},
                        "refresh_token": "ref_A",
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            session_meta.write_text(json.dumps({"auth_epoch": 3, "buvid3": "b3_cached"}), encoding="utf-8")
            inspect_file.write_text('{"ok": true}', encoding="utf-8")
            orig_bytes = cookies_file.read_bytes()

            with (
                mock.patch.object(bili_api, "AUTH_DIR", auth_dir),
                mock.patch.object(bili_api, "COOKIES_FILE", cookies_file),
                mock.patch.object(bili_api, "PENDING_QR_FILE", pending_qr),
                mock.patch.object(bili_api, "CACHE_DIR", cache_dir),
                mock.patch.object(bili_api, "SESSION_META_FILE", session_meta),
                mock.patch.object(bili_parser, "CACHE_DIR", cache_dir),
                mock.patch.object(bili_parser, "PENDING_QR_FILE", pending_qr),
            ):
                def _run_from_sessdata(val: str) -> tuple[int, dict]:
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = bili_parser.main(["login", "--from-sessdata", val])
                    return rc, json.loads(buf.getvalue())

                # 1. Whitespace-only input fails without touching cookies or cache
                rc_blank, out_blank = _run_from_sessdata("   ")
                self.assertNotEqual(rc_blank, 0)
                self.assertFalse(out_blank["ok"])
                self.assertEqual(cookies_file.read_bytes(), orig_bytes)
                self.assertEqual(json.loads(session_meta.read_text(encoding="utf-8"))["auth_epoch"], 3)
                self.assertTrue(inspect_file.is_file())

                # 2. Invalid SESSDATA B fails; candidate client MUST NOT send old sess_A
                seen_cookie_headers: list[str] = []

                def _mock_nav_invalid(self_client, url, **kwargs):
                    seen_cookie_headers.append(self_client.cookies.get("SESSDATA", ""))
                    if "nav" in url:
                        return {"code": -101, "data": {"isLogin": False}}
                    return {"code": 0, "data": {}}

                with mock.patch.object(BiliClient, "_request_json", _mock_nav_invalid):
                    rc_inv, out_inv = _run_from_sessdata("sess_B_invalid")
                self.assertNotEqual(rc_inv, 0)
                self.assertFalse(out_inv["ok"])
                self.assertIn("sess_B_invalid", seen_cookie_headers)
                self.assertNotIn("sess_A", seen_cookie_headers)
                self.assertEqual(cookies_file.read_bytes(), orig_bytes)
                self.assertEqual(json.loads(session_meta.read_text(encoding="utf-8"))["auth_epoch"], 3)
                self.assertTrue(inspect_file.is_file())

                # 3. Network timeout verifying SESSDATA B fails without touching old credentials
                def _mock_nav_timeout(self_client, persist_session_meta=True):
                    raise TimeoutError("timed out")

                with mock.patch.object(BiliClient, "get_auth_status", _mock_nav_timeout):
                    rc_to, out_to = _run_from_sessdata("sess_B_timeout")
                self.assertNotEqual(rc_to, 0)
                self.assertFalse(out_to["ok"])
                self.assertEqual(cookies_file.read_bytes(), orig_bytes)
                self.assertEqual(json.loads(session_meta.read_text(encoding="utf-8"))["auth_epoch"], 3)
                self.assertTrue(inspect_file.is_file())

                # 4. Valid SESSDATA B succeeds, replaces A cleanly (no stale bili_jct/refresh_token), bumps epoch & clears inspect cache
                def _mock_nav_ok(self_client, url, **kwargs):
                    if "nav" in url:
                        return {"code": 0, "data": {"isLogin": True, "uname": "UserB", "mid": 222, "vip": {"label": {"text": ""}}}}
                    return {"code": 0, "data": {}}

                with mock.patch.object(BiliClient, "_request_json", _mock_nav_ok):
                    rc_ok, out_ok = _run_from_sessdata("sess_B_valid")
                self.assertEqual(rc_ok, 0)
                self.assertTrue(out_ok["ok"])
                self.assertEqual(out_ok["uname"], "UserB")
                saved = json.loads(cookies_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["cookies"]["SESSDATA"], "sess_B_valid")
                self.assertEqual(saved["cookies"]["DedeUserID"], "222")
                self.assertNotIn("bili_jct", saved["cookies"])
                self.assertEqual(saved["refresh_token"], "")
                self.assertEqual(json.loads(session_meta.read_text(encoding="utf-8"))["auth_epoch"], 4)
                self.assertFalse(inspect_file.exists())


if __name__ == "__main__":
    unittest.main()
