/**
 * Laplace — Chat App Logic v3
 *
 * 对话式交互：发送消息 → SSE 流式接收 → 分阶段渲染 Thinking Steps + 卡片 + 文字
 * 向后兼容：保留旧 JSON 端点常量供调试使用
 */

const API_URL = "/api/chat";
const STREAM_API_URL = "/api/chat/stream";
const SSE_READ_TIMEOUT_MS = 60000; // SSE 单次 read 超时：60 秒无数据则判定连接异常

/**
 * 带超时保护的 ReadableStreamReader.read()。
 * 如果 timeoutMs 内没有收到任何数据，抛出超时错误。
 */
function readWithTimeout(reader, timeoutMs = SSE_READ_TIMEOUT_MS) {
  return Promise.race([
    reader.read(),
    new Promise((_, reject) =>
      setTimeout(() => reject(new Error("服务响应超时，请检查网络连接后重试")), timeoutMs)
    ),
  ]);
}

// === Class Display Names ===
const CLASS_NAMES = {
  saber: "Saber", archer: "Archer", lancer: "Lancer",
  rider: "Rider", caster: "Caster", assassin: "Assassin",
  berserker: "Berserker", ruler: "Ruler", avenger: "Avenger",
  moonCancer: "Moon Cancer", alterEgo: "Alter Ego",
  foreigner: "Foreigner", pretender: "Pretender",
  shielder: "Shielder", beast: "Beast",
};

// === DOM ===
const chatMessages = document.getElementById("chat-messages");
const chatInput = document.getElementById("chat-input");
const sendBtn = document.getElementById("send-btn");
const modelName = document.getElementById("model-name");
const chatContainer = document.getElementById("chat-container");

// === State ===
let isProcessing = false;
let lastTraceId = null;
let debugVisible = false;
let currentAbortController = null;

// === Chat History (localStorage) ===
const STORAGE_KEY = "laplace_chat_history";
let currentSessionId = Date.now().toString(36);
let chatHistory = []; // 当前会话的消息数组

// === Dialogue Sharing ===
const shareElement = id => document.getElementById(`share-${id}`);
const shareDialog = shareElement("dialog");
const shareButton = shareElement("btn");
const shareSnapshots = new WeakMap();
const shareKeyPrefix = "laplace_share:";
const shareRecords = new Map();
let shareMode = "";
let shareChoices = [];
let sharePreview = [];
let shareScrollTop = 0;
let shareBusy = false;

// Project only fields used in the public cards. Never copy an SSE payload or HTML snapshot wholesale.
const publicList = fields => value => Array.isArray(value)
  ? value.map(item => projectPublicFields(item, fields)).filter(item => item !== undefined)
  : undefined;
const publicStrings = publicList();
const publicEffects = publicList(["效果", "数值", "对象", "条件", "成长", "持续", "次数", "限定", "触发"]);
const publicSkills = publicList(["名称", "槽位", "卡色", "范围", "冷却", ["效果", publicEffects]]);
const publicAtlasFace = value => typeof value === "string" && /^https:\/\/static\.atlasacademy\.io\/(CN|JP)\/Faces\/f_[0-9]{1,20}\.png$/.test(value) ? value : undefined;
const publicServants = publicList([["头像", publicAtlasFace], "名称", "职阶", "稀有度", "数值", "数据说明", ["基础", ["职阶", "稀有度"]],
  ["依据", publicStrings], ["命中的宝具", publicStrings], ["技能", publicSkills],
  ["宝具", value => typeof value === "string" ? value : publicSkills(value)],
  ["职阶技能", publicSkills], ["附加技能", publicSkills]]);
const publicTeams = publicList(["来源", "队伍来源区服", "魔术礼装", ["匹配依据", publicStrings],
  ["国服尚未实装", publicStrings], ["说明", publicStrings],
  ["编队", publicList(["位置", "从者", "来源", "练度", "礼装", "附加技能", ["冠位礼装", publicStrings]])],
  ["回合", publicList(["回合", ["操作", publicStrings]])],
  ["首回合出卡前NP", publicList(["从者", "NP", "本回合宝具"])],
  ["单场羁绊", ["合计", "说明", ["成员", publicList(["从者", "单场羁绊"])]]]]);

function projectPublicFields(value, fields) {
  if (!fields) return typeof value === "string" || Number.isFinite(value) ? value : undefined;
  if (typeof fields === "function") return fields(value);
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const result = {};
  for (const field of fields) {
    const [key, shape] = typeof field === "string" ? [field, undefined] : field;
    const entry = projectPublicFields(value[key], shape);
    if (entry !== undefined) result[key] = entry;
  }
  return result;
}

const publicCraftEssences = publicList([["头像", publicAtlasFace], "名称", "稀有度", "数值", ["基础", ["稀有度", "满级ATK", "满级HP"]],
  ["依据", publicStrings], ["礼装效果", publicList(["名称", "版本", ["效果", publicEffects]])]]);

function publicShareDisplay(data) {
  const type = data?.["类型"];
  const isCe = ["礼装", "礼装列表", "礼装对比"].includes(type);
  const fields = type === "共享队伍"
    ? ["类型", "数据说明", "结论", ["关卡", ["名称", "敌人数据"]], ["推荐编队", publicTeams], ["说明", publicStrings]]
    : ["类型", "条件", "总数", ["项目", isCe ? publicCraftEssences : publicServants]];
  if (!isCe && !["共享队伍", "从者", "从者列表", "从者对比"].includes(type)) return undefined;
  return projectPublicFields(data, fields);
}

function bindShareMessage(row, { role, text, display }) {
  if (typeof text !== "string") return;
  const snapshot = { role, text };
  const cards = role === "assistant" && publicShareDisplay(display);
  if (cards) snapshot.display = cards;
  if (!text.trim() && !snapshot.display) return;
  shareSnapshots.set(row, snapshot);
  updateShareEntry();
}

function shareableRows() {
  return [...chatMessages.children].filter(row => shareSnapshots.has(row));
}

function updateShareEntry() {
  const hasCompletedAnswer = shareableRows().some(row => shareSnapshots.get(row).role === "assistant");
  shareElement("tail").hidden = Boolean(shareMode) || isProcessing || !hasCompletedAnswer;
  const manageButton = shareElement("history-manage");
  if (manageButton) manageButton.hidden = !shareRecords.size;
  shareElement("new").disabled = shareBusy || isProcessing || !shareableRows().length;
}

function setShareMode(mode) {
  shareMode = mode;
  chatMessages.hidden = mode === "preview";
  shareElement("preview").hidden = mode !== "preview";
  shareElement("select-bar").hidden = mode !== "select";
  shareElement("preview-bar").hidden = mode !== "preview";
  document.getElementById("chat-input-area").hidden = Boolean(mode);
  document.querySelector("#app-header .header-actions").inert = Boolean(mode);
  chatMessages.classList.toggle("share-selecting", mode === "select");
  for (const { picker } of shareChoices) picker.hidden = mode !== "select";
  updateShareEntry();
}

function updateShareSelection() {
  const count = shareChoices.filter(({ input }) => input.checked).length;
  shareElement("selection-count").textContent = `已选 ${count} 条`;
  shareElement("next").disabled = count === 0;
  shareElement("select-all").textContent = count === shareChoices.length ? "清空" : "全选";
}

function startShareSelection() {
  if (isProcessing || shareMode) return;
  const rows = shareableRows();
  if (!rows.length) return;
  shareChoices = rows.map((row, index) => {
    const message = shareSnapshots.get(row);
    const picker = document.createElement("label");
    picker.className = "share-picker";
    picker.hidden = true;
    const input = document.createElement("input");
    input.type = "checkbox";
    input.setAttribute("aria-label", `选择第 ${index + 1} 条${message.role === "user" ? "提问" : "回答"}`);
    input.addEventListener("change", updateShareSelection);
    picker.append(input);
    row.append(picker);
    return { message, picker, input };
  });
  shareElement("legacy-note").hidden = !chatMessages.querySelector(".share-legacy-answer");
  setShareMode("select");
  updateShareSelection();
  shareElement("cancel").focus({ preventScroll: true });
}

function endShareSelection() {
  const wasPreview = shareMode === "preview";
  for (const { picker } of shareChoices) picker.remove();
  shareChoices = [];
  sharePreview = [];
  shareElement("preview-messages").replaceChildren();
  setShareMode("");
  if (wasPreview) chatContainer.scrollTo({ top: shareScrollTop, behavior: "instant" });
  shareButton.focus({ preventScroll: true });
}

function previewShareSelection() {
  if (shareMode !== "select") return;
  sharePreview = shareChoices.filter(({ input }) => input.checked).map(({ message }) => message);
  if (!sharePreview.length) return;
  let questionSelected = false;
  const missingQuestion = shareChoices.some(({ input, message }) => {
    if (message.role === "user") questionSelected = input.checked;
    return message.role === "assistant" && input.checked && !questionSelected;
  });
  shareElement("preview-hint").textContent = missingQuestion
    ? "有回答未选对应提问，不会自动补入。" : "仅包含已选消息及它们的卡片，按原顺序展示。";
  shareElement("preview-count").textContent = `${sharePreview.length} 条消息`;
  shareElement("preview-messages").replaceChildren(ShareRender.renderMessages(sharePreview));
  shareScrollTop = chatContainer.scrollTop;
  setShareMode("preview");
  chatContainer.scrollTo({ top: 0, behavior: "instant" });
  shareElement("preview-title").focus({ preventScroll: true });
}

function loadShareRecords() {
  try {
    for (const key of Object.keys(localStorage)) {
      if (!key.startsWith(shareKeyPrefix)) continue;
      const record = JSON.parse(localStorage.getItem(key));
      const id = key.slice(shareKeyPrefix.length);
      if (typeof record?.key === "string" && Number.isFinite(record.created)) shareRecords.set(id, record);
    }
  } catch { /* Sharing still works while this page is open. */ }
}

function showShareNotice(message = "") {
  const notice = shareElement("notice");
  notice.textContent = message;
  notice.hidden = !message;
}

function showSharePanel(name) {
  for (const panel of ["create", "manage", "revoke"]) shareElement(`${panel}-panel`).hidden = panel !== name;
  showShareNotice();
  if (!shareDialog.open) shareDialog.showModal();
  shareElement(`${name}-panel`).querySelector("button:not(:disabled), select")?.focus();
}

function updateShareLink() {
  const id = shareElement("manage-list").value;
  const url = new URL(`/share/${encodeURIComponent(id)}`, location.origin).href;
  shareElement("link").value = url;
  shareElement("open").href = url;
}

function manageShares(id) {
  const list = shareElement("manage-list");
  const records = [...shareRecords].sort((a, b) => b[1].created - a[1].created);
  list.replaceChildren(...records.map(([publicId, record]) =>
    new Option(`${new Date(record.created).toLocaleString("zh-CN")} · ${publicId.slice(-6)}`, publicId)));
  if (shareRecords.has(id)) list.value = id;
  updateShareLink();
  showSharePanel("manage");
}

function setShareBusy(busy) {
  shareBusy = busy;
  for (const button of shareDialog.querySelectorAll("button")) button.disabled = busy;
  if (!busy) updateShareEntry();
}

async function createShare() {
  if (shareBusy || shareMode !== "preview" || !sharePreview.length) return;
  setShareBusy(true);
  showShareNotice("正在创建链接…");
  let createdId;
  let persisted = false;
  try {
    const response = await fetch("/api/shares", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ messages: sharePreview }),
    });
    if (!response.ok) {
      showShareNotice(response.status === 413 || response.status === 422
        ? "所选内容无法分享，请返回预览并减少消息后重试。" : "未能创建链接，请稍后重试。");
      return;
    }
    const { id, revoke_key: key } = await response.json();
    if (typeof id !== "string" || !id || typeof key !== "string" || !key) throw new Error();
    const record = { key, created: Date.now() };
    shareRecords.set(id, record);
    try {
      localStorage.setItem(shareKeyPrefix + id, JSON.stringify(record));
      persisted = true;
    } catch { /* Tell the sender before leaving the page. */ }
    createdId = id;
  } catch {
    showShareNotice("未能创建链接，请稍后重试。");
  } finally {
    setShareBusy(false);
  }
  if (createdId) {
    endShareSelection();
    manageShares(createdId);
    if (!persisted) showShareNotice("此浏览器未能保存管理凭据，关闭或刷新页面后可能无法撤销。请在离开前处理这条链接。");
  }
}

async function revokeShare() {
  if (shareBusy) return;
  const id = shareElement("manage-list").value;
  const record = shareRecords.get(id);
  if (!record) return;
  setShareBusy(true);
  showShareNotice("正在取消分享…");
  try {
    const response = await fetch(`/api/shares/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: { Authorization: `Bearer ${record.key}` },
    });
    if (!response.ok && response.status !== 404 && response.status !== 410) throw new Error();
    shareRecords.delete(id);
    try { localStorage.removeItem(shareKeyPrefix + id); } catch { /* Already revoked on the server. */ }
    updateShareEntry();
    if (shareRecords.size) {
      manageShares();
      showShareNotice("该链接已失效。");
    } else {
      shareDialog.close();
      showToast("该链接已失效。", "success");
    }
  } catch {
    showShareNotice("未能取消分享，请稍后重试。");
  } finally {
    setShareBusy(false);
  }
}

function initSharing() {
  loadShareRecords();
  updateShareEntry();
  shareButton.onclick = startShareSelection;
  shareElement("cancel").onclick = endShareSelection;
  shareElement("select-all").onclick = () => {
    const all = shareChoices.every(({ input }) => input.checked);
    for (const { input } of shareChoices) input.checked = !all;
    updateShareSelection();
  };
  shareElement("next").onclick = previewShareSelection;
  shareElement("back").onclick = () => {
    setShareMode("select");
    chatContainer.scrollTo({ top: shareScrollTop, behavior: "instant" });
    shareElement("next").focus({ preventScroll: true });
  };
  shareElement("confirm").onclick = () => showSharePanel("create");
  shareElement("create").onclick = createShare;
  shareElement("edit").onclick = shareElement("close").onclick = () => shareDialog.close();
  shareDialog.addEventListener("cancel", event => { if (shareBusy) event.preventDefault(); });
  shareElement("manage-list").onchange = () => { updateShareLink(); showShareNotice(); };
  shareElement("copy").onclick = async () => {
    const link = shareElement("link");
    try {
      await navigator.clipboard.writeText(link.value);
      showShareNotice("已复制链接。");
    } catch {
      link.focus();
      link.select();
      showShareNotice("请手动复制选中的链接。");
    }
  };
  shareElement("new").onclick = () => { shareDialog.close(); startShareSelection(); };
  shareElement("revoke").onclick = () => showSharePanel("revoke");
  shareElement("keep").onclick = () => showSharePanel("manage");
  shareElement("confirm-revoke").onclick = revokeShare;
}

// === Thinking Step Labels ===
const THINKING_LABELS = {
  // Skill 路由阶段（新）
  routing: "正在理解你的问题...",
  routed: "意图识别完成",
  executing: "正在检索从者数据...",
  generating: "正在生成分析...",
  // 链路 B：Atlas 知识问答
  atlas_search: "正在检索活动/卡池数据...",
  fact_verify: "正在校验事实准确性...",
  atlas_pipeline: "Atlas 知识问答",
  // 链路 C：攻略知识问答
  guide_search: "正在检索攻略文档...",
  guide_pipeline: "攻略知识问答",
  // 旧阶段名兼容映射
  parsing: "正在理解你的问题...",
  parsed: "意图识别完成",
  querying: "正在检索从者数据...",
};

// === Skill Display Names (internal name → user-friendly Chinese) ===
const SKILL_DISPLAY_NAMES = {
  search_by_effect: "效果筛选",
  search_by_np_charge: "宝具充能筛选",
  search_by_class: "职阶筛选",
  search_by_rarity: "稀有度筛选",
  search_by_attribute: "属性筛选",
  search_by_skill_effect: "技能效果筛选",
  search_by_np_effect: "宝具效果筛选",
  search_by_traits: "特性筛选",
  search_by_cards: "配卡筛选",
  search_by_class_advantage: "职阶克制筛选",
  lookup_servant: "从者查询",
  compare_servants: "从者对比",
  resolve_nickname: "昵称识别",
  coronation_knowledge: "戴冠战攻略",
  coronation_team: "戴冠战配队",
  ce_lookup: "礼装查询",
  ce_search_by_effect: "礼装效果筛选",
  ce_search_by_rarity: "礼装稀有度筛选",
  ce_search_by_atk_type: "礼装类型筛选",
  ce_search_by_obtain: "礼装获取方式筛选",
};

function getSkillDisplayName(skillName) {
  return SKILL_DISPLAY_NAMES[skillName] || skillName;
}

// === Send Preset Query (via SSE /api/chat/stream with preset_name) ===
// Tag Pill mode: userText is the natural language supplement typed after the pill.
// If empty, uses preset defaults only. Backend handles B1 supplement parsing.
// Uses the same SSE streaming pipeline as manual input for consistent thinking steps UX.
// === Frontend Tracking ===
function trackEvent(eventName, properties = {}) {
  try {
    const payload = {
      event: eventName,
      properties,
      timestamp: new Date().toISOString(),
      session_id: currentSessionId,
    };
    navigator.sendBeacon("/api/track", JSON.stringify(payload));
  } catch (err) {
    // 埋点不应影响正常功能
  }
}

// === Send Button State Helpers ===
const SEND_ICON_SVG = `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
  <line x1="22" y1="2" x2="11" y2="13"></line>
  <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
</svg>`;
const STOP_ICON_SVG = `<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
  <rect x="4" y="4" width="16" height="16" rx="2"></rect>
</svg>`;

function setSendButtonToStop() {
  sendBtn.innerHTML = STOP_ICON_SVG;
  sendBtn.classList.add("stop-mode");
  sendBtn.disabled = false;
  sendBtn.title = "停止生成";
}

function setSendButtonToSend() {
  sendBtn.innerHTML = SEND_ICON_SVG;
  sendBtn.classList.remove("stop-mode");
  sendBtn.disabled = false;
  sendBtn.title = "发送";
}

function stopGeneration() {
  if (currentAbortController) {
    currentAbortController.abort();
    currentAbortController = null;
  }
}

function finalizeStreamingContainer(els) {
  // Remove stream cursor (blinking caret)
  const cursor = els.replyBody.querySelector(".stream-cursor");
  if (cursor) cursor.remove();

  // Complete all active thinking steps (stop their animations)
  els.thinkingSteps.querySelectorAll(".thinking-step.active").forEach(step => {
    completeThinkingStep(step);
  });

  // Remove skeleton placeholder if still present
  const skeleton = els.container.querySelector(".skeleton-placeholder");
  if (skeleton) skeleton.remove();
}

// === Send Message (SSE Stream) ===
async function sendMessage() {
  const text = chatInput.value.trim();
  if (isProcessing || shareMode || !text) return;

  document.getElementById('supply-banner')?.remove();
  isProcessing = true;
  setSendButtonToStop();
  chatInput.value = "";

  appendMessage("user", text);
  chatHistory.push({ role: "user", text });
  saveSession();

  // Earlier cards cannot act on a newer conversation result.
  disableResultActions();
  const els = createStreamingContainer();

  currentAbortController = new AbortController();
  try {
    const url = `${STREAM_API_URL}?message=${encodeURIComponent(text)}&session_id=${encodeURIComponent(currentSessionId)}`;
    const resp = await fetch(url, { signal: currentAbortController.signal });
    if (!resp.ok) throw new Error(`服务器错误 (${resp.status})`);

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { done, value } = await readWithTimeout(reader);
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const events = parseSSE(buffer);
      buffer = events.remainder;

      for (const ev of events.parsed) {
        handleStreamEvent(ev.event, ev.data, els);
      }
    }

    // Finalize: remove cursor if present
    const cursor = els.replyBody.querySelector(".stream-cursor");
    if (cursor) cursor.remove();

  } catch (err) {
    if (err.name === "AbortError") {
      finalizeStreamingContainer(els);
    } else {
      els.container.remove();
      showToast(classifyError(err));
    }
  } finally {
    currentAbortController = null;
    isProcessing = false;
    setSendButtonToSend();
    updateShareEntry();
    if (!shareDialog.open && !shareMode) chatInput.focus();
  }
}

// === Parse SSE Text into Events ===
function parseSSE(text) {
  const parsed = [];
  const lines = text.split("\n");
  let currentEvent = null;
  let currentData = null;
  let lastProcessedIndex = 0;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];

    if (line.startsWith("event: ")) {
      currentEvent = line.slice(7).trim();
    } else if (line.startsWith("data: ")) {
      currentData = line.slice(6);
    } else if (line === "" && currentEvent && currentData !== null) {
      try {
        parsed.push({ event: currentEvent, data: JSON.parse(currentData) });
      } catch (e) {
        console.warn("SSE parse error:", currentData);
      }
      currentEvent = null;
      currentData = null;
      lastProcessedIndex = i + 1;
    }
  }

  // Keep unprocessed remainder for next chunk
  const remainderLines = lines.slice(lastProcessedIndex);
  const remainder = remainderLines.join("\n");

  return { parsed, remainder };
}

// === Create Streaming Container ===
function createStreamingContainer() {
  // accumulatedText 存储在返回的 els 对象上，每次新建容器自动隔离
  // A 链路推送完整回复（累积后即完整内容），C 链路推送增量片段（需逐次追加）

  const msg = document.createElement("div");
  msg.className = "message assistant-message";

  const thinkingSteps = document.createElement("div");
  thinkingSteps.className = "thinking-steps";

  const cardsArea = document.createElement("div");
  cardsArea.className = "chat-cards-grid stream-hidden";

  const replyBody = document.createElement("div");
  replyBody.className = "markdown-body stream-hidden";

  msg.innerHTML = `
    <div class="message-avatar">⧫</div>
    <div class="message-content">
      <div class="message-bubble"></div>
    </div>
  `;

  const bubble = msg.querySelector(".message-bubble");

  // 骨架屏占位 — 收到第一个 thinking 事件后移除
  const skeleton = document.createElement("div");
  skeleton.className = "skeleton-placeholder";
  skeleton.innerHTML = `
    <div class="skeleton-line w80"></div>
    <div class="skeleton-line w60"></div>
    <div class="skeleton-line w40"></div>
  `;
  bubble.appendChild(skeleton);

  bubble.appendChild(thinkingSteps);
  bubble.appendChild(cardsArea);
  bubble.appendChild(replyBody);

  chatMessages.appendChild(msg);
  scrollToBottom();

  return { container: msg, thinkingSteps, cardsArea, replyBody, accumulatedText: "" };
}

// === Handle Stream Event ===
function handleStreamEvent(eventType, data, els) {
  switch (eventType) {
    case "thinking":
      handleThinking(data, els);
      break;
    case "result":
      handleStructuredResult(data, els);
      break;
    case "servants":
      handleServants(data, els);
      break;
    case "clarification":
      handleClarification(data, els);
      break;
    case "delta":
      if (!data.structured_summary) handleDelta(data, els);
      break;
    case "done":
      handleDone(data, els);
      break;
    case "error":
      handleError(data, els);
      break;
  }
  scrollToBottom();
}

// === Handle Thinking Events ===
function handleThinking(data, els) {
  // 移除骨架屏（首次 thinking 事件时）
  const skel = els.container.querySelector(".skeleton-placeholder");
  if (skel) skel.remove();

  // Complete previous active step
  const activeStep = els.thinkingSteps.querySelector(".thinking-step.active");
  if (activeStep) completeThinkingStep(activeStep);

  const label = data.message || THINKING_LABELS[data.phase] || data.phase;
  const step = renderThinkingStep(data.phase, label, els.thinkingSteps);

  // If routed (Skill mode), show pre-digested Chinese detail from backend
  if (data.phase === "routed") {
    completeThinkingStep(step);
    if (data.detail) {
      const detail = document.createElement("div");
      detail.className = "thinking-step-detail";
      detail.textContent = data.detail;
      els.thinkingSteps.appendChild(detail);
    }
  }

  // If parsed (legacy mode), show conditions detail
  if (data.phase === "parsed" && data.conditions) {
    completeThinkingStep(step);
    const keys = Object.keys(data.conditions);
    if (keys.length > 0) {
      const detail = document.createElement("div");
      detail.className = "thinking-step-detail";
      detail.textContent = JSON.stringify(data.conditions);
      els.thinkingSteps.appendChild(detail);
    }
  }
}

// === Handle Clarification Event ===
function handleClarification(data, els) {
  els.needsConfirmation = true;
  // 移除骨架屏
  const skel = els.container.querySelector(".skeleton-placeholder");
  if (skel) skel.remove();

  // 完成当前活跃的 thinking step
  const activeStep = els.thinkingSteps.querySelector(".thinking-step.active");
  if (activeStep) completeThinkingStep(activeStep);

  // 渲染确认卡片
  const group = document.createElement("div");
  group.className = "clarification-group";

  const question = document.createElement("div");
  question.className = "clarification-question";
  question.textContent = data.question || "请确认你的查询条件：";
  group.appendChild(question);

  // 渲染纵向选项列表
  const btnRow = document.createElement("div");
  btnRow.className = "clarification-btn-row";
  (data.options || []).forEach((opt) => {
    const btn = document.createElement("button");
    btn.className = "clarification-option-btn";
    btn.dataset.optionId = opt.id;
    btn.innerHTML = `<span class="option-indicator"></span><span class="option-label">${escapeHtml(opt.label)}</span>`;
    btn.addEventListener("click", () => {
      trackEvent("clarification_option_selected", {
        trace_id: data.trace_id,
        option_id: opt.id,
        option_label: opt.label,
      });
      group.querySelectorAll(".clarification-option-btn").forEach((b) => {
        b.disabled = true;
        b.classList.toggle("selected", b === btn);
      });
      const inputEl = group.querySelector(".clarification-input");
      if (inputEl) inputEl.disabled = true;
      const submitEl = group.querySelector(".clarification-submit-btn");
      if (submitEl) submitEl.disabled = true;
      trackEvent("clarification_confirmed", {
        trace_id: data.trace_id,
        confirmed_value: opt.id,
        input_type: "option",
      });
      sendWithConfirmation(opt.label, opt.id);
    });
    btnRow.appendChild(btn);
  });
  group.appendChild(btnRow);

  // 分隔线
  const divider = document.createElement("div");
  divider.className = "clarification-divider";
  divider.textContent = "或自定义";
  group.appendChild(divider);

  // 自定义输入行
  const inputRow = document.createElement("div");
  inputRow.className = "clarification-input-row";
  const input = document.createElement("input");
  input.type = "text";
  input.className = "clarification-input";
  input.placeholder = "输入你的回复...";
  const submitBtn = document.createElement("button");
  submitBtn.className = "clarification-submit-btn";
  submitBtn.textContent = "确认";
  submitBtn.addEventListener("click", () => {
    const customText = input.value.trim();
    if (!customText) return;
    trackEvent("clarification_confirmed", {
      trace_id: data.trace_id,
      confirmed_value: customText,
      input_type: "custom",
    });
    group.querySelectorAll(".clarification-option-btn").forEach((b) => (b.disabled = true));
    input.disabled = true;
    submitBtn.disabled = true;
    sendWithConfirmation(customText, null);
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) submitBtn.click();
  });
  inputRow.appendChild(input);
  inputRow.appendChild(submitBtn);
  group.appendChild(inputRow);

  els.replyBody.innerHTML = "";
  els.replyBody.appendChild(group);
  els.replyBody.classList.remove("stream-hidden");

  // 埋点：clarification 面板展示
  trackEvent("clarification_shown", {
    trace_id: data.trace_id,
    question: data.question,
    option_count: (data.options || []).length,
  });
}

// === Send query with confirmation context ===
async function sendWithConfirmation(confirmationText, confirmationId) {
  // 获取最后一条用户消息作为原始查询
  const lastUserMsg = chatHistory.filter((m) => m.role === "user").pop();
  const originalQuery = lastUserMsg ? lastUserMsg.text || lastUserMsg.html?.replace(/<[^>]*>/g, "") || "" : "";

  // 复用现有的 stream 发送逻辑，携带 confirmation_context + confirmation_id
  const query = originalQuery || chatInput.value.trim();
  if (!query || isProcessing || shareMode) return;

  isProcessing = true;
  setSendButtonToStop();
  updateShareEntry();

  disableResultActions();
  const els = createStreamingContainer();

  currentAbortController = new AbortController();
  try {
    let url = `${STREAM_API_URL}?message=${encodeURIComponent(query)}&confirmation_context=${encodeURIComponent(confirmationText)}&session_id=${encodeURIComponent(currentSessionId)}`;
    if (confirmationId) {
      url += `&confirmation_id=${encodeURIComponent(confirmationId)}`;
    }
    const resp = await fetch(url, { signal: currentAbortController.signal });
    if (!resp.ok) throw new Error(`服务器错误 (${resp.status})`);

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    while (true) {
      const { done, value } = await readWithTimeout(reader);
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const events = parseSSE(buffer);
      buffer = events.remainder;

      for (const ev of events.parsed) {
        handleStreamEvent(ev.event, ev.data, els);
      }
    }

    // Finalize: remove cursor if present
    const cursor = els.replyBody.querySelector(".stream-cursor");
    if (cursor) cursor.remove();
  } catch (err) {
    if (err.name === "AbortError") {
      finalizeStreamingContainer(els);
    } else {
      handleError({ message: classifyError(err) }, els);
    }
  } finally {
    currentAbortController = null;
    isProcessing = false;
    setSendButtonToSend();
    updateShareEntry();
    if (!shareDialog.open && !shareMode) chatInput.focus();
  }
}

// === Handle Servants Event ===
function handleServants(data, els) {
  // Complete querying step
  const activeStep = els.thinkingSteps.querySelector(".thinking-step.active");
  if (activeStep) completeThinkingStep(activeStep);

  if (data.servants && data.servants.length > 0) {
    els.cardsArea.innerHTML = data.servants
      .map((s, i) => createCardHtml(s, i))
      .join("");
    // 触发 reflow 后移除 hidden，实现 opacity 渐入
    void els.cardsArea.offsetHeight;
    els.cardsArea.classList.remove("stream-hidden");
  }
}

function highlightResultNumbers(text) {
  return escapeHtml(String(text ?? "")).replace(/\d[\d,]*(?:\.\d+)?%?/g, "<strong>$&</strong>");
}

function resultList(items, format = escapeHtml) {
  if (!Array.isArray(items) || !items.length) return "";
  return `<ul class="result-list">${items.map(item => `<li>${format(item)}</li>`).join("")}</ul>`;
}

function resultDetails(label, contents) {
  return contents ? `<details class="result-disclosure"><summary>${escapeHtml(label)}</summary>${contents}</details>` : "";
}

function renderEquipmentName(text) {
  // Only the trailing equipment metadata is separated. Parentheses can be part of a name.
  const suffix = text.match(/（(?:(?:未)?满破(?:，Lv\.\d+)?|等级\d+)）(?:：.*)?$/);
  const name = suffix ? text.slice(0, suffix.index) : text;
  if (/^未收录的(?:魔术)?礼装$/.test(name)) return escapeHtml(text);
  return `<strong>${escapeHtml(name)}</strong>${escapeHtml(suffix?.[0] || "")}`;
}

function renderTeamMember(member) {
  const equipment = [member["礼装"], ...(member["冠位礼装"] || [])].filter(Boolean);
  const source = member["来源"];
  const append = member["附加技能"];
  return `<li class="result-member">
    <span class="result-slot">${escapeHtml(member["位置"] || "")}</span>
    <div class="result-member-body">
      <p class="result-member-name">${escapeHtml(member["从者"] || "")}${source ? ` <small>${escapeHtml(source)}</small>` : ""}</p>
      ${member["练度"] ? `<p class="result-meta">${escapeHtml(member["练度"])}</p>` : ""}
      ${equipment.length ? `<p class="result-equipment"><span>礼装</span> ${equipment.map(renderEquipmentName).join(" ／ ")}</p>` : ""}
      ${append ? `<p class="result-meta">附加技能 ${escapeHtml(append)}</p>` : ""}
    </div>
  </li>`;
}

function renderTeamAction(action) {
  const actor = action.match(/^([^：]+)：(?=技能)/);
  const body = actor ? action.slice(actor[0].length) : action;
  const text = escapeHtml(body).replace(/「[^」]+」|^(?:御主技能|技能)\d+|^出卡：| 宝具/g, "<strong>$&</strong>");
  return `<li>${actor ? `<b class="result-actor">${escapeHtml(actor[1])}</b> ` : ""}${text}</li>`;
}

function renderSharedTeam(team, index) {
  const lineup = team["编队"] || [];
  const names = lineup.filter(member => member["位置"]?.startsWith("前排")).map(member => member["从者"]);
  const bond = team["单场羁绊"];
  const total = typeof bond?.["合计"] === "number"
    ? `<span class="result-total"><span>单场羁绊</span><strong>${bond["合计"].toLocaleString()}</strong></span>` : "";
  const rounds = (team["回合"] || []).map(round => `<div class="result-turn">
    <h5>第 ${escapeHtml(String(round["回合"]))} 回合</h5>
    <ol class="result-steps">${(round["操作"] || []).map(renderTeamAction).join("")}</ol>
  </div>`).join("");
  const np = resultList(team["首回合出卡前NP"], row =>
    `${escapeHtml(row["从者"])} <strong>${escapeHtml(row["NP"])}</strong>
     ${escapeHtml(row["本回合宝具"] ? ` · ${row["本回合宝具"]}` : "")}`);
  const bondBreakdown = resultList(bond?.["成员"], row =>
    `${escapeHtml(row["从者"])} <strong>${escapeHtml(String(row["单场羁绊"]))}</strong>`);
  const evidence = resultList(team["匹配依据"]);
  const source = [team["来源"], team["队伍来源区服"]].filter(Boolean).join(" · ");
  return `<details class="result-team"${index === 0 ? " open" : ""}>
    <summary class="result-team-summary">
      <span class="result-team-title"><span class="result-team-number">队伍 ${index + 1}</span>
        <span class="result-team-names">${escapeHtml(names.join("、"))}</span>
      </span>
      ${total}<span class="result-team-toggle" aria-hidden="true"><span class="result-chevron"></span></span>
    </summary>
    <div class="result-team-body">
      ${source ? `<p class="result-meta">${escapeHtml(source)}</p>` : ""}
      ${evidence ? `<h4>匹配依据</h4>${evidence}` : ""}
      ${resultList(team["国服尚未实装"], text => `<strong>国服尚未实装</strong> · ${escapeHtml(text)}`)}
      ${lineup.length ? `<h4>编队</h4><ul class="result-roster">${lineup.map(renderTeamMember).join("")}</ul>` : ""}
      ${team["魔术礼装"] ? `<p class="result-equipment"><span>魔术礼装</span> ${renderEquipmentName(team["魔术礼装"])}</p>` : ""}
      ${rounds ? `<h4>逐回合操作</h4>${rounds}` : ""}
      ${resultDetails("首回合出卡前 NP", np)}
      ${resultDetails("羁绊明细", bondBreakdown + (bond?.["说明"] ? `<p class="result-meta">${escapeHtml(bond["说明"])}</p>` : ""))}
      <div class="result-notes">${resultList(team["说明"])}</div>
    </div>
  </details>`;
}

function renderResultServant(row) {
  const base = row["基础"] || {};
  const url = row["头像"] || "";
  const image = /^https:\/\/static\.atlasacademy\.io\/(CN|JP)\/Faces\/f_\d+\.png$/.test(url)
    ? `<img src="${url}" alt="" width="48" height="48" loading="lazy" data-result-face>` : "";
  const meta = [base["职阶"] || row["职阶"], base["稀有度"] || row["稀有度"]].filter(Boolean).join(" · ");
  const details = ["技能", "宝具", "职阶技能", "附加技能"].map(group => {
    const entries = row[group];
    if (!Array.isArray(entries)) return "";
    return resultDetails(group, entries.map(entry => {
      const traits = [entry["卡色"], entry["范围"], entry["冷却"]].filter(Boolean).join(" · ");
      return `<div class="result-effect-group"><p><b>${escapeHtml(entry["名称"] || "")}</b>
        ${traits ? ` <span class="result-meta">${highlightResultNumbers(traits)}</span>` : ""}</p>
        ${resultList(entry["效果"], effect => {
          const main = [effect["效果"], effect["数值"]].filter(Boolean).map(highlightResultNumbers).join(" ");
          const conditions = [effect["对象"], effect["条件"], effect["成长"]].filter(Boolean).map(escapeHtml).join(" · ");
          return main + (conditions ? ` <span class="result-meta">${conditions}</span>` : "");
        })}
      </div>`;
    }).join(""));
  }).join("");
  // A matched NP form is a label like the NP type, not another evidence line.
  const evidence = row["依据"] || [];
  const npLabel = typeof row["宝具"] === "string" ? row["宝具"] : (row["命中的宝具"] || []).join(" ／ ");
  const np = npLabel ? `<span class="result-np">${escapeHtml(npLabel)}</span>` : "";
  const note = row["数据说明"] ? `<p class="result-meta">${escapeHtml(row["数据说明"])}</p>` : "";
  return `<article class="result-servant">
    <div class="result-servant-heading">${image}<div class="result-profile">
      <h4>${escapeHtml(row["名称"] || "")}</h4>
      <div class="result-meta">${escapeHtml(meta)} ${np}</div>
    </div>${row["数值"] ? `<strong class="result-servant-value">${escapeHtml(row["数值"])}</strong>` : ""}</div>
    ${resultList(evidence, highlightResultNumbers)}${details}${note}
  </article>`;
}

function renderCompareEffect(effect) {
  const main = [effect["效果"], effect["数值"]].filter(Boolean).map(highlightResultNumbers).join(" ");
  const scope = [effect["对象"], effect["持续"], effect["次数"], effect["限定"], effect["触发"]]
    .filter(Boolean).map(escapeHtml).join(" · ");
  return main + (scope ? ` <span class="result-meta">${scope}</span>` : "");
}

function renderCompareBlock(entry, label) {
  const traits = [entry["卡色"], entry["范围"], entry["冷却"] && `冷却 ${entry["冷却"]}`].filter(Boolean).join(" · ");
  return `<section class="result-compare-block">
    <p class="result-compare-name"><span class="result-meta">${escapeHtml(label)}</span>
      <b>${escapeHtml(entry["名称"] || "")}</b></p>
    ${traits ? `<p class="result-meta">${escapeHtml(traits)}</p>` : ""}
    ${resultList(entry["效果"], renderCompareEffect)}
  </section>`;
}

function renderCompareServant(row) {
  const url = row["头像"] || "";
  const image = /^https:\/\/static\.atlasacademy\.io\/(CN|JP)\/Faces\/f_\d+\.png$/.test(url)
    ? `<img src="${url}" alt="" width="48" height="48" loading="lazy" data-result-face>` : "";
  const meta = [row["职阶"], row["稀有度"]].filter(Boolean).join(" · ");
  const skills = (row["技能"] || []).map(entry => renderCompareBlock(entry, `技能${entry["槽位"] || ""}`));
  const nps = (row["宝具"] || []).map(entry => renderCompareBlock(entry, "宝具"));
  return `<article class="result-servant result-compare-card">
    <div class="result-servant-heading">${image}<div class="result-profile">
      <h4>${escapeHtml(row["名称"] || "")}</h4>
      <div class="result-meta">${escapeHtml(meta)}</div>
    </div></div>
    ${skills.join("")}${nps.join("")}
  </article>`;
}

function renderCeCard(row, { compare = false } = {}) {
  const base = row["基础"] || {};
  const url = row["头像"] || "";
  const image = /^https:\/\/static\.atlasacademy\.io\/(CN|JP)\/Faces\/f_\d+\.png$/.test(url)
    ? `<img src="${url}" alt="" width="48" height="48" loading="lazy" data-result-face>` : "";
  const stats = [base["稀有度"] || row["稀有度"], base["满级ATK"] != null ? `ATK ${base["满级ATK"]}` : "",
    base["满级HP"] != null ? `HP ${base["满级HP"]}` : ""].filter(Boolean).join(" · ");
  const effects = (row["礼装效果"] || []).map(entry => `<section class="result-compare-block">
    <p class="result-compare-name"><b>${escapeHtml(entry["名称"] || "")}</b>
      ${entry["版本"] ? `<span class="result-meta">${escapeHtml(entry["版本"])}</span>` : ""}</p>
    ${resultList(entry["效果"], renderCompareEffect)}
  </section>`).join("");
  const evidence = compare ? "" : resultList(row["依据"], highlightResultNumbers);
  return `<article class="result-servant result-ce-card${compare ? " result-compare-card" : ""}">
    <div class="result-servant-heading">${image}<div class="result-profile">
      <h4>${escapeHtml(row["名称"] || "")}</h4>
      <div class="result-meta">${escapeHtml(stats)}</div>
    </div>${row["数值"] ? `<strong class="result-servant-value">${escapeHtml(row["数值"])}</strong>` : ""}</div>
    ${evidence}${effects}
  </article>`;
}

function handleStructuredResult(data, els) {
  let html = "";
  if (data["类型"] === "共享队伍") {
    const quest = data["关卡"] || {};
    const provenance = [data["数据说明"], quest["敌人数据"]].filter(Boolean).join(" · ");
    html = `<header class="result-intro">
      ${quest["名称"] ? `<h3>${escapeHtml(quest["名称"])}</h3>` : ""}
      <p>${highlightResultNumbers(data["结论"])}</p>
      ${provenance ? `<p class="result-meta">${escapeHtml(provenance)}</p>` : ""}
      </header>
      ${(data["推荐编队"] || []).map(renderSharedTeam).join("")}
      <div class="result-notes">${resultList(data["说明"])}</div>
      ${data["匹配队伍数"] ? `<div class="suggestion-chips result-actions">
        <button type="button" class="chip" data-result-action="teams-all" data-query="这批全部匹配的共享队伍里，哪支单场羁绊最高？">按全部队伍的羁绊排</button>
        <button type="button" class="chip" data-result-action="teams-shown" data-query="只比较刚才展示的队伍，哪支单场羁绊最高？">比较已展示队伍</button>
      </div>` : ""}`;
  } else if (data["类型"] === "从者对比") {
    const cards = data["项目"] || [];
    if (cards.length < 2) return;
    html = (data["条件"] ? `<p class="result-meta">${escapeHtml(data["条件"])}</p>` : "")
      + `<div class="result-compare" style="--compare-count:${cards.length}">${cards.map(renderCompareServant).join("")}</div>`;
  } else if (data["类型"] === "礼装对比") {
    const cards = data["项目"] || [];
    if (cards.length < 2) return;
    html = (data["条件"] ? `<p class="result-meta">${escapeHtml(data["条件"])}</p>` : "")
      + `<div class="result-compare" style="--compare-count:${cards.length}">${cards.map(row => renderCeCard(row, { compare: true })).join("")}</div>`;
  } else if (data["类型"] === "礼装" || data["类型"] === "礼装列表") {
    const cards = data["项目"] || [];
    if (!cards.length) return;
    const count = data["总数"];
    const header = Number.isInteger(count)
      ? `<p>符合条件共 <strong>${count}</strong> 张${cards.length < count ? `，本次列出 ${cards.length} 张` : ""}</p>` : "";
    const note = data["条件"] ? `<p class="result-meta">${escapeHtml(data["条件"])}</p>` : "";
    html = header + note + cards.slice(0, 6).map(row => renderCeCard(row)).join("")
      + resultDetails("查看更多", cards.slice(6).map(row => renderCeCard(row)).join(""));
  } else if (data["类型"] === "从者" || data["类型"] === "从者列表") {
    const cards = data["项目"] || [];
    if (!cards.length) return;
    const count = data["总数"];
    const header = Number.isInteger(count)
      ? `<p>符合条件共 <strong>${count}</strong> 位${cards.length < count ? `，本次列出 ${cards.length} 位` : ""}</p>` : "";
    const note = data["条件"] ? `<p class="result-meta">${escapeHtml(data["条件"])}</p>` : "";
    html = header + note + cards.slice(0, 6).map(renderResultServant).join("")
      + resultDetails("查看更多", cards.slice(6).map(renderResultServant).join(""));
  }
  if (!html) return;
  els.shareDisplay = publicShareDisplay(data);
  els.container.querySelector(".skeleton-placeholder")?.remove();
  els.cardsArea.classList.add("result-area");
  els.cardsArea.classList.remove("stream-hidden");
  els.cardsArea.innerHTML = html;
}

// 图片缺失时保留姓名与练度，历史结果使用同一事件处理。
document.addEventListener("error", event => {
  if (event.target.matches?.("img[data-result-face]")) event.target.remove();
}, true);

// === Unified Markdown Rendering ===
// marked.js v15 has a known edge case: when the closing ** has an ASCII punctuation
// char (like %) on its left (inside) and a CJK char on its right (outside), it fails
// to recognize the right delimiter. Fix: insert a space between closing ** and CJK.
// Previous fixCJKBold (inserting zero-width space INSIDE **) was harmful — it broke
// far more cases than it fixed. This approach matches complete **...** pairs safely.
// Markers are paired per line, so a closing ** is never mistaken for an opening one
// (e.g. "| **近藤勇** | …，**新选组**" used to gain a space after the second opener).
function fixBoldBoundary(text) {
  return text.split("\n").map(line => {
    let count = 0;
    return line.replace(/\*\*/g, (marker, offset) => {
      count += 1;
      const next = line[offset + 2] || "";
      return count % 2 === 0 && /[\u2e80-\u9fff\uff00-\uffef]/.test(next) ? "** " : marker;
    });
  }).join("\n");
}

function renderMarkdown(text) {
  if (typeof marked !== "undefined") {
    return marked.parse(fixBoldBoundary(text));
  }
  return `<p>${escapeHtml(text)}</p>`;
}

// === Handle Delta Event ===
// 累积流式文本片段，每次 delta 追加后整体渲染 markdown
// accumulatedText 存储在 els 对象上，避免全局变量跨请求污染

function handleDelta(data, els) {
  // Complete generating step
  const activeStep = els.thinkingSteps.querySelector(".thinking-step.active");
  if (activeStep) completeThinkingStep(activeStep);

  // 追加增量文本片段到 els 实例属性（而非全局变量）
  els.accumulatedText += data.text || "";
  const replyHtml = renderMarkdown(els.accumulatedText);
  els.replyBody.innerHTML = replyHtml + '<span class="stream-cursor"></span>';
  void els.replyBody.offsetHeight;
  els.replyBody.classList.remove("stream-hidden");
}

// === Handle Done Event ===
function handleDone(data, els) {
  if (data.model && data.model !== "error") {
    modelName.textContent = data.model;
  }
  if (data.traceId) {
    lastTraceId = data.traceId;
    updateDebugPanel();
  }
  // rejected_skills 可折叠调试信息展示
  if (els && data.rejected_skills && data.rejected_skills.length > 0) {
    const bubble = els.container.querySelector(".message-bubble");
    if (bubble) {
      const details = document.createElement("details");
      details.className = "rejected-skills-debug";
      const summary = document.createElement("summary");
      summary.textContent = `${data.rejected_skills.length} 个筛选条件被跳过`;
      details.appendChild(summary);
      const list = document.createElement("ul");
      for (const rs of data.rejected_skills) {
        const li = document.createElement("li");
        li.textContent = `${rs.skill || rs.skill_name || "未知"}: ${rs.reason || "参数校验失败"}`;
        list.appendChild(li);
      }
      details.appendChild(list);
      bubble.appendChild(details);
    }
  }
  // clarification 是中间询问步骤，不追加评分按钮
  const isClarification = data.needs_confirmation === true || els?.needsConfirmation;
  if (els && data.traceId && !isClarification) {
    appendRatingButtons(els.container, data.traceId);
  }
  // 追踪助手回复到历史（保存完整 HTML 快照以保留样式）
  if (els?.container.parentElement === chatMessages && !isClarification && !els.failed && !els.saved && data.model !== "error") {
    els.saved = true;
    els.replyBody.querySelector(".stream-cursor")?.remove();
    const html = els.container.querySelector(".message-bubble")?.innerHTML || "";
    const message = { role: "assistant", html };
    if (els.accumulatedText.trim() || els.shareDisplay) {
      message.text = els.accumulatedText;
      if (els.shareDisplay) message.display = els.shareDisplay;
      bindShareMessage(els.container, message);
    }
    chatHistory.push(message);
    saveSession();
  }
}

// === Rating Buttons ===
function appendRatingButtons(messageEl, traceId) {
  const bubble = messageEl.querySelector(".message-bubble");
  if (!bubble) return;

  const group = document.createElement("div");
  group.className = "rating-group";
  group.innerHTML = `
    <span class="rating-label">这个回答对你有帮助吗？</span>
    <button class="rating-btn" data-rating="bad" title="糟糕"><span class="rating-emoji">👎</span> 糟糕</button>
    <button class="rating-btn" data-rating="ok" title="一般"><span class="rating-emoji">👌</span> 一般</button>
    <button class="rating-btn" data-rating="good" title="优秀"><span class="rating-emoji">👍</span> 优秀</button>
  `;

  group.querySelectorAll(".rating-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const rating = btn.dataset.rating;
      // Disable all buttons and highlight selected
      group.querySelectorAll(".rating-btn").forEach((b) => {
        b.disabled = true;
        b.classList.toggle("active", b === btn);
      });
      group.querySelector(".rating-label").textContent = "感谢反馈！";
      try {
        await fetch("/api/rate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ trace_id: traceId, rating }),
        });
      } catch (err) {
        console.error("Rating failed:", err);
      }
    });
  });

  bubble.appendChild(group);
}

// === Handle Error Event ===
function handleError(data, els) {
  els.failed = true;
  // 移除骨架屏
  const skel = els.container.querySelector(".skeleton-placeholder");
  if (skel) skel.remove();

  const activeStep = els.thinkingSteps.querySelector(".thinking-step.active");
  if (activeStep) {
    activeStep.classList.remove("active");
    activeStep.classList.add("error");
    const icon = activeStep.querySelector(".thinking-step-icon");
    if (icon) icon.textContent = "✗";
  }
  els.replyBody.style.display = "";
  els.replyBody.innerHTML = `<p>⚠️ ${escapeHtml(data.message || "请求失败")}</p>`;
  showToast(data.message || "请求失败");
}

// === Render a Thinking Step ===
function renderThinkingStep(phase, message, container) {
  const step = document.createElement("div");
  step.className = "thinking-step active";
  step.dataset.phase = phase;
  step.innerHTML = `
    <span class="thinking-step-icon">◆</span>
    <span class="thinking-step-text">${escapeHtml(message)}</span>
  `;
  container.appendChild(step);
  return step;
}

// === Complete a Thinking Step ===
function completeThinkingStep(stepEl) {
  stepEl.classList.remove("active");
  stepEl.classList.add("completed");
  const icon = stepEl.querySelector(".thinking-step-icon");
  if (icon) icon.textContent = "✓";
}

// === Append User/Assistant Message ===
function appendMessage(role, text, isError = false) {
  const msg = document.createElement("div");
  msg.className = `message ${role}-message`;

  const avatar = role === "user" ? "👤" : "⧫";

  msg.innerHTML = `
    <div class="message-avatar">${avatar}</div>
    <div class="message-content">
      <div class="message-bubble ${isError ? 'error-bubble' : ''}">
        <p>${escapeHtml(text)}</p>
      </div>
    </div>
  `;

  chatMessages.appendChild(msg);
  if (role === "user" && !isError) bindShareMessage(msg, { role, text });
  scrollToBottom();
}

// === Append Assistant Response with Cards ===
function appendAssistantResponse(data) {
  const msg = document.createElement("div");
  msg.className = "message assistant-message";

  // Thinking steps: show pre-digested Chinese filter descriptions
  let thinkingHtml = "";
  const appliedFilters = data.query?.applied_filters || [];
  if (appliedFilters.length > 0) {
    const filterDetail = appliedFilters.join("、");
    thinkingHtml = `
      <div class="thinking-steps">
        <div class="thinking-step completed">
          <span class="thinking-step-icon">✓</span>
          <span class="thinking-step-text">意图识别完成</span>
        </div>
        <div class="thinking-step-detail">${escapeHtml(filterDetail)}</div>
        <div class="thinking-step completed">
          <span class="thinking-step-icon">✓</span>
          <span class="thinking-step-text">检索到 ${data.count || 0} 位从者</span>
        </div>
      </div>`;
  }

  let cardsHtml = "";
  if (data.servants && data.servants.length > 0) {
    cardsHtml = `<div class="chat-cards-grid">
      ${data.servants.map((s, i) => createCardHtml(s, i)).join("")}
    </div>`;
  }

  // 统一 Markdown 渲染（marked v15 原生支持 CJK + bold）
  const replyHtml = renderMarkdown(data.reply);

  msg.innerHTML = `
    <div class="message-avatar">⧫</div>
    <div class="message-content">
      <div class="message-bubble">
        ${thinkingHtml}
        ${cardsHtml}
        <div class="markdown-body">${replyHtml}</div>
      </div>
    </div>
  `;

  chatMessages.appendChild(msg);
  scrollToBottom();
}

// === Create Card HTML ===
function createCardHtml(servant, index) {
  // 检测是否为礼装数据（有 atkType 字段，无 className 字段）
  if (servant.atkType && !servant.className) {
    return createCECardHtml(servant, index);
  }

  const stars = getStars(servant.rarity);
  const className = CLASS_NAMES[servant.className] || servant.className;

  // 获取充能展示（三分类：自充/他充/群充）
  let chargeDisplay = "";
  if (servant.npCharges && servant.npCharges.length > 0) {
    const charges = servant.npCharges.map(c => {
      const label = c.targetType === 'self' ? '自充'
        : c.targetType === 'ptOne' ? '他充' : '群充';
      return `${c.chargePercent}${label}`;
    }).join('+');
    chargeDisplay = charges;
  } else if (servant.maxSelfCharge) {
    chargeDisplay = `自充${servant.maxSelfCharge}%`;
  }

  return `
    <div class="chat-card rarity-${servant.rarity}" style="animation-delay: ${Math.min(index * 20, 400)}ms">
      <div class="chat-card-row">
        <div class="chat-card-face">
          <img src="${servant.faceUrl}" alt="${servant.name}" loading="lazy"
               onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 42 42%22><rect fill=%22%23191c3a%22 width=%2242%22 height=%2242%22/><text x=%2221%22 y=%2225%22 text-anchor=%22middle%22 fill=%22%235c5a6e%22 font-size=%2212%22>?</text></svg>'">
          <div class="chat-card-face-border"></div>
        </div>
        <div class="chat-card-info">
          <div class="chat-card-name" title="${servant.aliasCN || servant.name}">${servant.aliasCN || servant.name}</div>
          <div class="chat-card-meta">
            <span class="chat-card-stars">${stars}</span>
            <span>${className}</span>
          </div>
        </div>
      </div>
      ${chargeDisplay ? `<div class="chat-card-charge">${chargeDisplay}</div>` : ""}
    </div>
  `;
}

// === Create CE (Craft Essence) Card HTML ===
const ATK_TYPE_LABELS = { pure_atk: "纯 ATK", pure_hp: "纯 HP", mixed: "ATK+HP" };

function createCECardHtml(ce, index) {
  const stars = getStars(ce.rarity);
  const typeLabel = ATK_TYPE_LABELS[ce.atkType] || "";
  const displayName = ce.nameCn || ce.name;

  // NP 充能高亮
  let chargeDisplay = "";
  if (ce.npChargePercent && ce.npChargePercent > 0) {
    chargeDisplay = `NP ${ce.npChargePercent}%`;
  }

  // 效果标签（简称风格：B卡↑15% · 宝具威力↑20%）
  const effectTags = ce.effectTags || [];
  const tagsHtml = effectTags.length > 0
    ? `<div class="chat-card-tags">${effectTags.map(t => `<span class="ce-tag">${escapeHtml(t)}</span>`).join("")}</div>`
    : "";

  return `
    <div class="chat-card rarity-${ce.rarity}" style="animation-delay: ${Math.min(index * 20, 400)}ms">
      <div class="chat-card-row">
        <div class="chat-card-face">
          <img src="${ce.faceUrl}" alt="${ce.name}" loading="lazy"
               onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 42 42%22><rect fill=%22%23191c3a%22 width=%2242%22 height=%2242%22/><text x=%2221%22 y=%2225%22 text-anchor=%22middle%22 fill=%22%235c5a6e%22 font-size=%2212%22>?</text></svg>'">
          <div class="chat-card-face-border"></div>
        </div>
        <div class="chat-card-info">
          <div class="chat-card-name" title="${displayName}">${displayName}</div>
          <div class="chat-card-meta">
            <span class="chat-card-stars">${stars}</span>
            ${typeLabel ? `<span>${typeLabel}</span>` : ""}
          </div>
        </div>
      </div>
      ${chargeDisplay ? `<div class="chat-card-charge ce-charge">${chargeDisplay}</div>` : ""}
      ${tagsHtml}
    </div>
  `;
}

// === Typing Indicator ===
function appendTypingIndicator() {
  const msg = document.createElement("div");
  msg.className = "message assistant-message";
  msg.innerHTML = `
    <div class="message-avatar">⧫</div>
    <div class="message-content">
      <div class="message-bubble">
        <div class="typing-indicator">
          <div class="typing-dot"></div>
          <div class="typing-dot"></div>
          <div class="typing-dot"></div>
        </div>
      </div>
    </div>
  `;
  chatMessages.appendChild(msg);
  scrollToBottom();
  return msg;
}

// === Error Classification ===
function classifyError(err) {
  const msg = (err && err.message) || String(err);
  const status = err && err.status;
  if (msg.includes("Failed to fetch") || msg.includes("NetworkError") || msg.includes("network")) {
    return "网络连接异常，请检查网络后重试";
  }
  if (status === 429 || msg.includes("429") || msg.includes("rate limit") || msg.includes("繁忙")) {
    return "服务繁忙，请稍后再试";
  }
  if (status >= 500 || msg.includes("500") || msg.includes("502") || msg.includes("503")) {
    return "服务暂时不可用，请稍后重试";
  }
  if (msg.includes("AbortError") || msg.includes("aborted")) {
    return "请求已取消";
  }
  if (status === 400 || msg.includes("400")) {
    return "请求参数有误，请调整后重试";
  }
  return msg || "请求失败，请重试";
}

// === Toast ===
function showToast(message, type = "error") {
  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;
  toast.textContent = message;
  document.body.appendChild(toast);
  requestAnimationFrame(() => toast.classList.add("visible"));
  setTimeout(() => {
    toast.classList.remove("visible");
    toast.addEventListener("transitionend", () => toast.remove());
  }, 3000);
}

// === Helpers ===
function getStars(rarity) {
  if (rarity === 0) return "☆";
  return "★".repeat(rarity);
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text;
  return div.innerHTML;
}

function scrollToBottom() {
  requestAnimationFrame(() => {
    chatContainer.scrollTop = chatContainer.scrollHeight;
  });
}

// === Event Listeners ===
sendBtn.addEventListener("click", () => {
  if (isProcessing) {
    stopGeneration();
  } else {
    sendMessage();
  }
});

chatInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    sendMessage();
  }
});

function disableResultActions() {
  chatMessages.querySelectorAll("[data-result-action]").forEach(button => { button.disabled = true; });
}

// Suggestion chips (event delegation)
document.addEventListener("click", (e) => {
  if (e.target.classList.contains("chip") && !e.target.disabled && !isProcessing && !shareMode) {
    chatInput.value = e.target.dataset.query;
    sendMessage();
  }
});

// Focus input on load
document.addEventListener("DOMContentLoaded", () => {
  chatInput.focus();
  createDebugPanel();
  initSharing();
});

// === Debug Panel (Ctrl+D, localhost only) ===
function createDebugPanel() {
  const panel = document.createElement("div");
  panel.id = "debug-panel";
  panel.className = "debug-panel hidden";
  panel.innerHTML = `
    <span class="debug-label">DEBUG</span>
    <span class="debug-trace">
      trace: <span id="debug-trace-id">-</span>
    </span>
    <button id="debug-copy-btn" class="debug-copy" title="复制 trace_id">复制</button>
  `;
  document.body.appendChild(panel);

  document.getElementById("debug-copy-btn").addEventListener("click", () => {
    if (!lastTraceId) return;
    navigator.clipboard.writeText(lastTraceId).then(() => {
      const btn = document.getElementById("debug-copy-btn");
      btn.textContent = "已复制";
      setTimeout(() => { btn.textContent = "复制"; }, 1500);
    });
  });
}

function toggleDebugPanel() {
  const panel = document.getElementById("debug-panel");
  if (!panel) return;
  if (debugVisible) {
    panel.classList.remove("hidden");
  } else {
    panel.classList.add("hidden");
  }
}

function updateDebugPanel() {
  const el = document.getElementById("debug-trace-id");
  if (el && lastTraceId) {
    el.textContent = lastTraceId;
  }
}

document.addEventListener("keydown", (e) => {
  if (e.ctrlKey && e.key === "d") {
    e.preventDefault();
    debugVisible = !debugVisible;
    toggleDebugPanel();
  }
});

// === Mobile Debug: tap logo 5 times ===
let _logoTapCount = 0;
let _logoTapTimer = null;
document.querySelector(".logo-icon")?.addEventListener("click", () => {
  _logoTapCount++;
  clearTimeout(_logoTapTimer);
  _logoTapTimer = setTimeout(() => { _logoTapCount = 0; }, 1500);
  if (_logoTapCount >= 5) {
    _logoTapCount = 0;
    debugVisible = !debugVisible;
    toggleDebugPanel();
  }
});

// === Session Persistence ===
function getStorageUsageBytes() {
  let total = 0;
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    total += key.length + (localStorage.getItem(key) || "").length;
  }
  return total * 2; // JS 字符串为 UTF-16，每字符 2 字节
}

function trimOldSessions(sessions) {
  // 按时间升序排列，删除最旧的 50%
  sessions.sort((a, b) => a.timestamp - b.timestamp);
  const removeCount = Math.max(1, Math.floor(sessions.length / 2));
  sessions.splice(0, removeCount);
  return sessions;
}

function saveSession() {
  let sessions = JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]");
  const idx = sessions.findIndex(s => s.id === currentSessionId);
  const sessionData = {
    id: currentSessionId,
    timestamp: Date.now(),
    messages: chatHistory,
    preview: chatHistory.find(m => m.role === "user")?.text?.slice(0, 40) || "新会话",
  };
  if (idx >= 0) sessions[idx] = sessionData;
  else sessions.push(sessionData);
  // 最多保留 20 个会话
  while (sessions.length > 20) sessions.shift();

  // 主动检查：存储超过 4MB 时预先清理
  if (getStorageUsageBytes() > 4 * 1024 * 1024) {
    sessions = trimOldSessions(sessions);
  }

  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(sessions));
  } catch (storageErr) {
    // QuotaExceededError: 清理最旧的 50% 会话后重试
    if (storageErr.name === "QuotaExceededError" || storageErr.code === 22) {
      sessions = trimOldSessions(sessions);
      try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify(sessions));
      } catch (_retryErr) {
        // 仍然失败则清空所有历史，保留当前会话
        localStorage.setItem(STORAGE_KEY, JSON.stringify([sessionData]));
      }
    }
  }
}

function loadSessions() {
  return JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]").sort((a, b) => b.timestamp - a.timestamp);
}

function deleteSession(sessionId) {
  const sessions = JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]");
  const filtered = sessions.filter(s => s.id !== sessionId);
  localStorage.setItem(STORAGE_KEY, JSON.stringify(filtered));
}

// === History Panel ===
function createHistoryPanel() {
  // Overlay
  const overlay = document.createElement("div");
  overlay.className = "history-overlay";
  overlay.id = "history-overlay";
  overlay.addEventListener("click", closeHistoryPanel);
  document.body.appendChild(overlay);

  // Panel
  const panel = document.createElement("div");
  panel.className = "history-panel";
  panel.id = "history-panel";
  panel.innerHTML = `
    <div class="history-panel-header">
      <h3>历史会话</h3>
      <div class="history-header-actions">
        <button class="history-clear-all-btn" id="history-clear-all-btn" title="清空全部历史">清空</button>
        <button class="history-close-btn" id="history-close-btn">&times;</button>
      </div>
    </div>
    <button class="share-control history-share-manage" id="share-history-manage" type="button" hidden>管理已分享链接</button>
    <div class="history-list" id="history-list"></div>
  `;
  document.body.appendChild(panel);

  document.getElementById("history-close-btn").addEventListener("click", closeHistoryPanel);
  document.getElementById("history-clear-all-btn").addEventListener("click", () => {
    if (!confirm("确定清空全部历史会话？此操作不可恢复。")) return;
    localStorage.removeItem(STORAGE_KEY);
    loadSessionList();
    showToast("已清空全部历史", "error");
  });
}

function openHistoryPanel() {
  loadSessionList();
  updateShareEntry();
  shareElement("history-manage").onclick = () => {
    closeHistoryPanel();
    manageShares();
  };
  document.getElementById("history-overlay").classList.add("visible");
  document.getElementById("history-panel").classList.add("visible");
}

function closeHistoryPanel() {
  document.getElementById("history-overlay").classList.remove("visible");
  document.getElementById("history-panel").classList.remove("visible");
}

function loadSessionList() {
  const list = document.getElementById("history-list");
  const sessions = loadSessions();
  if (sessions.length === 0) {
    list.innerHTML = '<div class="history-empty">暂无历史会话</div>';
    return;
  }
  list.innerHTML = sessions.map(s => {
    const time = new Date(s.timestamp).toLocaleString("zh-CN", {
      month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"
    });
    const msgCount = s.messages ? s.messages.length : 0;
    return `
      <div class="history-item" data-session-id="${s.id}">
        <div class="history-item-body">
          <div class="history-item-preview">${escapeHtml(s.preview)}</div>
          <div class="history-item-time">${time} · ${msgCount} 条消息</div>
        </div>
        <button class="history-item-delete" data-delete-id="${s.id}" title="删除此会话">&times;</button>
      </div>
    `;
  }).join("");

  // 点击会话恢复
  list.querySelectorAll(".history-item-body").forEach(body => {
    body.addEventListener("click", () => {
      const sessionId = body.closest(".history-item").dataset.sessionId;
      restoreSession(sessionId);
      closeHistoryPanel();
    });
  });

  // 单条删除
  list.querySelectorAll(".history-item-delete").forEach(btn => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const deleteId = btn.dataset.deleteId;
      deleteSession(deleteId);
      loadSessionList(); // 刷新列表
    });
  });
}

function restoreSession(sessionId) {
  const sessions = loadSessions();
  const session = sessions.find(s => s.id === sessionId);
  if (!session || !session.messages) return;

  // 切换到该会话
  currentSessionId = sessionId;
  if (typeof refreshImportState === "function") refreshImportState(); // 持有数据按会话隔离
  chatHistory = [...session.messages];

  // 清空聊天区域并重绘（保留完整样式）
  chatMessages.innerHTML = "";
  for (const msg of session.messages) {
    if (msg.role === "assistant" && msg.html) {
      // 助手消息：使用保存的 HTML 快照恢复完整样式
      const div = document.createElement("div");
      div.className = "message assistant-message";
      div.innerHTML = `
        <div class="message-avatar">⧫</div>
        <div class="message-content">
          <div class="message-bubble">${msg.html}</div>
        </div>
      `;
      chatMessages.appendChild(div);
      if (typeof msg.text === "string") bindShareMessage(div, msg);
      else div.classList.add("share-legacy-answer");
    } else {
      appendMessage(msg.role, msg.text);
    }
  }
  updateShareEntry();
  disableResultActions();
  if (session.messages.at(-1)?.role === "assistant") {
    chatMessages.lastElementChild?.querySelectorAll("[data-result-action]").forEach(button => { button.disabled = false; });
  }
  scrollToBottom();
}

// === Welcome Message ===
function appendWelcomeMessage() {
  const msg = document.createElement("div");
  msg.className = "message assistant-message";
  msg.innerHTML = `
    <div class="message-avatar">⧫</div>
    <div class="message-content">
      <div class="message-bubble">
        <p><strong>Master，今天想查什么？</strong></p>
        <p>我是 Laplace。你可以查国服和日服的从者、礼装、素材与关卡，也可以找戴冠战和活动最终本的通关队伍，或算宝具伤害、首回合 NP 和羁绊。</p>
        <p>直接问就行。想查日服，在问题里加上「日服」。</p>
        <div class="suggestion-chips">
          <button class="chip" data-query="千子村正的技能是什么？">查村正技能</button>
          <button class="chip" data-query="国服凤凰羽毛去哪刷？">找凤凰羽毛</button>
          <button class="chip" data-query="术阶戴冠战最终本有哪些共享队伍？">找术阶戴冠战队伍</button>
          <button class="chip" data-query="千子村正在蛇龙的恶作剧一场能拿多少羁绊？">算一场羁绊</button>
        </div>
      </div>
    </div>
  `;
  chatMessages.appendChild(msg);
  const banner = document.createElement('section');
  banner.id = 'supply-banner';
  banner.innerHTML = `<div><small class="supply-label">CHALDEA ARCHIVE ／ 迦勒底补给</small><strong>有 B 币券？可以用它支持 Laplace</strong></div><button class="supply-action" type="button">查看方法 →</button>`;
  banner.querySelector('button').onclick = () => document.getElementById('support-overlay').showModal();
  chatMessages.appendChild(banner);
}

// === New Chat + Clear + History Button Events ===
document.getElementById("new-chat-btn").addEventListener("click", () => {
  if (chatHistory.length > 0) {
    saveSession();
  }
  chatMessages.innerHTML = "";
  chatHistory = [];
  currentSessionId = Date.now().toString(36);
  if (typeof refreshImportState === "function") refreshImportState(); // 持有数据按会话隔离
  appendWelcomeMessage();
  updateShareEntry();
});

document.getElementById("clear-btn").addEventListener("click", () => {
  if (!confirm("确定清空当前对话？")) return;
  chatMessages.innerHTML = "";
  chatHistory = [];
  currentSessionId = Date.now().toString(36);
  if (typeof refreshImportState === "function") refreshImportState(); // 持有数据按会话隔离
  appendWelcomeMessage();
  updateShareEntry();
});

document.getElementById("history-btn").addEventListener("click", () => {
  openHistoryPanel();
});

document.getElementById("help-btn").addEventListener("click", () => {
  openHelpModal();
});

// === Help Modal ===
const HELP_SHOWN_KEY = "laplace_help_shown";

function createHelpModal() {
  const overlay = document.createElement("div");
  overlay.className = "help-overlay";
  overlay.id = "help-overlay";
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) closeHelpModal();
  });

  const modal = document.createElement("div");
  modal.className = "help-modal";
  modal.innerHTML = `
    <div class="help-modal-header">
      <h3><span class="help-icon">⧫</span> 使用说明</h3>
      <button class="help-close-btn" id="help-close-btn">&times;</button>
    </div>
    <div class="help-modal-body">
      <div class="help-welcome">
        Laplace 是一个 FGO 智能数据助手，你可以用日常语言向它提问。它会查游戏数据并写明依据（技能等级、版本、数值来源），就像和一个熟悉 FGO 的朋友聊天一样。
      </div>

      <div class="help-section">
        <div class="help-section-title">我能帮你做什么</div>
        <ul>
          <li><strong>从者 / 礼装</strong> — 详情、按效果或职阶 / 属性 / 特性筛选、对比，国服与日服都能查</li>
          <li><strong>活动 / 卡池 / 素材</strong> — 当前活动、UP 卡池、素材去哪刷、满练要多少 QP</li>
          <li><strong>关卡与敌人</strong> — 冠位戴冠战、活动 90++ 等关卡的敌人与血量</li>
          <li><strong>计算</strong> — 宝具伤害能否打穿、首回合能否开宝具、编队能否 3T、羁绊与挂羁绊配队</li>
          <li><strong>配队推荐</strong> — 冠位戴冠战与活动最终本的社区通关队伍（Chaldea 共享队伍）</li>
          <li><strong>分享链接讲解</strong> — 贴一条 Chaldea 分享链接，按回合讲清楚怎么打</li>
          <li><strong>攻略与机制</strong> — 戴冠战打法思路、伤害公式等攻略问答</li>
        </ul>
      </div>

      <div class="help-section">
        <div class="help-section-title">试试这样问</div>
        <div class="help-examples">
          <span class="help-example-chip" data-query="哪些五星术阶能自充至少 30%？">五星术阶自充 ≥30%</span>
          <span class="help-example-chip" data-query="千子村正的技能">千子村正的技能</span>
          <span class="help-example-chip" data-query="村正加两个术阶斯卡蒂，首回合能开宝具吗">首回合能开宝具吗</span>
          <span class="help-example-chip" data-query="二宝千子村正打狂阶，宝具能打多少？">宝具能打多少</span>
          <span class="help-example-chip" data-query="冠位戴冠战剑阶怎么配队">戴冠战剑阶配队</span>
          <span class="help-example-chip" data-query="冠位戴冠战狂阶最终本的敌人">戴冠战狂阶敌人</span>
          <span class="help-example-chip" data-query="凤凰羽毛去哪刷">凤凰羽毛去哪刷</span>
          <span class="help-example-chip" data-query="戴冠战剑阶有什么打法思路">戴冠战打法思路</span>
        </div>
      </div>

      <div class="help-section">
        <div class="help-tips">
          <strong>小贴士</strong><br>
          · 用自然语言提问即可，不需要记住任何指令<br>
          · 可以同时组合多个条件，比如"五星 Caster 有自充"<br>
          · 可以接着上一句追问，比如「如果满树呢」「换成 5 宝呢」「有没有不用梅林的」<br>
          · 说"技能"或"宝具"可以精确限定搜索范围；默认按国服数据，说"日服"可查日服
        </div>
      </div>
    </div>
    <div class="help-modal-footer">
      <label class="help-dismiss-label">
        <input type="checkbox" id="help-dismiss-check"> 不再自动弹出
      </label>
      <span class="help-version">Laplace v1.0</span>
    </div>
  `;

  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  document.getElementById("help-close-btn").addEventListener("click", closeHelpModal);

  // 示例可点击 → 填入输入框并发送
  overlay.querySelectorAll(".help-example-chip").forEach(chip => {
    chip.addEventListener("click", () => {
      const query = chip.dataset.query;
      if (query) {
        chatInput.value = query;
        closeHelpModal();
        chatInput.focus();
      }
    });
  });
}

function openHelpModal() {
  document.getElementById("help-overlay").classList.add("visible");
}

function closeHelpModal() {
  document.getElementById("help-overlay").classList.remove("visible");
  // 如果勾选了"不再自动弹出"，记录到 localStorage
  const checkbox = document.getElementById("help-dismiss-check");
  if (checkbox && checkbox.checked) {
    localStorage.setItem(HELP_SHOWN_KEY, "1");
  }
}

function checkFirstVisitHelp() {
  if (!localStorage.getItem(HELP_SHOWN_KEY)) {
    openHelpModal();
  }
}

// Init on load
// === Support Modal ===
function initSupportModal() {
  const overlay = document.getElementById("support-overlay");
  const openBtn = document.getElementById("support-btn");
  const closeBtn = document.getElementById("support-close-btn");
  if (!overlay || !openBtn) return;

  const openSupportModal = () => overlay.showModal();
  const closeSupportModal = () => overlay.close();

  openBtn.addEventListener("click", openSupportModal);
  if (closeBtn) closeBtn.addEventListener("click", closeSupportModal);
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) closeSupportModal();
  });
  // Native dialog handles Escape, focus trapping and return to its opener.
}

document.addEventListener("DOMContentLoaded", () => {
  createHistoryPanel();
  createHelpModal();
  initSupportModal();
  // Inject welcome message dynamically
  if (chatMessages.querySelectorAll(".message").length === 0) {
    appendWelcomeMessage();
  }
  // 首次访问自动弹出使用说明
  checkFirstVisitHelp();
});

// === 导入 Chaldea 用户数据（ADR-038；仅后端开启新查询链路时显示）===
const importBtn = document.getElementById("import-btn");
const importFile = document.getElementById("import-file");

async function refreshImportState() {
  if (!importBtn) return;
  try {
    const res = await fetch(`/api/userdata/chaldea/status?session_id=${encodeURIComponent(currentSessionId)}`);
    if (!res.ok) return;
    const data = await res.json();
    importBtn.hidden = !data.enabled;
    importBtn.classList.toggle("imported", !!data.imported);
  } catch (_) {
    /* 静默：按钮保持隐藏 */
  }
}

if (importBtn && importFile) {
  importBtn.addEventListener("click", () => importFile.click());
  importFile.addEventListener("change", async () => {
    const file = importFile.files && importFile.files[0];
    importFile.value = "";
    if (!file) return;
    try {
      const res = await fetch(`/api/userdata/chaldea?session_id=${encodeURIComponent(currentSessionId)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: await file.arrayBuffer(),
      });
      const data = await res.json().catch(() => ({}));
      appendMessage("assistant", data.message || (res.ok ? "导入完成" : "导入失败，请稍后再试"), !res.ok);
      importBtn.classList.toggle("imported", !!data.ok);
    } catch (_) {
      appendMessage("assistant", "导入失败，请检查网络后重试", true);
    }
  });
  refreshImportState();
}
