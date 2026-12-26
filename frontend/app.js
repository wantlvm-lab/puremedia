(() => {
  "use strict";

  const HISTORY_KEY = "puremedia_history_v1";
  const THEME_KEY = "puremedia_theme_v1";
  const PUBLIC_PREFS_KEY = "puremedia_public_prefs_v1";
  const MAX_HISTORY = 12;

  const PLATFORM_PATTERNS = [
    { id: "youtube", name: "YouTube", re: /(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/i },
    { id: "x", name: "X (Twitter)", re: /(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com|t\.co)\//i },
    { id: "tiktok", name: "TikTok", re: /tiktok\.com/i },
    { id: "douyin", name: "抖音", re: /(?:douyin\.com|iesdouyin\.com)/i },
    { id: "xiaohongshu", name: "小红书", re: /(?:xiaohongshu\.com|xhslink\.com|rednote\.com)/i },
  ];

  // DOM refs
  const urlInput = document.getElementById("urlInput");
  const extractBtn = document.getElementById("extractBtn");
  const pasteBtn = document.getElementById("pasteBtn");
  const clearBtn = document.getElementById("clearBtn");
  const detectedPlatformBar = document.getElementById("detectedPlatformBar");
  const errorBanner = document.getElementById("errorBanner");
  const errorMessage = document.getElementById("errorMessage");
  const errorSettingsBtn = document.getElementById("errorSettingsBtn");
  const loadingSection = document.getElementById("loadingSection");
  const loadingTitle = document.getElementById("loadingTitle");
  const loadingSub = document.getElementById("loadingSub");
  const loadingPercent = document.getElementById("loadingPercent");
  const loadingElapsed = document.getElementById("loadingElapsed");
  const extractProgressBar = document.getElementById("extractProgressBar");
  const extractProgressFill = document.getElementById("extractProgressFill");
  const cancelExtractBtn = document.getElementById("cancelExtractBtn");
  const resultsRoot = document.getElementById("resultsRoot");
  const historySection = document.getElementById("historySection");
  const historyList = document.getElementById("historyList");
  const clearHistoryBtn = document.getElementById("clearHistoryBtn");
  const engineStatusPill = document.getElementById("engineStatusPill");
  const engineStatusText = document.getElementById("engineStatusText");
  const privacyModePill = document.getElementById("privacyModePill");
  const privacyModeText = document.getElementById("privacyModeText");
  const themeToggleBtn = document.getElementById("themeToggleBtn");
  const themeIconSun = document.getElementById("themeIconSun");
  const themeIconMoon = document.getElementById("themeIconMoon");

  // Settings modal refs
  const settingsBtn = document.getElementById("settingsBtn");
  const settingsModal = document.getElementById("settingsModal");
  const settingsCloseBtn = document.getElementById("settingsCloseBtn");
  const settingsCancelBtn = document.getElementById("settingsCancelBtn");
  const settingsSaveBtn = document.getElementById("settingsSaveBtn");
  const browserCookiesSelect = document.getElementById("browserCookiesSelect");
  const allowThirdPartyToggle = document.getElementById("allowThirdPartyToggle");
  const importBrowserSelect = document.getElementById("importBrowserSelect");
  const importAllCookiesBtn = document.getElementById("importAllCookiesBtn");
  const cookieImportNotice = document.getElementById("cookieImportNotice");
  const publicModeBanner = document.getElementById("publicModeBanner");
  const localBrowserCookiesSection = document.getElementById("localBrowserCookiesSection");
  const localBrowserCookiesDivider = document.getElementById("localBrowserCookiesDivider");
  const cookieImportBar = document.getElementById("cookieImportBar");
  const platformCookiesLabel = document.getElementById("platformCookiesLabel");
  const platformCookiesHelp = document.getElementById("platformCookiesHelp");

  // Lightbox refs
  const lightboxModal = document.getElementById("lightboxModal");
  const lightboxImg = document.getElementById("lightboxImg");
  const lightboxCaption = document.getElementById("lightboxCaption");
  const lightboxDownload = document.getElementById("lightboxDownload");
  const lightboxClose = document.getElementById("lightboxClose");
  const lightboxPrev = document.getElementById("lightboxPrev");
  const lightboxNext = document.getElementById("lightboxNext");
  const toastStack = document.getElementById("toastStack");

  let lightboxItems = [];
  let lightboxIndex = 0;
  let pendingClearCookies = new Set();
  let deployMode = "local";
  let activeExtractController = null;

  function loadPublicPrefs() {
    try {
      const raw = localStorage.getItem(PUBLIC_PREFS_KEY);
      if (!raw) return { allow_third_party_apis: false, cookies: {} };
      const parsed = JSON.parse(raw);
      return {
        allow_third_party_apis: Boolean(parsed?.allow_third_party_apis),
        cookies: parsed?.cookies && typeof parsed.cookies === "object" ? parsed.cookies : {},
      };
    } catch {
      return { allow_third_party_apis: false, cookies: {} };
    }
  }

  function savePublicPrefs(prefs) {
    localStorage.setItem(PUBLIC_PREFS_KEY, JSON.stringify(prefs));
  }

  function detectTargetPlatformId(inputText) {
    const raw = String(inputText || "");
    const urlMatch = raw.match(/https?:\/\/[^\s<>"'`\u3000]+/i);
    let candidate = urlMatch ? urlMatch[0] : "";
    if (!candidate) {
      const bareMatch = raw.match(
        /(?:^|[\s\u3000])((?:www\.|m\.|vm\.|vt\.|v\.|music\.)?(?:youtube\.com|youtu\.be|youtube-nocookie\.com|x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com|t\.co|tiktok\.com|douyin\.com|iesdouyin\.com|xiaohongshu\.com|xhslink\.com|rednote\.com)\/[^\s<>"'`\u3000]+)/i
      );
      if (bareMatch) candidate = `https://${bareMatch[1]}`;
    }
    if (!candidate) return null;
    candidate = candidate.split(/[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/)[0];

    try {
      let host = new URL(candidate).hostname.toLowerCase();
      if (host.startsWith("www.")) host = host.slice(4);
      if (
        host === "youtu.be" ||
        host === "youtube.com" ||
        host.endsWith(".youtube.com") ||
        host === "youtube-nocookie.com"
      ) {
        return "youtube";
      }
      if (
        host === "x.com" ||
        host.endsWith(".x.com") ||
        host === "twitter.com" ||
        host.endsWith(".twitter.com") ||
        host === "fxtwitter.com" ||
        host === "vxtwitter.com" ||
        host === "fixupx.com" ||
        host === "fixvx.com" ||
        host === "t.co"
      ) {
        return "x";
      }
      if (host === "tiktok.com" || host.endsWith(".tiktok.com")) {
        return "tiktok";
      }
      if (
        host === "douyin.com" ||
        host.endsWith(".douyin.com") ||
        host === "iesdouyin.com" ||
        host.endsWith(".iesdouyin.com")
      ) {
        return "douyin";
      }
      if (
        host === "xiaohongshu.com" ||
        host.endsWith(".xiaohongshu.com") ||
        host === "xhslink.com" ||
        host.endsWith(".xhslink.com") ||
        host === "rednote.com" ||
        host.endsWith(".rednote.com")
      ) {
        return "xiaohongshu";
      }
    } catch {
      for (const p of PLATFORM_PATTERNS) {
        if (p.re.test(candidate)) return p.id;
      }
    }
    return null;
  }

  function buildExtractRequestBody(inputText) {
    const body = { input: inputText };
    if (deployMode === "public") {
      const prefs = loadPublicPrefs();
      body.allow_third_party_apis = Boolean(prefs.allow_third_party_apis);
      // Privacy minimization: only attach the cookie for the single detected target platform
      const targetPlatform = detectTargetPlatformId(inputText);
      const rawCookie = targetPlatform ? prefs.cookies?.[targetPlatform] : null;
      if (typeof rawCookie === "string" && rawCookie.trim()) {
        body.cookies = { [targetPlatform]: rawCookie.trim() };
      }
    }
    return body;
  }

  function applyDeployModeUI(mode) {
    deployMode = mode === "public" ? "public" : "local";
    const isPub = deployMode === "public";
    publicModeBanner.classList.toggle("hidden", !isPub);
    localBrowserCookiesSection.classList.toggle("hidden", isPub);
    localBrowserCookiesDivider.classList.toggle("hidden", isPub);
    cookieImportBar.classList.toggle("hidden", isPub);
    document.querySelectorAll("[data-import-cookie]").forEach((btn) => {
      btn.classList.toggle("hidden", isPub);
    });
    if (isPub) {
      platformCookiesLabel.innerHTML =
        "分平台 Cookie（仅保存在您当前浏览器的 <code>localStorage</code>，服务端不保存）";
      platformCookiesHelp.innerHTML =
        "公网模式下浏览器无法自动读取外部站点 Cookie；如需提取受限内容，可从 DevTools → Network 复制请求头中的 <code>Cookie</code> 粘贴，留空表示保持原状。";
    } else {
      platformCookiesLabel.innerHTML =
        "分平台 Cookie（仅保存在本机 <code>.puremedia_settings.json</code>，权限 0600）";
      platformCookiesHelp.innerHTML =
        "可直接从本机浏览器一键提取（纯本地读取、仅过滤以下 5 个平台域名，不上传任何服务器），也可手动粘贴请求头中的 <code>Cookie</code> 字符串。";
    }
  }
  let extractTimerId = null;
  let extractProgressState = {
    startedAt: 0,
    percent: 0,
    ceiling: 90,
    autoCreep: true,
  };

  function setExtractProgress(percent, title, sub, ceiling = null) {
    const clamped = Math.max(0, Math.min(100, Number(percent) || 0));
    extractProgressState.percent = Math.max(extractProgressState.percent, clamped);
    if (ceiling !== null) {
      extractProgressState.ceiling = Math.max(extractProgressState.ceiling, Math.min(95, ceiling));
    }
    const displayPct = Math.round(extractProgressState.percent);
    loadingPercent.textContent = `${displayPct}%`;
    extractProgressFill.style.width = `${Math.max(4, displayPct)}%`;
    extractProgressBar.setAttribute("aria-valuenow", String(displayPct));
    extractProgressFill.classList.toggle("complete", displayPct >= 100);
    extractProgressFill.classList.toggle("shimmer", displayPct < 100);
    if (title) loadingTitle.textContent = title;
    if (sub !== undefined && sub !== null) loadingSub.textContent = sub;
  }

  function startExtractProgressUI(title, sub, autoCreep = true) {
    stopExtractProgressTimer();
    extractProgressState = {
      startedAt: performance.now(),
      percent: 5,
      ceiling: 88,
      autoCreep,
    };
    loadingElapsed.textContent = "0.0s";
    extractProgressFill.classList.remove("complete", "error");
    extractProgressFill.classList.add("shimmer");
    setExtractProgress(5, title, sub, 88);
    loadingSection.classList.remove("hidden");

    extractTimerId = setInterval(() => {
      const elapsedSec = (performance.now() - extractProgressState.startedAt) / 1000;
      loadingElapsed.textContent = `${elapsedSec.toFixed(1)}s`;
      if (extractProgressState.autoCreep && extractProgressState.percent < extractProgressState.ceiling) {
        // Gentle asymptotic advance so slow platforms (like YouTube) visibly progress
        const remaining = extractProgressState.ceiling - extractProgressState.percent;
        const step = Math.max(0.15, remaining * 0.025);
        extractProgressState.percent = Math.min(extractProgressState.ceiling, extractProgressState.percent + step);
        const displayPct = Math.round(extractProgressState.percent);
        loadingPercent.textContent = `${displayPct}%`;
        extractProgressFill.style.width = `${Math.max(4, displayPct)}%`;
        extractProgressBar.setAttribute("aria-valuenow", String(displayPct));
      }
    }, 200);
  }

  function stopExtractProgressTimer() {
    if (extractTimerId !== null) {
      clearInterval(extractTimerId);
      extractTimerId = null;
    }
  }

  async function extractSingleWithStream(inputText, signal) {
    const payloadBody = buildExtractRequestBody(inputText);
    const resp = await fetch("/api/extract-stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payloadBody),
      signal,
    });

    if (!resp.ok) {
      let detail = `解析失败 (HTTP ${resp.status})`;
      let needsCookie = false;
      try {
        const errData = await resp.json();
        if (errData.detail) detail = errData.detail;
        needsCookie = Boolean(errData.needs_cookie);
      } catch {}
      const err = new Error(detail);
      err.needsCookie = needsCookie;
      throw err;
    }

    if (!resp.body) {
      // Fallback for environments without readable response streams
      const fallback = await fetch("/api/extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payloadBody),
        signal,
      });
      const data = await fallback.json();
      if (!fallback.ok) {
        const err = new Error(data.detail || "解析失败，请稍后重试");
        err.needsCookie = Boolean(data.needs_cookie);
        throw err;
      }
      return data;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let finalResult = null;
    let streamError = null;

    const handleBlock = (block) => {
      let eventName = "message";
      const dataLines = [];
      for (const rawLine of block.split(/\r?\n/)) {
        if (!rawLine || rawLine.startsWith(":")) continue;
        if (rawLine.startsWith("event:")) {
          eventName = rawLine.slice(6).trim();
        } else if (rawLine.startsWith("data:")) {
          dataLines.push(rawLine.slice(5).trim());
        }
      }
      if (dataLines.length === 0) return;
      let payload;
      try {
        payload = JSON.parse(dataLines.join("\n"));
      } catch {
        return;
      }
      if (eventName === "progress") {
        const pct = Number(payload.percent ?? extractProgressState.percent);
        setExtractProgress(
          pct,
          payload.message || loadingTitle.textContent,
          payload.detail || loadingSub.textContent,
          Math.min(95, Math.max(pct + 15, 88))
        );
      } else if (eventName === "result") {
        setExtractProgress(100, "提取完成，正在渲染媒体列表…", payload.title || "");
        finalResult = payload;
      } else if (eventName === "error") {
        const err = new Error(payload.detail || "解析失败，请稍后重试");
        err.needsCookie = Boolean(payload.needs_cookie);
        streamError = err;
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() || "";
      for (const block of parts) {
        if (block.trim()) handleBlock(block);
      }
    }
    if (buffer.trim()) {
      handleBlock(buffer);
    }

    if (streamError) throw streamError;
    if (!finalResult) throw new Error("解析流异常中断，请重试");
    return finalResult;
  }

  // Utilities
  function showToast(msg, type = "info") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    toastStack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(6px)";
      el.style.transition = "all 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, 2800);
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0;
    let val = bytes;
    while (val >= 1024 && i < units.length - 1) {
      val /= 1024;
      i++;
    }
    return `${val.toFixed(val >= 100 || i === 0 ? 0 : 1)} ${units[i]}`;
  }

  function formatDuration(sec) {
    if (!sec || sec <= 0) return "";
    const total = Math.round(sec);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function formatCount(n) {
    if (n === null || n === undefined) return "";
    if (n >= 100000000) return `${(n / 100000000).toFixed(1)}亿`;
    if (n >= 10000) return `${(n / 10000).toFixed(1)}万`;
    return String(n);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function extractBatchLines(raw) {
    const lines = raw
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean);
    // Keep as single item if it's multi-line share text containing only 1 URL total
    const allUrls = raw.match(/https?:\/\/[^\s<>\"'`\u3000]+/gi) || [];
    if (allUrls.length <= 1) {
      return raw.trim() ? [raw.trim()] : [];
    }
    // Otherwise split by lines that contain URLs, or fall back to individual URLs
    const linesWithUrls = lines.filter((l) => /https?:\/\/|(?:youtube\.com|youtu\.be|x\.com|twitter\.com|tiktok\.com|douyin\.com|xiaohongshu\.com|xhslink\.com)/i.test(l));
    return linesWithUrls.length > 1 ? linesWithUrls : allUrls;
  }

  // Theme
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    themeIconSun.classList.toggle("hidden", theme !== "dark");
    themeIconMoon.classList.toggle("hidden", theme === "dark");
    localStorage.setItem(THEME_KEY, theme);
  }

  function initTheme() {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "light" || saved === "dark") {
      applyTheme(saved);
    } else {
      applyTheme("dark");
    }
  }

  // Platform live detection
  function updatePlatformDetection() {
    const text = urlInput.value.trim();
    clearBtn.classList.toggle("hidden", !text);

    const chips = document.querySelectorAll(".platform-chip");
    chips.forEach((c) => c.classList.remove("active"));

    if (!text) {
      detectedPlatformBar.innerHTML = `<span class="detected-placeholder">等待粘贴链接（支持多行批量提取）</span>`;
      return;
    }

    const items = extractBatchLines(text);
    const matched = new Map();
    for (const p of PLATFORM_PATTERNS) {
      if (p.re.test(text)) {
        matched.set(p.id, p.name);
        const chip = document.querySelector(`.platform-chip[data-platform="${p.id}"]`);
        if (chip) chip.classList.add("active");
      }
    }

    const pills = [];
    for (const [id, name] of matched.entries()) {
      pills.push(`<span class="detected-pill ${id}">已识别 · ${escapeHtml(name)}</span>`);
    }
    if (items.length > 1) {
      pills.push(`<span class="detected-pill">批量模式 · ${items.length} 条链接</span>`);
    }
    if (pills.length === 0) {
      pills.push(`<span class="detected-placeholder">输入中…支持 YouTube / X / TikTok / 抖音 / 小红书</span>`);
    }
    detectedPlatformBar.innerHTML = pills.join("");
  }

  function updatePrivacyModePill(allowThirdParty) {
    const enabled = Boolean(allowThirdParty);
    privacyModePill.classList.toggle("local-only", !enabled);
    privacyModePill.classList.toggle("third-party", enabled);
    privacyModeText.textContent = enabled ? "第三方回退已开" : "纯本地模式";
    privacyModePill.title = enabled
      ? "已开启第三方公开解析回退（仅在 X / TikTok 本地解析失败时启用，不传 Cookie）；点击前往设置关闭"
      : "当前仅直连目标平台官方与本机 yt-dlp，不调用第三方解析 API；点击前往设置";
  }

  // Engine health check
  async function loadHealth() {
    try {
      const res = await fetch("/api/health");
      const data = await res.json();
      if (data.ok) {
        engineStatusPill.classList.add("ready");
        const parts = [];
        if (data.ytdlp_available) parts.push(`yt-dlp ${data.ytdlp_version || ""}`.trim());
        if (data.ffmpeg_available) parts.push("FFmpeg");
        engineStatusText.textContent = parts.length ? `${parts.join(" + ")} 就绪` : "引擎就绪";
        applyDeployModeUI(data.deploy_mode || "local");
        if (deployMode === "public") {
          const prefs = loadPublicPrefs();
          updatePrivacyModePill(Boolean(prefs.allow_third_party_apis));
        } else {
          updatePrivacyModePill(Boolean(data.allow_third_party_apis));
        }
      }
    } catch {
      engineStatusText.textContent = "后端连接异常";
    }
  }

  // Error banner
  function showError(msg, needsCookie = false) {
    errorMessage.textContent = msg;
    errorSettingsBtn.classList.toggle("hidden", !needsCookie);
    errorBanner.classList.remove("hidden");
  }

  function hideError() {
    errorBanner.classList.add("hidden");
  }

  // History
  function loadHistory() {
    try {
      const raw = localStorage.getItem(HISTORY_KEY);
      return raw ? JSON.parse(raw) : [];
    } catch {
      return [];
    }
  }

  function saveHistoryItem(result) {
    const list = loadHistory().filter((item) => item.url !== result.canonical_url);
    list.unshift({
      platform: result.platform,
      platform_name: result.platform_name,
      title: result.title,
      url: result.canonical_url,
      count: result.media_items.length,
      ts: Date.now(),
    });
    localStorage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, MAX_HISTORY)));
    renderHistory();
  }

  function renderHistory() {
    const list = loadHistory();
    historySection.classList.toggle("hidden", list.length === 0);
    if (list.length === 0) return;
    historyList.innerHTML = list
      .map(
        (item, idx) => `
      <button type="button" class="history-item" data-history-idx="${idx}">
        <span class="detected-pill ${escapeHtml(item.platform)}">${escapeHtml(item.platform_name)}</span>
        <div class="history-item-meta">
          <div class="history-item-title">${escapeHtml(item.title)}</div>
          <div class="history-item-sub">${item.count} 个资源 · 点击重新提取</div>
        </div>
      </button>
    `
      )
      .join("");
  }

  function startDirectBrowserDownload(url) {
    const a = document.createElement("a");
    a.href = url;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  // Download helper (supports real-time SSE progress bar for yt-dlp + FFmpeg merge/audio jobs)
  async function triggerDownload(token, buttonEl, isMerge = false, progressBox = null) {
    if (!isMerge) {
      startDirectBrowserDownload(`/api/download/${encodeURIComponent(token)}`);
      showToast("已开始下载无水印原画文件", "success");
      return;
    }

    const origText = buttonEl.textContent;
    buttonEl.disabled = true;
    buttonEl.textContent = "处理中…";

    const msgEl = progressBox?.querySelector(".dl-progress-msg");
    const pctEl = progressBox?.querySelector(".dl-progress-pct");
    const fillEl = progressBox?.querySelector(".progress-fill");
    const detailEl = progressBox?.querySelector(".dl-progress-detail");
    const cancelBtn = progressBox?.querySelector(".dl-cancel-btn");

    const setBoxState = ({ message, percent, detail, state = "running" }) => {
      if (!progressBox) return;
      progressBox.classList.remove("hidden", "done", "error");
      if (state === "done") progressBox.classList.add("done");
      if (state === "error") progressBox.classList.add("error");
      if (msgEl && message) msgEl.textContent = message;
      const pctNum = Math.max(0, Math.min(100, Number(percent) || 0));
      if (pctEl) pctEl.textContent = `${pctNum.toFixed(pctNum > 0 && pctNum < 100 ? 1 : 0)}%`;
      if (fillEl) {
        fillEl.style.width = `${Math.max(3, pctNum)}%`;
        fillEl.classList.toggle("complete", state === "done");
        fillEl.classList.toggle("error", state === "error");
        fillEl.classList.toggle("shimmer", state === "running");
      }
      if (detailEl && detail !== undefined) detailEl.textContent = detail;
      if (cancelBtn) cancelBtn.classList.toggle("hidden", state !== "running");
    };

    setBoxState({
      message: "正在创建服务端下载与合成任务…",
      percent: 3,
      detail: "连接媒体服务器中",
      state: "running",
    });

    let eventSource = null;
    let jobId = null;
    let finished = false;

    const cleanup = () => {
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
      buttonEl.disabled = false;
      buttonEl.textContent = origText;
    };

    const onCancel = async () => {
      if (finished) return;
      finished = true;
      if (jobId) {
        try {
          await fetch(`/api/download-jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
        } catch {}
      }
      cleanup();
      if (progressBox) progressBox.classList.add("hidden");
      showToast("已取消下载任务", "info");
    };

    if (cancelBtn) {
      cancelBtn.onclick = onCancel;
    }

    try {
      const startResp = await fetch(`/api/download-jobs/${encodeURIComponent(token)}`, {
        method: "POST",
      });
      const jobData = await startResp.json();
      if (!startResp.ok) {
        throw new Error(jobData.detail || `任务创建失败 (HTTP ${startResp.status})`);
      }

      if (jobData.direct && jobData.download_url) {
        finished = true;
        cleanup();
        if (progressBox) progressBox.classList.add("hidden");
        startDirectBrowserDownload(jobData.download_url);
        showToast("已开始下载无水印原画文件", "success");
        return;
      }

      jobId = jobData.job_id;
      setBoxState({
        message: jobData.message || "正在连接媒体服务器…",
        percent: jobData.percent || 5,
        detail: jobData.detail || "准备拉取高清音视频流",
        state: "running",
      });

      await new Promise((resolve, reject) => {
        eventSource = new EventSource(`/api/download-jobs/${encodeURIComponent(jobId)}/events`);
        let connErrors = 0;

        eventSource.addEventListener("progress", (evt) => {
          if (finished) return;
          connErrors = 0;
          try {
            const p = JSON.parse(evt.data);
            setBoxState({
              message: p.message || "正在下载与合成…",
              percent: p.percent ?? 10,
              detail: p.detail || "",
              state: "running",
            });
          } catch {}
        });

        eventSource.addEventListener("done", (evt) => {
          if (finished) return;
          finished = true;
          let payload = {};
          try {
            payload = JSON.parse(evt.data);
          } catch {}
          const sizeText = payload.filesize ? `文件大小：${formatBytes(payload.filesize)}` : "已开始保存文件";
          setBoxState({
            message: "✓ 处理完成，已开始保存文件",
            percent: 100,
            detail: payload.filename ? `${payload.filename} · ${sizeText}` : sizeText,
            state: "done",
          });
          if (payload.download_url) {
            startDirectBrowserDownload(payload.download_url);
          }
          showToast("处理完成，正在保存文件", "success");
          cleanup();
          setTimeout(() => {
            if (progressBox && progressBox.classList.contains("done")) {
              progressBox.classList.add("hidden");
            }
          }, 5000);
          resolve();
        });

        eventSource.addEventListener("error", (evt) => {
          if (finished) return;
          if (evt && evt.data) {
            let errMsg = "媒体合成下载失败，请重试";
            try {
              const p = JSON.parse(evt.data);
              errMsg = p.error || p.message || errMsg;
            } catch {}
            finished = true;
            reject(new Error(errMsg));
            return;
          }
          connErrors += 1;
          if (eventSource && eventSource.readyState === EventSource.CLOSED || connErrors >= 3) {
            finished = true;
            reject(new Error("下载进度连接中断，请重试"));
          }
        });
      });
    } catch (err) {
      if (!finished) finished = true;
      const errText = err?.message || "合成下载失败";
      setBoxState({
        message: "下载失败",
        percent: 100,
        detail: errText,
        state: "error",
      });
      showToast(errText, "error");
      cleanup();
    }
  }

  function buildRandomZipFallback() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, "0");
    const d = String(now.getDate()).padStart(2, "0");
    const chars = "abcdefghijklmnopqrstuvwxyz0123456789";
    let rand = "";
    for (let i = 0; i < 8; i++) {
      rand += chars[Math.floor(Math.random() * chars.length)];
    }
    return `${y}${m}${d}_${rand}.zip`;
  }

  async function triggerZipDownload(tokens, btnEl) {
    const orig = btnEl.textContent;
    btnEl.disabled = true;
    btnEl.textContent = `正在打包 ${tokens.length} 个文件…`;
    try {
      const resp = await fetch("/api/download-zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tokens }),
      });
      if (!resp.ok) {
        let detail = `打包失败 (HTTP ${resp.status})`;
        try {
          const err = await resp.json();
          if (err.detail) detail = err.detail;
        } catch {}
        throw new Error(detail);
      }
      const cd = resp.headers.get("Content-Disposition") || "";
      let filename = buildRandomZipFallback();
      const mUtf8 = cd.match(/filename\*=UTF-8''([^;]+)/i);
      const mAscii = cd.match(/filename="([^"]+)"/i);
      if (mUtf8) filename = decodeURIComponent(mUtf8[1]);
      else if (mAscii) filename = mAscii[1];

      const blob = await resp.blob();
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objUrl), 10000);
      showToast("ZIP 打包完成，开始下载", "success");
    } catch (err) {
      showToast(err.message || "打包下载失败", "error");
    } finally {
      btnEl.disabled = false;
      btnEl.textContent = orig;
    }
  }

  // Lightbox
  function openLightbox(items, startIndex) {
    lightboxItems = items;
    lightboxIndex = startIndex;
    renderLightbox();
    lightboxModal.classList.remove("hidden");
    document.body.style.overflow = "hidden";
  }

  function closeLightbox() {
    lightboxModal.classList.add("hidden");
    document.body.style.overflow = "";
  }

  function renderLightbox() {
    const current = lightboxItems[lightboxIndex];
    if (!current) return;
    lightboxImg.src = `/api/preview/${encodeURIComponent(current.token)}`;
    lightboxCaption.textContent = `${current.title} (${lightboxIndex + 1} / ${lightboxItems.length})${current.dim ? " · " + current.dim : ""}`;
    lightboxDownload.href = `/api/download/${encodeURIComponent(current.token)}`;
    lightboxPrev.classList.toggle("hidden", lightboxItems.length <= 1);
    lightboxNext.classList.toggle("hidden", lightboxItems.length <= 1);
  }

  // Render a single ExtractResult card
  function buildResultCard(result) {
    const card = document.createElement("article");
    card.className = "result-card";

    const directBundleTokens = [];
    for (const item of result.media_items) {
      const defVar = item.variants.find((v) => v.is_default) || item.variants[0];
      if (defVar && (defVar.download_mode === "direct" || defVar.download_mode === "ffmpeg_gif")) {
        directBundleTokens.push(defVar.token);
      }
    }

    const statsParts = [];
    if (result.stats?.views) statsParts.push(`播放 ${formatCount(result.stats.views)}`);
    if (result.stats?.likes) statsParts.push(`点赞 ${formatCount(result.stats.likes)}`);
    if (result.stats?.comments) statsParts.push(`评论 ${formatCount(result.stats.comments)}`);
    if (result.published_at) statsParts.push(result.published_at);

    const authorName = result.author?.name || "";
    const authorHandle = result.author?.handle || "";
    const avatarHtml = result.author?.avatar_token
      ? `<img class="author-avatar" src="/api/preview/${encodeURIComponent(result.author.avatar_token)}" alt="${escapeHtml(authorName)}" loading="lazy" />`
      : `<div class="author-avatar-fallback">${escapeHtml((authorName || result.platform_name || "P").slice(0, 1).toUpperCase())}</div>`;

    const allClean = result.media_items.every((m) => m.watermark_free);

    card.innerHTML = `
      <div class="result-header">
        <div class="result-meta-left">
          ${avatarHtml}
          <div class="result-title-block">
            <div class="badges-row">
              <span class="detected-pill ${escapeHtml(result.platform)}">${escapeHtml(result.platform_name)}</span>
              ${allClean ? `<span class="badge clean">✓ 无水印原画</span>` : ""}
              <span class="badge engine">${escapeHtml(result.extractor_used)}</span>
            </div>
            <h2 class="result-title">${escapeHtml(result.title)}</h2>
            <div class="result-subline">
              ${authorName ? `<span>作者：${escapeHtml(authorName)}${authorHandle && authorHandle !== authorName ? ` (${escapeHtml(authorHandle)})` : ""}</span>` : ""}
              ${statsParts.map((s) => `<span>${escapeHtml(s)}</span>`).join("")}
              <a href="${escapeHtml(result.canonical_url)}" target="_blank" rel="noopener noreferrer">查看原链接 ↗</a>
            </div>
            ${result.description && result.description.trim() !== result.title.trim() ? `<p class="result-desc" title="点击展开完整文案">${escapeHtml(result.description)}</p>` : ""}
          </div>
        </div>
        <div class="result-actions-top">
          ${directBundleTokens.length >= 2 ? `<button type="button" class="secondary-btn accent-outline zip-all-btn">打包下载全部 (${directBundleTokens.length} 个 · ZIP)</button>` : ""}
        </div>
      </div>
      ${(result.warnings || []).map((w) => `<div class="warning-box">提示：${escapeHtml(w)}</div>`).join("")}
      <div class="result-body"></div>
    `;

    const descEl = card.querySelector(".result-desc");
    if (descEl) {
      descEl.addEventListener("click", () => descEl.classList.toggle("expanded"));
    }

    const zipBtn = card.querySelector(".zip-all-btn");
    if (zipBtn) {
      zipBtn.addEventListener("click", () => triggerZipDownload(directBundleTokens, zipBtn));
    }

    const body = card.querySelector(".result-body");

    // Partition media items into Videos/GIFs/LivePhotos, Images, Audios
    const videos = result.media_items.filter(
      (m) => m.type === "video" || m.type === "gif" || m.type === "live_photo"
    );
    const images = result.media_items.filter((m) => m.type === "image");
    const audios = result.media_items.filter((m) => m.type === "audio");

    // 1. Videos, GIFs & Live Photos
    for (const item of videos) {
      const box = document.createElement("div");
      box.className = "video-item";

      let selectedVariant = item.variants.find((v) => v.is_default) || item.variants[0];
      const specParts = [];
      if (item.width && item.height) specParts.push(`${item.width}×${item.height}`);
      if (item.duration) specParts.push(formatDuration(item.duration));

      const isGif = item.type === "gif";
      const posterAttr = item.thumbnail_token ? `poster="/api/preview/${encodeURIComponent(item.thumbnail_token)}"` : "";
      const videoAttrs = isGif
        ? `controls autoplay loop muted playsinline preload="metadata"`
        : `controls playsinline preload="metadata"`;
      const playerHtml = item.preview_token
        ? `<video ${videoAttrs} ${posterAttr} src="/api/preview/${encodeURIComponent(item.preview_token)}"></video>`
        : item.thumbnail_token
          ? `<img src="/api/preview/${encodeURIComponent(item.thumbnail_token)}" alt="${escapeHtml(item.title || "视频封面")}" />`
          : `<div style="color:#9aa4b6;font-size:13px;">无在线预览</div>`;

      const typeBadgeHtml =
        item.type === "live_photo"
          ? `<span class="badge live">LIVE 实况</span> `
          : isGif
            ? `<span class="badge gif">GIF 动图</span> `
            : "";

      box.innerHTML = `
        <div class="video-player-box">${playerHtml}</div>
        <div class="video-controls-col">
          <div>
            <div class="media-item-head">
              <div class="media-item-title">
                ${typeBadgeHtml}${escapeHtml(item.title || (isGif ? "GIF 动图" : "视频资源"))}
              </div>
              <div class="media-specs">${escapeHtml(specParts.join(" · "))}</div>
            </div>
            <div class="variant-list" style="margin-top:12px;"></div>
          </div>
          <div class="video-cta-row">
            <button type="button" class="primary-btn dl-video-btn">下载所选画质</button>
            <button type="button" class="secondary-btn copy-url-btn">复制原链</button>
          </div>
          <div class="dl-progress-box hidden" aria-live="polite">
            <div class="dl-progress-top">
              <span class="dl-progress-msg">正在准备下载…</span>
              <div class="dl-progress-right">
                <span class="dl-progress-pct">0%</span>
                <button type="button" class="mini-btn dl-cancel-btn">取消</button>
              </div>
            </div>
            <div class="progress-track">
              <div class="progress-fill shimmer" style="width: 3%"></div>
            </div>
            <div class="dl-progress-detail"></div>
          </div>
        </div>
      `;

      const variantList = box.querySelector(".variant-list");
      const dlBtn = box.querySelector(".dl-video-btn");
      const copyBtn = box.querySelector(".copy-url-btn");
      const dlProgressBox = box.querySelector(".dl-progress-box");

      function updateVariantButtons() {
        variantList.innerHTML = "";
        for (const v of item.variants) {
          const isSel = v.token === selectedVariant.token;
          const sizeBytes = v.filesize || v.filesize_approx;
          const modeHint =
            v.download_mode === "ffmpeg_gif"
              ? "FFmpeg 转 GIF"
              : v.download_mode !== "direct"
                ? "FFmpeg 无损合成"
                : "";
          const sizeStr = sizeBytes ? `${v.filesize ? "" : "≈"}${formatBytes(sizeBytes)}` : modeHint;
          const opt = document.createElement("button");
          opt.type = "button";
          opt.className = `variant-option ${isSel ? "selected" : ""}`;
          opt.innerHTML = `
            <span class="variant-main">
              <span class="variant-radio"></span>
              <span class="variant-label">${escapeHtml(v.label)}</span>
            </span>
            <span class="variant-size">${escapeHtml(sizeStr)}</span>
          `;
          opt.addEventListener("click", () => {
            selectedVariant = v;
            updateVariantButtons();
          });
          variantList.appendChild(opt);
        }
        if (selectedVariant) {
          dlBtn.textContent = selectedVariant.ext === "gif" ? "下载 GIF 动图" : "下载所选画质";
        }
        copyBtn.classList.toggle("hidden", !selectedVariant?.direct_url);
      }

      updateVariantButtons();

      dlBtn.addEventListener("click", () => {
        if (!selectedVariant) return;
        triggerDownload(selectedVariant.token, dlBtn, selectedVariant.download_mode !== "direct", dlProgressBox);
      });

      copyBtn.addEventListener("click", async () => {
        if (!selectedVariant?.direct_url) return;
        try {
          await navigator.clipboard.writeText(selectedVariant.direct_url);
          showToast("已复制原始媒体直链到剪贴板", "success");
        } catch {
          showToast("复制失败，请检查浏览器剪贴板权限", "error");
        }
      });

      body.appendChild(box);
    }

    // 2. Image Gallery
    if (images.length > 0) {
      const section = document.createElement("div");
      const imgTokens = images
        .map((im) => (im.variants.find((v) => v.is_default) || im.variants[0])?.token)
        .filter(Boolean);

      const lbPayload = images.map((im, i) => {
        const v = im.variants.find((x) => x.is_default) || im.variants[0];
        return {
          token: v.token,
          title: im.title || `图片 ${i + 1}`,
          dim: im.width && im.height ? `${im.width}×${im.height}` : "",
        };
      });

      section.innerHTML = `
        <div class="gallery-section-head">
          <h3>原始无水印图片（共 ${images.length} 张）</h3>
          ${imgTokens.length >= 2 ? `<button type="button" class="mini-btn zip-imgs-btn">打包下载全部图片 (ZIP)</button>` : ""}
        </div>
        <div class="image-grid"></div>
      `;

      const zipImgsBtn = section.querySelector(".zip-imgs-btn");
      if (zipImgsBtn) {
        zipImgsBtn.addEventListener("click", () => triggerZipDownload(imgTokens, zipImgsBtn));
      }

      const grid = section.querySelector(".image-grid");
      images.forEach((im, idx) => {
        const v = im.variants.find((x) => x.is_default) || im.variants[0];
        if (!v) return;
        const dimText = im.width && im.height ? `${im.width}×${im.height}` : "";
        const imgCard = document.createElement("div");
        imgCard.className = "image-card";
        imgCard.innerHTML = `
          <div class="image-thumb-wrap" title="点击放大查看原图">
            <img src="/api/preview/${encodeURIComponent(im.preview_token || v.token)}" alt="${escapeHtml(im.title || `图片 ${idx + 1}`)}" loading="lazy" />
            <span class="image-index-tag">#${idx + 1}</span>
            ${dimText ? `<span class="image-dim-tag">${escapeHtml(dimText)}</span>` : ""}
          </div>
          <div class="image-card-foot">
            <span class="image-ext-label">${escapeHtml(v.quality)} · ${escapeHtml(v.ext.toUpperCase())}</span>
            <div class="image-card-actions">
              <button type="button" class="mini-btn img-dl-btn">下载</button>
            </div>
          </div>
        `;
        imgCard.querySelector(".image-thumb-wrap").addEventListener("click", () => openLightbox(lbPayload, idx));
        imgCard.querySelector(".img-dl-btn").addEventListener("click", (e) => {
          triggerDownload(v.token, e.currentTarget, false);
        });
        grid.appendChild(imgCard);
      });

      body.appendChild(section);
    }

    // 3. Audio items
    for (const item of audios) {
      const box = document.createElement("div");
      box.className = "audio-item";
      const previewAudio = item.preview_token
        ? `<audio controls preload="metadata" src="/api/preview/${encodeURIComponent(item.preview_token)}"></audio>`
        : "";
      box.innerHTML = `
        <div class="audio-info">
          <div class="audio-icon" aria-hidden="true">♪</div>
          <div>
            <div class="media-item-title">${escapeHtml(item.title || "提取音频")}</div>
            <div class="media-specs">${item.duration ? formatDuration(item.duration) : "原始音轨"}</div>
          </div>
        </div>
        ${previewAudio ? `<div class="audio-player-wrap">${previewAudio}</div>` : ""}
        <div class="audio-actions"></div>
        <div class="dl-progress-box hidden" aria-live="polite">
          <div class="dl-progress-top">
            <span class="dl-progress-msg">正在准备音频转换…</span>
            <div class="dl-progress-right">
              <span class="dl-progress-pct">0%</span>
              <button type="button" class="mini-btn dl-cancel-btn">取消</button>
            </div>
          </div>
          <div class="progress-track">
            <div class="progress-fill shimmer" style="width: 3%"></div>
          </div>
          <div class="dl-progress-detail"></div>
        </div>
      `;
      const actions = box.querySelector(".audio-actions");
      const audioProgressBox = box.querySelector(".dl-progress-box");
      for (const v of item.variants) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = v.is_default ? "secondary-btn accent-outline" : "secondary-btn";
        btn.textContent = `下载 ${v.ext.toUpperCase()}`;
        btn.title = v.label;
        btn.addEventListener("click", () =>
          triggerDownload(v.token, btn, v.download_mode !== "direct", audioProgressBox)
        );
        actions.appendChild(btn);
      }
      body.appendChild(box);
    }

    return card;
  }

  // Main Extract Flow
  async function runExtraction() {
    const raw = urlInput.value.trim();
    if (!raw) {
      showToast("请先粘贴视频或图片链接", "error");
      urlInput.focus();
      return;
    }

    if (activeExtractController) {
      activeExtractController.abort();
      activeExtractController = null;
    }

    hideError();
    const items = extractBatchLines(raw).slice(0, 20);
    const isBatch = items.length > 1;
    const isYouTube = /(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/i.test(raw);
    const controller = new AbortController();
    activeExtractController = controller;

    extractBtn.disabled = true;
    extractBtn.querySelector(".btn-label").textContent = isBatch ? `正在批量解析 (${items.length})…` : "正在解析…";
    extractBtn.querySelector(".btn-spinner").classList.remove("hidden");
    resultsRoot.innerHTML = "";

    startExtractProgressUI(
      isBatch
        ? `正在批量解析 0 / ${items.length} 条链接…`
        : isYouTube
          ? "正在连接 YouTube 并解析多画质媒体流…"
          : "正在识别平台并提取无水印原始媒体…",
      isBatch
        ? "每完成一条会自动在下方展示结果"
        : isYouTube
          ? "YouTube 需拉取播放器签名与高清流列表，通常需要 3～10 秒"
          : "正在解析短链重定向、剔除水印参数并探测最高画质流",
      !isBatch
    );

    try {
      if (!isBatch) {
        const data = await extractSingleWithStream(items[0], controller.signal);
        resultsRoot.appendChild(buildResultCard(data));
        saveHistoryItem(data);
        showToast(`提取成功：${data.platform_name}（${data.media_items.length} 个资源）`, "success");
      } else {
        let completed = 0;
        let okCount = 0;
        const failedMsgs = [];
        const concurrency = 3;
        let cursor = 0;

        const worker = async () => {
          while (cursor < items.length && !controller.signal.aborted) {
            const idx = cursor++;
            const targetInput = items[idx];
            try {
              const resp = await fetch("/api/extract", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(buildExtractRequestBody(targetInput)),
                signal: controller.signal,
              });
              const data = await resp.json();
              if (resp.ok) {
                okCount++;
                resultsRoot.appendChild(buildResultCard(data));
                saveHistoryItem(data);
              } else {
                failedMsgs.push(`${targetInput.slice(0, 50)}: ${data.detail || "失败"}`);
              }
            } catch (err) {
              if (err.name === "AbortError") return;
              failedMsgs.push(`${targetInput.slice(0, 50)}: ${err.message || "网络异常"}`);
            } finally {
              completed++;
              const pct = Math.round((completed / items.length) * 100);
              setExtractProgress(
                pct,
                `正在批量解析 ${completed} / ${items.length} 条链接…`,
                `已成功 ${okCount} 条${failedMsgs.length ? `，失败 ${failedMsgs.length} 条` : ""}`
              );
            }
          }
        };

        await Promise.all(Array.from({ length: Math.min(concurrency, items.length) }, () => worker()));

        if (controller.signal.aborted) return;

        if (failedMsgs.length > 0) {
          showError(`部分链接解析失败（成功 ${okCount}/${items.length}）：${failedMsgs[0]}`, true);
        } else {
          showToast(`批量提取完成，共成功 ${okCount} 条`, "success");
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        showToast("已取消提取", "info");
        return;
      }
      showError(err?.message || `网络请求失败：${err}`, Boolean(err?.needsCookie));
    } finally {
      stopExtractProgressTimer();
      if (activeExtractController === controller) {
        activeExtractController = null;
      }
      extractBtn.disabled = false;
      extractBtn.querySelector(".btn-label").textContent = "立即提取";
      extractBtn.querySelector(".btn-spinner").classList.add("hidden");
      loadingSection.classList.add("hidden");
    }
  }

  const COOKIE_PLATFORM_LABELS = {
    douyin: "抖音",
    xiaohongshu: "小红书",
    youtube: "YouTube",
    x: "X",
    tiktok: "TikTok",
  };

  const BROWSER_LABELS = {
    chrome: "Google Chrome",
    safari: "Safari",
    edge: "Microsoft Edge",
    firefox: "Firefox",
    brave: "Brave",
    chromium: "Chromium",
    vivaldi: "Vivaldi",
    opera: "Opera",
  };

  function applySettingsToModal(data) {
    applyDeployModeUI(data.deploy_mode || deployMode);

    if (deployMode === "public") {
      const prefs = loadPublicPrefs();
      allowThirdPartyToggle.checked = Boolean(prefs.allow_third_party_apis);
      updatePrivacyModePill(Boolean(prefs.allow_third_party_apis));
      for (const p of ["douyin", "xiaohongshu", "youtube", "x", "tiktok"]) {
        const isSet = Boolean(prefs.cookies?.[p] && String(prefs.cookies[p]).trim());
        const badge = document.getElementById(`badge_${p}`);
        const input = document.getElementById(`cookie_${p}`);
        const clearEl = document.querySelector(`[data-clear-cookie="${p}"]`);
        if (input) input.value = "";
        if (badge) {
          badge.textContent = isSet ? "已存在浏览器 ✓" : "未配置";
          badge.classList.toggle("set", isSet);
        }
        if (clearEl) clearEl.classList.toggle("hidden", !isSet);
      }
      return;
    }

    allowThirdPartyToggle.checked = Boolean(data.allow_third_party_apis);
    updatePrivacyModePill(Boolean(data.allow_third_party_apis));
    browserCookiesSelect.value = data.browser_cookies || "";

    const detected = Array.isArray(data.detected_browsers) ? data.detected_browsers : [];
    for (const opt of importBrowserSelect.options) {
      const base = BROWSER_LABELS[opt.value] || opt.value;
      opt.textContent = detected.includes(opt.value) ? `${base}（已检测到）` : base;
    }
    if (data.browser_cookies && importBrowserSelect.querySelector(`option[value="${data.browser_cookies}"]`)) {
      importBrowserSelect.value = data.browser_cookies;
    } else if (detected.length > 0 && !importBrowserSelect.dataset.userPicked) {
      importBrowserSelect.value = detected[0];
    }

    for (const p of ["douyin", "xiaohongshu", "youtube", "x", "tiktok"]) {
      const isSet = Boolean(data.configured_cookies?.[p]);
      const badge = document.getElementById(`badge_${p}`);
      const input = document.getElementById(`cookie_${p}`);
      const clearEl = document.querySelector(`[data-clear-cookie="${p}"]`);
      if (input) input.value = "";
      if (badge) {
        badge.textContent = isSet ? "已配置 ✓" : "未配置";
        badge.classList.toggle("set", isSet);
      }
      if (clearEl) clearEl.classList.toggle("hidden", !isSet);
    }
  }

  function showCookieImportNotice(msg, type = "info") {
    cookieImportNotice.textContent = msg;
    cookieImportNotice.className = `cookie-import-notice ${type}`;
  }

  async function importCookiesFromBrowser(platforms = null, triggerBtn = null) {
    const browser = importBrowserSelect.value || "chrome";
    const browserName = BROWSER_LABELS[browser] || browser;
    const allImportButtons = [importAllCookiesBtn, ...document.querySelectorAll("[data-import-cookie]")];
    const origText = triggerBtn ? triggerBtn.textContent : "";

    allImportButtons.forEach((b) => {
      b.disabled = true;
    });
    if (triggerBtn) triggerBtn.textContent = "读取中…";
    showCookieImportNotice(
      `正在从本机 ${browserName} 读取 Cookie…（首次读取如弹出 macOS 钥匙串授权框，请点击「允许」）`,
      "info"
    );

    try {
      const resp = await fetch("/api/settings/import-browser-cookies", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ browser, platforms }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(data.detail || `读取失败 (HTTP ${resp.status})`);
      }

      const imported = data.imported || {};
      const okParts = [];
      const missParts = [];
      for (const [plat, info] of Object.entries(imported)) {
        const label = COOKIE_PLATFORM_LABELS[plat] || plat;
        if (info.found) {
          pendingClearCookies.delete(plat);
          const statusTxt = info.logged_in_hint ? "已登录态" : "仅游客态";
          okParts.push(`${label} (${info.count}条·${statusTxt})`);
        } else {
          missParts.push(label);
        }
      }

      if (data.settings) {
        applySettingsToModal(data.settings);
      }

      if (okParts.length > 0 && missParts.length === 0) {
        const msg = `✓ 已从 ${browserName} 导入并保存：${okParts.join("、")}`;
        showCookieImportNotice(msg, "success");
        showToast("已一键导入本机浏览器 Cookie", "success");
      } else if (okParts.length > 0) {
        const msg = `✓ 已导入：${okParts.join("、")}；未在 ${browserName} 检测到：${missParts.join("、")}`;
        showCookieImportNotice(msg, "warning");
        showToast("已完成部分平台 Cookie 导入", "success");
      } else {
        const msg = `未在 ${browserName} 中找到 ${missParts.join("、")} 的有效 Cookie。若刚刚登录，请刷新该网站页面等待 3～5 秒后再点一次「一键获取」。`;
        showCookieImportNotice(msg, "warning");
        showToast("未检测到对应平台的浏览器 Cookie", "info");
      }
    } catch (err) {
      const msg = err?.message || "读取浏览器 Cookie 失败";
      showCookieImportNotice(msg, "error");
      showToast(msg, "error");
    } finally {
      allImportButtons.forEach((b) => {
        b.disabled = false;
      });
      if (triggerBtn) triggerBtn.textContent = origText;
    }
  }

  // Settings Modal
  async function openSettings() {
    pendingClearCookies.clear();
    cookieImportNotice.classList.add("hidden");
    settingsModal.classList.remove("hidden");
    document.body.style.overflow = "hidden";
    try {
      const resp = await fetch("/api/settings");
      const data = await resp.json();
      applySettingsToModal(data);
    } catch {
      showToast("无法加载当前设置", "error");
    }
  }

  function closeSettings() {
    settingsModal.classList.add("hidden");
    document.body.style.overflow = "";
  }

  async function saveSettings() {
    if (deployMode === "public") {
      const prefs = loadPublicPrefs();
      const nextCookies = { ...(prefs.cookies || {}) };
      for (const p of ["douyin", "xiaohongshu", "youtube", "x", "tiktok"]) {
        const input = document.getElementById(`cookie_${p}`);
        const val = input ? input.value.trim() : "";
        if (val) {
          nextCookies[p] = val;
        } else if (pendingClearCookies.has(p)) {
          delete nextCookies[p];
        }
      }
      const nextPrefs = {
        allow_third_party_apis: allowThirdPartyToggle.checked,
        cookies: nextCookies,
      };
      savePublicPrefs(nextPrefs);
      updatePrivacyModePill(nextPrefs.allow_third_party_apis);
      closeSettings();
      showToast(
        nextPrefs.allow_third_party_apis
          ? "已保存在您的浏览器本地（已开启第三方解析回退）"
          : "已保存在您的浏览器本地（纯本地直连模式）",
        "success"
      );
      return;
    }

    const cookies = {};
    for (const p of ["douyin", "xiaohongshu", "youtube", "x", "tiktok"]) {
      const input = document.getElementById(`cookie_${p}`);
      const val = input ? input.value.trim() : "";
      if (val) {
        cookies[p] = val;
      } else if (pendingClearCookies.has(p)) {
        cookies[p] = "";
      }
    }
    try {
      const resp = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          cookies,
          browser_cookies: browserCookiesSelect.value || null,
          allow_third_party_apis: allowThirdPartyToggle.checked,
        }),
      });
      if (!resp.ok) throw new Error("保存失败");
      const saved = await resp.json();
      updatePrivacyModePill(Boolean(saved.allow_third_party_apis));
      closeSettings();
      showToast(
        saved.allow_third_party_apis
          ? "设置已保存（已开启第三方解析回退）"
          : "设置已保存（纯本地模式）",
        "success"
      );
    } catch (err) {
      showToast(err.message || "设置保存失败", "error");
    }
  }

  // Event wiring
  urlInput.addEventListener("input", updatePlatformDetection);
  urlInput.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      runExtraction();
    }
  });

  extractBtn.addEventListener("click", runExtraction);

  cancelExtractBtn.addEventListener("click", () => {
    if (activeExtractController) {
      activeExtractController.abort();
      activeExtractController = null;
    }
  });

  pasteBtn.addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) {
        urlInput.value = text;
        updatePlatformDetection();
        urlInput.focus();
      } else {
        showToast("剪贴板为空", "info");
      }
    } catch {
      showToast("无法读取剪贴板，请直接使用 ⌘V / Ctrl+V 粘贴", "info");
      urlInput.focus();
    }
  });

  clearBtn.addEventListener("click", () => {
    urlInput.value = "";
    updatePlatformDetection();
    hideError();
    urlInput.focus();
  });

  themeToggleBtn.addEventListener("click", () => {
    const curr = document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(curr === "dark" ? "light" : "dark");
  });

  settingsBtn.addEventListener("click", openSettings);
  privacyModePill.addEventListener("click", openSettings);
  errorSettingsBtn.addEventListener("click", openSettings);
  settingsCloseBtn.addEventListener("click", closeSettings);
  settingsCancelBtn.addEventListener("click", closeSettings);
  settingsSaveBtn.addEventListener("click", saveSettings);
  settingsModal.querySelector(".modal-backdrop").addEventListener("click", closeSettings);

  importBrowserSelect.addEventListener("change", () => {
    importBrowserSelect.dataset.userPicked = "1";
  });

  importAllCookiesBtn.addEventListener("click", () => {
    importCookiesFromBrowser(null, importAllCookiesBtn);
  });

  document.querySelectorAll("[data-import-cookie]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const plat = btn.getAttribute("data-import-cookie");
      if (plat) {
        importCookiesFromBrowser([plat], btn);
      }
    });
  });

  document.querySelectorAll("[data-clear-cookie]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.getAttribute("data-clear-cookie");
      pendingClearCookies.add(p);
      const badge = document.getElementById(`badge_${p}`);
      if (badge) {
        badge.textContent = "待清除（点保存生效）";
        badge.classList.remove("set");
      }
      btn.classList.add("hidden");
    });
  });

  historyList.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-history-idx]");
    if (!btn) return;
    const idx = Number(btn.getAttribute("data-history-idx"));
    const item = loadHistory()[idx];
    if (!item) return;
    urlInput.value = item.url;
    updatePlatformDetection();
    runExtraction();
  });

  clearHistoryBtn.addEventListener("click", () => {
    localStorage.removeItem(HISTORY_KEY);
    renderHistory();
    showToast("已清空提取记录", "info");
  });

  // Lightbox events
  lightboxClose.addEventListener("click", closeLightbox);
  lightboxModal.querySelector(".lightbox-backdrop").addEventListener("click", closeLightbox);
  lightboxPrev.addEventListener("click", () => {
    lightboxIndex = (lightboxIndex - 1 + lightboxItems.length) % lightboxItems.length;
    renderLightbox();
  });
  lightboxNext.addEventListener("click", () => {
    lightboxIndex = (lightboxIndex + 1) % lightboxItems.length;
    renderLightbox();
  });
  document.addEventListener("keydown", (e) => {
    if (!lightboxModal.classList.contains("hidden")) {
      if (e.key === "Escape") closeLightbox();
      if (e.key === "ArrowLeft" && lightboxItems.length > 1) {
        lightboxIndex = (lightboxIndex - 1 + lightboxItems.length) % lightboxItems.length;
        renderLightbox();
      }
      if (e.key === "ArrowRight" && lightboxItems.length > 1) {
        lightboxIndex = (lightboxIndex + 1) % lightboxItems.length;
        renderLightbox();
      }
    } else if (!settingsModal.classList.contains("hidden") && e.key === "Escape") {
      closeSettings();
    }
  });

  // Init
  initTheme();
  updatePlatformDetection();
  renderHistory();
  loadHealth();
})();
