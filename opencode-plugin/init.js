const plugin = require("@opencode/plugin");
const ui = require("@opencode/ui");

const REPO_DIR = "__REPO_DIR__";
const PYTHON_EXE = REPO_DIR + "\\.venv\\Scripts\\python.exe";
const WORKER_SCRIPT = REPO_DIR + "\\stream_worker.py";
const WORKER_CWD = REPO_DIR;
const GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models";
const GROQ_KEYS_URL = "https://console.groq.com/keys";
const DEEPGRAM_PROJECTS_URL = "https://api.deepgram.com/v1/projects";
const DEEPGRAM_CONSOLE_URL = "https://console.deepgram.com";
const SECRET_GROQ_KEY = "groq_api_key";
const SECRET_DEEPGRAM_KEY = "deepgram_api_key";

const DEFAULT_PROMPT = "";
const DEFAULT_KEYTERMS =
  "OpenCode, speech2text, API, Git, commit, branch, React, TypeScript, Python, Deepgram, Groq, Claude Code, AntiGravity, backend, frontend, bug, refactor, terminal";

const STT_PROVIDERS = [
  { value: "deepgram", label: "Deepgram Nova-3 Realtime (WebSocket siêu nhanh)" },
  { value: "groq", label: "Groq Whisper (HTTP miễn phí dự phòng)" },
];

const WHISPER_MODELS = [
  { value: "whisper-large-v3", label: "whisper-large-v3 (Tiếng Việt chuẩn nhất)" },
  { value: "whisper-large-v3-turbo", label: "whisper-large-v3-turbo (Siêu nhanh)" },
];

const POLISH_MODELS = [
  { value: "openai/gpt-oss-20b", label: "GPT-OSS 20B (Siêu nhanh, chỉnh chữ chuẩn)" },
  { value: "openai/gpt-oss-120b", label: "GPT-OSS 120B (Chỉnh chữ kỹ nhất)" },
];

const LANGUAGES = [
  { value: "multi", label: "Song ngữ Việt + Anh (multi, khuyên dùng)" },
  { value: "vi", label: "Thuần Tiếng Việt (vi)" },
  { value: "en", label: "Tiếng Anh (en)" },
];

const LEGACY_POLISH_MODELS = {
  "llama-3.3-70b-versatile": "openai/gpt-oss-20b",
  "llama-3.1-8b-instant": "openai/gpt-oss-20b",
};

function normalizePolishModel(model) {
  const m = String(model || "").trim();
  if (!m) return "openai/gpt-oss-20b";
  return LEGACY_POLISH_MODELS[m] || m;
}

function joinComposerText(base, addition) {
  const cleanAdd = String(addition || "").trim();
  if (!base) return cleanAdd;
  if (!cleanAdd) return base;
  if (/\s$/.test(base)) return base + cleanAdd;
  return base + " " + cleanAdd;
}

module.exports = plugin.defineWindow((ctx) => {
  const Composer = ctx.GetService("Composer");
  const Process = ctx.GetService("Process");
  const Http = ctx.GetService("Http");
  const Secrets = ctx.GetService("Secrets");
  const Store = ctx.GetService("Store");
  const Toast = ctx.GetService("Toast");
  const Layout = ctx.GetService("Layout");
  const Links = ctx.GetService("Links");

  // Persistent settings
  const sttProvider = Store.Value("sttProvider", "deepgram");
  const livePreview = Store.Value("livePreview", true);
  const polishEnabled = Store.Value("polishEnabled", true);
  const whisperModel = Store.Value("whisperModel", "whisper-large-v3");
  const polishModel = Store.Value("polishModel", "openai/gpt-oss-20b");
  const language = Store.Value("language", "multi");
  const migratedLangMulti = Store.Value("migratedLangMulti", false);
  const keytermsStore = Store.Value("keyterms", DEFAULT_KEYTERMS);
  const promptStore = Store.Value("prompt", DEFAULT_PROMPT);
  const apiKeyFallback = Store.Value("apiKeyFallback", "");
  const deepgramKeyFallback = Store.Value("deepgramKeyFallback", "");

  // One-time upgrade from pure "vi" to Nova-3 code-switching "multi"
  if (!migratedLangMulti.Get()) {
    migratedLangMulti.Set(true);
    if (language.Get() === "vi" || language.Get() === "auto") {
      language.Set("multi");
    }
  }

  // Migrate deprecated Llama 3.1/3.3 models from earlier plugin versions
  if (LEGACY_POLISH_MODELS[polishModel.Get()]) {
    polishModel.Set(normalizePolishModel(polishModel.Get()));
  }

  // Clear legacy full-sentence prompt that caused LLM polish to echo it as a prefix
  if (String(promptStore.Get() || "").indexOf("Xin chào, đây là câu lệnh") === 0) {
    promptStore.Set("");
  }

  // Host-owned editors for Settings page
  const dgKeyEditor = ctx.CreateEditor("");
  const groqKeyEditor = ctx.CreateEditor("");
  const keytermsEditor = ctx.CreateEditor(keytermsStore.Get() || DEFAULT_KEYTERMS);

  // Reactive host-tracked UI state + redraw trigger
  const uiState = Store.Memory("voiceUiState", "idle");
  uiState.Set("idle");
  const uiTick = ctx.CreateSignal();

  // Persistent warm daemon state
  let daemonProc = null;
  let daemonReady = false;
  let daemonStdoutBuf = "";
  let daemonStderrBuf = "";
  let daemonPendingStart = null; // queued start payload while daemon boots
  let daemonCrashCount = 0;
  let respawnTimerId = null;
  let disposing = false;

  // In-memory API key cache (loaded once at startup so Mic click is 0-await synchronous)
  let cachedDgKey = String(deepgramKeyFallback.Get() || "").trim();
  let cachedGroqKey = String(apiKeyFallback.Get() || "").trim();

  // Active recording state
  let reqSeq = 0;
  let activeReqId = 0;
  let state = "idle"; // "idle" | "starting" | "recording" | "transcribing" | "polishing"
  let baseText = "";
  let lastPartialText = "";
  let autoSendAfterPolish = false;
  let startTimeoutId = null;

  // Settings UI state
  let settingsPreloaded = false;
  let dgTestBusy = false;
  let dgStatusText = "";
  let dgStatusTone = "text-weak";
  let groqTestBusy = false;
  let groqStatusText = "";
  let groqStatusTone = "text-weak";
  let polishBusy = false;

  function redraw() {
    uiTick.Fire();
  }

  function setUiState(nextState) {
    state = nextState;
    uiState.Set(nextState);
    uiTick.Fire();
  }

  function clearStartTimeout() {
    if (startTimeoutId !== null) {
      clearTimeout(startTimeoutId);
      startTimeoutId = null;
    }
  }

  function clearRespawnTimer() {
    if (respawnTimerId !== null) {
      clearTimeout(respawnTimerId);
      respawnTimerId = null;
    }
  }

  function resetRuntime() {
    clearStartTimeout();
    activeReqId = 0;
    autoSendAfterPolish = false;
    lastPartialText = "";
    daemonPendingStart = null;
    setUiState("idle");
  }

  async function getSecretAsync(secretName, fallbackStore) {
    try {
      if (Secrets.Available()) {
        const stored = await Secrets.GetAsync(secretName);
        if (stored && stored.trim()) {
          return stored.trim();
        }
      }
    } catch (_err) {
      // Fallback below
    }
    return String(fallbackStore.Get() || "").trim();
  }

  async function saveSecretAsync(secretName, fallbackStore, rawKey) {
    const key = String(rawKey || "").trim();
    if (secretName === SECRET_DEEPGRAM_KEY) {
      cachedDgKey = key;
    } else if (secretName === SECRET_GROQ_KEY) {
      cachedGroqKey = key;
    }

    if (!key) {
      try {
        if (Secrets.Available()) {
          await Secrets.DeleteAsync(secretName);
        }
      } catch (_err) {
        // Ignore
      }
      fallbackStore.Set("");
      return true;
    }

    let savedInKeyring = false;
    try {
      if (Secrets.Available()) {
        savedInKeyring = await Secrets.SetAsync(secretName, key);
      }
    } catch (_err) {
      savedInKeyring = false;
    }

    if (savedInKeyring) {
      fallbackStore.Set("");
      return true;
    }
    fallbackStore.Set(key);
    return true;
  }

  function warmSecretCache() {
    getSecretAsync(SECRET_DEEPGRAM_KEY, deepgramKeyFallback).then((key) => {
      if (key) cachedDgKey = key;
    });
    getSecretAsync(SECRET_GROQ_KEY, apiKeyFallback).then((key) => {
      if (key) cachedGroqKey = key;
    });
  }

  function preloadSettingsOnce() {
    if (settingsPreloaded) return;
    settingsPreloaded = true;
    keytermsEditor.SetText(keytermsStore.Get() || DEFAULT_KEYTERMS);
    getSecretAsync(SECRET_DEEPGRAM_KEY, deepgramKeyFallback).then((key) => {
      if (key) {
        cachedDgKey = key;
        if (!dgKeyEditor.Text()) {
          dgKeyEditor.SetText(key);
          redraw();
        }
      }
    });
    getSecretAsync(SECRET_GROQ_KEY, apiKeyFallback).then((key) => {
      if (key) {
        cachedGroqKey = key;
        if (!groqKeyEditor.Text()) {
          groqKeyEditor.SetText(key);
          redraw();
        }
      }
    });
  }

  function sendToDaemon(payload, closeStdin = false) {
    if (!daemonProc) return false;
    try {
      return daemonProc.Write(JSON.stringify(payload) + "\n", closeStdin);
    } catch (_err) {
      return false;
    }
  }

  function handleDaemonMessage(msg) {
    if (!msg || typeof msg !== "object") return;
    const type = msg.type;

    if (type === "daemon_ready") {
      daemonReady = true;
      daemonCrashCount = 0;
      clearRespawnTimer();
      if (daemonPendingStart && state === "starting") {
        const pending = daemonPendingStart;
        daemonPendingStart = null;
        if (pending.req_id === activeReqId) {
          const ok = sendToDaemon(pending, false);
          if (!ok) {
            Composer.SetText(baseText);
            resetRuntime();
            Toast.Error("Lỗi nhập giọng nói", "Không gửi được lệnh start tới daemon.");
          }
        }
      }
      return;
    }

    // Request-ID gating: ignore stale events from cancelled/previous recordings
    if (msg.req_id !== undefined && msg.req_id !== null && msg.req_id !== activeReqId) {
      return;
    }

    if (type === "ready") {
      if (state !== "starting") return;
      clearStartTimeout();
      setUiState("recording");
    } else if (type === "partial") {
      if (state === "recording" || state === "transcribing" || state === "polishing") {
        const cleanPartial = typeof msg.text === "string" ? msg.text.trim() : "";
        if (cleanPartial && cleanPartial !== lastPartialText) {
          lastPartialText = cleanPartial;
          Composer.SetText(joinComposerText(baseText, cleanPartial));
          Composer.RevealCaret();
        }
      }
    } else if (type === "status") {
      if (msg.stage === "transcribing" || msg.stage === "polishing") {
        setUiState(msg.stage);
      }
    } else if (type === "final") {
      const shouldSend = autoSendAfterPolish;
      const finalText = String(msg.text || msg.raw || "").trim();
      Composer.SetText(joinComposerText(baseText, finalText));
      Composer.Focus();
      Composer.RevealCaret();
      resetRuntime();
      if (shouldSend && finalText) {
        Process.RunAsync({
          program: PYTHON_EXE,
          args: ["-u", WORKER_SCRIPT, "--send-enter"],
          cwd: WORKER_CWD,
          timeout: 5,
        }).catch(() => {});
      }
    } else if (type === "empty") {
      Composer.SetText(baseText);
      resetRuntime();
    } else if (type === "cancelled") {
      Composer.SetText(baseText);
      resetRuntime();
    } else if (type === "error") {
      const errMsg = String(msg.message || "Có lỗi xảy ra khi nhận diện giọng nói.");
      Composer.SetText(baseText);
      resetRuntime();
      Toast.Error("Lỗi nhập giọng nói", errMsg);
      if (errMsg.indexOf("API key") !== -1) {
        Layout.OpenSettings("voice-input");
      }
    }
  }

  function ensureDaemon() {
    if (disposing || daemonProc) return;
    daemonReady = false;
    daemonStdoutBuf = "";
    daemonStderrBuf = "";

    let proc;
    try {
      proc = Process.Spawn({
        program: PYTHON_EXE,
        args: ["-u", WORKER_SCRIPT, "--daemon"],
        cwd: WORKER_CWD,
        env: {
          PYTHONIOENCODING: "utf-8",
          PYTHONUTF8: "1",
        },
        keepStdin: true,
      });
    } catch (err) {
      daemonProc = null;
      daemonReady = false;
      if (state !== "idle") {
        Composer.SetText(baseText);
        resetRuntime();
        Toast.Error("Không khởi động được worker", String(err));
      }
      return;
    }

    daemonProc = proc;

    proc.Output.Connect((stream, chunk) => {
      if (daemonProc !== proc) return;
      const text = String(chunk || "");
      if (stream === "stderr") {
        daemonStderrBuf = (daemonStderrBuf + text + "\n").slice(-600);
        return;
      }

      daemonStdoutBuf += text;
      const lines = daemonStdoutBuf.split(/\r?\n/);
      daemonStdoutBuf = lines.pop() || "";

      for (const rawLine of lines) {
        const trimmed = rawLine.trim();
        if (!trimmed) continue;
        try {
          handleDaemonMessage(JSON.parse(trimmed));
        } catch (_parseErr) {
          // Ignore non-JSON stray output
        }
      }

      const leftover = daemonStdoutBuf.trim();
      if (leftover && leftover[0] === "{" && leftover[leftover.length - 1] === "}") {
        try {
          const parsed = JSON.parse(leftover);
          daemonStdoutBuf = "";
          handleDaemonMessage(parsed);
        } catch (_parseErr) {
          // Wait for remaining bytes
        }
      }
    });

    proc.Exited.Connect((exit) => {
      if (daemonProc !== proc) return;
      const errDetail =
        daemonStderrBuf.trim() ||
        (exit && exit.error ? String(exit.error) : "") ||
        "Worker daemon đã dừng.";
      daemonProc = null;
      daemonReady = false;

      if (!disposing && state !== "idle") {
        Composer.SetText(baseText);
        resetRuntime();
        Toast.Error("Lỗi nhập giọng nói", errDetail);
      }
      if (!disposing && daemonCrashCount < 3) {
        daemonCrashCount += 1;
        clearRespawnTimer();
        respawnTimerId = setTimeout(() => {
          respawnTimerId = null;
          ensureDaemon();
        }, 1200);
      }
    });
  }

  function startRecording() {
    if (state !== "idle") return;

    try {
      reqSeq += 1;
      const reqId = reqSeq;
      activeReqId = reqId;
      baseText = Composer.Text() || "";
      lastPartialText = "";
      autoSendAfterPolish = false;
      setUiState("starting");

      clearStartTimeout();
      startTimeoutId = setTimeout(() => {
        startTimeoutId = null;
        if (activeReqId !== reqId || state !== "starting") return;
        const detail = daemonStderrBuf.trim();
        Composer.SetText(baseText);
        resetRuntime();
        Toast.Error(
          "Lỗi nhập giọng nói",
          detail
            ? "Worker không phản hồi: " + detail.slice(0, 220)
            : "Không mở được micro sau 6 giây."
        );
      }, 6000);

      const startPayload = {
        cmd: "start",
        req_id: reqId,
        provider: sttProvider.Get() || "deepgram",
        deepgram_api_key: cachedDgKey,
        groq_api_key: cachedGroqKey,
        deepgram_model: "nova-3",
        model: whisperModel.Get(),
        language: language.Get(),
        keyterms: keytermsStore.Get() || DEFAULT_KEYTERMS,
        prompt: promptStore.Get() || DEFAULT_PROMPT,
        live_preview: !!livePreview.Get(),
        polish_enabled: !!polishEnabled.Get(),
        polish_model: normalizePolishModel(polishModel.Get()),
        device_index: null,
      };

      ensureDaemon();
      if (!daemonProc) {
        Composer.SetText(baseText);
        resetRuntime();
        return;
      }

      if (daemonReady) {
        const ok = sendToDaemon(startPayload, false);
        if (!ok) {
          // Daemon pipe died unexpectedly; respawn and queue this start
          try {
            daemonProc.Kill();
          } catch (_err) {
            // Ignore
          }
          daemonProc = null;
          daemonReady = false;
          daemonPendingStart = startPayload;
          ensureDaemon();
        }
      } else {
        daemonPendingStart = startPayload;
      }
    } catch (err) {
      resetRuntime();
      Toast.Error("Lỗi khởi động mic", String(err));
    }
  }

  function stopRecording(autoSend = false) {
    if (state !== "recording") return;
    autoSendAfterPolish = !!autoSend;
    setUiState("transcribing");
    const ok = sendToDaemon({ cmd: "stop", req_id: activeReqId }, false);
    if (!ok) {
      Composer.SetText(baseText);
      resetRuntime();
      Toast.Error("Lỗi nhập giọng nói", "Không thể gửi lệnh dừng tới worker daemon.");
    }
  }

  function cancelRecording(restoreComposer = true) {
    if (state === "idle") return;
    const prevReqId = activeReqId;
    const prevBase = baseText;
    reqSeq += 1;
    resetRuntime();
    if (restoreComposer) {
      Composer.SetText(prevBase);
    }
    if (daemonProc && daemonReady) {
      sendToDaemon({ cmd: "cancel", req_id: prevReqId }, false);
    }
  }

  function toggleRecording() {
    if (state === "idle") {
      startRecording();
    } else if (state === "recording") {
      stopRecording(false);
    }
  }

  async function polishCurrentComposer() {
    if (polishBusy || state !== "idle") return;
    const currentText = String(Composer.Text() || "").trim();
    if (!currentText) return;

    polishBusy = true;
    setUiState("polishing");
    try {
      const groqKey = await getSecretAsync(SECRET_GROQ_KEY, apiKeyFallback);
      const payload = {
        groq_api_key: groqKey,
        text: currentText,
        prompt: promptStore.Get() || DEFAULT_PROMPT,
        polish_model: normalizePolishModel(polishModel.Get()),
      };
      const result = await Process.RunAsync({
        program: PYTHON_EXE,
        args: ["-u", WORKER_SCRIPT, "--polish"],
        cwd: WORKER_CWD,
        env: {
          PYTHONIOENCODING: "utf-8",
          PYTHONUTF8: "1",
        },
        stdin: JSON.stringify(payload) + "\n",
        timeout: 15,
      });

      const lines = String(result.stdout || "").split(/\r?\n/);
      for (let i = lines.length - 1; i >= 0; i--) {
        const line = lines[i].trim();
        if (!line) continue;
        try {
          const msg = JSON.parse(line);
          if (msg.type === "polished" && typeof msg.text === "string") {
            Composer.SetText(msg.text);
            Composer.Focus();
            Composer.RevealCaret();
            break;
          }
          if (msg.type === "error") {
            Toast.Error("AI chỉnh chữ", String(msg.message || "Lỗi không xác định."));
            break;
          }
        } catch (_err) {
          // Skip non-JSON
        }
      }
    } catch (err) {
      Toast.Error("AI chỉnh chữ", String(err));
    } finally {
      polishBusy = false;
      setUiState("idle");
    }
  }

  async function testDeepgramKeyAsync() {
    if (dgTestBusy) return;
    const key =
      String(dgKeyEditor.Text() || "").trim() ||
      (await getSecretAsync(SECRET_DEEPGRAM_KEY, deepgramKeyFallback));
    if (!key) {
      dgStatusText = "Đang dùng key từ file .env (nếu có). Nhập key để kiểm tra trực tiếp.";
      dgStatusTone = "text-weak";
      redraw();
      return;
    }

    dgTestBusy = true;
    dgStatusText = "Đang kiểm tra kết nối tới Deepgram...";
    dgStatusTone = "text-weak";
    redraw();

    try {
      const resp = await Http.FetchAsync({
        url: DEEPGRAM_PROJECTS_URL,
        method: "GET",
        headers: { Authorization: "Token " + key },
        timeout: 10,
      });
      if (resp.ok) {
        dgStatusText = "Deepgram API key hợp lệ! Sẵn sàng streaming.";
        dgStatusTone = "status-success";
      } else if (resp.status === 401 || resp.status === 403) {
        dgStatusText = "Deepgram API key không hợp lệ (" + resp.status + ").";
        dgStatusTone = "status-danger";
      } else {
        dgStatusText = "Không xác thực được key (HTTP " + resp.status + ").";
        dgStatusTone = "status-danger";
      }
    } catch (err) {
      dgStatusText = "Lỗi kết nối Deepgram: " + String(err);
      dgStatusTone = "status-danger";
    } finally {
      dgTestBusy = false;
      redraw();
    }
  }

  async function testGroqKeyAsync() {
    if (groqTestBusy) return;
    const key =
      String(groqKeyEditor.Text() || "").trim() ||
      (await getSecretAsync(SECRET_GROQ_KEY, apiKeyFallback));
    if (!key) {
      groqStatusText = "Vui lòng nhập Groq API key trước khi kiểm tra.";
      groqStatusTone = "status-danger";
      redraw();
      return;
    }

    groqTestBusy = true;
    groqStatusText = "Đang kiểm tra kết nối tới Groq...";
    groqStatusTone = "text-weak";
    redraw();

    try {
      const resp = await Http.FetchAsync({
        url: GROQ_MODELS_URL,
        method: "GET",
        headers: { Authorization: "Bearer " + key },
        timeout: 10,
      });
      if (resp.ok) {
        groqStatusText = "Groq API key hợp lệ!";
        groqStatusTone = "status-success";
      } else if (resp.status === 401) {
        groqStatusText = "Groq API key không hợp lệ (401).";
        groqStatusTone = "status-danger";
      } else if (resp.status === 429) {
        groqStatusText = "Đang bị giới hạn tạm thời (429).";
        groqStatusTone = "status-warning";
      } else {
        groqStatusText = "Không xác thực được key (HTTP " + resp.status + ").";
        groqStatusTone = "status-danger";
      }
    } catch (err) {
      groqStatusText = "Lỗi kết nối Groq: " + String(err);
      groqStatusTone = "status-danger";
    } finally {
      groqTestBusy = false;
      redraw();
    }
  }

  // Cancel cleanly without restoring text if user submits prompt while recording
  Composer.Submitted.Connect(() => {
    if (state !== "idle") {
      cancelRecording(false);
    }
  });

  // Gracefully shut down warm daemon on plugin dispose/reload
  ctx.Disposing.Connect(() => {
    disposing = true;
    clearStartTimeout();
    clearRespawnTimer();
    const proc = daemonProc;
    daemonProc = null;
    daemonReady = false;
    if (proc) {
      try {
        proc.Write(JSON.stringify({ cmd: "shutdown" }) + "\n", true);
      } catch (_err) {
        // Ignore
      }
      try {
        proc.Kill();
      } catch (_err) {
        // Ignore
      }
    }
  });

  // Immediately cache API keys in RAM and pre-warm Python daemon on plugin load
  warmSecretCache();
  ensureDaemon();

  // Commands
  ctx.AddCommand({
    id: "toggle",
    title: "Bắt đầu / Dừng nhập giọng nói",
    description: "Streaming giọng nói thời gian thực với Deepgram Nova-3 ngay trong ô nhập",
    section: "prompt",
    bind: "ctrl+alt+space",
    editable: true,
    run: () => toggleRecording(),
  });

  ctx.AddCommand({
    id: "cancel",
    title: "Hủy ghi âm giọng nói",
    section: "prompt",
    bind: "escape",
    editable: true,
    hidden: true,
    enabled: () => state !== "idle",
    run: () => {
      if (state === "idle") return false;
      cancelRecording(true);
    },
  });

  ctx.AddCommand({
    id: "polish-draft",
    title: "AI chỉnh lại câu chữ trong ô nhập",
    description: "Sửa dấu câu và thuật ngữ IT trong bản nháp hiện tại bằng Groq LLM",
    section: "prompt",
    editable: true,
    run: () => polishCurrentComposer(),
  });

  // Single compact 28x28 rounded-square voice button right next to OpenCode's Send (↑) button
  ctx.AddSlot({
    id: "voice-toolbar-btn",
    at: "composer.toolbar",
    order: 999,
    render: (_view, _props) => {
      const curState = uiState.Get();
      void uiState.Version();
      void uiTick.Version();

      let btn;
      if (curState === "idle" && !polishBusy) {
        btn = ui.box(
          {
            key: "voice-btn",
            w: 28,
            h: 28,
            radius: 7,
            fill: "surface-2",
            hover: "surface-hover",
            press: "surface-press",
            border: "border-weak",
            borderWidth: 1,
            center: true,
            cursor: "pointer",
            role: "button",
            label: "Nhập bằng giọng nói",
            help: "Nhập bằng giọng nói (Ctrl+Alt+Space)",
            onPress: () => toggleRecording(),
          },
          [ui.icon("outline-audio", { size: 15, color: "icon-strong" })]
        );
      } else if (curState === "starting" || curState === "recording") {
        btn = ui.box(
          {
            key: "voice-btn",
            w: 28,
            h: 28,
            radius: 7,
            fill: "#ef4444",
            hover: "#dc2626",
            press: "#b91c1c",
            border: "#fca5a5",
            borderWidth: 1,
            center: true,
            cursor: "pointer",
            role: "button",
            label: "Dừng ghi âm",
            help: "Nhấp để dừng (Esc để hủy)",
            onPress: () => (state === "recording" ? stopRecording(false) : cancelRecording(true)),
          },
          [ui.icon("stop", { size: 12, color: "#ffffff" })]
        );
      } else {
        btn = ui.box(
          {
            key: "voice-btn-busy",
            w: 28,
            h: 28,
            radius: 7,
            fill: "surface-2",
            border: "#38bdf8",
            borderWidth: 1,
            center: true,
            label: "Đang xử lý",
            help: "Đang xử lý...",
          },
          [ui.loader()]
        );
      }

      return ui.row({ grow: 1000, justify: "end", align: "center", pr: 2 }, [btn]);
    },
  });

  // Native Settings page inside OpenCode Desktop
  ctx.AddSettingsPage({
    id: "voice-input",
    title: "Nhập giọng nói",
    description: "Deepgram Nova-3 WebSocket Realtime + tùy chọn Groq LLM chỉnh câu chữ.",
    icon: "outline-audio",
    entries: [
      { id: "stt-provider", title: "Engine giọng nói", keywords: "deepgram nova-3 groq whisper" },
      { id: "deepgram-api-key", title: "Deepgram API Key", keywords: "deepgram api key" },
      { id: "groq-api-key", title: "Groq API Key", keywords: "groq whisper api key polish" },
      { id: "polish-enabled", title: "AI tự chỉnh câu chữ", keywords: "polish grammar llm" },
    ],
    render: (_view, _props) => {
      preloadSettingsOnce();
      void uiTick.Version();
      void sttProvider.Version();
      void livePreview.Version();
      void polishEnabled.Version();
      void whisperModel.Version();
      void polishModel.Version();
      void language.Version();

      return ui.col({ gap: 12 }, [
        ui.settingsList({ title: "Engine nhận diện giọng nói" }, [
          ui.settingsRow(
            {
              id: "stt-provider",
              title: "Engine giọng nói",
              description: "Deepgram Nova-3 truyền trực tiếp qua WebSocket (nhanh, ít chập chờn).",
            },
            ui.select({
              value: sttProvider.Get() || "deepgram",
              options: STT_PROVIDERS,
              onChange: (ev) => {
                if (ev.value) sttProvider.Set(ev.value);
              },
            })
          ),
          ui.settingsRow(
            {
              id: "deepgram-api-key",
              title: "Deepgram API Key",
              description:
                dgStatusText ||
                "Để trống nếu đã cấu hình DEEPGRAM_API_KEY trong file .env của dự án.",
            },
            ui.row({ gap: 6, align: "center" }, [
              ui.field({
                editor: dgKeyEditor,
                secure: true,
                placeholder: "Đã có sẵn trong .env",
                w: 200,
              }),
              ui.button({
                text: "Lưu",
                variant: "primary",
                size: "small",
                onPress: async () => {
                  await saveSecretAsync(SECRET_DEEPGRAM_KEY, deepgramKeyFallback, dgKeyEditor.Text());
                  dgStatusText = "Đã lưu Deepgram API key.";
                  dgStatusTone = "status-success";
                  redraw();
                },
              }),
              ui.button({
                text: dgTestBusy ? "..." : "Kiểm tra",
                variant: "outline",
                size: "small",
                disabled: dgTestBusy,
                onPress: () => testDeepgramKeyAsync(),
              }),
              ui.button({
                text: "Console",
                variant: "ghost",
                size: "small",
                onPress: () => Links.Open({ href: DEEPGRAM_CONSOLE_URL }),
              }),
            ])
          ),
          ui.settingsRow(
            {
              id: "language",
              title: "Ngôn ngữ",
              description: "Chọn Tiếng Việt để tối ưu dấu thanh và thuật ngữ IT.",
            },
            ui.select({
              value: language.Get(),
              options: LANGUAGES,
              onChange: (ev) => {
                if (ev.value) language.Set(ev.value);
              },
            })
          ),
          ui.settingsRow(
            {
              id: "keyterms",
              title: "Từ khóa ưu tiên (Keyterms)",
              description: "Phân cách bằng dấu phẩy — giúp Nova-3 viết chuẩn tên kỹ thuật.",
            },
            ui.row({ gap: 6, align: "center" }, [
              ui.field({
                editor: keytermsEditor,
                placeholder: DEFAULT_KEYTERMS,
                w: 280,
              }),
              ui.button({
                text: "Lưu",
                variant: "outline",
                size: "small",
                onPress: () => {
                  keytermsStore.Set(String(keytermsEditor.Text() || "").trim());
                },
              }),
            ])
          ),
        ]),
        dgStatusText ? ui.text(dgStatusText, { size: 12, color: dgStatusTone }) : null,
        ui.settingsList({ title: "Groq AI chỉnh câu chữ & Dự phòng" }, [
          ui.settingsRow(
            {
              id: "groq-api-key",
              title: "Groq API Key",
              description:
                groqStatusText ||
                "Tùy chọn: dùng cho AI tự chỉnh câu chữ (GPT-OSS 20B) và chế độ Groq Whisper dự phòng.",
            },
            ui.row({ gap: 6, align: "center" }, [
              ui.field({
                editor: groqKeyEditor,
                secure: true,
                placeholder: "gsk_...",
                w: 200,
              }),
              ui.button({
                text: "Lưu",
                variant: "primary",
                size: "small",
                onPress: async () => {
                  await saveSecretAsync(SECRET_GROQ_KEY, apiKeyFallback, groqKeyEditor.Text());
                  groqStatusText = "Đã lưu Groq API key.";
                  groqStatusTone = "status-success";
                  redraw();
                },
              }),
              ui.button({
                text: groqTestBusy ? "..." : "Kiểm tra",
                variant: "outline",
                size: "small",
                disabled: groqTestBusy,
                onPress: () => testGroqKeyAsync(),
              }),
              ui.button({
                text: "Lấy Key",
                variant: "ghost",
                size: "small",
                onPress: () => Links.Open({ href: GROQ_KEYS_URL }),
              }),
            ])
          ),
          ui.settingsRow(
            {
              id: "polish-enabled",
              title: "AI tự chỉnh câu chữ khi nói xong",
              description: "Chạy thêm 1 lượt Groq LLM sau khi dừng nói (cần Groq API key).",
            },
            ui.switch({
              checked: !!polishEnabled.Get(),
              onChange: (ev) => polishEnabled.Set(!!ev.checked),
            })
          ),
          ui.settingsRow(
            {
              id: "polish-model",
              title: "Model AI chỉnh câu chữ",
              description: "Model LLM miễn phí trên Groq.",
            },
            ui.select({
              value: normalizePolishModel(polishModel.Get()),
              options: POLISH_MODELS,
              onChange: (ev) => {
                if (ev.value) polishModel.Set(ev.value);
              },
            })
          ),
          ui.settingsRow(
            {
              id: "whisper-model",
              title: "Model Groq Whisper (dự phòng)",
              description: "Chỉ dùng khi chuyển Engine sang Groq Whisper.",
            },
            ui.select({
              value: whisperModel.Get(),
              options: WHISPER_MODELS,
              onChange: (ev) => {
                if (ev.value) whisperModel.Set(ev.value);
              },
            })
          ),
          ui.settingsRow(
            {
              id: "live-preview",
              title: "Hiện chữ nháp khi dùng Groq Whisper",
              description: "Deepgram Nova-3 luôn hiện chữ trực tiếp theo thời gian thực.",
            },
            ui.switch({
              checked: !!livePreview.Get(),
              onChange: (ev) => livePreview.Set(!!ev.checked),
            })
          ),
        ]),
        groqStatusText ? ui.text(groqStatusText, { size: 12, color: groqStatusTone }) : null,
      ]);
    },
  });
});
