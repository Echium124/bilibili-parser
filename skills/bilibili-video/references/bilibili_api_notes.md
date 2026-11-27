# Bilibili API & Pitfall Reference

Load this file only when diagnosing Bilibili API failures, subtitle gaps, or media stream issues.

## Key Endpoints & Auth Behavior

- `x/frontend/finger/spi`: Anonymous endpoint returning `buvid3` / `buvid4`. Required alongside desktop `User-Agent` and `Referer` to prevent `HTTP 412`.
- `x/web-interface/nav`: Returns daily rotating `wbi_img.{img_url, sub_url}` keys even when `code == -101` (not logged in).
- `x/player/wbi/v2`: Returns subtitle list. When anonymous, `need_login_subtitle: true` and `subtitles: []` even if the video actually has CC/AI subtitles.
- `x/web-interface/view/conclusion/get`: Official Bilibili AI summary/outline. Requires valid `SESSDATA`.
- `x/player/wbi/playurl`:
  - `fnval=4048`: DASH separated video & audio tracks. Anonymous requests work for audio (`30216`, `30232`, `30280`) and up to 480p video; higher resolutions require valid `SESSDATA`.
  - Quality (`qn`) mapping used by CLI `--height`: `16` = 360p, `32` = 480p, `64` = 720p, `80` = 1080p (Bilibili automatically downgrades if the video or auth level lacks the requested `qn`).
  - `fnval=1&platform=html5`: Single or segmented MP4 fallback when `ffmpeg` is absent (multi-segment HTML5 streams require `ffmpeg` to merge/trim).
- `x/v1/dm/list.so`: Danmaku XML compressed with raw deflate (`zlib.decompress(raw, -zlib.MAX_WBITS)`).

## Structured Source Statuses & Coverage Fields

- `inspect` reports per-source `status` in `sources_status`:
  - `available`: Data fetched cleanly and usable.
  - `absent`: Endpoint succeeded (`code == 0` or closed replies), no track/summary/comments exist.
  - `login_required`: Requires authenticated session (`SESSDATA`).
  - `upstream_error`: API returned non-zero risk-control/rate-limit code (e.g., `-352`, HTTP `412`) or network/parse error; degraded results are never cached for 1h.
  - `skipped`: Optional source skipped by CLI flags (e.g., `--comments 0`, omitted `--with-danmaku`).
- `audio` / `video` / `frames` coverage fields:
  - `audio` / `video` return `coverage_status` (`full` vs `partial`), and `video` reports per-track `video_coverage_status` / `audio_coverage_status` alongside `video_actual_end_ts` / `audio_actual_end_ts` (never using container duration alone to mask a shorter video track).
  - `frames` returns `coverage_mode: "sampled_keyframes"`, `coverage_status: "sampled" | "partial"`, `window_coverage_status: "full" | "partial"`, and `frame_timestamps` preserving original source-frame `pts_time`.
  - `RANGE_OUT_OF_BOUNDS` / `EMPTY_MEDIA_OUTPUT` / `NO_FRAMES_EXTRACTED`: Fail explicitly with `ok: false` when nothing usable exists in the requested window.
- Network security boundary:
  - Default downloads run through Python `safe_urlopen()` (with standard HTTP redirect/error handling, HTTP `200`/`206` check on media streams, per-hop host/IP validation, and cross-host `Cookie`/`Authorization` stripping). FFmpeg reads local cached files by default (`--remote-slice` is opt-in because FFmpeg manages its own HTTP redirects).
  - Direct DNS resolution failures and literal private/loopback/Fake-IP (`198.18.0.0/15`) addresses are blocked (`UNSAFE_URL`). When a local HTTP/HTTPS proxy is configured (or `BILIBILI_ALLOW_PROXY_FAKE_IP=1` is set), domain names resolved to `198.18.0.0/15` TUN Fake-IPs are permitted.

## Common Error Codes

| Code / Status | Meaning | Action |
| :--- | :--- | :--- |
| `HTTP 412` | Edge risk-control / rate limit | Ensure `buvid3` + `Referer`, retry later, or sign in via `login` |
| `-101` | Not logged in | Normal for anonymous `nav`/`conclusion/get`; use Tier 2 `audio` or run `login` |
| `-352` | WBI signature mismatch / risk control | `BiliClient` auto-refreshes WBI keys once; if persistent, wait or log in |
| `-404` / `62002` | Video deleted, private, or invisible | Report clearly to the user |
| `UNSAFE_URL` | Blocked URL scheme, local/private IP, or untrusted redirect | Verify link is public `bilibili.com` / `b23.tv` / CDN HTTPS URL |
| `is_preview: true` | Paid/charging/VIP preview clip only | Media is isolated under `preview/`; warn user of preview truncation |

## Why `--cookies-from-browser` Is Avoided on Windows

Chrome/Edge 127+ on Windows encrypts cookies with App-Bound Encryption tied to a SYSTEM service, causing `yt-dlp --cookies-from-browser` to fail or hit file locks while browsers are open. Using Bilibili's official `passport.bilibili.com/x/passport-login/web/qrcode/*` endpoints stores a dedicated session in `.auth/cookies.json` without touching browser profiles. Login/logout automatically invalidates stale `inspect` caches, and cookies are sent strictly to HTTPS `*.bilibili.com` trusted endpoints without cross-host redirect forwarding.
