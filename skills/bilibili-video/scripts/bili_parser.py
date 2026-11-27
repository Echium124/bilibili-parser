"""Unified CLI entrypoint for the bilibili-parser Antigravity skill."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from bili_api import (  # noqa: E402
    CACHE_DIR,
    PENDING_QR_FILE,
    BiliAPIError,
    BiliClient,
    _read_json_file,
    format_timestamp,
    resolve_input,
)
from media_tools import extract_keyframes, find_ffmpeg, prepare_audio, prepare_video  # noqa: E402


def _configure_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


def _resolve_video_and_page(
    client: BiliClient,
    raw_input: str,
    page: int | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    resolved = resolve_input(raw_input)
    if resolved.get("media_type") == "bangumi":
        raise BiliAPIError("BANGUMI_UNSUPPORTED", resolved["error"])

    eff_page = page if page is not None else int(resolved.get("page") or 1)
    info = client.get_video_info(bvid=resolved.get("bvid"), aid=resolved.get("aid"))
    pages = info.get("pages") or []
    if not pages:
        page_info = {
            "page": 1,
            "cid": info["cid"],
            "part": info["title"],
            "duration": info["duration"],
            "duration_ts": info["duration_ts"],
        }
    else:
        page_info = next((p for p in pages if p["page"] == eff_page), None)
        if not page_info:
            raise ValueError(f"Page p={eff_page} out of range (video has {len(pages)} pages)")
    return info, page_info


def _video_cache_dir(bvid: str, page_info: dict[str, Any]) -> Path:
    path = CACHE_DIR / f"{bvid}_p{page_info['page']}_{page_info['cid']}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def cmd_inspect(args: argparse.Namespace) -> int:
    client = BiliClient()
    info, page_info = _resolve_video_and_page(client, args.input, args.page)
    bvid = str(info["bvid"])
    cid = int(page_info["cid"])
    vcache = _video_cache_dir(bvid, page_info)
    auth_key = client.auth_cache_key()

    inspect_cache = vcache / f"inspect_{auth_key}_c{args.comments}_dm{1 if args.with_danmaku else 0}.json"
    if (
        not args.no_cache
        and inspect_cache.is_file()
        and (time.time() - inspect_cache.stat().st_mtime) < 3600
    ):
        cached = json.loads(inspect_cache.read_text(encoding="utf-8"))
        cached["cached"] = True
        return _emit(cached)

    sub_data = client.get_subtitles(bvid, cid)
    sub_file_path: str | None = None
    sub_preview = ""
    if sub_data["available"] and sub_data["text"]:
        sub_path = vcache / f"subtitles_{auth_key}.txt"
        sub_path.write_text(sub_data["text"], encoding="utf-8")
        sub_file_path = str(sub_path)
        sub_preview = sub_data["text"][:1200] + ("\n..." if len(sub_data["text"]) > 1200 else "")

    ai_conc = client.get_ai_conclusion(bvid, cid, info["owner"]["mid"])
    ai_file_path: str | None = None
    if ai_conc.get("available"):
        ai_path = vcache / f"ai_conclusion_{auth_key}.json"
        ai_path.write_text(
            json.dumps(
                {"summary": ai_conc.get("summary", ""), "outline": ai_conc.get("outline", [])},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        ai_file_path = str(ai_path)

    comments_res = client.get_top_comments_result(info["aid"], bvid, limit=args.comments)
    danmaku_res = (
        client.get_danmaku_highlights_result(cid, page_info["duration"])
        if args.with_danmaku
        else {"status": "skipped", "available": False, "total_count": 0, "bucket_sec": 0, "windows": []}
    )

    warnings: list[str] = []
    for label, src in (
        ("subtitles", sub_data),
        ("ai_conclusion", ai_conc),
        ("top_comments", comments_res),
        ("danmaku", danmaku_res),
    ):
        if src.get("status") == "upstream_error":
            warnings.append(f"{label} upstream_error ({src.get('error_code')}): {src.get('error', '')}".strip())

    rights = info.get("rights") or {}
    if rights.get("ugc_pay"):
        warnings.append("Video is marked as paid content (ugc_pay); streams may be preview-only.")
    if info.get("is_upower_exclusive"):
        warnings.append("Video is UPower charging-exclusive (is_upower_exclusive); streams may be preview-only.")
    if rights.get("is_stein_gate"):
        warnings.append("Video is an interactive video (is_stein_gate); branches may not be linear.")

    dur = int(page_info["duration"] or info["duration"] or 0)
    logged_in = client.has_login_cookie()
    if sub_data["status"] == "available":
        rec = "use_subtitles"
    elif sub_data["status"] == "upstream_error":
        rec = "retry_inspect_or_check_auth"
    elif sub_data["status"] == "login_required" and not logged_in:
        rec = "run_audio_or_login"
    else:
        rec = "run_audio"

    sub_payload: dict[str, Any] = {
        "status": sub_data["status"],
        "available": sub_data["available"],
        "language": sub_data.get("language"),
        "language_doc": sub_data.get("language_doc"),
        "track_count": sub_data["track_count"],
        "tracks": sub_data["tracks"],
        "file_path": sub_file_path,
        "char_count": len(sub_data["text"]),
        "preview": sub_preview,
    }
    if sub_data.get("error"):
        sub_payload["error_code"] = sub_data.get("error_code")
        sub_payload["error"] = sub_data.get("error")

    ai_payload: dict[str, Any] = {
        "status": ai_conc["status"],
        "available": ai_conc["available"],
        "summary": ai_conc.get("summary", "") if ai_conc.get("available") else "",
        "outline_count": len(ai_conc.get("outline", [])) if ai_conc.get("available") else 0,
        "file_path": ai_file_path,
    }
    if ai_conc.get("error"):
        ai_payload["error_code"] = ai_conc.get("error_code")
        ai_payload["error"] = ai_conc.get("error")

    sources_status = {
        "subtitles": sub_data["status"],
        "ai_conclusion": ai_conc["status"],
        "top_comments": comments_res["status"],
        "danmaku": danmaku_res["status"],
    }

    pages_list = info["pages"]
    result = {
        "ok": True,
        "cached": False,
        "video": {
            "bvid": bvid,
            "aid": info["aid"],
            "title": info["title"],
            "url": f"https://www.bilibili.com/video/{bvid}/?p={page_info['page']}",
            "owner": info["owner"],
            "tname": info["tname"],
            "duration_sec": dur,
            "duration_ts": format_timestamp(dur),
            "desc": info["desc"][:1500] + ("..." if len(info["desc"]) > 1500 else ""),
            "stat": info["stat"],
            "rights": info["rights"],
            "is_upower_exclusive": info["is_upower_exclusive"],
        },
        "selected_page": page_info,
        "pages_count": len(pages_list),
        "pages": pages_list[:30],
        "auth": {
            "logged_in": logged_in,
            "cookie_source": client.cookie_source,
            "cache_scope": auth_key,
            "need_login_subtitle": sub_data.get("need_login_subtitle", False),
        },
        "sources_status": sources_status,
        "warnings": warnings,
        "subtitles": sub_payload,
        "ai_conclusion": ai_payload,
        "top_comments": comments_res["items"],
        "danmaku_highlights": danmaku_res if args.with_danmaku else None,
        "token_budget": {
            "audio_est_tokens": dur * 29,
            "compact_video_1fps_est_tokens": dur * 107,
            "full_video_est_tokens": dur * 263,
            "ffmpeg_available": bool(find_ffmpeg()),
        },
        "recommended_next_step": rec,
    }
    has_upstream_err = any(st == "upstream_error" for st in sources_status.values())
    if not has_upstream_err:
        inspect_cache.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return _emit(result)


def cmd_audio(args: argparse.Namespace) -> int:
    client = BiliClient()
    info, page_info = _resolve_video_and_page(client, args.input, args.page)
    vcache = _video_cache_dir(str(info["bvid"]), page_info)
    res = prepare_audio(
        client,
        info,
        page_info,
        vcache,
        max_chunk_sec=args.chunk_sec,
        bitrate=args.bitrate,
        start=args.start,
        end=args.end,
        allow_remote_slice=args.remote_slice,
    )
    res["bvid"] = info["bvid"]
    res["title"] = info["title"]
    res["page"] = page_info["page"]
    return _emit(res, exit_code=0 if res.get("ok") else 2)


def cmd_video(args: argparse.Namespace) -> int:
    client = BiliClient()
    info, page_info = _resolve_video_and_page(client, args.input, args.page)
    vcache = _video_cache_dir(str(info["bvid"]), page_info)
    res = prepare_video(
        client,
        info,
        page_info,
        vcache,
        start=args.start,
        end=args.end,
        max_height=args.height,
        fps=args.fps,
        max_video_sec=args.max_video_sec,
        force=args.force,
        allow_remote_slice=args.remote_slice,
    )
    res["bvid"] = info["bvid"]
    res["title"] = info["title"]
    res["page"] = page_info["page"]
    return _emit(res, exit_code=0 if res.get("ok") else 2)


def cmd_frames(args: argparse.Namespace) -> int:
    client = BiliClient()
    info, page_info = _resolve_video_and_page(client, args.input, args.page)
    vcache = _video_cache_dir(str(info["bvid"]), page_info)
    res = extract_keyframes(
        client,
        info,
        page_info,
        vcache,
        start=args.start,
        end=args.end,
        threshold=args.threshold,
        min_interval_sec=args.min_interval,
        max_frames=args.max_frames,
        max_height=args.height,
        allow_remote_slice=args.remote_slice,
    )
    res["bvid"] = info["bvid"]
    res["title"] = info["title"]
    res["page"] = page_info["page"]
    return _emit(res, exit_code=0 if res.get("ok") else 2)


def cmd_login(args: argparse.Namespace) -> int:
    client = BiliClient()

    if args.from_sessdata is not None:
        candidate = args.from_sessdata.strip()
        if not candidate:
            return _emit(
                {
                    "ok": False,
                    "error_code": "INVALID_SESSDATA",
                    "error": "SESSDATA cannot be empty; existing credentials unchanged.",
                },
                exit_code=1,
            )

        verify_client = BiliClient(
            timeout=client.timeout,
            load_auth=False,
            cookies={"SESSDATA": candidate},
        )
        try:
            status = verify_client.get_auth_status(persist_session_meta=False)
        except Exception as exc:
            return _emit(
                {
                    "ok": False,
                    "error_code": "AUTH_VERIFY_FAILED",
                    "error": f"暂时无法验证候选凭据，原有本地登录态未修改: {exc}",
                },
                exit_code=1,
            )

        if not status.get("logged_in"):
            return _emit(
                {
                    "ok": False,
                    "error_code": "INVALID_SESSDATA",
                    "logged_in": False,
                    "error": "候选 SESSDATA 凭据无效或已过期，原有本地登录态未修改。",
                },
                exit_code=1,
            )

        new_cookies = {"SESSDATA": candidate}
        if status.get("mid"):
            new_cookies["DedeUserID"] = str(status["mid"])
        client.save_cookies(new_cookies, refresh_token="")
        return _emit({"ok": True, **status, "source": "file:.auth/cookies.json"})

    if args.poll:
        pending = _read_json_file(PENDING_QR_FILE)
        qr_key = str(args.qrcode_key or pending.get("qrcode_key", ""))
        if not qr_key:
            return _emit(
                {"ok": False, "error": "No pending QR login session found. Run `login --start` first."},
                exit_code=1,
            )
        deadline = time.time() + max(5, args.timeout)
        last_status: dict[str, Any] = {}
        while time.time() < deadline:
            last_status = client.qr_login_poll_once(qr_key)
            if last_status["status"] == "success":
                auth = client.get_auth_status()
                return _emit({"ok": True, **last_status, "auth": auth})
            if last_status["status"] in {"expired", "error"}:
                return _emit({"ok": False, **last_status}, exit_code=1)
            time.sleep(2)
        return _emit(
            {"ok": False, "status": "timeout", "last_poll": last_status, "message": "Timed out waiting for QR scan"},
            exit_code=1,
        )

    qr_data = client.qr_login_generate()
    qr_out = Path(args.qr_out) if args.qr_out else (CACHE_DIR / "login_qr.png")
    rendered = client.render_qr(qr_data["url"], png_path=qr_out)

    if args.start:
        return _emit(
            {
                "ok": True,
                "status": "pending_scan",
                "qrcode_key": qr_data["qrcode_key"],
                "qr_url": qr_data["url"],
                "qr_image_path": rendered.get("png_path"),
                "expires_at": qr_data["expires_at"],
                "ascii_qr": rendered.get("ascii_qr"),
                "next_step": "Scan the QR code with the Bilibili mobile app, then run `login --poll`.",
            }
        )

    # Interactive terminal mode: display ASCII QR on stderr and poll automatically
    if rendered.get("ascii_qr"):
        print("\n请使用手机 B 站 App 扫描下方二维码登录：\n", file=sys.stderr)
        print(rendered["ascii_qr"], file=sys.stderr)
    if rendered.get("png_path"):
        print(f"二维码图片已保存至: {rendered['png_path']}", file=sys.stderr)
    print("等待扫码确认中...", file=sys.stderr)

    deadline = time.time() + max(5, args.timeout)
    last_status = {}
    while time.time() < deadline:
        last_status = client.qr_login_poll_once(qr_data["qrcode_key"])
        if last_status["status"] == "success":
            auth = client.get_auth_status()
            return _emit({"ok": True, **last_status, "auth": auth})
        if last_status["status"] in {"expired", "error"}:
            return _emit({"ok": False, **last_status}, exit_code=1)
        time.sleep(2)

    return _emit(
        {"ok": False, "status": "timeout", "last_poll": last_status, "message": "Timed out waiting for QR scan"},
        exit_code=1,
    )


def cmd_auth_status(_: argparse.Namespace) -> int:
    client = BiliClient()
    return _emit({"ok": True, **client.get_auth_status()})


def cmd_logout(_: argparse.Namespace) -> int:
    client = BiliClient()
    return _emit(client.logout())


def cmd_cache_clean(args: argparse.Namespace) -> int:
    if not CACHE_DIR.exists():
        return _emit({"ok": True, "removed_dirs": 0, "freed_mb": 0.0})

    removed = 0
    freed_bytes = 0
    cutoff = time.time() - (args.days * 86400)
    for entry in CACHE_DIR.iterdir():
        if entry.name == "session_meta.json" and not args.all:
            continue
        if args.all or entry.stat().st_mtime < cutoff:
            if entry.is_dir():
                size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                shutil.rmtree(entry, ignore_errors=True)
                freed_bytes += size
                removed += 1
            elif entry.is_file():
                freed_bytes += entry.stat().st_size
                entry.unlink(missing_ok=True)
                removed += 1

    return _emit({"ok": True, "removed_items": removed, "freed_mb": round(freed_bytes / 1048576, 2)})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="3-tier Bilibili video parser for Antigravity + Gemini 4")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Tier 1: fetch metadata, subtitles, AI summary, and top comments")
    p_ins.add_argument("input", help="Bilibili URL, short link (b23.tv), share text, BV, or av ID")
    p_ins.add_argument("--page", type=int, default=None, help="Page number (分P), defaults to URL ?p= or 1")
    p_ins.add_argument("--with-danmaku", action="store_true", help="Include high-density danmaku windows")
    p_ins.add_argument("--comments", type=int, default=10, help="Max top comments to fetch")
    p_ins.add_argument("--no-cache", action="store_true", help="Bypass 1h inspect cache")
    p_ins.set_defaults(func=cmd_inspect)

    p_aud = sub.add_parser("audio", help="Tier 2: download & chunk lightweight audio for Gemini native audio")
    p_aud.add_argument("input", help="Bilibili URL, BV, or av ID")
    p_aud.add_argument("--page", type=int, default=None)
    p_aud.add_argument("--start", default=None, help="Optional start timestamp (SS, MM:SS, or HH:MM:SS)")
    p_aud.add_argument("--end", default=None, help="Optional end timestamp (SS, MM:SS, or HH:MM:SS)")
    p_aud.add_argument("--chunk-sec", type=int, default=900, help="Max seconds per audio chunk (default 900)")
    p_aud.add_argument("--bitrate", default="40k", help="Target audio bitrate (default 40k)")
    p_aud.add_argument("--remote-slice", action="store_true", help="Opt in to FFmpeg direct HTTP Range slicing")
    p_aud.set_defaults(func=cmd_audio)

    p_vid = sub.add_parser("video", help="Tier 3A: prepare compact MP4 clip for Gemini native video")
    p_vid.add_argument("input", help="Bilibili URL, BV, or av ID")
    p_vid.add_argument("--page", type=int, default=None)
    p_vid.add_argument("--start", default=None, help="Start timestamp (SS, MM:SS, or HH:MM:SS)")
    p_vid.add_argument("--end", default=None, help="End timestamp (SS, MM:SS, or HH:MM:SS)")
    p_vid.add_argument("--height", type=int, default=480, choices=[360, 480, 720, 1080], help="Target video height")
    p_vid.add_argument("--fps", type=float, default=1.0, help="Target FPS (default 1.0)")
    p_vid.add_argument("--max-video-sec", type=int, default=600, help="Guardrail max clip duration (default 600)")
    p_vid.add_argument("--force", action="store_true", help="Override duration guardrail")
    p_vid.add_argument("--remote-slice", action="store_true", help="Opt in to FFmpeg direct HTTP Range slicing")
    p_vid.set_defaults(func=cmd_video)

    p_frm = sub.add_parser("frames", help="Tier 3B: extract scene-change deduplicated keyframes")
    p_frm.add_argument("input", help="Bilibili URL, BV, or av ID")
    p_frm.add_argument("--page", type=int, default=None)
    p_frm.add_argument("--start", default=None)
    p_frm.add_argument("--end", default=None)
    p_frm.add_argument("--height", type=int, default=480, choices=[360, 480, 720, 1080], help="Target frame height")
    p_frm.add_argument("--threshold", type=float, default=0.25, help="Scene change threshold (default 0.25)")
    p_frm.add_argument("--min-interval", type=float, default=8.0, help="Min seconds between kept frames")
    p_frm.add_argument("--max-frames", type=int, default=24, help="Max frames to output (default 24)")
    p_frm.add_argument("--remote-slice", action="store_true", help="Opt in to FFmpeg direct HTTP Range slicing")
    p_frm.set_defaults(func=cmd_frames)

    p_log = sub.add_parser("login", help="Sign in to Bilibili via official Web QR code")
    p_log.add_argument("--start", action="store_true", help="Generate QR code and return immediately")
    p_log.add_argument("--poll", action="store_true", help="Poll pending QR login until confirmed or timeout")
    p_log.add_argument("--qrcode-key", default=None, help="Optional qrcode_key to poll")
    p_log.add_argument("--timeout", type=int, default=180, help="Poll timeout seconds (default 180)")
    p_log.add_argument("--qr-out", default=None, help="Output path for QR code PNG image")
    p_log.add_argument("--from-sessdata", default=None, help="Directly store a SESSDATA cookie value")
    p_log.set_defaults(func=cmd_login)

    p_auth = sub.add_parser("auth-status", help="Check current Bilibili login state without exposing secrets")
    p_auth.set_defaults(func=cmd_auth_status)

    p_out = sub.add_parser("logout", help="Remove stored Bilibili login credentials")
    p_out.set_defaults(func=cmd_logout)

    p_clean = sub.add_parser("cache-clean", help="Clean cached downloaded media and metadata")
    p_clean.add_argument("--days", type=int, default=7, help="Delete cache entries older than N days")
    p_clean.add_argument("--all", action="store_true", help="Delete all cache entries")
    p_clean.set_defaults(func=cmd_cache_clean)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (BiliAPIError, ValueError, RuntimeError) as exc:
        return _emit({"ok": False, "error": str(exc)}, exit_code=1)


if __name__ == "__main__":
    raise SystemExit(main())
