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
  const send = root.querySelector("#send");
  const welcome = root.querySelector("#welcome");
  const messages = root.querySelector("#messages");
  const scrollRegion = root.querySelector("#scroll-region");

  const historyPanel = root.querySelector("#history-panel");
  const historyToggle = root.querySelector("#history-toggle");
  const footer = root.querySelector("#chat-footer");
  let authenticated = false;
  const historyList = root.querySelector("#history-list");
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
          typeof chat.id === "string" && typeof chat.title === "string" && Array.isArray(chat.turns)
        ).slice(0, 25);
        current = conversations.find(chat => chat.id === stored.current) || null;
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

  async function saveDraft(draft) {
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

  function showDraft(turn) {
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
    messages.append(card);
  }

  root.querySelectorAll("[data-prompt]").forEach(button => {
    button.addEventListener("click", () => {
      prompt.value = button.dataset.prompt;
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
    send.disabled = Boolean(current && requests.has(current.id));
    for (const turn of turns) {
      addMessage("user", "Вы", turn.question);
      if (turn.answer !== undefined) {
        addMessage("assistant", "Codex", turn.answer);
        if (turn.actions?.length) {
          const labels = {completed: "выполнено", error: "ошибка", unconfirmed: "не подтверждено"};
          const items = turn.actions.map(action => `${action.service} — ${labels[action.status] || labels.unconfirmed}`);
          messages.append(element("p", items.join(" · "), "save-status"));
        }
        if (turn.draft) showDraft(turn);
      } else if (turn.error) {
        addMessage("assistant error", "Codex", turn.error);
      } else if (requests.has(current.id)) {
        addMessage("assistant", "Codex", "Обрабатываю запрос…");
      } else {
        addMessage("assistant error", "Codex", "Запрос прерван. Отправьте его ещё раз.");
      }
    }
    scrollToLatest();
  }

  function renderHistory() {
    historyList.replaceChildren();
    if (storageFailed) historyList.append(element("p", "Браузер не сохранил историю."));
    if (!conversations.length) historyList.append(element("p", "Здесь появятся ваши чаты."));
    for (const chat of conversations) {
      const button = element("button", undefined, "history-item");
      button.type = "button";
      if (chat === current) button.setAttribute("aria-current", "true");
      const updated = new Date(chat.updated).toLocaleString(undefined, {
        day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
      });
      button.append(element("span", chat.title), element("small", updated));
      button.addEventListener("click", () => {
        selectChat(chat);
        closeDrawer();
      });
      historyList.append(button);
    }
  }

  function selectChat(chat) {
    current = chat;
    form.reset();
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
  historyPanel.addEventListener("close", () => historyToggle.setAttribute("aria-expanded", "false"));
  historyPanel.addEventListener("cancel", event => {
    event.preventDefault();
    closeDrawer();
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

  form.addEventListener("submit", async event => {
    event.preventDefault();
    const text = prompt.value.trim();
    if (!authenticated || !text || (current && requests.has(current.id))) return;
    const chat = current || {
      id: globalThis.crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`,
      title: text.replace(/\s+/g, " ").slice(0, 100),
      turns: [],
    };
    const previous = chat.turns.filter(turn => typeof turn.answer === "string").slice(-6)
      .flatMap(turn => [{role: "user", text: turn.question.slice(0, 8000)},
        {role: "assistant", text: turn.answer.slice(0, 8000)}]);
    const turn = {question: text};
    chat.turns = [...chat.turns.slice(-29), turn];
    chat.updated = Date.now();
    conversations = [chat, ...conversations.filter(item => item !== chat)].slice(0, 25);
    current = chat;
    prompt.value = "";
    const controller = new AbortController();
    requests.set(chat.id, controller);
    persist();
    renderChat();
    try {
      const {job} = await api("chat", {prompt: text, history: previous, allow_control: true});
      let data;
      do {
        await new Promise(resolve => setTimeout(resolve, 1000));
        if (controller.signal.aborted) return;
        data = await api("result", {job});
      } while (data.pending);
      if (controller.signal.aborted) return;
      turn.answer = data.answer;
      turn.actions = data.actions;
      if (data.draft) {
        turn.draft = data.draft;
        try {
          await saveDraft(data.draft);
          turn.saved = true;
          turn.savedAutomatically = true;
        } catch (error) {
          turn.saveError = error.message;
        }
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      turn.error = error.message;
      if (current === chat && !prompt.value) prompt.value = text;
    } finally {
      requests.delete(chat.id);
      if (!controller.signal.aborted) {
        persist();
        if (current === chat) renderChat();
        if (historyPanel.open) renderHistory();
      }
    }
  });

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
    for (const controller of requests.values()) controller.abort();
    clearTimeout(authTimer);
    ++authRequest;
    panel.onHassReady = undefined;
    window.removeEventListener("popstate", onNavigation);
  };

  function showAuth(state) {
    deviceStep.hidden = !state.code;
    deviceCode.textContent = state.code || "";
    let label;
    authActionName = undefined;
    const wasAuthenticated = authenticated;
    authenticated = state.state === "signed_in" || state.state === "api_key";
    authPanel.hidden = authenticated;
    scrollRegion.hidden = !authenticated;
    footer.hidden = !authenticated;
    historyToggle.hidden = !authenticated;
    logout.hidden = state.state !== "signed_in";
    if (authenticated) {
      logoutStatus.hidden = true;
      if (!wasAuthenticated) renderChat();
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
