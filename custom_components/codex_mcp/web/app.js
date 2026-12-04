class CodexPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
  }

  set hass(value) {
    this.homeAssistant = value;
    const menu = this.shadowRoot.querySelector("hass-toggle-menu");
    if (menu) menu.hass = value;
  }

  get hass() {
    return this.homeAssistant;
  }

  set narrow(value) {
    this.toggleAttribute("narrow", Boolean(value));
  }

  connectedCallback() {
    this.load();
  }

  disconnectedCallback() {
    this.dispose?.();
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
      this.hass = this.homeAssistant;
      mount(this.shadowRoot, this);
    } catch (error) {
      if (!controller.signal.aborted) this.shadowRoot.textContent = error.message;
    }
  }
}

function mount(root, panel) {
  const form = root.querySelector("#composer");
  const prompt = root.querySelector("#prompt");
  const command = root.querySelector("#command");
  const send = root.querySelector("#send");
  const autoSave = root.querySelector("#auto-save");
  const welcome = root.querySelector("#welcome");
  const messages = root.querySelector("#messages");
  const scrollRegion = root.querySelector("#scroll-region");

  let history = [];
  let activeRequest;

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
    scrollToLatest();
    return {block, text};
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

  function showDraft(draft, saved, saveError) {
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
      apply.textContent = "Сохранено автоматически";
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
        apply.textContent = "Сохранено";
        status.textContent = "Home Assistant принял конфигурацию.";
      } catch (error) {
        status.textContent = error.message;
        apply.disabled = false;
      }
    });
    card.append(apply, status);
    messages.append(card);
    scrollToLatest();
  }

  root.querySelectorAll("[data-prompt]").forEach(button => {
    button.addEventListener("click", () => {
      prompt.value = button.dataset.prompt;
      prompt.focus();
    });
  });

  root.querySelector("#reset").addEventListener("click", () => {
    activeRequest?.abort();
    activeRequest = undefined;
    history = [];
    messages.replaceChildren();
    messages.hidden = true;
    welcome.hidden = false;
    form.reset();
    send.disabled = false;
    prompt.focus();
  });

  form.addEventListener("submit", async event => {
    event.preventDefault();
    const text = prompt.value.trim();
    if (activeRequest || !text) return;
    const task = command.value.trim();
    const saveAutomatically = autoSave.checked;
    autoSave.checked = false;
    const displayed = task ? `${task}\n\n${text}` : text;
    const previous = history.slice(-12);
    addMessage("user", "Вы", displayed);
    const waiting = addMessage("assistant", "Codex", "Обрабатываю запрос…");
    prompt.value = "";
    send.disabled = true;
    const controller = new AbortController();
    activeRequest = controller;
    try {
      const {job} = await api("chat", {command: task, prompt: text, history: previous});
      let data;
      do {
        await new Promise(resolve => setTimeout(resolve, 1000));
        if (controller.signal.aborted) return;
        data = await api("result", {job});
      } while (data.pending);
      if (controller.signal.aborted) return;
      waiting.text.textContent = data.answer;
      history = [...previous, {role: "user", text: displayed.slice(0, 8000)},
        {role: "assistant", text: data.answer.slice(0, 8000)}];
      if (data.draft) {
        let saved = false;
        let saveError;
        if (saveAutomatically) {
          try {
            await saveDraft(data.draft);
            saved = true;
          } catch (error) {
            saveError = error.message;
          }
        }
        if (!controller.signal.aborted) showDraft(data.draft, saved, saveError);
      }
      scrollToLatest();
    } catch (error) {
      if (controller.signal.aborted) return;
      waiting.block.classList.add("error");
      waiting.text.textContent = error.message;
      if (!prompt.value) prompt.value = text;
    } finally {
      if (activeRequest === controller) {
        activeRequest = undefined;
        send.disabled = false;
      }
    }
  });

  const account = root.querySelector("#account");
  const authPanel = root.querySelector("#auth-panel");
  const authStatus = root.querySelector("#auth-status");
  const authAction = root.querySelector("#auth-action");
  const deviceStep = root.querySelector("#device-step");
  const deviceCode = root.querySelector("#device-code");
  let authTimer;
  let authActionName;
  let authRequest = 0;

  panel.dispose = () => {
    activeRequest?.abort();
    clearTimeout(authTimer);
    ++authRequest;
  };

  function showAuth(state) {
    deviceStep.hidden = !state.code;
    deviceCode.textContent = state.code || "";
    let label;
    authActionName = undefined;
    if (state.state === "signed_in") {
      authStatus.textContent = "Аккаунт ChatGPT подключён.";
      label = "Выйти";
      authActionName = "logout";
    } else if (state.state === "api_key") {
      authStatus.textContent = "Codex использует API-ключ из настроек интеграции.";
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
      if (request === authRequest) authStatus.textContent = error.message;
    }
  }

  account.addEventListener("click", () => {
    authPanel.hidden = !authPanel.hidden;
    account.setAttribute("aria-expanded", String(!authPanel.hidden));
    if (authPanel.hidden) clearTimeout(authTimer);
    else {
      scrollRegion.scrollTop = 0;
      refreshAuth();
    }
  });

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
