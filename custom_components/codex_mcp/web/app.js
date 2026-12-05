const HISTORY_LIMIT = 20;

class CodexPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
  }

  set hass(value) {
    this.homeAssistant = value;
    if (value) this.onHassReady?.();

  }

  get hass() {
    return this.homeAssistant;
  }

  set narrow(value) {
    this.toggleAttribute("narrow", Boolean(value));
  }

  fitViewport = () => {
    const viewport = window.visualViewport;
    if (!viewport) return;
    const panelTop = Math.max(0, this.getBoundingClientRect().top - viewport.offsetTop);
    this.style.setProperty("--codex-viewport", `${Math.max(0, viewport.height - panelTop)}px`);
  };

  connectedCallback() {
    this.fitViewport();
    window.visualViewport?.addEventListener("resize", this.fitViewport);
    window.visualViewport?.addEventListener("scroll", this.fitViewport);
    this.load();
  }

  disconnectedCallback() {
    this.dispose?.();
    window.visualViewport?.removeEventListener("resize", this.fitViewport);
    window.visualViewport?.removeEventListener("scroll", this.fitViewport);
    this.loadController?.abort();
    this.shadowRoot.replaceChildren();
  }

  async load() {
    const controller = new AbortController();
    this.loadController = controller;
    const assets = new URL(".", import.meta.url);
    try {
      const response = await fetch(new URL("index.html", assets), {signal: controller.signal});
      if (!response.ok) throw new Error("Не удалось загрузить панель Codex.");
      const html = await response.text();
      if (controller.signal.aborted) return;
      const template = document.createElement("template");
      template.innerHTML = html;
      const style = document.createElement("link");
      style.rel = "stylesheet";
      style.href = new URL("style.css", assets);
      this.shadowRoot.replaceChildren(style, template.content);
      mount(this.shadowRoot, this);
    } catch (error) {
      if (!controller.signal.aborted) this.shadowRoot.textContent = error.message;
    }
  }
}

function mount(root, panel) {
  const form = root.querySelector("#composer");
  const prompt = root.querySelector("#prompt");
  const composerStatus = root.querySelector("#composer-status");
  const welcome = root.querySelector("#welcome");
  const messages = root.querySelector("#messages");
  const scrollRegion = root.querySelector("#scroll-region");

  const historyPanel = root.querySelector("#history-panel");
  const historyToggle = root.querySelector("#history-toggle");
  const chatSurface = root.querySelector("#chat-surface");
  let authenticated = false;
  const historyList = root.querySelector("#history-list");
  const historyScroll = root.querySelector("#history-scroll");
  const pinnedChats = root.querySelector("#pinned-chats");
  const pinnedList = root.querySelector("#pinned-list");
  const storageKey = panel.hass?.user?.id ? `codex-mcp:chats:v1:${panel.hass.user.id}` : null;
  let storageFailed = false;
  let conversations = [];
  let current = null;
  const requests = new Map();

  if (storageKey) {
    try {
      const stored = JSON.parse(localStorage.getItem(storageKey));
      if (Array.isArray(stored?.conversations)) {
        conversations = stored.conversations.filter(chat =>
          chat && typeof chat.id === "string" && typeof chat.title === "string" && Array.isArray(chat.turns)
        );
        trimHistory();
        current = conversations.find(chat => chat.id === stored.current) || null;
        if (conversations.length !== stored.conversations.length) persist();
      }
    } catch {
      storageFailed = true;
    }
  }

  function element(tag, value, className) {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = value;
    if (className) node.className = className;
    return node;
  }

  function scrollToLatest() {
    scrollRegion.scrollTop = scrollRegion.scrollHeight;
  }

  function addMessage(role, caption, value) {
    welcome.hidden = true;
    messages.hidden = false;
    const block = element("article", undefined, `message ${role}`);
    const text = element("p", value);
    block.append(element("b", caption), text);
    messages.append(block);
    return block;
  }

  function api(action, values = {}) {
    return panel.hass.callWS({type: "codex_mcp/request", action, ...values});
  }

  function normalized(value) {
    if (Array.isArray(value)) return value.map(normalized);
    if (value !== null && typeof value === "object") {
      return Object.fromEntries(Object.keys(value).sort().map(key => [key, normalized(value[key])]));
    }
    return value;
  }

  function apiError(error) {
    return error.body?.message || error.message || error.error || "Home Assistant отклонил изменение.";
  }

  async function saveDraft(draft, signal) {
    if (!["automation", "script"].includes(draft.kind) || !/^[A-Za-z0-9_-]{1,128}$/.test(draft.key)) {
      throw new Error("Недопустимый ключ конфигурации.");
    }
    const path = `config/${draft.kind}/config/${encodeURIComponent(draft.key)}`;
    let current = null;
    try {
      current = await panel.hass.callApi("GET", path);
    } catch (error) {
      if ((error.status_code ?? error.status) !== 404) throw new Error(apiError(error));
    }
    if (JSON.stringify(normalized(current)) !== JSON.stringify(normalized(draft.before))) {
      throw new Error("Конфигурация изменилась. Подготовьте новый проект.");
    }
    signal?.throwIfAborted();
    try {
      await panel.hass.callApi("POST", path, draft.after);
    } catch (error) {
      throw new Error(apiError(error));
    }
  }

  function configDetails(title, config, open) {
    const details = element("details");
    details.open = open;
    details.append(element("summary", title), element("pre", JSON.stringify(config, null, 2)));
    return details;
  }

  function renderDraft(turn) {
    const {draft, saved, saveError} = turn;
    const card = element("section", undefined, "draft");
    const kind = draft.kind === "automation" ? "автоматизация" : "сценарий";
    const action = draft.operation === "create" ? "Создание" : "Редактирование";
    card.append(element("h2", `${action} · ${kind}`), element("p", draft.key, "key"));
    if (draft.before) card.append(configDetails("Текущая конфигурация", draft.before, false));
    card.append(configDetails("Предлагаемая конфигурация", draft.after, true));
    const apply = element("button", "Сохранить в Home Assistant", "apply");
    const status = element("p", "", "save-status");
    status.setAttribute("role", "status");
    if (saved) {
      apply.disabled = true;
      apply.textContent = turn.savedAutomatically ? "Сохранено автоматически" : "Сохранено";
      status.textContent = "Home Assistant принял конфигурацию.";
    } else if (saveError) {
      status.textContent = saveError;
    }
    apply.type = "button";
    apply.addEventListener("click", async () => {
      apply.disabled = true;
      status.textContent = "Сохраняю…";
      try {
        await saveDraft(draft);
        turn.saved = true;
        delete turn.saveError;
        persist();
        apply.textContent = "Сохранено";
        status.textContent = "Home Assistant принял конфигурацию.";
      } catch (error) {
        turn.saveError = error.message;
        persist();
        status.textContent = error.message;
        apply.disabled = false;
      }
    });
    card.append(apply, status);
    return card;
  }

  function draftStore() {
    const userId = panel.hass?.user?.id;
    if (!userId) return null;
    const key = `codex-mcp:drafts:v1:${userId}`;
    const cookieName = "codex_mcp_draft_session";
    const readSession = () => document.cookie.split("; ")
      .find(item => item.startsWith(`${cookieName}=`))?.slice(cookieName.length + 1);
    let session = readSession();
    if (!session) {
      session = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        byte => byte.toString(16).padStart(2, "0")).join("");
      const secure = location.protocol === "https:" ? "; Secure" : "";
      document.cookie = `${cookieName}=${session}; Path=/; SameSite=Strict${secure}`;
      if (readSession() !== session) session = undefined;
    }
    const storage = session ? localStorage : sessionStorage;
    const stored = JSON.parse(storage.getItem(key));
    const drafts = stored?.session === session ? stored?.drafts : {};
    if (stored && stored.session !== session) storage.removeItem(key);
    return {key, session, storage, drafts: drafts || {}};
  }

  function saveInputDraft(chat, text) {
    try {
      const store = draftStore();
      if (!store) return;
      const {key, session, storage, drafts} = store;
      const id = chat?.id ?? "new";
      if (text) drafts[id] = text;
      else delete drafts[id];
      if (Object.keys(drafts).length) storage.setItem(key, JSON.stringify({session, drafts}));
      else storage.removeItem(key);
    } catch {
      // Storage can be unavailable in a restricted browser session.
    }
  }

  function restoreInputDraft() {
    try {
      prompt.value = draftStore()?.drafts[current?.id ?? "new"] ?? "";
    } catch {
      prompt.value = "";
    }
  }

  prompt.addEventListener("input", () => saveInputDraft(current, prompt.value));

  root.querySelectorAll("[data-prompt]").forEach(button => {
    button.addEventListener("click", () => {
      prompt.value = button.dataset.prompt;
      saveInputDraft(current, prompt.value);
      prompt.focus();
    });
  });

  function persist() {
    if (!storageKey) return;
    try {
      localStorage.setItem(storageKey, JSON.stringify({current: current?.id, conversations}));
      storageFailed = false;
    } catch {
      storageFailed = true;
    }
  }

  function renderChat() {
    messages.replaceChildren();
    const turns = current?.turns || [];
    messages.hidden = turns.length === 0;
    welcome.hidden = !messages.hidden;
    for (const turn of turns) {
      addMessage("user", "Вы", turn.question);
      let response;
      if (turn.answer !== undefined) {
        response = addMessage("assistant", "Codex", turn.answer);
        if (turn.actions?.length) {
          const labels = {completed: "выполнено", error: "ошибка", unconfirmed: "не подтверждено"};
          const items = turn.actions.map(action => `${action.service} — ${labels[action.status] || labels.unconfirmed}`);
          response.append(element("p", items.join(" · "), "save-status"));
        }
        if (turn.draft) response.append(renderDraft(turn));
      } else if (turn.cancelled) {
        response = addMessage("assistant", "Codex", "Запрос отменён.");
      } else if (turn.error) {
        addMessage("assistant error", "Codex", turn.error);
      } else if (requests.get(current.id)?.turn === turn) {
        const pending = addMessage("assistant", "Codex", "Обрабатываю запрос…");
        const indicator = element("span", undefined, "pending-spinner");
        indicator.setAttribute("aria-hidden", "true");
        pending.querySelector("p").append(indicator);
      } else {
        addMessage("assistant error", "Codex", "Запрос прерван. Отправьте его ещё раз.");
      }
      if (turn.cancelled && turn === turns.at(-1)) {
        const retry = element("button", "Повторить запрос", "quiet retry-request");
        retry.type = "button";
        retry.addEventListener("click", () => submitRequest(turn.question, turn));
        response.append(retry);
      }
    }
    scrollToLatest();
  }

  function lastUsed(chat) {
    return chat.lastUsed || chat.updated || 0;
  }

  function trimHistory() {
    conversations.sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)) || lastUsed(b) - lastUsed(a));
    const excess = conversations.splice(HISTORY_LIMIT);
    for (const chat of excess) {
      cancelRequest(chat.id);
      saveInputDraft(chat, "");
    }
  }

  let openHistoryActions;

  function closeHistoryActions(restoreFocus = false) {
    if (!openHistoryActions) return;
    const {actions, trigger} = openHistoryActions;
    openHistoryActions = undefined;
    actions.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    if (restoreFocus) trigger.focus();
  }

  function positionHistoryActions() {
    if (!openHistoryActions) return;
    const {actions, trigger} = openHistoryActions;
    const anchor = trigger.getBoundingClientRect();
    const list = historyScroll.getBoundingClientRect();
    if (anchor.bottom <= list.top || anchor.top >= list.bottom) {
      closeHistoryActions();
      return;
    }
    const drawer = historyPanel.getBoundingClientRect();
    const viewport = window.visualViewport;
    const bottom = Math.min(drawer.bottom, viewport ? viewport.offsetTop + viewport.height : window.innerHeight);
    const top = Math.max(drawer.top, viewport?.offsetTop ?? 0) + 8;
    actions.style.maxHeight = `${Math.max(0, bottom - top - 8)}px`;
    const menu = actions.getBoundingClientRect();
    const left = Math.max(drawer.left + 8, Math.min(anchor.right, drawer.right - 8) - menu.width);
    const below = anchor.bottom + 4;
    const preferredTop = below + menu.height <= bottom - 8 ? below : anchor.top - menu.height - 4;
    actions.style.left = `${left}px`;
    actions.style.top = `${Math.max(top, Math.min(preferredTop, bottom - menu.height - 8))}px`;
  }

  function renderHistory() {
    closeHistoryActions();
    historyList.replaceChildren();
    pinnedList.replaceChildren();
    pinnedChats.hidden = !conversations.some(chat => chat.pinned);
    if (storageFailed) historyList.append(element("p", "Браузер не сохранил историю."));
    if (!conversations.some(chat => !chat.pinned)) historyList.append(element("p", "Нет недавних чатов.", "history-empty"));
    for (const chat of conversations) {
      const button = element("button", undefined, "history-item");
      button.type = "button";
      if (chat === current) button.setAttribute("aria-current", "true");
      button.textContent = chat.title;
      button.title = chat.title;
      button.addEventListener("click", () => {
        selectChat(chat);
        closeDrawer();
      });
      const row = element("div", undefined, "history-row");
      const trigger = element("button", "⋯", "history-more");
      trigger.type = "button";
      trigger.setAttribute("aria-label", `Действия чата «${chat.title}»`);
      trigger.setAttribute("aria-expanded", "false");
      const actions = element("div", undefined, "history-actions");
      actions.hidden = true;
      trigger.addEventListener("click", () => {
        const wasOpen = openHistoryActions?.trigger === trigger;
        closeHistoryActions();
        if (wasOpen) return;
        openHistoryActions = {actions, trigger};
        trigger.setAttribute("aria-expanded", "true");
        actions.hidden = false;
        positionHistoryActions();
      });
      const pin = element("button", chat.pinned ? "Открепить" : "Закрепить", "quiet");
      pin.type = "button";
      pin.setAttribute("aria-pressed", String(Boolean(chat.pinned)));
      pin.addEventListener("click", () => {
        chat.pinned = !chat.pinned;
        trimHistory();
        persist();
        renderHistory();
      });
      const remove = element("button", "Удалить", "quiet history-remove");
      remove.type = "button";
      remove.setAttribute("aria-label", `Удалить чат «${chat.title}»`);
      remove.addEventListener("click", () => {
        if (!window.confirm(`Удалить чат «${chat.title}»?`)) return;
        cancelRequest(chat.id);
        saveInputDraft(chat, "");
        conversations = conversations.filter(item => item !== chat);
        if (current === chat) selectChat(null);
        else persist();
        renderHistory();
      });
      actions.append(pin, remove);
      row.append(button, trigger, actions);
      (chat.pinned ? pinnedList : historyList).append(row);
    }
  }

  function selectChat(chat) {
    current = chat;
    if (chat) {
      chat.lastUsed = Date.now();
      trimHistory();
    }
    restoreInputDraft();
    composerStatus.hidden = true;
    persist();
    renderChat();
  }

  root.querySelector("#ha-menu").addEventListener("click", event => {
    event.currentTarget.dispatchEvent(new CustomEvent("hass-toggle-menu", {bubbles: true, composed: true}));
  });

  const drawerKey = "codexMcpDrawer";
  let touchStart;

  function closeDrawer() {
    if (!historyPanel.open) return;
    historyPanel.close();
    if (window.history.state?.[drawerKey]) window.history.back();
  }

  function onNavigation() {
    if (!window.history.state?.[drawerKey] && historyPanel.open) historyPanel.close();
  }

  window.addEventListener("popstate", onNavigation);

  historyToggle.addEventListener("click", () => {
    if (!authenticated || historyPanel.open) return;
    renderHistory();
    if (!window.history.state?.[drawerKey]) {
      window.history.pushState({...window.history.state, [drawerKey]: true}, "");
    }
    historyPanel.showModal();
    historyToggle.setAttribute("aria-expanded", "true");
  });
  root.querySelector("#history-close").addEventListener("click", closeDrawer);
  historyPanel.addEventListener("close", () => {
    closeHistoryActions();
    historyToggle.setAttribute("aria-expanded", "false");
  });
  historyScroll.addEventListener("scroll", positionHistoryActions, {passive: true});
  window.visualViewport?.addEventListener("resize", positionHistoryActions);
  historyPanel.addEventListener("pointerdown", event => {
    if (openHistoryActions && !event.target.closest(".history-more, .history-actions")) closeHistoryActions();
  });
  historyPanel.addEventListener("cancel", event => {
    event.preventDefault();
    if (openHistoryActions) closeHistoryActions(true);
    else closeDrawer();
  });
  historyPanel.addEventListener("click", event => {
    if (event.target !== historyPanel) return;
    const rect = historyPanel.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right) closeDrawer();
  });
  historyPanel.addEventListener("touchstart", event => {
    touchStart = event.touches.length === 1 ? event.touches[0] : undefined;
  }, {passive: true});
  historyPanel.addEventListener("touchcancel", () => { touchStart = undefined; });
  historyPanel.addEventListener("touchend", event => {
    const start = touchStart;
    const end = event.changedTouches[0];
    touchStart = undefined;
    if (!start || !end) return;
    const horizontal = end.clientX - start.clientX;
    if (horizontal > 60 && horizontal > 1.5 * Math.abs(end.clientY - start.clientY)) closeDrawer();
  }, {passive: true});

  root.querySelector("#reset").addEventListener("click", () => {
    selectChat(null);
    closeDrawer();
    prompt.focus();
  });

  function cancelRequest(chatId) {
    const request = requests.get(chatId);
    if (!request) return;
    requests.delete(chatId);
    request.turn.cancelled = true;
    request.controller.abort();
    if (request.job) void api("cancel", {job: request.job}).catch(() => {});
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    void submitRequest(prompt.value.trim());
  });

  async function submitRequest(text, retryTurn) {
    if (!authenticated || !text) return;
    if (retryTurn && current?.turns.at(-1) !== retryTurn) return;
    if (!current && conversations.length >= HISTORY_LIMIT && conversations.every(chat => chat.pinned)) {
      composerStatus.textContent = "Закреплены все 20 чатов. Открепите или удалите один, чтобы начать новый.";
      composerStatus.hidden = false;
      return;
    }
    composerStatus.hidden = true;
    const chat = current || {
      id: globalThis.crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`,
      title: text.replace(/\s+/g, " ").slice(0, 100),
      turns: [],
    };
    for (const chatId of requests.keys()) cancelRequest(chatId);
    const previous = chat.turns.filter(turn => typeof turn.answer === "string" && !turn.cancelled && !turn.failed && !turn.saveError).slice(-6)
      .flatMap(turn => [{role: "user", text: turn.question.slice(0, 8000)},
        {role: "assistant", text: turn.answer.slice(0, 8000)}]);
    const turn = {question: text};
    if (retryTurn) chat.turns[chat.turns.length - 1] = turn;
    else chat.turns = [...chat.turns.slice(-29), turn];
    chat.updated = Date.now();
    chat.lastUsed = chat.updated;
    conversations = [chat, ...conversations.filter(item => item !== chat)];
    trimHistory();
    if (!retryTurn) {
      saveInputDraft(current, "");
      prompt.value = "";
    }
    current = chat;
    const controller = new AbortController();
    const request = {controller, turn};
    requests.set(chat.id, request);
    persist();
    renderChat();
    try {
      const {job} = await api("chat", {prompt: text, history: previous, allow_control: true});
      request.job = job;
      if (controller.signal.aborted) {
        void api("cancel", {job}).catch(() => {});
        return;
      }
      let data;
      do {
        await new Promise(resolve => setTimeout(resolve, 1000));
        if (controller.signal.aborted) return;
        data = await api("result", {job});
      } while (data.pending);
      if (controller.signal.aborted) return;
      if (data.cancelled) {
        turn.cancelled = true;
        return;
      }
      turn.answer = data.answer;
      turn.actions = data.actions;
      turn.failed = data.failed;
      if (data.draft) {
        turn.draft = data.draft;
        try {
          await saveDraft(data.draft, controller.signal);
          turn.saved = true;
          turn.savedAutomatically = true;
        } catch (error) {
          if (!controller.signal.aborted) turn.saveError = error.message;
        }
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      turn.error = error.message;
      if (request.job) void api("cancel", {job: request.job}).catch(() => {});
    } finally {
      if (requests.get(chat.id) === request) requests.delete(chat.id);
      if (!controller.signal.aborted) {
        persist();
        if (current === chat) renderChat();
        if (historyPanel.open) renderHistory();
      }
    }
  }

  renderChat();

  const logout = root.querySelector("#logout");
  const logoutStatus = root.querySelector("#logout-status");
  const authPanel = root.querySelector("#auth-panel");
  const authStatus = root.querySelector("#auth-status");
  const authAction = root.querySelector("#auth-action");
  const deviceStep = root.querySelector("#device-step");
  const deviceCode = root.querySelector("#device-code");
  let authTimer;
  let authActionName;
  let authRequest = 0;

  panel.dispose = () => {
    for (const chatId of requests.keys()) cancelRequest(chatId);
    persist();
    clearTimeout(authTimer);
    ++authRequest;
    panel.onHassReady = undefined;
    window.removeEventListener("popstate", onNavigation);
    window.visualViewport?.removeEventListener("resize", positionHistoryActions);
  };

  function showAuth(state) {
    deviceStep.hidden = !state.code;
    deviceCode.textContent = state.code || "";
    let label;
    authActionName = undefined;
    const wasAuthenticated = authenticated;
    authenticated = state.state === "signed_in" || state.state === "api_key";
    authPanel.hidden = authenticated;
    chatSurface.hidden = !authenticated;
    historyToggle.hidden = !authenticated;
    logout.hidden = state.state !== "signed_in";
    if (authenticated) {
      logoutStatus.hidden = true;
      if (!wasAuthenticated) {
        restoreInputDraft();
        renderChat();
      }
    } else if (state.state === "pending") {
      authStatus.textContent = state.own_session
        ? (state.code ? "Ожидаю подтверждения входа…" : "Запрашиваю код устройства…")
        : "Другой администратор уже выполняет вход.";
      if (state.own_session) {
        label = "Отменить вход";
        authActionName = "logout";
      }
    } else {
      authStatus.textContent = state.error || "Войдите через ChatGPT, чтобы начать работу с Codex.";
      label = "Войти через ChatGPT";
      authActionName = "login";
    }
    if (wasAuthenticated && !authenticated) closeDrawer();
    authAction.hidden = !label;
    authAction.textContent = label || "";
    clearTimeout(authTimer);
    if (state.state === "pending" && panel.isConnected && !authPanel.hidden) {
      authTimer = setTimeout(refreshAuth, 1500);
    }
  }

  async function refreshAuth(action) {
    const request = ++authRequest;
    clearTimeout(authTimer);
    try {
      const state = await api(action || "status");
      if (request === authRequest) showAuth(state);
    } catch (error) {
      if (request !== authRequest) return;
      if (authenticated) {
        logoutStatus.hidden = false;
        logoutStatus.textContent = error.message;
      } else {
        authStatus.textContent = error.message;
        if (!action) {
          authAction.hidden = false;
          authAction.textContent = "Проверить подключение";
        }
      }
    }
  }

  logout.addEventListener("click", async () => {
    logout.disabled = true;
    try {
      await refreshAuth("logout");
    } finally {
      logout.disabled = false;
    }
  });

  if (panel.hass) refreshAuth();
  else panel.onHassReady = () => {
    panel.onHassReady = undefined;
    refreshAuth();
  };

  authAction.addEventListener("click", async () => {
    authAction.disabled = true;
    if (authActionName === "login") authStatus.textContent = "Подготавливаю Codex и запрашиваю код…";
    try {
      await refreshAuth(authActionName);
    } finally {
      authAction.disabled = false;
    }
  });
}

if (!customElements.get("codex-mcp-panel")) customElements.define("codex-mcp-panel", CodexPanel);
