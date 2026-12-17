# Vocal Extractor PWA

A personal, mobile-first Progressive Web App for isolating vocals from songs (removing instrumentals/backing tracks) using **Demucs (`htdemucs`, `--two-stems=vocals`)**, **FFmpeg**, and **FastAPI**.

- **Privacy-first:** No accounts, no database, no tracking, no cloud storage. Uploaded tracks and separated outputs are automatically deleted right after download or after 30 minutes.
- **Hardware-aware:** Automatically uses NVIDIA CUDA GPUs when available and falls back to CPU cleanly.
- **Mobile-first:** Dark-mode glassmorphic UI designed for `< 480px` screens with an in-app synced **A/B player** (`Isolated Vocals` vs `Original Track`).

---

## Project Structure

```text
backend/
  main.py            # FastAPI server, Demucs + FFmpeg pipeline, auto-cleanup, static hosting
  requirements.txt   # Python dependencies
  colab_runner.py    # Google Colab GPU launcher with Cloudflare/ngrok HTTPS tunnel
frontend/
  index.html         # Mobile-first dark-mode UI (Tailwind CDN)
  app.js             # Upload progress, job polling, synced A/B player, error handling
  manifest.json      # Android "Add to Home Screen" PWA manifest
  sw.js              # App-shell service worker
  icons/             # 192x192 & 512x512 PWA icons
```

---

## 1. Run Locally on Your Laptop

### Prerequisites
- **Python 3.10+**
- **FFmpeg** on your `PATH`:
  - **Windows (PowerShell):** `winget install Gyan.FFmpeg` (then open a new terminal)
  - **macOS:** `brew install ffmpeg`
  - **Ubuntu/Debian:** `sudo apt update && sudo apt install -y ffmpeg`

### Install & Start
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend/requirements.txt
python -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

*(On macOS/Linux, activate with `source .venv/bin/activate`.)*

Open `http://localhost:8000` in your browser.

---

## 2. Access from Your Phone on the Same Wi-Fi

1. Start the server with `--host 0.0.0.0` (shown above).
2. Find your laptop's local IPv4 address:
   - **Windows:** run `ipconfig` and look for `IPv4 Address` (e.g., `192.168.1.42`).
   - **macOS/Linux:** run `ifconfig` or `ip addr`.
3. Make sure Windows Firewall allows incoming TCP traffic on port `8000` on your private Wi-Fi network.
4. On your phone's browser (connected to the same Wi-Fi), open:
   ```text
   http://<YOUR_LAPTOP_IP>:8000
   ```
5. **Android "Add to Home Screen":**
   - Chrome installs PWAs automatically over **HTTPS** (for example when using the Google Colab tunnel below) or `localhost`.
   - Over plain `http://<LAN_IP>:8000`, tap Chrome's **⋮ menu → Add to Home screen** to pin a shortcut (or whitelist `http://<YOUR_LAPTOP_IP>:8000` in `chrome://flags/#unsafely-treat-insecure-origin-as-secure` on Android Chrome for standalone PWA mode).

---

## 3. Offload to Google Colab (Free GPU)

When you don't want to run Demucs on your laptop CPU:

1. Open [Google Colab](https://colab.research.google.com/) and switch to GPU:
   **Runtime → Change runtime type → T4 GPU**.
2. Upload this project folder (or clone your repository) into Colab, then run:
   ```python
   !python backend/colab_runner.py
   ```
   - By default, this starts a free **Cloudflare Quick Tunnel** (no account required) and prints a public `https://....trycloudflare.com` URL.
   - To use **ngrok** instead:
     ```python
     !NGROK_AUTHTOKEN="your_token" python backend/colab_runner.py --tunnel ngrok
     ```
3. Open the printed `https://...` URL directly on your phone (and tap **Install app / Add to Home screen**), **or** tap the **Settings (gear)** icon in your installed PWA and paste the Colab HTTPS URL as the Backend Connection.

