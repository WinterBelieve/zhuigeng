const EXTENSION_CONFIG = Object.freeze({
  backendHost: "127.0.0.1",
  // 後端埠號定案後只需要在這裡同步更新。
  backendPort: 8765,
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
// 連續查不到進度幾次才放棄；中間偶爾失敗會自動重試。
const MAX_POLL_FAILURES = 5;

const state = {
  style: "meme",
  sample: null,
  activeJob: null,
  busy: false,
  // "mock"：畫面是範例資料；"live"：畫面是後端回的資料。live 時不可以混進範例的影片和網址。
  mode: "mock",
  backendAvailable: false,
  announcement: null,
  // 這次讀的分頁 { id, windowId, url }（公告頁或 Outlook），給「跳回原文」用。
  sourceTab: null
};

const elements = {};

document.addEventListener("DOMContentLoaded", initialize);
document.addEventListener("click", handleSourceClick);

async function initialize() {
  elements.connectionStatus = document.querySelector("#connectionStatus");
  elements.connectionDot = document.querySelector("#connectionDot");
  elements.connectionText = document.querySelector("#connectionText");
  elements.statusMessage = document.querySelector("#statusMessage");
  elements.factsList = document.querySelector("#factsList");
  elements.videoSection = document.querySelector("#videoSection");
  elements.videoFrame = document.querySelector("#videoFrame");
  elements.reportLink = document.querySelector("#reportLink");
  elements.playLink = document.querySelector("#playLink");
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

  // 後端有開：依目前分頁顯示（長庚公告頁才顯示重點）；後端沒開：才用範例資料展示。
  if (await checkBackend()) {
    await refreshForActiveTab();
  } else {
    try {
      state.sample = await loadSampleProgress();
      renderProgress(state.sample);
    } catch (error) {
      renderError("範例資料讀取失敗", error);
    }
  }
  chrome.tabs.onActivated.addListener(() => refreshForActiveTab());
  chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
    if (tab.active && (info.status === "complete" || info.url)) refreshForActiveTab();
  });
}

const CGU_PAGE = /^https:\/\/www\.cgu\.edu\.tw\//i;
// 新版 Outlook 網頁版的網址是 outlook.cloud.microsoft
const OUTLOOK_PAGE = /^https:\/\/outlook\.(?:(?:office|office365|live)\.com|cloud\.microsoft)\//i;

// 到了長庚公告頁才顯示重點：問後端這則做過沒有，做過就直接顯示重點與影片。
async function refreshForActiveTab() {
  if (state.busy || !state.backendAvailable) return;
  let tab;
  try {
    [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  } catch (error) {
    return;
  }
  const url = tab?.url || "";
  if (CGU_PAGE.test(url)) {
    if (await showExistingJob(tab, url, "這則公告")) return;
    showPageHint("這則公告還沒做過，按「產生短影音」開始。");
  } else if (OUTLOOK_PAGE.test(url)) {
    // Outlook 信件：用和「產生短影音」同一套規則算出這封信的編號，做過就直接顯示重點與影片
    const outlookKey = await currentOutlookKey(tab);
    if (outlookKey && await showExistingJob(tab, outlookKey, "這封信")) return;
    showPageHint(outlookKey ? "這封信還沒做過，按「產生短影音」開始。" : "點開一封信後，按「產生短影音」。");
  } else {
    showPageHint("請打開長庚大學公告頁或 Outlook 信件。");
  }
}

// 問後端這則（公告網址或 outlook:<編號>）這個風格做過沒有；做過就畫出重點與影片，回傳 true。
async function showExistingJob(tab, lookupUrl, label) {
  try {
    const response = await fetchWithTimeout(
      `${getBackendBaseUrl()}/api/lookup?url=${encodeURIComponent(lookupUrl)}&style=${encodeURIComponent(state.style)}`, 3000);
    if (!response.ok) return false;
    const progress = await response.json();
    state.mode = "live";
    state.sourceTab = { id: tab.id, windowId: tab.windowId, url: tab.url };
    renderProgress(progress);
    if (progress.stage === "done") {
      elements.statusMessage.textContent = `${label}的${styleLabel(state.style)}已經做好，可以直接播放。`;
    }
    return true;
  } catch (error) {
    return false;  // 查不到就當作還沒做過
  }
}

// 目前 Outlook 分頁這封信的編號（outlook:<雜湊>）；網址沒帶信件編號時，讀主旨和寄件時間來算。
async function currentOutlookKey(tab) {
  let identity = outlookIdentity(tab.url, {});
  if (!identity) {
    try {
      const [injection] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: readOutlookMessage });
      const message = injection?.result;
      if (message && !message.error) identity = outlookIdentity(tab.url, message);
    } catch (error) {
      return "";
    }
  }
  return identity ? `outlook:${await hashText(identity)}` : "";
}

function showPageHint(message) {
  state.mode = "live";
  clearProgress();
  renderFacts([]);
  elements.videoSection.hidden = true;
  elements.videoFrame.replaceChildren();
  elements.statusMessage.textContent = message;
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
    state.mode = "mock";
    renderProgress(progress);
    elements.statusMessage.textContent = `目前為「${sampleStateLabel(stateName)}」展示狀態。`;
  } catch (error) {
    renderError("模擬資料讀取失敗", error);
  }
}

function selectStyle(style) {
  // 處理中不能換風格：進度是照送出時的風格查的。
  if (state.busy) return;
  state.style = style;
  document.querySelectorAll(".style-button").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.style === style));
  });
  const styleName = styleLabel(style);
  elements.statusMessage.textContent = state.mode === "mock"
    ? `目前選擇${styleName}，範例重點仍可先查看。`
    : `目前選擇${styleName}，按「產生短影音」就會用這個風格產生。`;
  refreshForActiveTab();  // 換風格時，這則公告這個風格如果做過就直接顯示
}

async function checkBackend({ showHint = true } = {}) {
  const backendUrl = getBackendBaseUrl();
  if (!backendUrl) {
    setBackendStatus(false, "展示模式");
    return false;
  }

  try {
    const response = await fetchWithTimeout(`${backendUrl}/api/health`, 1200);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    setBackendStatus(true, "後端已連線");
    if (showHint) {
      elements.statusMessage.textContent = "後端已連線，請開啟公告頁並按產生短影音。";
    }
    return true;
  } catch (error) {
    setBackendStatus(false, "後端未連線・Mock");
    return false;
  }
}

async function generateVideo() {
  setBusy(true);
  clearProgress();
  // 送出時就把風格記下來，之後查進度都用這個，不跟著畫面上的選項變。
  const style = state.style;
  try {
    await runGenerate(style);
  } finally {
    setBusy(false);
  }
}

async function runGenerate(style) {
  // 1. 讀公告頁。這一步失敗和後端無關，不改連線狀態。
  elements.statusMessage.textContent = "正在讀取目前公告頁…";
  let request;
  try {
    request = await collectCurrentRequest();
  } catch (error) {
    showFailure("讀不到目前的頁面", `${error.message}。請切到公告頁或點開 Outlook 信件，再按一次產生短影音。`);
    return;
  }
  state.announcement = request;
  announceCapture(request);

  // 2. 後端沒啟動時才跑範例流程，畫面標明是 Mock。
  if (!(await checkBackend({ showHint: false }))) {
    await runSampleDemo(request);
    return;
  }

  // 3. 送出請求。
  let job;
  try {
    const response = await fetchWithTimeout(`${getBackendBaseUrl()}/api/jobs`, 5000, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...request, style, force: false })
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    job = await response.json();
  } catch (error) {
    setBackendStatus(false, "後端沒有回應");
    showFailure("送出失敗", `後端沒有回應（${error.message}）。請確認主機上的後端已啟動，再按一次。`);
    return;
  }
  if (!job || !job.job_id) {
    showFailure("送出失敗", "後端沒有回傳 job_id。");
    return;
  }

  // 4. 查進度，到 done 或 error 才結束。
  state.mode = "live";
  state.activeJob = job.job_id;
  elements.statusMessage.textContent = `已送出公告（${styleLabel(style)}），等待處理結果…`;
  try {
    const progress = await pollJob(job.job_id, style);
    if (progress?.stage === "done") {
      elements.statusMessage.textContent = progress.video_url
        ? "影片已完成，按播放鍵觀看。"
        : "後端回報完成，但沒有影片網址。";
    } else if (progress?.stage === "error") {
      elements.statusMessage.textContent = "後端處理失敗，原因見下方。";
    }
  } catch (error) {
    showFailure("查不到進度", `${error.message}。請確認主機上的後端還在執行，再按一次。`);
  }
}

function showFailure(title, detail) {
  elements.statusMessage.textContent = title;
  renderProgressMessage("error", detail, true);
}

async function playSampleDemo(announcement) {
  const working = await loadSampleState("working");
  const title = announcement?.title ? `「${truncate(announcement.title, 36)}」` : "目前公告";
  elements.statusMessage.textContent = `已讀取${title}，後端未連線，先顯示 Mock 進度。`;
  renderProgress(working);
  await wait(550);

  const facts = await loadSampleState("facts");
  elements.statusMessage.textContent = "模擬找重點完成，截止日與資格已先顯示。";
  renderProgress(facts);
  await wait(650);

  const done = await loadSampleState("done");
  elements.statusMessage.textContent = "Mock 影片已完成，可以按影片控制列播放。";
  state.sample = done;
  renderProgress(done);
}

async function runSampleDemo(announcement) {
  state.mode = "mock";
  try {
    await playSampleDemo(announcement);
  } catch (error) {
    renderError("範例資料讀取失敗", error);
  }
}

async function loadSampleState(stateName) {
  const path = EXTENSION_CONFIG.sampleProgressUrls[stateName];
  const response = await fetch(chrome.runtime.getURL(path));
  if (!response.ok) throw new Error(`sample HTTP ${response.status}`);
  return response.json();
}

async function collectAnnouncement(tab) {
  const [result] = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: () => {
      // 長庚公告頁的本文在 #main_content，標題在 .title h2；附件網址是 /ServerFile/Get/<代碼>，網址裡沒有 .pdf。
      // 是不是 PDF 由 read 段照回應的檔案類型判斷，這裡只挑出看起來像附件的連結。
      const main = document.querySelector("#main_content") || document.querySelector("main") || document.body;
      const heading = document.querySelector("#main_content .title h2");
      const title = (heading?.innerText || document.title || "").trim();
      const seenUrls = new Set();
      const usedNames = new Map();
      const attachments = [];
      for (const link of main.querySelectorAll("a[href]")) {
        const text = (link.textContent || "").replace(/\s+/g, " ").trim();
        const looksLikeFile = /ServerFile\/Get\//i.test(link.href)
          || /\.pdf(?:$|[?#])/i.test(link.href) || /\.pdf\b/i.test(text);
        if (!looksLikeFile || seenUrls.has(link.href)) continue;
        if (new URL(link.href, location.href).origin !== location.origin) continue;
        seenUrls.add(link.href);
        let name = text.replace(/^PDF\s+/i, "").replace(/\s*\([\d.]+\s*[KMG]?B?\)\s*$/i, "") || link.href;
        const count = (usedNames.get(name) || 0) + 1;
        usedNames.set(name, count);
        if (count > 1) name = `${name} (${count})`;   // read 段遇到重名會整個失敗
        attachments.push({ name, url: link.href });
      }
      return { url: location.href, title, body_text: main.innerText || "", attachments };
    }
  });
  if (!result?.result) throw new Error("讀不到目前的公告頁");
  return result.result;
}

async function collectCurrentRequest() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || typeof tab.id !== "number") throw new Error("找不到目前分頁");

  // 記下這次讀的是哪個分頁，「跳回原文」切回這裡（公告頁和 Outlook 都一樣）。
  const sourceTab = { id: tab.id, windowId: tab.windowId, url: tab.url };
  const request = isOutlookUrl(tab.url) ? await collectOutlookRequest(tab) : await collectAnnouncement(tab);
  state.sourceTab = sourceTab;
  return request;
}

const OUTLOOK_HOSTS = ["outlook.office.com", "outlook.office365.com", "outlook.live.com", "outlook.cloud.microsoft"];

function isOutlookUrl(url) {
  if (!url) return false;
  try {
    return OUTLOOK_HOSTS.includes(new URL(url).hostname.toLowerCase());
  } catch (error) {
    return false;
  }
}

async function collectOutlookRequest(tab) {
  const [injection] = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: readOutlookMessage
  });

  // readOutlookMessage 不丟錯誤，而是回傳 { error }：注入函式裡丟出的錯誤不一定會原樣傳回面板。
  const message = injection?.result;
  if (!message) throw new Error("讀不到目前的 Outlook 頁面，請先點開一封信");
  if (message.error) throw new Error(message.error);

  const identity = outlookIdentity(tab.url, message);
  if (!identity) throw new Error("找不到目前 Outlook 信件的寄件日期");

  return {
    url: `outlook:${await hashText(identity)}`,
    // 信件內容原樣送出，不移除姓名、電話、信箱（要留著才知道找誰聯絡）。
    title: message.title,
    body_text: message.body_text,
    attachments: []
  };
}

// 同一封信要得到同一個編號（後端用 url 決定工作資料夾）。
// Outlook 網頁版點開信件時，網址會帶 /id/<信件編號>，優先用它；
// 沒有才用主旨加寄件時間（時間的寫法會隨語言和畫面不同，比較不穩）。
function outlookIdentity(tabUrl, message) {
  try {
    const match = /\/id\/([^/?#]+)/.exec(new URL(tabUrl).pathname);
    if (match) return `id:${decodeURIComponent(match[1])}`;
  } catch (error) {
    // 網址解析失敗時改用主旨和寄件時間。
  }
  if (!message.sent_date) return "";
  return `subject:${message.title}\n${message.sent_date}`;
}

// 這個函式會被放進 Outlook 頁面執行，只能用頁面裡有的東西，不能用面板的變數。
function readOutlookMessage() {
  const isVisible = (element) => {
    if (!element) return false;
    const style = window.getComputedStyle(element);
    return style.display !== "none" && style.visibility !== "hidden" && element.getClientRects().length > 0;
  };
  const textOf = (element) => element?.innerText?.trim().replace(/ /g, " ") || "";
  const firstVisible = (selectors) => selectors
    .flatMap((selector) => Array.from(document.querySelectorAll(selector)))
    .find(isVisible);

  const subjectElement = firstVisible([
    '[role="main"] h1',
    '[role="main"] h2',
    '[role="main"] [role="heading"]',
    '[aria-label^="Subject"]',
    '[aria-label^="主旨"]'
  ]);
  const bodyElement = firstVisible([
    '[role="main"] [role="document"]',
    '[role="main"] [contenteditable="true"]',
    '[role="main"] .x_elementToProof',
    '#ReadingPaneContainer [role="document"]',
    '#ReadingPaneContainer'
  ]);
  const dateElement = firstVisible([
    '[role="main"] time[datetime]',
    'time[datetime]',
    '[role="main"] [title*="202"]',
    '[role="main"] [aria-label*="202"]',
    '[role="main"] [aria-label*="Sent"]',
    '[role="main"] [aria-label*="寄件"]'
  ]);
  const title = textOf(subjectElement);
  const bodyText = textOf(bodyElement);
  const sentDate = dateElement?.getAttribute("datetime")
    || dateElement?.getAttribute("title")
    || dateElement?.getAttribute("aria-label")
    || textOf(dateElement);

  if (!title) return { error: "找不到目前 Outlook 信件的主旨，請先點開一封信" };
  if (!bodyText) return { error: "找不到目前 Outlook 信件的本文" };
  return { title, body_text: bodyText, sent_date: sentDate };
}

async function hashText(value) {
  const bytes = new TextEncoder().encode(value);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("").slice(0, 16);
}

// 「跳回原文」：重點在內文時，切回這次讀的分頁（公告頁或 Outlook）；分頁關掉了就開新分頁。
function handleSourceClick(event) {
  const link = event.target.closest?.(".source-link");
  if (!link || link.dataset.backToTab !== "true" || !state.sourceTab) return;

  event.preventDefault();
  const { id, windowId } = state.sourceTab;
  chrome.tabs.update(id, { active: true })
    .then(() => (typeof windowId === "number" ? chrome.windows.update(windowId, { focused: true }) : null))
    .catch(() => chrome.tabs.create({ url: link.href }));
}

// 用迴圈查進度：每一次都等上一次回來才查下一次，出錯會被呼叫的人接住。
// 回傳最後一次的進度（stage 是 done 或 error）。
async function pollJob(jobId, style) {
  const url = `${getBackendBaseUrl()}/api/jobs/${encodeURIComponent(jobId)}?style=${encodeURIComponent(style)}`;
  let failures = 0;
  while (state.activeJob === jobId) {
    try {
      const response = await fetchWithTimeout(url, 5000);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const progress = await response.json();
      failures = 0;
      if (state.activeJob !== jobId) return null;
      renderProgress(progress);
      if (progress.stage === "done" || progress.stage === "error") return progress;
    } catch (error) {
      failures += 1;
      if (failures >= MAX_POLL_FAILURES) {
        throw new Error(`連續 ${failures} 次查不到進度（${error.message}）`);
      }
      elements.statusMessage.textContent = `查進度失敗，重試中（${failures}/${MAX_POLL_FAILURES}）…`;
    }
    await wait(POLL_INTERVAL_MS);
  }
  return null;
}

function renderProgress(progress) {
  const facts = Array.isArray(progress.facts) ? progress.facts : [];
  renderFacts(facts);
  renderProgressMessage(progress.stage, progress.error || stageLabel(progress.stage), progress.stage === "error");

  // 只有範例模式可以退回測試影片；後端沒給 video_url 就不顯示影片。
  const videoUrl = progress.video_url
    || (state.mode === "mock" && progress.stage === "done" ? EXTENSION_CONFIG.sampleVideoUrl : "");
  if (videoUrl) {
    renderVideo(videoUrl);
  } else {
    elements.videoSection.hidden = true;
    elements.videoFrame.replaceChildren();
  }
  // 側邊面板裡的全螢幕不一定能用，另外給一個在新分頁播放的連結。
  renderPlayLink(videoUrl ? resolveVideoUrl(videoUrl) : "");
  // 核對結果頁只在後端真的有給 report_url 時顯示（範例模式沒有）。
  renderReportLink(state.mode === "live" ? progress.report_url : "");
}

function renderPlayLink(src) {
  elements.playLink.hidden = !src;
  if (src) {
    elements.playLink.href = src;
  } else {
    elements.playLink.removeAttribute("href");
  }
}

function renderReportLink(reportUrl) {
  const href = reportUrl ? resolveBackendFileUrl(reportUrl) : "";
  elements.reportLink.hidden = !href;
  if (href) {
    elements.reportLink.href = href;
  } else {
    elements.reportLink.removeAttribute("href");
  }
}

function resolveBackendFileUrl(path) {
  if (/^https?:\/\//i.test(path)) return path;
  const backendUrl = getBackendBaseUrl();
  return backendUrl ? `${backendUrl}/${path.replace(/^\/+/, "")}` : "";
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
    label.textContent = fact.label || factLabel(fact.type);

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

    // 重點沒帶出處網址時：範例模式用範例的公告網址，真實模式用剛剛讀到的公告頁網址。
    const fallbackUrl = state.mode === "mock" ? state.sample?.source_url : state.announcement?.url;
    let sourceUrl = fact.source_url || fallbackUrl;
    const page = Number(fact.page) || 0;
    // 重點在內文時（page 0）：真實模式切回這次讀的分頁。Outlook 信的網址是 outlook:<編號>，沒辦法直接開。
    const backToTab = page === 0 && state.mode === "live" && Boolean(state.sourceTab);
    if (backToTab && (!sourceUrl || sourceUrl.startsWith("outlook:"))) sourceUrl = state.sourceTab.url;
    if (sourceUrl && !sourceUrl.startsWith("outlook:")) {
      const link = document.createElement("a");
      link.className = "source-link";
      link.dataset.backToTab = String(backToTab);
      // 附件：網址加 #page=頁碼（AGENTS.md 第 8 節）。
      link.href = page > 0 && !/#page=\d+/.test(sourceUrl) ? `${sourceUrl.split("#")[0]}#page=${page}` : sourceUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = page > 0 ? `跳回原文（附件第 ${page} 頁）` : "跳回原文";
      meta.append(link);
    }

    card.append(label, text, meta);
    elements.factsList.append(card);
  });
}

function renderVideo(videoUrl) {
  const src = resolveVideoUrl(videoUrl);
  // 每次查進度都會呼叫這裡；同一支影片已經放上去就不要重建，避免播放中被打斷。
  const current = elements.videoFrame.querySelector("video");
  if (current && current.dataset.src === src && !elements.videoSection.hidden) return;

  elements.videoSection.hidden = false;
  elements.videoFrame.replaceChildren();
  const video = document.createElement("video");
  video.controls = true;
  video.preload = "metadata";
  video.src = src;
  video.dataset.src = src;
  video.setAttribute("aria-label", "追庚短影音預覽");
  video.addEventListener("loadedmetadata", () => {
    elements.statusMessage.textContent = "影片已載入，請按播放。";
  }, { once: true });
  video.addEventListener("canplay", () => {
    elements.videoSection.dataset.ready = "true";
  }, { once: true });
  video.addEventListener("error", () => {
    elements.videoSection.dataset.ready = "false";
    elements.statusMessage.textContent = "影片檔無法載入，請確認後端輸出的檔案網址。";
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

// 每次按下按鈕都清掉上一次的重點和影片，失敗時才不會留著舊的（或範例的）結果。
function clearProgress() {
  state.activeJob = null;
  renderFacts([]);
  elements.videoSection.hidden = true;
  elements.videoSection.dataset.ready = "false";
  elements.videoFrame.replaceChildren();
  renderPlayLink("");
  renderReportLink("");
  elements.progressCard.hidden = true;
}

function setBusy(isBusy) {
  state.busy = isBusy;
  elements.generateButton.disabled = isBusy;
  elements.generateButton.textContent = isBusy ? "處理中…" : "產生短影音";
  document.querySelectorAll(".style-button").forEach((button) => {
    button.disabled = isBusy;
  });
  elements.sampleState.disabled = isBusy;
}

function styleLabel(style) {
  return style === "meme" ? "迷因版" : "正經版";
}

function renderError(title, error) {
  elements.statusMessage.textContent = `${title}，${error.message}`;
  renderProgressMessage("error", "範例資料讀取失敗，請確認 extension/sample/ 內的範例檔案存在。", true);
}

function setBackendStatus(isAvailable, label) {
  state.backendAvailable = isAvailable;
  elements.connectionDot.classList.toggle("online", isAvailable);
  elements.connectionDot.classList.toggle("offline", !isAvailable);
  elements.connectionText.textContent = label;
  elements.connectionStatus?.setAttribute("aria-label", label);
}

function announceCapture(request) {
  const title = request.title ? `「${truncate(request.title, 36)}」` : "未命名公告";
  const attachmentCount = Array.isArray(request.attachments) ? request.attachments.length : 0;
  elements.statusMessage.textContent = `已讀取公告${title}，找到 ${attachmentCount} 個附件。`;
}

function truncate(value, maxLength) {
  if (value.length <= maxLength) return value;
  return `${value.slice(0, maxLength - 1)}…`;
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
  const source = fact.source || "內文";
  if (Number(fact.page) > 0) return `出處：附件「${source}」第 ${fact.page} 頁`;
  return "出處：內文";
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
