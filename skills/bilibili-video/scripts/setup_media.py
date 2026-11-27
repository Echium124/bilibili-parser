"""Idempotent setup script for bilibili-parser's isolated .venv (imageio-ffmpeg + qrcode[pil])."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
VENV_DIR = PLUGIN_ROOT / ".venv"


def _venv_python() -> Path:
    win = VENV_DIR / "Scripts" / "python.exe"
    if win.is_file():
        return win
    posix = VENV_DIR / "bin" / "python"
    return posix if posix.is_file() else win


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if not VENV_DIR.is_dir():
        subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)], check=True)

    py = _venv_python()
    if not py.is_file():
        raise RuntimeError(f"Virtualenv python not found at {py}")

    subprocess.run(
        [str(py), "-m", "pip", "install", "--upgrade", "imageio-ffmpeg", "qrcode[pil]"],
        check=True,
    )

    verify_code = (
        "import json, imageio_ffmpeg, qrcode, PIL; "
        "print(json.dumps({'ok': True, 'ffmpeg_path': imageio_ffmpeg.get_ffmpeg_exe(), "
        "'qrcode_available': True, 'pil_available': True}, ensure_ascii=False))"
    )
    proc = subprocess.run(
        [str(py), "-c", verify_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        check=True,
    )
    print(proc.stdout.strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
