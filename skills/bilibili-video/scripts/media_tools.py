"""Media downloading, audio chunking, targeted video trimming, and scene keyframe extraction."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from bili_api import (
    UA,
    VENV_DIR,
    BiliClient,
    bootstrap_venv_site_packages,
    format_timestamp,
    parse_timestamp,
    safe_urlopen,
    validate_url_target,
)


def find_ffmpeg() -> str | None:
    """Locate ffmpeg executable via FFMPEG_PATH, .venv imageio-ffmpeg, or system PATH."""
    env_ff = os.environ.get("FFMPEG_PATH", "").strip()
    if env_ff and Path(env_ff).is_file():
        return env_ff

    bootstrap_venv_site_packages()
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass

    venv_bin = VENV_DIR / "Lib" / "site-packages" / "imageio_ffmpeg" / "binaries"
    if venv_bin.is_dir():
        for candidate in sorted(venv_bin.glob("ffmpeg*")):
            if candidate.is_file():
                return str(candidate)

    return shutil.which("ffmpeg")


def _run_ffmpeg(ffmpeg_exe: str, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = [ffmpeg_exe, "-hide_banner", "-y", *args]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        tail = "\n".join(proc.stderr.splitlines()[-15:])
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}):\n{tail}")
    return proc


def download_stream(urls: list[str], dest_path: Path, referer: str, timeout: int = 30) -> Path:
    """Download a DASH/MP4 media stream with safe HTTP validation and backup URL fallback."""
    if dest_path.is_file() and dest_path.stat().st_size > 0:
        return dest_path

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    last_err: Exception | None = None

    for url in urls:
        for attempt in range(2):
            try:
                headers = {
                    "User-Agent": UA,
                    "Referer": referer,
                    "Origin": "https://www.bilibili.com",
                    "Accept": "*/*",
                }
                with safe_urlopen(
                    url,
                    headers=headers,
                    timeout=timeout,
                    allow_cookies=False,
                ) as resp:
                    status = getattr(resp, "status", None)
                    if status is None and hasattr(resp, "getcode"):
                        status = resp.getcode()
                    if status is not None and int(status) not in (200, 206):
                        raise RuntimeError(f"Unexpected HTTP status {status} while downloading {url}")
                    with part_path.open("wb") as fh:
                        while True:
                            chunk = resp.read(262144)
                            if not chunk:
                                break
                            fh.write(chunk)
                if part_path.stat().st_size == 0:
                    raise RuntimeError("Downloaded 0 bytes")
                part_path.replace(dest_path)
                return dest_path
            except Exception as exc:
                last_err = exc
                if part_path.is_file():
                    part_path.unlink(missing_ok=True)
                time.sleep(0.5 * (attempt + 1))

    raise RuntimeError(f"All stream URLs failed for {dest_path.name}: {last_err}")


def pick_audio_stream(audios: list[dict[str, Any]]) -> dict[str, Any]:
    """Select a lightweight DASH audio stream (prefer ~44k/103k AAC to save bandwidth)."""
    if not audios:
        raise ValueError("No DASH audio streams available for this video")

    for preferred_id in (30216, 30232):
        match = next((a for a in audios if a.get("id") == preferred_id), None)
        if match:
            return match

    valid = [a for a in audios if a.get("bandwidth", 0) >= 32000]
    pool = valid or audios
    return min(pool, key=lambda a: a.get("bandwidth", 0))


def pick_video_stream(videos: list[dict[str, Any]], max_height: int = 480) -> dict[str, Any]:
    """Select a compact DASH video stream within max_height, preferring AVC for fast decode."""
    if not videos:
        raise ValueError("No DASH video streams available for this video")

    candidates = [v for v in videos if 0 < int(v.get("height", 0)) <= max_height]
    if not candidates:
        min_h = min(int(v.get("height", 9999) or 9999) for v in videos)
        candidates = [v for v in videos if int(v.get("height", 9999) or 9999) == min_h]

    def _codec_rank(codecs: str) -> int:
        c = codecs.lower()
        if c.startswith("avc"):
            return 3
        if c.startswith("hev") or c.startswith("hvc"):
            return 2
        if c.startswith("av01"):
            return 1
        return 0

    return max(
        candidates,
        key=lambda v: (int(v.get("height", 0)), _codec_rank(str(v.get("codecs", ""))), -int(v.get("bandwidth", 0))),
    )


def _probe_media_with_ffmpeg(ffmpeg_exe: str, media_path: Path) -> dict[str, Any]:
    """Inspect duration, streams, and resolution of a local media file via ffmpeg."""
    proc = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-i", str(media_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    stderr = proc.stderr or ""
    duration_sec: float | None = None
    dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if dur_match:
        h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        duration_sec = h * 3600.0 + m * 60.0 + s

    has_video = bool(re.search(r"Stream\s+#\d+:\d+.*?Video:", stderr))
    has_audio = bool(re.search(r"Stream\s+#\d+:\d+.*?Audio:", stderr))
    width: int | None = None
    height: int | None = None
    if has_video:
        for line in stderr.splitlines():
            if "Video:" in line:
                dim_match = re.search(r",\s*(\d{2,5})x(\d{2,5})(?:\D|$)", line)
                if dim_match:
                    width = int(dim_match.group(1))
                    height = int(dim_match.group(2))
                break

    return {
        "duration_sec": duration_sec,
        "has_video": has_video,
        "has_audio": has_audio,
        "width": width,
        "height": height,
    }


def _probe_duration_with_ffmpeg(ffmpeg_exe: str, media_path: Path, fallback_sec: float) -> float:
    info = _probe_media_with_ffmpeg(ffmpeg_exe, media_path)
    if info["duration_sec"] is not None:
        return float(info["duration_sec"])
    return float(fallback_sec)


def _parse_last_ffmpeg_time(stderr: str) -> float | None:
    matches = re.findall(r"time=\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr or "")
    if not matches:
        return None
    h, m, s = matches[-1]
    return int(h) * 3600.0 + int(m) * 60.0 + float(s)


def _parse_last_ffmpeg_frame_count(stderr: str) -> int | None:
    matches = re.findall(r"frame=\s*(\d+)", stderr or "")
    if not matches:
        return None
    return int(matches[-1])


def _probe_stream_durations_with_ffmpeg(ffmpeg_exe: str, media_path: Path) -> dict[str, Any]:
    """Measure per-track video and audio durations alongside container metadata."""
    info = _probe_media_with_ffmpeg(ffmpeg_exe, media_path)
    video_duration_sec: float | None = None
    video_frames: int | None = None
    audio_duration_sec: float | None = None

    if info["has_video"]:
        proc_v = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", str(media_path), "-map", "0:v:0", "-f", "null", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        video_duration_sec = _parse_last_ffmpeg_time(proc_v.stderr)
        video_frames = _parse_last_ffmpeg_frame_count(proc_v.stderr)
        if video_duration_sec is None:
            video_duration_sec = info["duration_sec"]

    if info["has_audio"]:
        proc_a = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", str(media_path), "-map", "0:a:0", "-c", "copy", "-f", "null", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        audio_duration_sec = _parse_last_ffmpeg_time(proc_a.stderr)
        if audio_duration_sec is None:
            audio_duration_sec = info["duration_sec"]

    return {
        **info,
        "container_duration_sec": info["duration_sec"],
        "video_duration_sec": video_duration_sec,
        "video_frames": video_frames,
        "audio_duration_sec": audio_duration_sec,
    }


def _safe_tag(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "_", text)


def _sec_to_ms(sec: float) -> int:
    return int(round(float(sec) * 1000))


def _media_scope_dir(cache_dir: Path, is_preview: bool) -> Path:
    scope = cache_dir / ("preview" if is_preview else "full")
    scope.mkdir(parents=True, exist_ok=True)
    return scope


def _height_to_qn(max_height: int) -> int:
    if max_height <= 360:
        return 16
    if max_height <= 480:
        return 32
    if max_height <= 720:
        return 64
    return 80


def _remote_input_args(url: str, referer: str, start_sec: float, clip_dur: float) -> list[str]:
    validate_url_target(url, allowed_schemes=("http", "https"))
    return [
        "-protocol_whitelist",
        "file,http,https,httpproxy,tcp,tls,crypto",
        "-user_agent",
        UA,
        "-headers",
        f"Referer: {referer}\r\nOrigin: https://www.bilibili.com\r\n",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "2",
        "-rw_timeout",
        "15000000",
        "-ss",
        f"{start_sec:.3f}",
        "-t",
        f"{clip_dur:.3f}",
        "-i",
        url,
    ]


def _should_try_remote_slice(
    raw_paths: list[Path],
    is_sliced: bool,
    clip_dur: float,
    playable_sec: float,
    max_height: int = 480,
) -> bool:
    if not is_sliced:
        return False
    if raw_paths and all(p.is_file() and p.stat().st_size > 0 for p in raw_paths):
        return False
    if playable_sec <= 0:
        return True
    return clip_dur <= max(180.0, playable_sec * 0.45) or max_height >= 720


def compute_clip_bounds(
    duration: int,
    start: str | float | None = None,
    end: str | float | None = None,
) -> tuple[float, float, float]:
    """Resolve and validate requested [start_sec, end_sec] without mutating out-of-bounds starts."""
    req_start = 0.0 if start is None else parse_timestamp(start)
    req_end = float(duration) if end is None else parse_timestamp(end)

    if req_end <= req_start:
        raise ValueError(
            f"End timestamp ({format_timestamp(req_end)}) must be greater than start ({format_timestamp(req_start)})."
        )
    return req_start, req_end, req_end - req_start


def _resolve_playable_window(
    req_start: float,
    req_end: float,
    playable_sec: float,
    is_preview: bool,
) -> tuple[float, float, float] | dict[str, Any]:
    """Clamp requested window against actual playable duration or return RANGE_OUT_OF_BOUNDS."""
    if playable_sec <= 0.05 or req_start >= playable_sec - 0.05:
        preview_note = " (preview stream only)" if is_preview else ""
        return {
            "ok": False,
            "error_code": "RANGE_OUT_OF_BOUNDS",
            "is_preview_only": is_preview,
            "requested_start_sec": round(req_start, 3),
            "requested_end_sec": round(req_end, 3),
            "requested_start_ts": format_timestamp(req_start),
            "requested_end_ts": format_timestamp(req_end),
            "playable_duration_sec": round(max(0.0, playable_sec), 3),
            "playable_duration_ts": format_timestamp(max(0.0, playable_sec)),
            "message": (
                f"Requested range {format_timestamp(req_start)}-{format_timestamp(req_end)} starts at or beyond "
                f"playable duration ({format_timestamp(max(0.0, playable_sec))}{preview_note})."
            ),
        }

    eff_end = min(req_end, playable_sec)
    eff_dur = eff_end - req_start
    if eff_dur <= 0.05:
        return {
            "ok": False,
            "error_code": "RANGE_OUT_OF_BOUNDS",
            "is_preview_only": is_preview,
            "requested_start_sec": round(req_start, 3),
            "requested_end_sec": round(req_end, 3),
            "requested_start_ts": format_timestamp(req_start),
            "requested_end_ts": format_timestamp(req_end),
            "playable_duration_sec": round(playable_sec, 3),
            "playable_duration_ts": format_timestamp(playable_sec),
            "message": "Requested window has zero usable playable duration.",
        }
    return req_start, eff_end, eff_dur


def _coverage_fields(
    req_start: float,
    req_end: float,
    actual_start: float,
    actual_end: float,
    playable_sec: float,
    is_preview: bool,
) -> dict[str, Any]:
    actual_dur = max(0.0, actual_end - actual_start)
    is_partial = (actual_end < req_end - 0.75) or (actual_start > req_start + 0.75)
    fields: dict[str, Any] = {
        "is_preview_only": is_preview,
        "coverage_status": "partial" if is_partial else "full",
        "start_sec": int(round(actual_start)),
        "end_sec": int(round(actual_end)),
        "start_ts": format_timestamp(actual_start),
        "end_ts": format_timestamp(actual_end),
        "requested_start_sec": round(req_start, 3),
        "requested_end_sec": round(req_end, 3),
        "requested_start_ts": format_timestamp(req_start),
        "requested_end_ts": format_timestamp(req_end),
        "actual_start_sec": round(actual_start, 3),
        "actual_end_sec": round(actual_end, 3),
        "actual_start_ts": format_timestamp(actual_start),
        "actual_end_ts": format_timestamp(actual_end),
        "actual_duration_sec": round(actual_dur, 3),
        "playable_duration_sec": round(max(0.0, playable_sec), 3),
        "playable_duration_ts": format_timestamp(max(0.0, playable_sec)),
    }
    notes: list[str] = []
    if is_preview:
        notes.append(f"Preview-only stream (playable up to {format_timestamp(max(0.0, playable_sec))}).")
    if is_partial:
        notes.append(
            f"Requested {format_timestamp(req_start)}-{format_timestamp(req_end)}, "
            f"actual covered range is {format_timestamp(actual_start)}-{format_timestamp(actual_end)}."
        )
    if notes:
        fields["warning"] = " ".join(notes)
    return fields


def prepare_audio(
    client: BiliClient,
    video_info: dict[str, Any],
    page_info: dict[str, Any],
    cache_dir: Path,
    max_chunk_sec: int = 900,
    max_chunk_mb: float = 15.0,
    bitrate: str = "40k",
    start: str | None = None,
    end: str | None = None,
    allow_remote_slice: bool = False,
) -> dict[str, Any]:
    """Download/slice DASH audio and transcode/split into <=15min/<=15MB chunks for Gemini audio."""
    bvid = str(video_info["bvid"])
    cid = int(page_info["cid"])
    duration = int(page_info.get("duration") or video_info.get("duration") or 0)
    referer = f"https://www.bilibili.com/video/{bvid}"

    req_start, req_end, _ = compute_clip_bounds(duration, start, end)
    is_sliced = start is not None or end is not None
    ffmpeg_exe = find_ffmpeg()

    if not ffmpeg_exe and is_sliced:
        return {
            "ok": False,
            "error_code": "FFMPEG_REQUIRED",
            "message": "ffmpeg is required for --start/--end partial audio slicing. Run setup_media.py.",
        }

    playurl = client.get_playurl_dash(bvid, cid, qn=32)
    if not playurl["audios"]:
        raise RuntimeError("No DASH audio tracks returned for this video.")

    is_preview = bool(playurl.get("is_preview"))
    scope_dir = _media_scope_dir(cache_dir, is_preview)
    playable_sec = (playurl["timelength"] / 1000.0) if playurl.get("timelength", 0) > 0 else float(duration)

    if playable_sec > 0:
        bounded = _resolve_playable_window(req_start, req_end, playable_sec, is_preview)
        if isinstance(bounded, dict):
            return bounded
        eff_start, eff_end, eff_dur = bounded
    else:
        eff_start, eff_end, eff_dur = req_start, req_end, req_end - req_start

    stream = pick_audio_stream(playurl["audios"])
    raw_audio = scope_dir / "raw_audio.m4a"

    if not ffmpeg_exe:
        download_stream(stream["urls"], raw_audio, referer=referer)
        actual_dur = max(0.0, eff_end - eff_start)
        size_mb = round(raw_audio.stat().st_size / 1048576, 2)
        cov = _coverage_fields(req_start, req_end, eff_start, eff_end, playable_sec, is_preview)
        extra_warn = (
            "ffmpeg not found; returning raw DASH .m4a without chunking. "
            "Run setup_media.py to enable MP3 compression and automatic splitting."
            + (" File exceeds 15 MB." if size_mb > max_chunk_mb else "")
        )
        combined_warn = f"{cov['warning']} {extra_warn}".strip() if "warning" in cov else extra_warn
        return {
            "ok": True,
            "ffmpeg_available": False,
            "cached": False,
            "download_mode": "local_raw_fallback",
            "total_duration_sec": int(round(actual_dur)),
            "total_duration_ts": format_timestamp(actual_dur),
            "chunk_count": 1,
            **cov,
            "warning": combined_warn,
            "chunks": [
                {
                    "index": 1,
                    "path": str(raw_audio),
                    "start_sec": int(round(eff_start)),
                    "end_sec": int(round(eff_end)),
                    "start_ts": format_timestamp(eff_start),
                    "end_ts": format_timestamp(eff_end),
                    "size_mb": size_mb,
                    "est_tokens": int(round(actual_dur * 29)),
                }
            ],
        }

    chunks_dir = scope_dir / f"audio_{_sec_to_ms(req_start)}ms_{_sec_to_ms(req_end)}ms_{_safe_tag(bitrate)}_{int(max_chunk_sec)}"
    manifest_path = chunks_dir / "audio_manifest.json"
    if manifest_path.is_file():
        cached = json.loads(manifest_path.read_text(encoding="utf-8"))
        if cached.get("ok") and cached.get("chunks") and all(
            Path(c["path"]).is_file() and Path(c["path"]).stat().st_size > 0 for c in cached["chunks"]
        ):
            cached["cached"] = True
            return cached

    chunks_dir.mkdir(parents=True, exist_ok=True)
    full_mp3 = chunks_dir / "full_audio.mp3"
    full_m4a = chunks_dir / "full_audio.m4a"
    for stale in (full_mp3, full_m4a):
        stale.unlink(missing_ok=True)

    def _transcode_audio(input_prefix: list[str]) -> tuple[Path, str]:
        try:
            _run_ffmpeg(
                ffmpeg_exe,
                [*input_prefix, "-vn", "-ac", "1", "-ar", "24000", "-b:a", bitrate, "-c:a", "libmp3lame", str(full_mp3)],
            )
            return full_mp3, ".mp3"
        except RuntimeError:
            _run_ffmpeg(
                ffmpeg_exe,
                [*input_prefix, "-vn", "-ac", "1", "-ar", "24000", "-b:a", bitrate, "-c:a", "aac", str(full_m4a)],
            )
            return full_m4a, ".m4a"

    full_file: Path | None = None
    ext = ".mp3"
    download_mode = "local_cached_track"
    real_playable_sec = playable_sec

    if allow_remote_slice and _should_try_remote_slice([raw_audio], is_sliced, eff_dur, playable_sec):
        for r_url in stream["urls"][:2]:
            try:
                remote_args = _remote_input_args(r_url, referer, eff_start, eff_dur)
                candidate_file, candidate_ext = _transcode_audio(remote_args)
                probe = _probe_media_with_ffmpeg(ffmpeg_exe, candidate_file)
                if candidate_file.is_file() and candidate_file.stat().st_size > 0 and probe["has_audio"] and (probe["duration_sec"] or 0.0) > 0.05:
                    full_file = candidate_file
                    ext = candidate_ext
                    download_mode = "remote_range_slice"
                    break
            except Exception:
                pass
            for stale in (full_mp3, full_m4a):
                stale.unlink(missing_ok=True)

    if full_file is None:
        download_stream(stream["urls"], raw_audio, referer=referer)
        real_playable_sec = _probe_duration_with_ffmpeg(ffmpeg_exe, raw_audio, playable_sec or duration)
        bounded_real = _resolve_playable_window(req_start, req_end, real_playable_sec, is_preview)
        if isinstance(bounded_real, dict):
            return bounded_real
        eff_start, eff_end, eff_dur = bounded_real
        local_args = (
            ["-ss", f"{eff_start:.3f}", "-t", f"{eff_dur:.3f}", "-i", str(raw_audio)]
            if is_sliced or eff_end < real_playable_sec - 0.1
            else ["-i", str(raw_audio)]
        )
        full_file, ext = _transcode_audio(local_args)
        download_mode = "local_cached_track"

    probe = _probe_media_with_ffmpeg(ffmpeg_exe, full_file)
    actual_dur = float(probe["duration_sec"] or 0.0)
    if not probe["has_audio"] or actual_dur <= 0.05:
        full_file.unlink(missing_ok=True)
        return {
            "ok": False,
            "error_code": "EMPTY_MEDIA_OUTPUT",
            "is_preview_only": is_preview,
            "message": "Produced audio file has no readable audio stream or zero duration.",
        }

    actual_end = eff_start + actual_dur
    if real_playable_sec > 0:
        actual_end = min(real_playable_sec, actual_end)

    full_size_mb = full_file.stat().st_size / 1048576
    effective_chunk_sec = max(60, int(max_chunk_sec))
    if full_size_mb > max_chunk_mb and actual_dur > 0:
        mb_based_sec = int(actual_dur * (max_chunk_mb * 0.85) / full_size_mb)
        effective_chunk_sec = max(60, min(effective_chunk_sec, mb_based_sec))

    chunks: list[dict[str, Any]] = []
    if actual_dur <= effective_chunk_sec and full_size_mb <= max_chunk_mb:
        part_path = chunks_dir / f"audio_part_01{ext}"
        full_file.replace(part_path)
        chunks.append(
            {
                "index": 1,
                "path": str(part_path),
                "start_sec": int(round(eff_start)),
                "end_sec": int(round(actual_end)),
                "start_ts": format_timestamp(eff_start),
                "end_ts": format_timestamp(actual_end),
                "size_mb": round(part_path.stat().st_size / 1048576, 2),
                "est_tokens": int(round(actual_dur * 29)),
            }
        )
    else:
        for old in chunks_dir.glob(f"audio_part_*{ext}"):
            old.unlink(missing_ok=True)
        pattern = str(chunks_dir / f"audio_part_%02d{ext}")
        _run_ffmpeg(
            ffmpeg_exe,
            [
                "-i",
                str(full_file),
                "-c",
                "copy",
                "-f",
                "segment",
                "-segment_time",
                str(effective_chunk_sec),
                "-segment_start_number",
                "1",
                "-reset_timestamps",
                "1",
                pattern,
            ],
        )
        full_file.unlink(missing_ok=True)
        part_files = sorted(chunks_dir.glob(f"audio_part_*{ext}"))
        cursor = eff_start
        for idx, pf in enumerate(part_files, start=1):
            remaining = max(0.1, actual_end - cursor)
            part_dur = _probe_duration_with_ffmpeg(ffmpeg_exe, pf, min(float(effective_chunk_sec), remaining))
            chunk_end = min(actual_end, cursor + part_dur)
            chunks.append(
                {
                    "index": idx,
                    "path": str(pf),
                    "start_sec": int(round(cursor)),
                    "end_sec": int(round(chunk_end)),
                    "start_ts": format_timestamp(cursor),
                    "end_ts": format_timestamp(chunk_end),
                    "size_mb": round(pf.stat().st_size / 1048576, 2),
                    "est_tokens": int(round(max(0.0, chunk_end - cursor) * 29)),
                }
            )
            cursor = chunk_end

    cov = _coverage_fields(req_start, req_end, eff_start, actual_end, real_playable_sec, is_preview)
    result = {
        "ok": True,
        "ffmpeg_available": True,
        "cached": False,
        "download_mode": download_mode,
        "total_duration_sec": int(round(actual_dur)),
        "total_duration_ts": format_timestamp(actual_dur),
        "chunk_count": len(chunks),
        **cov,
        "chunks": chunks,
    }
    manifest_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def prepare_video(
    client: BiliClient,
    video_info: dict[str, Any],
    page_info: dict[str, Any],
    cache_dir: Path,
    start: str | None = None,
    end: str | None = None,
    max_height: int = 480,
    fps: float = 1.0,
    max_video_sec: int = 600,
    max_size_mb: float = 18.0,
    force: bool = False,
    allow_remote_slice: bool = False,
) -> dict[str, Any]:
    """Prepare a compact targeted MP4 clip for Gemini native video reading, with per-track coverage checks."""
    bvid = str(video_info["bvid"])
    cid = int(page_info["cid"])
    duration = int(page_info.get("duration") or video_info.get("duration") or 0)
    referer = f"https://www.bilibili.com/video/{bvid}"

    req_start, req_end, req_dur = compute_clip_bounds(duration, start, end)
    is_sliced = start is not None or end is not None
    ffmpeg_exe = find_ffmpeg()

    if req_dur > max_video_sec and not force:
        guard_rate = 107 if (ffmpeg_exe and fps <= 1.0) else 263
        return {
            "ok": False,
            "error_code": "VIDEO_TOO_LONG",
            "clip_duration_sec": int(round(req_dur)),
            "max_video_sec": max_video_sec,
            "est_tokens": int(round(req_dur * guard_rate)),
            "suggestion": (
                f"Clip duration ({int(round(req_dur))}s) exceeds the {max_video_sec}s guardrail "
                f"(~{int(round(req_dur * guard_rate)):,} video tokens). "
                "First locate key timestamps via `inspect` or `audio`, then pass `--start` and `--end` "
                "(15s-3min slices), or use `frames` for scene-deduplicated keyframes. Pass `--force` to override."
            ),
        }

    qn = _height_to_qn(max_height)

    if not ffmpeg_exe:
        if is_sliced:
            return {
                "ok": False,
                "error_code": "FFMPEG_REQUIRED",
                "message": "ffmpeg is required for --start/--end video trimming. Run setup_media.py to install imageio-ffmpeg.",
            }
        html5 = client.get_playurl_html5(bvid, cid, qn=min(qn, 32))
        if not html5["durl"]:
            return {
                "ok": False,
                "error_code": "FFMPEG_REQUIRED",
                "message": "HTML5 single-file MP4 unavailable and ffmpeg is missing. Run setup_media.py.",
            }
        if len(html5["durl"]) > 1:
            return {
                "ok": False,
                "error_code": "FFMPEG_REQUIRED",
                "segment_count": len(html5["durl"]),
                "message": (
                    f"HTML5 stream is split into {len(html5['durl'])} segments; "
                    "ffmpeg is required to merge or trim multi-segment video. Run setup_media.py."
                ),
            }

        is_preview = bool(html5.get("is_preview"))
        scope_dir = _media_scope_dir(cache_dir, is_preview)
        out_mp4 = scope_dir / f"video_html5_qn{min(qn, 32)}.mp4"
        download_stream(html5["durl"][0]["urls"], out_mp4, referer=referer)
        seg_ms = int(html5["durl"][0].get("length_ms") or html5.get("timelength") or 0)
        playable_sec = (seg_ms / 1000.0) if seg_ms > 0 else float(duration)
        actual_end = min(req_end, playable_sec) if playable_sec > 0 else req_end
        cov = _coverage_fields(req_start, req_end, req_start, actual_end, playable_sec, is_preview)
        size_mb = round(out_mp4.stat().st_size / 1048576, 2)
        extra_warn = "ffmpeg not found; downloaded full HTML5 MP4 without fps/size optimization."
        combined_warn = f"{cov['warning']} {extra_warn}".strip() if "warning" in cov else extra_warn
        return {
            "ok": True,
            "ffmpeg_available": False,
            "cached": False,
            "download_mode": "local_html5_fallback",
            "path": str(out_mp4),
            "size_mb": size_mb,
            "est_tokens": int(round(max(0.0, actual_end - req_start) * 263)),
            "video_coverage_status": cov["coverage_status"],
            "audio_coverage_status": cov["coverage_status"],
            **cov,
            "warning": combined_warn,
        }

    playurl = client.get_playurl_dash(bvid, cid, qn=qn)
    is_preview = bool(playurl.get("is_preview"))
    scope_dir = _media_scope_dir(cache_dir, is_preview)
    v_stream = pick_video_stream(playurl["videos"], max_height=max_height)
    playable_sec = (playurl["timelength"] / 1000.0) if playurl.get("timelength", 0) > 0 else float(duration)

    if playable_sec > 0:
        bounded = _resolve_playable_window(req_start, req_end, playable_sec, is_preview)
        if isinstance(bounded, dict):
            return bounded
        eff_start, eff_end, eff_dur = bounded
    else:
        eff_start, eff_end, eff_dur = req_start, req_end, req_dur

    clip_name = f"clip_{_sec_to_ms(req_start)}ms_{_sec_to_ms(req_end)}ms_h{max_height}_fps{fps:g}.mp4"
    out_mp4 = scope_dir / _safe_tag(clip_name)
    meta_path = out_mp4.with_suffix(".meta.json")
    compact_rate = 107 if fps <= 1.0 else min(263, int(round(107 * fps)))

    if out_mp4.is_file() and out_mp4.stat().st_size > 0 and meta_path.is_file():
        cached = json.loads(meta_path.read_text(encoding="utf-8"))
        if cached.get("video_coverage_status"):
            probe_cached = _probe_media_with_ffmpeg(ffmpeg_exe, out_mp4)
            if probe_cached["has_video"] and (probe_cached["duration_sec"] or 0.0) > 0.05:
                cached["cached"] = True
                return cached
        out_mp4.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)

    has_audio = bool(playurl["audios"])
    a_stream = pick_audio_stream(playurl["audios"]) if has_audio else None
    raw_video = scope_dir / f"raw_video_{v_stream['height']}p.m4s"
    raw_audio = scope_dir / "raw_audio.m4a"
    raw_needed = [raw_video, raw_audio] if has_audio else [raw_video]

    def _encode_from_inputs(input_args: list[str], target_height: int, crf: int) -> None:
        vf = f"scale=-2:min(ih\\,{target_height}),fps={fps}"
        args = [
            *input_args,
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
        ]
        if has_audio:
            args += ["-c:a", "aac", "-ac", "1", "-b:a", "48k"]
        else:
            args += ["-an"]
        args += ["-movflags", "+faststart", str(out_mp4)]
        _run_ffmpeg(ffmpeg_exe, args)

    def _encode_with_size_cap(build_inputs_fn, target_height: int) -> int:
        out_mp4.unlink(missing_ok=True)
        _encode_from_inputs(build_inputs_fn(), target_height, 30)
        size_mb_local = out_mp4.stat().st_size / 1048576
        eff_h = min(target_height, v_stream["height"] or target_height)
        if size_mb_local > max_size_mb:
            out_mp4.unlink(missing_ok=True)
            step_h = 720 if eff_h > 720 else (480 if eff_h > 480 else 360)
            eff_h = min(step_h, v_stream["height"] or step_h)
            _encode_from_inputs(build_inputs_fn(), eff_h, 34)
        return eff_h

    download_mode = "local_cached_track"
    real_video_playable_sec = playable_sec
    real_audio_playable_sec = playable_sec
    effective_h = min(max_height, v_stream["height"] or max_height)
    remote_ok = False

    if allow_remote_slice and _should_try_remote_slice(raw_needed, is_sliced, eff_dur, playable_sec, max_height=max_height):
        for v_url in v_stream["urls"][:2]:
            a_url = a_stream["urls"][0] if (a_stream and a_stream["urls"]) else None
            try:
                def _remote_args_fn(vu: str = v_url, au: str | None = a_url) -> list[str]:
                    args = _remote_input_args(vu, referer, eff_start, eff_dur)
                    if has_audio and au:
                        args += _remote_input_args(au, referer, eff_start, eff_dur)
                    return args

                effective_h = _encode_with_size_cap(_remote_args_fn, max_height)
                probe_remote = _probe_media_with_ffmpeg(ffmpeg_exe, out_mp4)
                if out_mp4.is_file() and out_mp4.stat().st_size > 0 and probe_remote["has_video"] and (probe_remote["duration_sec"] or 0.0) > 0.05:
                    download_mode = "remote_range_slice"
                    remote_ok = True
                    break
            except Exception:
                pass
            out_mp4.unlink(missing_ok=True)

    if not remote_ok:
        download_stream(v_stream["urls"], raw_video, referer=referer)
        if has_audio and a_stream:
            download_stream(a_stream["urls"], raw_audio, referer=referer)

        real_video_playable_sec = _probe_duration_with_ffmpeg(ffmpeg_exe, raw_video, playable_sec or duration)
        if has_audio and a_stream:
            real_audio_playable_sec = _probe_duration_with_ffmpeg(ffmpeg_exe, raw_audio, playable_sec or duration)
        bounded_real = _resolve_playable_window(req_start, req_end, real_video_playable_sec, is_preview)
        if isinstance(bounded_real, dict):
            return bounded_real
        eff_start, eff_end, eff_dur = bounded_real

        def _local_args_fn() -> list[str]:
            args = ["-ss", f"{eff_start:.3f}", "-t", f"{eff_dur:.3f}", "-i", str(raw_video)]
            if has_audio:
                args += ["-ss", f"{eff_start:.3f}", "-t", f"{eff_dur:.3f}", "-i", str(raw_audio)]
            return args

        effective_h = _encode_with_size_cap(_local_args_fn, max_height)
        download_mode = "local_cached_track"

    probe_out = _probe_stream_durations_with_ffmpeg(ffmpeg_exe, out_mp4)
    video_dur = float(probe_out["video_duration_sec"] or 0.0)
    video_frames = int(probe_out["video_frames"] or 0)
    if not probe_out["has_video"] or video_dur <= 0.05 or video_frames <= 0:
        out_mp4.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        return {
            "ok": False,
            "error_code": "EMPTY_MEDIA_OUTPUT",
            "is_preview_only": is_preview,
            "message": "Produced video clip contains no readable video stream or has zero duration.",
        }

    video_actual_end = eff_start + video_dur
    if not remote_ok and real_video_playable_sec > 0:
        video_actual_end = min(real_video_playable_sec, video_actual_end)

    audio_dur = float(probe_out["audio_duration_sec"] or 0.0) if (has_audio and probe_out["has_audio"]) else 0.0
    audio_actual_end: float | None = None
    if has_audio and probe_out["has_audio"] and audio_dur > 0.05:
        audio_actual_end = eff_start + audio_dur
        if not remote_ok and real_audio_playable_sec > 0:
            audio_actual_end = min(real_audio_playable_sec, audio_actual_end)

    video_is_partial = (video_actual_end < req_end - 0.75) or (eff_start > req_start + 0.75)
    video_cov_status = "partial" if video_is_partial else "full"
    if not has_audio:
        audio_cov_status = "absent"
        audio_is_partial = False
    else:
        audio_is_partial = (
            audio_actual_end is None
            or (audio_actual_end < req_end - 0.75)
            or (eff_start > req_start + 0.75)
        )
        audio_cov_status = "partial" if audio_is_partial else "full"

    cov = _coverage_fields(req_start, req_end, eff_start, video_actual_end, real_video_playable_sec, is_preview)
    cov["coverage_status"] = "partial" if (video_is_partial or audio_is_partial) else "full"
    if has_audio and audio_actual_end is not None and abs(audio_actual_end - video_actual_end) > 0.75:
        mismatch_note = (
            f"Video track covers {format_timestamp(eff_start)}-{format_timestamp(video_actual_end)}, "
            f"while audio track covers {format_timestamp(eff_start)}-{format_timestamp(audio_actual_end)}."
        )
        cov["warning"] = f"{cov['warning']} {mismatch_note}".strip() if "warning" in cov else mismatch_note

    size_mb = round(out_mp4.stat().st_size / 1048576, 2)
    container_dur = float(probe_out["container_duration_sec"] or video_dur)
    result = {
        "ok": True,
        "ffmpeg_available": True,
        "cached": False,
        "download_mode": download_mode,
        "path": str(out_mp4),
        "height": effective_h,
        "source_height": int(v_stream.get("height") or effective_h),
        "fps": fps,
        "size_mb": size_mb,
        "est_tokens": int(round(max(video_dur, audio_dur if has_audio else 0.0) * compact_rate)),
        "container_duration_sec": round(container_dur, 3),
        "video_duration_sec": round(video_dur, 3),
        "video_frames": video_frames,
        "video_actual_start_sec": round(eff_start, 3),
        "video_actual_end_sec": round(video_actual_end, 3),
        "video_actual_start_ts": format_timestamp(eff_start),
        "video_actual_end_ts": format_timestamp(video_actual_end),
        "video_coverage_status": video_cov_status,
        "audio_duration_sec": round(audio_dur, 3),
        "audio_actual_start_sec": round(eff_start, 3) if audio_actual_end is not None else None,
        "audio_actual_end_sec": round(audio_actual_end, 3) if audio_actual_end is not None else None,
        "audio_actual_start_ts": format_timestamp(eff_start) if audio_actual_end is not None else None,
        "audio_actual_end_ts": format_timestamp(audio_actual_end) if audio_actual_end is not None else None,
        "audio_coverage_status": audio_cov_status,
        **cov,
    }
    meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def extract_keyframes(
    client: BiliClient,
    video_info: dict[str, Any],
    page_info: dict[str, Any],
    cache_dir: Path,
    start: str | None = None,
    end: str | None = None,
    threshold: float = 0.25,
    min_interval_sec: float = 8.0,
    max_frames: int = 24,
    max_height: int = 480,
    allow_remote_slice: bool = False,
) -> dict[str, Any]:
    """Extract scene-change deduplicated keyframes preserving source PTS and discrete sampling semantics."""
    if int(max_frames) < 1:
        raise ValueError(f"max_frames must be >= 1, got {max_frames}")
    max_frames = int(max_frames)

    ffmpeg_exe = find_ffmpeg()
    if not ffmpeg_exe:
        return {
            "ok": False,
            "error_code": "FFMPEG_REQUIRED",
            "message": "ffmpeg is required for keyframe extraction. Run setup_media.py to install imageio-ffmpeg.",
        }

    bvid = str(video_info["bvid"])
    cid = int(page_info["cid"])
    duration = int(page_info.get("duration") or video_info.get("duration") or 0)
    referer = f"https://www.bilibili.com/video/{bvid}"

    req_start, req_end, req_dur = compute_clip_bounds(duration, start, end)
    is_sliced = start is not None or end is not None
    qn = _height_to_qn(max_height)

    playurl = client.get_playurl_dash(bvid, cid, qn=qn)
    is_preview = bool(playurl.get("is_preview"))
    scope_dir = _media_scope_dir(cache_dir, is_preview)
    v_stream = pick_video_stream(playurl["videos"], max_height=max_height)
    playable_sec = (playurl["timelength"] / 1000.0) if playurl.get("timelength", 0) > 0 else float(duration)

    if playable_sec > 0:
        bounded = _resolve_playable_window(req_start, req_end, playable_sec, is_preview)
        if isinstance(bounded, dict):
            return bounded
        eff_start, eff_end, eff_dur = bounded
    else:
        eff_start, eff_end, eff_dur = req_start, req_end, req_dur

    tag = (
        f"frames_{_sec_to_ms(req_start)}ms_{_sec_to_ms(req_end)}ms"
        f"_h{max_height}_t{threshold:g}_m{_sec_to_ms(min_interval_sec)}ms_n{max_frames}"
    )
    out_dir = scope_dir / _safe_tag(tag)
    manifest_path = out_dir / "frames_manifest.json"
    if manifest_path.is_file():
        cached = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            cached.get("ok")
            and cached.get("coverage_mode")
            and cached.get("frames")
            and all(Path(f["path"]).is_file() for f in cached["frames"])
        ):
            cached["cached"] = True
            return cached

    raw_video = scope_dir / f"raw_video_{v_stream['height']}p.m4s"
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.jpg"):
        old.unlink(missing_ok=True)

    max_width = max(960, int(round(max_height * 16 / 9)))
    jpeg_q = "3" if max_height >= 720 else "4"
    tmp_pattern = str(out_dir / "raw_%05d.jpg")

    def _extract_input_duration(stderr: str) -> float | None:
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr or "")
        if not m:
            return None
        return int(m.group(1)) * 3600.0 + int(m.group(2)) * 60.0 + float(m.group(3))

    def _run_extract_passes(
        input_args: list[str],
        clip_duration_sec: float,
    ) -> tuple[list[Path], list[float], bool, float, float | None]:
        proc = _run_ffmpeg(
            ffmpeg_exe,
            [
                *input_args,
                "-vf",
                f"select='gt(scene,{threshold})',scale='min({max_width},iw)':-2,format=yuvj420p,showinfo",
                "-vsync",
                "vfr",
                "-strict",
                "unofficial",
                "-q:v",
                jpeg_q,
                tmp_pattern,
            ],
            check=False,
        )
        pts_local = [max(0.0, float(m.group(1))) for m in re.finditer(r"pts_time:\s*(-?\d+(?:\.\d+)?)", proc.stderr)]
        raw_local = sorted(out_dir.glob("raw_*.jpg"))
        detected_dur = _extract_input_duration(proc.stderr)

        if len(raw_local) >= 3:
            return raw_local, pts_local, False, min_interval_sec, detected_dur

        for old in raw_local:
            old.unlink(missing_ok=True)
        target_count = max(3, min(max_frames, 8)) if clip_duration_sec >= 20 else max(1, min(max_frames, 3))
        interval = max(1.0, clip_duration_sec / target_count)
        proc = _run_ffmpeg(
            ffmpeg_exe,
            [
                *input_args,
                "-vf",
                (
                    f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{interval:.3f})',"
                    f"scale='min({max_width},iw)':-2,format=yuvj420p,showinfo"
                ),
                "-vsync",
                "vfr",
                "-strict",
                "unofficial",
                "-q:v",
                jpeg_q,
                tmp_pattern,
            ],
            check=False,
        )
        pts_local = [max(0.0, float(m.group(1))) for m in re.finditer(r"pts_time:\s*(-?\d+(?:\.\d+)?)", proc.stderr)]
        raw_local = sorted(out_dir.glob("raw_*.jpg"))
        detected_dur = detected_dur or _extract_input_duration(proc.stderr)
        return raw_local, pts_local, True, interval, detected_dur

    raw_files: list[Path] = []
    pts_list: list[float] = []
    used_uniform_fallback = False
    interval_used = min_interval_sec
    detected_source_dur: float | None = None
    download_mode = "local_cached_track"
    real_playable_sec = playable_sec
    remote_ok = False

    if allow_remote_slice and _should_try_remote_slice([raw_video], is_sliced, eff_dur, playable_sec, max_height=max_height):
        for v_url in v_stream["urls"][:2]:
            try:
                remote_args = _remote_input_args(v_url, referer, eff_start, eff_dur)
                cand_files, cand_pts, cand_unif, cand_iv, cand_dur = _run_extract_passes(remote_args, eff_dur)
                if cand_files:
                    raw_files = cand_files
                    pts_list = cand_pts
                    used_uniform_fallback = cand_unif
                    interval_used = cand_iv
                    detected_source_dur = cand_dur
                    download_mode = "remote_range_slice"
                    remote_ok = True
                    break
            except Exception:
                pass
            for old in out_dir.glob("raw_*.jpg"):
                old.unlink(missing_ok=True)

    if not remote_ok:
        download_stream(v_stream["urls"], raw_video, referer=referer)
        real_playable_sec = _probe_duration_with_ffmpeg(ffmpeg_exe, raw_video, playable_sec or duration)
        detected_source_dur = real_playable_sec
        bounded_real = _resolve_playable_window(req_start, req_end, real_playable_sec, is_preview)
        if isinstance(bounded_real, dict):
            return bounded_real
        eff_start, eff_end, eff_dur = bounded_real
        local_args = ["-ss", f"{eff_start:.3f}", "-t", f"{eff_dur:.3f}", "-i", str(raw_video)]
        raw_files, pts_list, used_uniform_fallback, interval_used, pass_dur = _run_extract_passes(local_args, eff_dur)
        if pass_dur and pass_dur > 0:
            detected_source_dur = min(detected_source_dur, pass_dur)
            real_playable_sec = detected_source_dur
        download_mode = "local_cached_track"

    effective_playable = detected_source_dur if (detected_source_dur and detected_source_dur > 0) else real_playable_sec
    actual_window_end = min(eff_end, effective_playable) if effective_playable > 0 else eff_end

    paired: list[tuple[Path, float]] = []
    for idx, fpath in enumerate(raw_files):
        rel_sec = pts_list[idx] if idx < len(pts_list) else (idx * max(0.0, actual_window_end - eff_start) / max(1, len(raw_files)))
        paired.append((fpath, eff_start + rel_sec))

    if used_uniform_fallback:
        filtered = paired
    else:
        filtered = []
        last_kept = -1e9
        for fpath, g_sec in paired:
            if g_sec - last_kept >= min_interval_sec or not filtered:
                filtered.append((fpath, g_sec))
                last_kept = g_sec
            else:
                fpath.unlink(missing_ok=True)

    # Cap at max_frames cleanly (including max_frames == 1)
    if len(filtered) > max_frames:
        if max_frames == 1:
            keep_indices = {0}
        else:
            keep_indices = {
                int(round(i * (len(filtered) - 1) / (max_frames - 1)))
                for i in range(max_frames)
            }
        kept: list[tuple[Path, float]] = []
        for idx, item in enumerate(filtered):
            if idx in keep_indices:
                kept.append(item)
            else:
                item[0].unlink(missing_ok=True)
        filtered = kept

    frames: list[dict[str, Any]] = []
    for idx, (fpath, g_sec) in enumerate(filtered, start=1):
        ts_label = format_timestamp(g_sec).replace(":", "m") + "s"
        final_path = out_dir / f"frame_{idx:03d}_{ts_label}.jpg"
        fpath.replace(final_path)
        frames.append(
            {
                "index": idx,
                "seconds": round(g_sec, 2),
                "timestamp": format_timestamp(g_sec),
                "path": str(final_path),
                "size_kb": round(final_path.stat().st_size / 1024, 1),
            }
        )

    cov = _coverage_fields(req_start, req_end, eff_start, actual_window_end, effective_playable, is_preview)
    if not frames:
        manifest_path.unlink(missing_ok=True)
        return {
            "ok": False,
            "error_code": "NO_FRAMES_EXTRACTED",
            "frame_count": 0,
            "frames": [],
            "coverage_mode": "sampled_keyframes",
            "window_coverage_status": "partial",
            **cov,
            "coverage_status": "partial",
            "message": "ffmpeg extracted 0 usable keyframes for the requested window.",
        }

    window_is_partial = (actual_window_end < req_end - 0.75) or (eff_start > req_start + 0.75)
    if remote_ok and not detected_source_dur and frames[-1]["seconds"] < req_end - max(interval_used, 2.0):
        window_is_partial = True
    window_cov_status = "partial" if window_is_partial else "full"
    cov["coverage_status"] = "partial" if window_is_partial else "sampled"

    eff_height = min(max_height, int(v_stream.get("height") or max_height))
    result = {
        "ok": True,
        "ffmpeg_available": True,
        "cached": False,
        "download_mode": download_mode,
        "height": eff_height,
        "source_height": int(v_stream.get("height") or eff_height),
        "coverage_mode": "sampled_keyframes",
        "window_coverage_status": window_cov_status,
        "sampling_window_start_sec": round(eff_start, 3),
        "sampling_window_end_sec": round(actual_window_end, 3),
        "sampling_window_start_ts": format_timestamp(eff_start),
        "sampling_window_end_ts": format_timestamp(actual_window_end),
        "source_video_duration_sec": round(effective_playable, 3) if effective_playable > 0 else None,
        "first_frame_sec": frames[0]["seconds"],
        "last_frame_sec": frames[-1]["seconds"],
        "first_frame_ts": frames[0]["timestamp"],
        "last_frame_ts": frames[-1]["timestamp"],
        "frame_timestamps": [f["timestamp"] for f in frames],
        "frame_count": len(frames),
        "frames": frames,
        **cov,
    }
    manifest_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
