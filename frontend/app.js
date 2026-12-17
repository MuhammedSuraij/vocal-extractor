(() => {
  "use strict";

  const ALLOWED_EXTENSIONS = new Set([".mp3", ".wav", ".m4a", ".flac", ".ogg"]);
  const STORAGE_BACKEND_KEY = "vocal_extractor_backend_url";

  const els = {
    statusPill: document.getElementById("status-pill"),
    statusDot: document.getElementById("status-dot"),
    statusText: document.getElementById("status-text"),
    settingsToggle: document.getElementById("settings-toggle"),
    settingsPanel: document.getElementById("settings-panel"),
    settingsClose: document.getElementById("settings-close"),
    backendUrlInput: document.getElementById("backend-url-input"),
    saveBackendBtn: document.getElementById("save-backend-btn"),
    resetBackendBtn: document.getElementById("reset-backend-btn"),
    errorBanner: document.getElementById("error-banner"),
    errorMessage: document.getElementById("error-message"),
    errorDismiss: document.getElementById("error-dismiss"),
    audioInput: document.getElementById("audio-input"),
    uploadDropzone: document.getElementById("upload-dropzone"),
    fileCard: document.getElementById("file-card"),
    fileName: document.getElementById("file-name"),
    fileMeta: document.getElementById("file-meta"),
    changeFileBtn: document.getElementById("change-file-btn"),
    formatBtns: Array.from(document.querySelectorAll(".format-btn")),
    trimSilenceToggle: document.getElementById("trim-silence-toggle"),
    extractBtn: document.getElementById("extract-btn"),
    extractBtnLabel: document.getElementById("extract-btn-label"),
    progressPanel: document.getElementById("progress-panel"),
    progressStage: document.getElementById("progress-stage"),
    progressPct: document.getElementById("progress-pct"),
    progressBar: document.getElementById("progress-bar"),
    progressHint: document.getElementById("progress-hint"),
    resultPanel: document.getElementById("result-panel"),
    resultSubtitle: document.getElementById("result-subtitle"),
    abVocalsBtn: document.getElementById("ab-vocals-btn"),
    abOriginalBtn: document.getElementById("ab-original-btn"),
    playPauseBtn: document.getElementById("play-pause-btn"),
    playIcon: document.getElementById("play-icon"),
    pauseIcon: document.getElementById("pause-icon"),
    audioScrubber: document.getElementById("audio-scrubber"),
    timeCurrent: document.getElementById("time-current"),
    timeTotal: document.getElementById("time-total"),
    activeTrackLabel: document.getElementById("active-track-label"),
    downloadBtn: document.getElementById("download-btn"),
    resetBtn: document.getElementById("reset-btn"),
    privacyNote: document.getElementById("privacy-note")
  };

  const state = {
    backendUrl: (localStorage.getItem(STORAGE_BACKEND_KEY) || "").replace(/\/+$/, ""),
    backendReady: false,
    selectedFile: null,
    selectedDuration: null,
    localPreviewUrl: null,
    outputFormat: "mp3",
    busy: false,
    currentJobId: null,
    pollTimer: null,
    activeTrack: "vocals",
    audioEl: new Audio(),
    vocalsBlob: null,
    vocalsUrl: null,
    originalUrl: null,
    downloadFilename: "vocals.mp3",
    serverCleaned: false,
    isSeeking: false
  };

  function apiUrl(path) {
    return `${state.backendUrl}${path}`;
  }

  function showError(msg) {
    els.errorMessage.textContent = msg;
    els.errorBanner.classList.remove("hidden");
  }

  function clearError() {
    els.errorBanner.classList.add("hidden");
    els.errorMessage.textContent = "";
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 MB";
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function formatTime(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "0:00";
    const mins = Math.floor(seconds / 60);
    const secs = Math.floor(seconds % 60);
    return `${mins}:${secs.toString().padStart(2, "0")}`;
  }

  function getFileExtension(name) {
    const idx = name.lastIndexOf(".");
    return idx >= 0 ? name.slice(idx).toLowerCase() : "";
  }

  function updateExtractButtonState() {
    els.extractBtn.disabled = state.busy || !state.selectedFile || !state.backendReady;
  }

  function renderFormatToggle() {
    els.formatBtns.forEach((btn) => {
      const active = btn.dataset.format === state.outputFormat;
      btn.classList.toggle("bg-cyan-400", active);
      btn.classList.toggle("text-zinc-950", active);
      btn.classList.toggle("shadow-sm", active);
      btn.classList.toggle("text-zinc-400", !active);
      btn.classList.toggle("hover:text-zinc-200", !active);
    });
  }

  function setStatusPill(kind, label) {
    els.statusText.textContent = label;
    els.statusDot.className = "h-2 w-2 rounded-full";
    if (kind === "gpu") {
      els.statusDot.classList.add("bg-emerald-400", "shadow-[0_0_8px_#34d399]");
    } else if (kind === "cpu") {
      els.statusDot.classList.add("bg-cyan-400");
    } else if (kind === "warn") {
      els.statusDot.classList.add("bg-amber-400");
    } else {
      els.statusDot.classList.add("bg-rose-400");
    }
  }

  async function checkBackendHealth() {
    try {
      const res = await fetch(apiUrl("/api/health"), { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();

      if (!data.ffmpeg_available) {
        state.backendReady = false;
        setStatusPill("warn", "No FFmpeg");
        showError("FFmpeg is missing on the backend server. Install FFmpeg and restart the server.");
      } else if (!data.demucs_available) {
        state.backendReady = false;
        setStatusPill("warn", "No Demucs");
        showError("Demucs is not installed on the backend server. Run pip install -r backend/requirements.txt.");
      } else {
        state.backendReady = true;
        if (data.cuda_available) {
          setStatusPill("gpu", "CUDA GPU");
        } else {
          setStatusPill("cpu", "CPU Ready");
        }
      }
    } catch (_err) {
      state.backendReady = false;
      setStatusPill("error", "Offline");
      showError(
        state.backendUrl
          ? `Cannot reach backend at ${state.backendUrl}. Check that the Colab tunnel is running.`
          : "Cannot reach local backend server. Start uvicorn or set a Colab URL in Settings."
      );
    } finally {
      updateExtractButtonState();
    }
  }

  function revokePreviewUrls() {
    if (state.localPreviewUrl) {
      URL.revokeObjectURL(state.localPreviewUrl);
      state.localPreviewUrl = null;
    }
  }

  function revokeResultAudio() {
    state.audioEl.pause();
    state.audioEl.removeAttribute("src");
    state.audioEl.load();
    if (state.vocalsUrl) {
      URL.revokeObjectURL(state.vocalsUrl);
      state.vocalsUrl = null;
    }
    if (state.originalUrl) {
      URL.revokeObjectURL(state.originalUrl);
      state.originalUrl = null;
    }
    state.vocalsBlob = null;
    state.serverCleaned = false;
  }

  function handleSelectedFile(file) {
    clearError();
    if (!file) return;

    const ext = getFileExtension(file.name);
    if (!ALLOWED_EXTENSIONS.has(ext)) {
      showError(`Unsupported file '${ext || file.name}'. Please pick an .mp3, .wav, .m4a, .flac, or .ogg file.`);
      els.audioInput.value = "";
      return;
    }

    revokePreviewUrls();
    state.selectedFile = file;
    state.selectedDuration = null;

    els.fileName.textContent = file.name;
    els.fileMeta.textContent = `${formatBytes(file.size)} • Reading duration...`;
    els.uploadDropzone.classList.add("hidden");
    els.fileCard.classList.remove("hidden");
    els.fileCard.classList.add("flex");

    const tempUrl = URL.createObjectURL(file);
    state.localPreviewUrl = tempUrl;
    const probe = new Audio();
    probe.preload = "metadata";
    probe.src = tempUrl;
    probe.onloadedmetadata = () => {
      if (state.localPreviewUrl !== tempUrl) return;
      state.selectedDuration = probe.duration;
      els.fileMeta.textContent = `${formatBytes(file.size)} • ${formatTime(probe.duration)}`;
    };
    probe.onerror = () => {
      if (state.localPreviewUrl !== tempUrl) return;
      els.fileMeta.textContent = `${formatBytes(file.size)}`;
    };

    updateExtractButtonState();
  }

  function setProgress(pct, stageText, hintText) {
    const clamped = Math.max(0, Math.min(100, Math.round(pct)));
    els.progressBar.style.width = `${clamped}%`;
    els.progressPct.textContent = `${clamped}%`;
    if (stageText) els.progressStage.textContent = stageText;
    if (hintText) els.progressHint.textContent = hintText;
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function uploadFileWithProgress(file, format, trimSilence) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", apiUrl("/api/separate"), true);

      xhr.upload.onprogress = (evt) => {
        if (evt.lengthComputable) {
          const uploadPct = (evt.loaded / evt.total) * 100;
          setProgress(
            Math.max(2, uploadPct * 0.15),
            `Uploading track (${Math.round(uploadPct)}%)...`,
            "Sending audio securely to your backend."
          );
        }
      };

      xhr.onload = () => {
        let payload = null;
        try {
          payload = JSON.parse(xhr.responseText);
        } catch (_e) {
          payload = null;
        }
        if (xhr.status >= 200 && xhr.status < 300 && payload && payload.job_id) {
          resolve(payload);
        } else {
          const detail = payload && payload.detail ? payload.detail : `Upload failed (HTTP ${xhr.status})`;
          reject(new Error(detail));
        }
      };

      xhr.onerror = () => reject(new Error("Network error while uploading audio to the server."));

      const formData = new FormData();
      formData.append("file", file);
      formData.append("output_format", format);
      formData.append("trim_silence", trimSilence ? "true" : "false");
      xhr.send(formData);
    });
  }

  async function loadAudioBlobs(job) {
    setProgress(98, "Loading preview player...", "Buffering isolated vocals and original track.");

    const [vocalsRes, originalRes] = await Promise.all([
      fetch(apiUrl(`/api/jobs/${job.job_id}/audio/vocals`)),
      fetch(apiUrl(`/api/jobs/${job.job_id}/audio/original`))
    ]);

    if (!vocalsRes.ok || !originalRes.ok) {
      throw new Error("Separation completed, but preview audio could not be loaded.");
    }

    const [vocalsBlob, originalBlob] = await Promise.all([
      vocalsRes.blob(),
      originalRes.blob()
    ]);

    revokeResultAudio();
    state.vocalsBlob = vocalsBlob;
    state.vocalsUrl = URL.createObjectURL(vocalsBlob);
    state.originalUrl = URL.createObjectURL(originalBlob);

    const baseName = (job.original_filename || "track").replace(/\.[^/.]+$/, "");
    state.downloadFilename = `${baseName}_vocals.${job.output_format || state.outputFormat}`;
    state.activeTrack = "vocals";
    state.audioEl.src = state.vocalsUrl;
    state.audioEl.load();

    renderAbButtons();
    updatePlayIcons(false);
    els.audioScrubber.value = "0";
    els.timeCurrent.textContent = "0:00";
    const previewDuration = job.vocals_duration_seconds || job.duration_seconds;
    els.timeTotal.textContent = previewDuration ? formatTime(previewDuration) : "0:00";

    if (
      job.trim_silence &&
      Number.isFinite(job.duration_seconds) &&
      Number.isFinite(job.vocals_duration_seconds) &&
      job.duration_seconds - job.vocals_duration_seconds >= 1
    ) {
      const savedSec = Math.round(job.duration_seconds - job.vocals_duration_seconds);
      els.resultSubtitle.textContent = `Trimmed ${savedSec}s of blank music gaps (max 1s pause)`;
    } else {
      els.resultSubtitle.textContent = "Instant synced A/B comparison";
    }

    els.privacyNote.textContent = "Temporary server files auto-clean after download or 30 minutes.";
    els.resultPanel.classList.remove("hidden");
  }

  async function pollJob(jobId) {
    try {
      const res = await fetch(apiUrl(`/api/jobs/${jobId}`), { cache: "no-store" });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.detail || `Status check failed (HTTP ${res.status})`);
      }

      if (data.status === "failed") {
        throw new Error(data.error || "Vocal separation failed.");
      }

      if (data.status === "completed") {
        await loadAudioBlobs(data);
        state.busy = false;
        els.progressPanel.classList.add("hidden");
        els.extractBtnLabel.textContent = "Extract Vocals";
        updateExtractButtonState();
        return;
      }

      const pct = Math.max(15, data.progress || 15);
      const hint =
        data.device === "cuda"
          ? "Running htdemucs on CUDA GPU..."
          : "Running htdemucs on CPU (this can take 1–3 minutes)...";
      setProgress(pct, data.stage || "Isolating vocals...", hint);

      state.pollTimer = setTimeout(() => pollJob(jobId), 900);
    } catch (err) {
      stopPolling();
      state.busy = false;
      els.progressPanel.classList.add("hidden");
      els.extractBtnLabel.textContent = "Extract Vocals";
      updateExtractButtonState();
      showError(err.message || "Unexpected error during vocal extraction.");
    }
  }

  async function startExtraction() {
    if (state.busy || !state.selectedFile) return;
    clearError();
    stopPolling();
    els.resultPanel.classList.add("hidden");
    revokeResultAudio();

    state.busy = true;
    els.extractBtnLabel.textContent = "Processing...";
    updateExtractButtonState();
    els.progressPanel.classList.remove("hidden");
    setProgress(2, "Starting upload...", "Preparing audio track.");

    try {
      const trimSilence = Boolean(els.trimSilenceToggle && els.trimSilenceToggle.checked);
      const job = await uploadFileWithProgress(state.selectedFile, state.outputFormat, trimSilence);
      state.currentJobId = job.job_id;
      setProgress(15, job.stage || "Queued for Demucs...", "Waiting for worker...");
      pollJob(job.job_id);
    } catch (err) {
      state.busy = false;
      els.progressPanel.classList.add("hidden");
      els.extractBtnLabel.textContent = "Extract Vocals";
      updateExtractButtonState();
      showError(err.message || "Could not start separation.");
    }
  }

  function renderAbButtons() {
    const isVocals = state.activeTrack === "vocals";
    els.abVocalsBtn.className = isVocals
      ? "min-h-[44px] rounded-xl bg-cyan-400 text-xs font-semibold text-zinc-950 shadow-sm transition"
      : "min-h-[44px] rounded-xl text-xs font-semibold text-zinc-400 transition hover:text-zinc-200";

    els.abOriginalBtn.className = !isVocals
      ? "min-h-[44px] rounded-xl bg-violet-400 text-xs font-semibold text-zinc-950 shadow-sm transition"
      : "min-h-[44px] rounded-xl text-xs font-semibold text-zinc-400 transition hover:text-zinc-200";

    els.activeTrackLabel.textContent = isVocals ? "Isolated Vocals" : "Original Track";
    els.activeTrackLabel.className = isVocals
      ? "font-sans text-[11px] font-medium text-cyan-300"
      : "font-sans text-[11px] font-medium text-violet-300";
  }

  function switchAbTrack(targetTrack) {
    if (state.activeTrack === targetTrack) return;
    const nextUrl = targetTrack === "vocals" ? state.vocalsUrl : state.originalUrl;
    if (!nextUrl) return;

    const wasPlaying = !state.audioEl.paused;
    const savedTime = state.audioEl.currentTime || 0;

    state.activeTrack = targetTrack;
    renderAbButtons();

    state.audioEl.src = nextUrl;
    state.audioEl.addEventListener(
      "loadedmetadata",
      () => {
        if (Number.isFinite(state.audioEl.duration)) {
          state.audioEl.currentTime = Math.min(savedTime, state.audioEl.duration);
        }
        if (wasPlaying) {
          state.audioEl.play().catch(() => {});
        }
      },
      { once: true }
    );
    state.audioEl.load();
  }

  function updatePlayIcons(isPlaying) {
    els.playIcon.classList.toggle("hidden", isPlaying);
    els.pauseIcon.classList.toggle("hidden", !isPlaying);
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function handleDownload() {
    if (!state.currentJobId && !state.vocalsBlob) return;

    if (!state.serverCleaned && state.currentJobId) {
      // Download through the backend endpoint so server temp files clean immediately post-download.
      const a = document.createElement("a");
      a.href = apiUrl(`/api/jobs/${state.currentJobId}/download`);
      a.download = state.downloadFilename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      state.serverCleaned = true;
      els.privacyNote.textContent = "Server temporary files cleaned. Cached preview remains until you close or reset.";
      return;
    }

    if (state.vocalsBlob) {
      triggerBlobDownload(state.vocalsBlob, state.downloadFilename);
    }
  }

  function resetAll() {
    stopPolling();
    revokePreviewUrls();
    revokeResultAudio();
    state.selectedFile = null;
    state.selectedDuration = null;
    state.currentJobId = null;
    state.busy = false;
    els.audioInput.value = "";
    els.fileCard.classList.add("hidden");
    els.fileCard.classList.remove("flex");
    els.uploadDropzone.classList.remove("hidden");
    els.progressPanel.classList.add("hidden");
    els.resultPanel.classList.add("hidden");
    els.extractBtnLabel.textContent = "Extract Vocals";
    clearError();
    updateExtractButtonState();
  }

  // Event wiring
  els.audioInput.addEventListener("change", (evt) => {
    const file = evt.target.files && evt.target.files[0];
    if (file) handleSelectedFile(file);
  });

  els.changeFileBtn.addEventListener("click", () => {
    if (!state.busy) els.audioInput.click();
  });

  els.formatBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.busy) return;
      state.outputFormat = btn.dataset.format;
      renderFormatToggle();
    });
  });

  els.extractBtn.addEventListener("click", startExtraction);
  els.errorDismiss.addEventListener("click", clearError);
  els.abVocalsBtn.addEventListener("click", () => switchAbTrack("vocals"));
  els.abOriginalBtn.addEventListener("click", () => switchAbTrack("original"));
  els.downloadBtn.addEventListener("click", handleDownload);
  els.resetBtn.addEventListener("click", resetAll);

  els.playPauseBtn.addEventListener("click", () => {
    if (!state.audioEl.src) return;
    if (state.audioEl.paused) {
      state.audioEl.play().catch(() => {
        showError("Tap Play again to start audio playback.");
      });
    } else {
      state.audioEl.pause();
    }
  });

  state.audioEl.addEventListener("play", () => updatePlayIcons(true));
  state.audioEl.addEventListener("pause", () => updatePlayIcons(false));
  state.audioEl.addEventListener("ended", () => updatePlayIcons(false));

  state.audioEl.addEventListener("loadedmetadata", () => {
    if (Number.isFinite(state.audioEl.duration)) {
      els.audioScrubber.max = String(state.audioEl.duration);
      els.timeTotal.textContent = formatTime(state.audioEl.duration);
    }
  });

  state.audioEl.addEventListener("timeupdate", () => {
    if (!state.isSeeking && Number.isFinite(state.audioEl.currentTime)) {
      els.audioScrubber.value = String(state.audioEl.currentTime);
      els.timeCurrent.textContent = formatTime(state.audioEl.currentTime);
    }
  });

  els.audioScrubber.addEventListener("input", () => {
    state.isSeeking = true;
    els.timeCurrent.textContent = formatTime(Number(els.audioScrubber.value));
  });

  els.audioScrubber.addEventListener("change", () => {
    state.audioEl.currentTime = Number(els.audioScrubber.value);
    state.isSeeking = false;
  });

  // Settings drawer
  els.backendUrlInput.value = state.backendUrl;
  els.settingsToggle.addEventListener("click", () => {
    els.settingsPanel.classList.toggle("hidden");
  });
  els.settingsClose.addEventListener("click", () => {
    els.settingsPanel.classList.add("hidden");
  });
  els.saveBackendBtn.addEventListener("click", () => {
    const raw = els.backendUrlInput.value.trim().replace(/\/+$/, "");
    state.backendUrl = raw;
    if (raw) {
      localStorage.setItem(STORAGE_BACKEND_KEY, raw);
    } else {
      localStorage.removeItem(STORAGE_BACKEND_KEY);
    }
    clearError();
    checkBackendHealth();
    els.settingsPanel.classList.add("hidden");
  });
  els.resetBackendBtn.addEventListener("click", () => {
    state.backendUrl = "";
    els.backendUrlInput.value = "";
    localStorage.removeItem(STORAGE_BACKEND_KEY);
    clearError();
    checkBackendHealth();
    els.settingsPanel.classList.add("hidden");
  });

  // Service worker registration for Android PWA installability
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    });
  }

  renderFormatToggle();
  updateExtractButtonState();
  checkBackendHealth();
})();

