const EXTENSION_CONFIG = Object.freeze({
  backendHost: "127.0.0.1",
  backendPort: null,
  sampleProgressUrls: Object.freeze({
    initial: "sample/progress-initial.json",
    working: "sample/progress-working.json",
    facts: "sample/progress-facts.json",
    done: "sample/progress-done.json",
    error: "sample/progress-error.json"
  }),
  sampleVideoUrl: "sample/test-video.mp4"
});
const POLL_INTERVAL_MS = 1500;

const state = {
  style: "meme",
  sample: null,
  activeJob: null,
  pollTimer: null
};

const elements = {};

document.addEventListener("DOMContentLoaded", initialize);

async function initialize() {
  elements.connectionDot = document.querySelector("#connectionDot");
  elements.connectionText = document.querySelector("#connectionText");
  elements.statusMessage = document.querySelector("#statusMessage");
  elements.factsList = document.querySelector("#factsList");
  elements.videoSection = document.querySelector("#videoSection");
  elements.videoFrame = document.querySelector("#videoFrame");
  elements.progressCard = document.querySelector("#progressCard");
  elements.progressTitle = document.querySelector("#progressTitle");
  elements.progressDetail = document.querySelector("#progressDetail");
  elements.generateButton = document.querySelector("#generateButton");
  elements.sampleState = document.querySelector("#sampleState");

  document.querySelectorAll(".style-button").forEach((button) => {
    button.addEventListener("click", () => selectStyle(button.dataset.style));
  });
  elements.generateButton.addEventListener("click", generateVideo);
  elements.sampleState.addEventListener("change", () => showSampleState(elements.sampleState.value));

  try {
    state.sample = await loadSampleProgress();
    renderProgress(state.sample);
  } catch (error) {
    renderError("範例資料讀取失敗", error);
  }

  await checkBackend();
}

async function loadSampleProgress() {
  const response = await fetch(chrome.runtime.getURL(EXTENSION_CONFIG.sampleProgressUrls.done));
  if (!response.ok) {
    throw new Error(`sample HTTP ${response.status}`);
  }
  return response.json();
}

async function showSampleState(stateName) {
  try {
    const progress = await loadSampleState(stateName);
    state.sample = progress;
    renderProgress(progress);
    elements.statusMessage.textContent = `目前為「${sampleStateLabel(stateName)}」展示狀態。`;
  } catch (error) {
    renderError("模擬資料讀取失敗", error);
  }
}

function selectStyle(style) {
  state.style = style;
  document.querySelectorAll(".style-button").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.style === style));
  });
  if (state.sample) {
    elements.statusMessage.textContent = `目前選擇${style === "meme" ? "迷因版" : "正經版"}，範例重點仍可先查看。`;
  }
}

async function checkBackend() {
  const backendUrl = getBackendBaseUrl();
  if (!backendUrl) {
    elements.connectionText.textContent = "展示模式";
    return;
  }

  try {
    const response = await fetchWithTimeout(`${backendUrl}/api/health`, 1200);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    elements.connectionDot.classList.add("online");
    elements.connectionText.textContent = "後端已連線";
  } catch (error) {
    elements.connectionText.textContent = "展示模式";
  }
}

async function generateVideo() {
  setBusy(true);
  clearProgress();
  elements.statusMessage.textContent = "正在讀取目前公告頁…";

  try {
    if (!getBackendBaseUrl()) {
      await runSampleDemo();
      return;
    }

    const request = await collectAnnouncement();
    const backendUrl = getBackendBaseUrl();
    const response = await fetchWithTimeout(`${backendUrl}/api/jobs`, 5000, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...request, style: state.style, force: false })
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const job = await response.json();
    if (!job.job_id) throw new Error("後端沒有回傳 job_id");
    state.activeJob = job.job_id;
    elements.statusMessage.textContent = "已送出公告，等待處理結果…";
    await pollJob(job.job_id);
  } catch (error) {
    elements.statusMessage.textContent = "本機後端尚未啟動，先保留範例結果供展示。";
    if (state.sample) renderProgress(state.sample);
    renderProgressMessage("展示模式", "可以先查看截止日、資格與出處。啟動後端後再按一次產生短影音。", false);
  } finally {
    setBusy(false);
  }
}

async function runSampleDemo() {
  const working = await loadSampleState("working");
  elements.statusMessage.textContent = "模擬處理中，先顯示工作進度。";
  renderProgress(working);
  await wait(550);

  const facts = await loadSampleState("facts");
  elements.statusMessage.textContent = "模擬找重點完成，截止日與資格已先顯示。";
  renderProgress(facts);
  await wait(650);

  const done = await loadSampleState("done");
  elements.statusMessage.textContent = "模擬影片已完成，可以按影片控制列播放。";
  state.sample = done;
  renderProgress(done);
}

async function loadSampleState(stateName) {
  const path = EXTENSION_CONFIG.sampleProgressUrls[stateName];
  const response = await fetch(chrome.runtime.getURL(path));
  if (!response.ok) throw new Error(`sample HTTP ${response.status}`);
  return response.json();
}

async function collectAnnouncement() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || typeof tab.id !== "number") throw new Error("找不到目前分頁");

  const [result] = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: () => ({
      url: location.href,
      title: document.title,
      body_text: document.body?.innerText || "",
      attachments: Array.from(document.querySelectorAll("a[href]"))
        .map((link) => ({ name: (link.textContent || link.href).trim(), url: link.href }))
        .filter((link) => /\.pdf(?:$|[?#])/i.test(link.url))
    })
  });
  return result.result;
}

async function pollJob(jobId) {
  const poll = async () => {
    const response = await fetchWithTimeout(
      `${getBackendBaseUrl()}/api/jobs/${encodeURIComponent(jobId)}?style=${encodeURIComponent(state.style)}`,
      5000
    );
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const progress = await response.json();
    renderProgress(progress);
    if (progress.stage === "done" || progress.stage === "error") return;
    state.pollTimer = window.setTimeout(poll, POLL_INTERVAL_MS);
  };
  await poll();
}

function renderProgress(progress) {
  const facts = Array.isArray(progress.facts) ? progress.facts : [];
  renderFacts(facts);
  renderProgressMessage(progress.stage, progress.error || stageLabel(progress.stage), progress.stage === "error");

  if (progress.video_url || progress.stage === "done") {
    renderVideo(progress.video_url || EXTENSION_CONFIG.sampleVideoUrl);
  } else {
    elements.videoSection.hidden = true;
    elements.videoFrame.replaceChildren();
  }
}

function renderFacts(facts) {
  elements.factsList.replaceChildren();
  if (!facts.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "目前沒有可顯示的重點。";
    elements.factsList.append(empty);
    return;
  }

  facts.forEach((fact) => {
    const card = document.createElement("article");
    card.className = "fact-card";

    const label = document.createElement("p");
    label.className = "fact-label";
    label.textContent = factLabel(fact.type);

    const text = document.createElement("p");
    text.className = "fact-text";
    text.textContent = fact.text || "（沒有文字）";

    const meta = document.createElement("div");
    meta.className = "fact-meta";
    const source = document.createElement("span");
    source.textContent = formatSource(fact);
    meta.append(source);

    const verification = document.createElement("span");
    verification.textContent = verificationLabel(fact.verified);
    verification.className = fact.verified === true ? "fact-verified" : "fact-warning";
    meta.append(verification);

    const originLabel = factOriginLabel(fact.origin);
    if (originLabel) {
      const origin = document.createElement("span");
      origin.textContent = originLabel;
      origin.className = "fact-origin";
      meta.append(origin);
    }

    const sourceUrl = fact.source_url || state.sample?.source_url;
    if (sourceUrl) {
      const link = document.createElement("a");
      link.className = "source-link";
      link.href = sourceUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "跳回原文";
      meta.append(link);
    }

    card.append(label, text, meta);
    elements.factsList.append(card);
  });
}

function renderVideo(videoUrl) {
  elements.videoSection.hidden = false;
  elements.videoFrame.replaceChildren();
  const video = document.createElement("video");
  video.controls = true;
  video.preload = "metadata";
  video.src = resolveVideoUrl(videoUrl);
  video.setAttribute("aria-label", "追庚短影音預覽");
  video.addEventListener("error", () => {
    elements.videoFrame.replaceChildren(createVideoPlaceholder("影片檔尚未就緒", "完成後會在這裡播放。"));
  }, { once: true });
  elements.videoFrame.append(video);
}

function createVideoPlaceholder(title, detail) {
  const placeholder = document.createElement("div");
  placeholder.className = "video-placeholder";
  const content = document.createElement("div");
  const heading = document.createElement("strong");
  heading.textContent = title;
  const message = document.createElement("span");
  message.textContent = detail;
  content.append(heading, message);
  placeholder.append(content);
  return placeholder;
}

function resolveVideoUrl(videoUrl) {
  if (!videoUrl || videoUrl === EXTENSION_CONFIG.sampleVideoUrl) {
    return chrome.runtime.getURL(EXTENSION_CONFIG.sampleVideoUrl);
  }
  if (/^https?:\/\//i.test(videoUrl)) return videoUrl;
  const backendUrl = getBackendBaseUrl();
  return backendUrl ? `${backendUrl}/${videoUrl.replace(/^\/+/, "")}` : "";
}

function renderProgressMessage(stage, detail, isError) {
  elements.progressCard.hidden = false;
  const title = stage === "展示模式" ? "展示模式" : stageLabel(stage);
  elements.progressTitle.textContent = isError ? "處理遇到問題" : title;
  elements.progressDetail.textContent = detail;
}

function clearProgress() {
  if (state.pollTimer) window.clearTimeout(state.pollTimer);
  state.pollTimer = null;
  elements.progressCard.hidden = true;
}

function setBusy(isBusy) {
  elements.generateButton.disabled = isBusy;
  elements.generateButton.textContent = isBusy ? "處理中…" : "產生短影音";
}

function renderError(title, error) {
  elements.statusMessage.textContent = `${title}，${error.message}`;
  renderProgressMessage("error", "請確認 extension/sample/ 內的範例檔案存在。", true);
}

function stageLabel(stage) {
  const labels = {
    queued: "等待處理",
    read: "讀取公告與附件",
    facts: "找重點",
    script: "寫台詞",
    voice: "產生語音",
    cards: "製作字卡",
    render: "輸出影片",
    verify: "核對結果",
    done: "影片已完成",
    error: "處理失敗"
  };
  return labels[stage] || "處理中";
}

function sampleStateLabel(stateName) {
  const labels = {
    initial: "初始",
    working: "處理中",
    facts: "重點先出來",
    done: "影片完成",
    error: "錯誤"
  };
  return labels[stateName] || "範例";
}

function factLabel(type) {
  const labels = { deadline: "截止日", eligibility: "資格", amount: "金額", documents: "應備文件", other: "其他" };
  return labels[type] || "重點";
}

function verificationLabel(verified) {
  if (verified === true) return "已核對出處";
  if (verified === false) return "找不到出處";
  return "未驗證";
}

function factOriginLabel(origin) {
  if (origin === "answer_table") return "人工整理";
  if (origin === "ai") return "AI 找重點";
  return "";
}

function formatSource(fact) {
  const source = fact.source || "公告內文";
  if (Number(fact.page) > 0) return `出處：${source}第 ${fact.page} 頁`;
  return `出處：${source}`;
}

function getBackendBaseUrl() {
  if (!EXTENSION_CONFIG.backendPort) return null;
  return `http://${EXTENSION_CONFIG.backendHost}:${EXTENSION_CONFIG.backendPort}`;
}

function wait(durationMs) {
  return new Promise((resolve) => window.setTimeout(resolve, durationMs));
}

async function fetchWithTimeout(url, timeoutMs, options) {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: controller.signal });
  } finally {
    window.clearTimeout(timeout);
  }
}
