(() => {
  const byId = id => document.getElementById(id);
  const state = byId("share-state");
  const title = byId("share-state-title");
  const detail = byId("share-state-message");
  const transcript = byId("share-transcript");
  const scope = byId("share-scope");
  const copy = byId("share-copy");
  const copyStatus = byId("share-copy-status");
  const retry = byId("share-retry");
  const path = /^\/share\/([^/]+)$/.exec(location.pathname);
  const id = path?.[1] ?? (location.pathname === "/share.html" ? new URLSearchParams(location.search).get("id") : null);

  function showState(heading, message, canRetry = false) {
    title.textContent = heading;
    detail.textContent = message;
    detail.hidden = !message;
    state.hidden = false;
    retry.hidden = !canRetry;
  }

  async function load() {
    copy.hidden = true;
    scope.hidden = true;
    transcript.hidden = true;
    transcript.replaceChildren();
    copyStatus.textContent = "";
    if (!id || !/^[A-Za-z0-9_-]{22}$/.test(id)) {
      showState("无法打开分享", "请检查链接是否完整。");
      return;
    }
    showState("正在打开分享…", "");
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch(`/api/shares/${id}`, {
        method: "GET",
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        referrerPolicy: "no-referrer",
        signal: controller.signal,
      });
      if ([404, 410].includes(response.status)) {
        showState("分享链接已失效", "这条分享不存在，或已被取消。");
        return;
      }
      if (!response.ok) throw new Error("Share unavailable");
      const snapshot = await response.json();
      if (!window.ShareRender.validMessages(snapshot?.messages)) {
        showState("无法读取分享内容", "这条分享的内容不完整。", true);
        return;
      }
      transcript.append(window.ShareRender.renderMessages(snapshot.messages));
      scope.textContent = `${snapshot.messages.length} 条消息 · 只读记录`;
      scope.hidden = false;
      transcript.hidden = false;
      state.hidden = true;
      copy.hidden = false;
    } catch {
      showState("暂时无法打开分享", "请稍后重试。", true);
    } finally {
      clearTimeout(timeout);
    }
  }

  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(new URL(`/share/${id}`, location.origin).href);
      copyStatus.textContent = "链接已复制。";
    } catch {
      copyStatus.textContent = "未能复制，请从浏览器地址栏复制链接。";
    }
  });
  retry.addEventListener("click", load);
  window.addEventListener("pageshow", event => {
    if (event.persisted) load();
  });
  load();
})();
