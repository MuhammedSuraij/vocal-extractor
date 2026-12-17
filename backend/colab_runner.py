"""Standalone Google Colab GPU runner for the Vocal Extractor backend.

Run inside Google Colab (with Runtime -> Change runtime type -> T4 GPU):
    !python backend/colab_runner.py

Options:
    --tunnel cloudflare   Free HTTPS tunnel with no account required (default)
    --tunnel ngrok        Use pyngrok (set NGROK_AUTHTOKEN env var or --ngrok-token)
    --port 8000           Port for FastAPI/Uvicorn
    --skip-install        Skip pip/apt dependency checks
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    print(f"$ {' '.join(cmd)}")
    return subprocess.run(cmd, check=check)


def ensure_dependencies(use_ngrok: bool) -> None:
    """Install FFmpeg and Python packages when running in a fresh Colab runtime."""
    if shutil.which("ffmpeg") is None:
        print("[setup] Installing ffmpeg...")
        if shutil.which("apt-get"):
            run_cmd(["apt-get", "update", "-qq"])
            run_cmd(["apt-get", "install", "-y", "-qq", "ffmpeg"])
        else:
            print("[warn] apt-get not available; please install ffmpeg manually.")

    pkgs = ["fastapi", "uvicorn[standard]", "python-multipart", "demucs"]
    if use_ngrok:
        pkgs.append("pyngrok")

    print("[setup] Installing Python packages:", ", ".join(pkgs))
    run_cmd([sys.executable, "-m", "pip", "install", "-q", *pkgs])


def print_hardware_status() -> None:
    try:
        import torch  # noqa: PLC0415

        if torch.cuda.is_available():
            print(f"[gpu] CUDA active: {torch.cuda.get_device_name(0)}")
        else:
            print(
                "[warn] CUDA not detected. In Colab, go to Runtime -> Change runtime type -> T4 GPU."
            )
    except Exception as exc:
        print(f"[warn] Could not inspect PyTorch CUDA status: {exc}")


def wait_for_server(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/api/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"FastAPI server did not become ready on port {port} within {timeout}s.")


def start_cloudflare_tunnel(port: int) -> tuple[subprocess.Popen, str]:
    cloudflared_bin = shutil.which("cloudflared")
    if cloudflared_bin is None:
        local_bin = Path("/tmp/cloudflared")
        if not local_bin.exists():
            print("[tunnel] Downloading cloudflared binary...")
            dl_url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
            urllib.request.urlretrieve(dl_url, local_bin)
            local_bin.chmod(0o755)
        cloudflared_bin = str(local_bin)

    proc = subprocess.Popen(
        [cloudflared_bin, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    url_pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.stdout is None:
            break
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            continue
        match = url_pattern.search(line)
        if match:
            return proc, match.group(0)

    proc.terminate()
    raise RuntimeError("Failed to obtain a Cloudflare Quick Tunnel URL. Try --tunnel ngrok instead.")


def start_ngrok_tunnel(port: int, token: str | None) -> str:
    from pyngrok import ngrok  # noqa: PLC0415

    auth_token = token or os.environ.get("NGROK_AUTHTOKEN", "").strip()
    if auth_token:
        ngrok.set_auth_token(auth_token)
    tunnel = ngrok.connect(port, bind_tls=True)
    return tunnel.public_url


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Vocal Extractor on Google Colab GPU.")
    parser.add_argument(
        "--tunnel",
        choices=["cloudflare", "ngrok"],
        default="cloudflare",
        help="Public HTTPS tunnel provider (default: cloudflare).",
    )
    parser.add_argument("--ngrok-token", default=None, help="Optional ngrok auth token.")
    parser.add_argument("--port", type=int, default=8000, help="Local FastAPI port (default: 8000).")
    parser.add_argument("--skip-install", action="store_true", help="Skip dependency installation.")
    args = parser.parse_args()

    backend_main = PROJECT_ROOT / "backend" / "main.py"
    if not backend_main.exists():
        raise FileNotFoundError(
            f"Could not find {backend_main}. Run this script from the cloned/uploaded project root."
        )

    if not args.skip_install:
        ensure_dependencies(use_ngrok=(args.tunnel == "ngrok"))

    print_hardware_status()

    server_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            str(args.port),
        ],
        cwd=str(PROJECT_ROOT),
    )

    tunnel_proc: subprocess.Popen | None = None

    def cleanup(*_args) -> None:
        if tunnel_proc and tunnel_proc.poll() is None:
            tunnel_proc.terminate()
        if server_proc.poll() is None:
            server_proc.terminate()

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    try:
        wait_for_server(args.port)
        if args.tunnel == "ngrok":
            public_url = start_ngrok_tunnel(args.port, args.ngrok_token)
        else:
            tunnel_proc, public_url = start_cloudflare_tunnel(args.port)

        print("\n" + "=" * 64)
        print("VOCAL EXTRACTOR COLAB BACKEND IS LIVE")
        print(f"Open on your phone:  {public_url}")
        print(f"Or paste into PWA -> Server Settings: {public_url}")
        print("Keep this Colab cell running while extracting vocals.")
        print("=" * 64 + "\n")

        server_proc.wait()
    finally:
        cleanup()


if __name__ == "__main__":
    main()

