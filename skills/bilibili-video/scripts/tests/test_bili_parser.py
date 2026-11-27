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
        self.assertEqual(res["coverage_status"], "full")
        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[0][1])
        self.assertFalse(calls[1][1])
        for args, _ in calls:
            vf = args[args.index("-vf") + 1]
            self.assertIn("format=yuvj420p", vf)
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
        # 1. Blocked schemes & literal local/private/Fake-IP addresses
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
        for bad in blocked_urls:
            with self.assertRaises(BiliAPIError, msg=f"Should block {bad}"):
                validate_url_target(bad)

        # 2. Domain resolving to loopback is blocked
        with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(BiliAPIError):
                validate_url_target("https://evil.example.com/path")

        # 3. Public domain resolving to TUN Fake-IP (198.18.x.x) is allowed
        with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.2", 443))]):
            parsed = validate_url_target("https://api.bilibili.com/x/web-interface/nav")
            self.assertEqual(parsed.hostname, "api.bilibili.com")

        # 4. Cross-host redirect strips Cookie & Authorization headers and rejects untrusted redirect hosts
        handler = _SafeRedirectHandler(
            allowed_schemes=("http", "https"),
            allowed_hosts=None,
            allowed_host_suffixes=(".bilibili.com", ".bilivideo.com"),
        )
        orig_req = urllib.request.Request(
            "https://api.bilibili.com/test",
            headers={"Cookie": "SESSDATA=secret", "Authorization": "Bearer abc"},
        )
        with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]):
            new_req = handler.redirect_request(orig_req, None, 302, "Found", {}, "https://cdn.bilivideo.com/media.m4s")
            self.assertIsNotNone(new_req)
            self.assertNotIn("Cookie", {k.title() for k in new_req.headers})
            self.assertNotIn("Cookie", {k.title() for k in new_req.unredirected_hdrs})
            self.assertNotIn("Authorization", {k.title() for k in new_req.headers})

            with self.assertRaises(BiliAPIError):
                handler.redirect_request(orig_req, None, 302, "Found", {}, "https://evil.attacker.com/steal")


if __name__ == "__main__":
    unittest.main()
