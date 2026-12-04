const form = document.querySelector("#composer");
const prompt = document.querySelector("#prompt");
const command = document.querySelector("#command");
const send = document.querySelector("#send");
const welcome = document.querySelector("#welcome");
const messages = document.querySelector("#messages");
const scrollRegion = document.querySelector("#scroll-region");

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

async function api(path, {body, signal} = {}) {
  const options = {cache: "no-store", signal};
  if (body !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(new URL(`./api/${path}`, document.baseURI), options);
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error(`Home Assistant вернул HTTP ${response.status}. Переоткройте панель и повторите запрос.`);
  }
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function configDetails(title, config, open) {
  const details = element("details");
  details.open = open;
  details.append(element("summary", title), element("pre", JSON.stringify(config, null, 2)));
  return details;
}

function showDraft(draft, job) {
  const card = element("section", undefined, "draft");
  const kind = draft.kind === "automation" ? "автоматизация" : "сценарий";
  const action = draft.operation === "create" ? "Создание" : "Редактирование";
  card.append(element("h2", `${action} · ${kind}`), element("p", draft.key, "key"));
  if (draft.before) card.append(configDetails("Текущая конфигурация", draft.before, false));
  card.append(configDetails("Предлагаемая конфигурация", draft.after, true));
  const apply = element("button", "Сохранить в Home Assistant", "apply");
  const status = element("p", "", "save-status");
  status.setAttribute("role", "status");
  apply.type = "button";
  apply.addEventListener("click", async () => {
    apply.disabled = true;
    status.textContent = "Сохраняю…";
    try {
      await api(`chat/${job}/apply`, {body: {}});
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

document.querySelectorAll("[data-prompt]").forEach(button => {
  button.addEventListener("click", () => {
    prompt.value = button.dataset.prompt;
    prompt.focus();
  });
});

document.querySelector("#reset").addEventListener("click", () => {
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
  const displayed = task ? `${task}\n\n${text}` : text;
  const previous = history.slice(-12);
  addMessage("user", "Вы", displayed);
  const waiting = addMessage("assistant", "Codex", "Обрабатываю запрос…");
  prompt.value = "";
  send.disabled = true;
  const controller = new AbortController();
  activeRequest = controller;
  try {
    const {job} = await api("chat", {
      body: {command: task, prompt: text, history: previous},
      signal: controller.signal,
    });
    let data;
    do {
      await new Promise(resolve => setTimeout(resolve, 1000));
      data = await api(`chat/${job}`, {signal: controller.signal});
    } while (data.pending);
    waiting.text.textContent = data.answer;
    history = [...previous, {role: "user", text: displayed.slice(0, 8000)},
      {role: "assistant", text: data.answer.slice(0, 8000)}];
    if (data.draft) showDraft(data.draft, job);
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
