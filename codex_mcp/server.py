"""Supervisor ingress chat and internal Home Assistant action bridge."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
from time import monotonic
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from login import Login
from runner import CodexError, run_codex

LOGGER = logging.getLogger(__name__)
WEB_DIR = Path(__file__).with_name("web")
SUPERVISOR_URL = "http://supervisor"
HA_URL = SUPERVISOR_URL + "/core/api"
KINDS = ("automation", "script")
MAX_JOBS = 24
JOB_LIFETIME = 30 * 60


class RequestError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass
class Job:
    owner: str
    task: asyncio.Task
    expires: float
    applied: bool = False


class Backend:
    def __init__(self, options, supervisor_token):
        self.options = options
        self.login = Login(options.get("openai_api_key", ""))
        self.active_asks = 0
        self.supervisor_token = supervisor_token
        self.jobs = {}
        self.slots = asyncio.Semaphore(2)
        self.write_lock = asyncio.Lock()

    async def core(self, path, method="GET", data=None, missing=False):
        if not self.supervisor_token:
            raise RequestError("Supervisor не передал токен доступа к Home Assistant.", 503)
        try:
            async with self.client.request(method, HA_URL + path, json=data) as response:
                if response.status == 404 and missing:
                    return None
                if response.status == 400 and method == "POST":
                    body = await response.json(content_type=None)
                    raise RequestError(body.get("message", "Home Assistant отклонил конфигурацию."), 422)
                if response.status in (401, 403):
                    raise RequestError("Supervisor не разрешил доступ к редактору Home Assistant.", 502)
                if response.status >= 400:
                    raise RequestError(f"Home Assistant вернул HTTP {response.status}.", 502)
                return await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            raise RequestError("Не удалось получить ответ от Home Assistant.", 502) from err

    @staticmethod
    def config_path(kind, key):
        return f"/config/{kind}/config/{quote(key, safe='')}"

    async def registry(self):
        try:
            async with asyncio.timeout(12), self.client.ws_connect(HA_URL + "/websocket") as ws:
                if (await ws.receive_json())["type"] != "auth_required":
                    raise RequestError("Не удалось подключиться к реестру Home Assistant.", 502)
                await ws.send_json({"type": "auth", "access_token": self.supervisor_token})
                if (await ws.receive_json())["type"] != "auth_ok":
                    raise RequestError("Supervisor не разрешил доступ к реестру Home Assistant.", 502)
                registries = []
                for index, name in enumerate(("entity", "device", "area"), start=1):
                    await ws.send_json({"id": index, "type": f"config/{name}_registry/list"})
                    result = await ws.receive_json()
                    if result.get("id") != index or not result.get("success"):
                        if name == "entity":
                            raise RequestError("Не удалось прочитать реестр сущностей Home Assistant.", 502)
                        registries.append([])
                    else:
                        registries.append(result["result"])
                return registries
        except (ClientError, TimeoutError, ValueError, TypeError, KeyError) as err:
            raise RequestError("Не удалось прочитать реестр Home Assistant.", 502) from err

    async def snapshot(self):
        states, registries = await asyncio.gather(self.core("/states"), self.registry())
        registry, devices, areas = registries
        device_areas = {device["id"]: device.get("area_id") for device in devices}
        area_names = {area["area_id"]: area["name"] for area in areas}
        entities = {
            state["entity_id"]: {
                "entity_id": state["entity_id"],
                "name": state["attributes"].get("friendly_name") or state["entity_id"],
            }
            for state in states
        }
        keys = {kind: set() for kind in KINDS}
        configs = {kind: {} for kind in KINDS}
        pending = []
        for entry in registry:
            entity_id = entry["entity_id"]
            kind = entity_id.partition(".")[0]
            item = entities.get(entity_id)
            if item is not None:
                area_id = entry.get("area_id") or device_areas.get(entry.get("device_id"))
                if area_id in area_names:
                    item["area"] = area_names[area_id]
            if kind not in KINDS or entry["platform"] != kind:
                continue
            key = entry["unique_id"]
            if not key:
                continue
            keys[kind].add(key)
            if item is None:
                item = {"entity_id": entity_id, "name": entry.get("name") or entry.get("original_name") or entity_id}
                entities[entity_id] = item
            pending.append((kind, key, item))

        async def load(kind, key, item):
            config = await self.core(self.config_path(kind, key), missing=True)
            if config is not None:
                configs[kind][key] = config
                item["config_key"] = key

        for start in range(0, len(pending), 8):
            await asyncio.gather(*(load(*item) for item in pending[start:start + 8]))
        return {"entities": list(entities.values()), "configs": configs, "keys": {k: sorted(v) for k, v in keys.items()}}

    @asynccontextmanager
    async def capacity(self):
        if self.slots.locked():
            raise RequestError("Codex занят. Повторите запрос через некоторое время.", 429)
        async with self.slots:
            yield

    async def ask(self, command, prompt, history=None, chat=False):
        async with self.capacity():
            async with self.login.lock:
                if not self.login.api_key and not self.login.signed_in:
                    raise CodexError("Откройте панель Codex и войдите через ChatGPT.")
                self.active_asks += 1
            try:
                snapshot = await self.snapshot() if chat else None
                return await run_codex(self.options, command, prompt, history, snapshot, self.login.home)
            finally:
                self.active_asks -= 1

    async def announce(self):
        if not self.supervisor_token:
            return
        payload = {"service": "codex_mcp", "config": {"token": self.options["bridge_token"]}}
        for delay in (0, 2, 5, 15, 30):
            await asyncio.sleep(delay)
            try:
                async with self.client.post(SUPERVISOR_URL + "/discovery", json=payload) as response:
                    if response.status == 200:
                        return
            except (ClientError, TimeoutError):
                pass
        LOGGER.warning("Supervisor did not accept Codex MCP discovery.")

    async def resources(self, app):
        headers = {"Authorization": f"Bearer {self.supervisor_token}"}
        async with ClientSession(headers=headers, timeout=ClientTimeout(total=12)) as self.client:
            discovery = asyncio.create_task(self.announce()) if self.options.get("bridge_token") else None
            try:
                yield
            finally:
                if discovery:
                    discovery.cancel()
                    await asyncio.gather(discovery, return_exceptions=True)
            await self.login.cancel()
            tasks = [job.task for job in self.jobs.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def fields(self, request):
        if request.content_type != "application/json":
            raise RequestError("Ожидался JSON.", 415)
        try:
            body = await request.json()
        except ValueError as err:
            raise RequestError("Некорректный JSON.") from err
        if not isinstance(body, dict):
            raise RequestError("Ожидался объект JSON.")
        command, prompt = body.get("command", ""), body.get("prompt")
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 8000:
            raise RequestError("Введите промпт длиной до 8000 символов.")
        if not isinstance(command, str) or len(command) > 500:
            raise RequestError("Команда должна содержать до 500 символов.")
        return body, command.strip(), prompt.strip()

    def ingress_user(self, request):
        user = request.headers.get("X-Remote-User-Id")
        if request.remote != "172.30.32.2" or not user:
            raise RequestError("Откройте Codex через боковое меню Home Assistant.", 403)
        return user

    async def auth(self, request):
        user = self.ingress_user(request)
        return web.json_response(self.login.status(user))

    async def change_auth(self, request):
        user = self.ingress_user(request)
        if request.content_type != "application/json":
            raise RequestError("Ожидался JSON.", 415)
        action = request.match_info["action"]
        async with self.login.lock:
            state = self.login.status(user)
            if action == "login":
                return web.json_response(self.login.start(user))
            if state["state"] == "pending":
                if not state["own_session"]:
                    raise RequestError("Вход уже запустил другой администратор.", 409)
                await self.login.cancel()
            elif state["state"] == "signed_in":
                if self.active_asks:
                    raise RequestError("Дождитесь завершения текущих запросов Codex.", 409)
                try:
                    if not await self.login.logout():
                        raise RequestError("Не удалось завершить сеанс ChatGPT.", 502)
                except (OSError, TimeoutError) as err:
                    raise RequestError("Не удалось завершить сеанс ChatGPT.", 502) from err
            return web.json_response(self.login.status(user))

    async def asset(self, request):
        self.ingress_user(request)
        name = request.match_info.get("name") or "index.html"
        return web.FileResponse(WEB_DIR / name, headers={"Cache-Control": "no-store"})

    def authorize_bridge(self, request):
        token = self.options.get("bridge_token", "")
        supplied = request.headers.get("Authorization", "").encode()
        if len(token) < 32 or not hmac.compare_digest(supplied, f"Bearer {token}".encode()):
            raise RequestError("Проверьте токен связи с дополнением.", 401)
    async def bridge_health(self, request):
        self.authorize_bridge(request)
        return web.json_response({"ready": True})

    async def bridge(self, request):
        self.authorize_bridge(request)
        _, command, prompt = await self.fields(request)
        return web.json_response(await self.ask(command, prompt))

    async def start(self, request):
        owner = self.ingress_user(request)
        body, command, prompt = await self.fields(request)
        auto_save = body.get("auto_save", False)
        if not isinstance(auto_save, bool):
            raise RequestError("Параметр автоматического сохранения должен быть логическим.")
        history = body.get("history", [])
        if not isinstance(history, list) or len(history) > 12 or any(
            not isinstance(turn, dict)
            or turn.get("role") not in ("user", "assistant")
            or not isinstance(turn.get("text"), str)
            or len(turn["text"]) > 8000
            for turn in history
        ):
            raise RequestError("История чата имеет неверный формат.")
        history = [{"role": turn["role"], "text": turn["text"]} for turn in history]

        now = monotonic()
        self.jobs = {
            key: job for key, job in self.jobs.items()
            if not job.task.done() or job.expires > now
        }
        if len(self.jobs) >= MAX_JOBS:
            oldest = next((key for key, job in self.jobs.items() if job.task.done()), None)
            if oldest is None:
                raise RequestError("Очередь чата заполнена.", 429)
            del self.jobs[oldest]
        key = secrets.token_urlsafe(24)
        task = asyncio.create_task(self.chat_result(command, prompt, history, auto_save))
        task.add_done_callback(self.observe_task)
        self.jobs[key] = Job(owner, task, now + JOB_LIFETIME)
        return web.json_response({"job": key}, status=202)

    async def chat_result(self, command, prompt, history, auto_save):
        result = await self.ask(command, prompt, history, chat=True)
        draft = result.get("draft")
        if auto_save and draft:
            async with self.write_lock:
                try:
                    await self.save_draft(draft)
                except RequestError as err:
                    result["save_error"] = str(err)
                else:
                    result["saved"] = True
        return result

    @staticmethod
    def observe_task(task):
        if not task.cancelled():
            task.exception()

    def find_job(self, request):
        owner = self.ingress_user(request)
        job = self.jobs.get(request.match_info["key"])
        if job is None or job.owner != owner or job.expires <= monotonic():
            raise RequestError("Запрос больше недоступен. Отправьте его снова.", 404)
        return job

    async def status(self, request):
        job = self.find_job(request)
        if not job.task.done():
            return web.json_response({"pending": True}, status=202)
        return web.json_response(job.task.result())

    async def apply(self, request):
        job = self.find_job(request)
        if request.content_type != "application/json":
            raise RequestError("Ожидался JSON.", 415)
        if not job.task.done():
            raise RequestError("Проект ещё не готов.", 409)
        result = job.task.result()
        async with self.write_lock:
            if not job.applied and not result.get("saved"):
                await self.save_draft(result.get("draft"))
                job.applied = True
        return web.json_response({"saved": True})

    async def save_draft(self, draft):
        if not draft:
            raise RequestError("В этом ответе нет проекта.")
        kind, key, config = draft["kind"], draft["key"], draft["after"]
        if (
            kind not in KINDS
            or not isinstance(config, dict)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
        ):
            raise RequestError("Недопустимый ключ или конфигурация.")
        path = self.config_path(kind, key)
        current = await self.core(path, missing=True)
        if current != draft["before"]:
            raise RequestError("Конфигурация изменилась. Подготовьте новый проект.", 409)
        await self.core(path, "POST", config)


@web.middleware
async def errors(request, handler):
    try:
        response = await handler(request)
    except RequestError as err:
        response = web.json_response({"error": str(err)}, status=err.status)
    except CodexError as err:
        response = web.json_response({"error": str(err)}, status=502)
    except web.HTTPException:
        raise
    except Exception:
        LOGGER.exception("Unexpected request failure")
        response = web.json_response({"error": "Внутренняя ошибка дополнения."}, status=500)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; base-uri 'none'; object-src 'none'; form-action 'none'"
    )
    return response


def create_app(backend):
    app = web.Application(middlewares=[errors], client_max_size=512 * 1024)
    app.cleanup_ctx.append(backend.resources)
    app.router.add_get("/", backend.asset)
    app.router.add_get(r"/{name:app\.js|style\.css}", backend.asset)
    app.router.add_get("/api/auth", backend.auth)
    app.router.add_post(r"/api/auth/{action:login|logout}", backend.change_auth)
    app.router.add_get("/api/health", backend.bridge_health)
    app.router.add_post("/api/ask", backend.bridge)
    app.router.add_post("/api/chat", backend.start)
    app.router.add_get("/api/chat/{key}", backend.status)
    app.router.add_post("/api/chat/{key}/apply", backend.apply)
    return app


def bridge_token(options, path):
    configured = options.get("bridge_token", "").strip()
    if len(configured) >= 32 and configured.isascii():
        return configured
    if path.exists():
        return path.read_text(encoding="ascii").strip()
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write(token)
    return token


if __name__ == "__main__":
    # Access URLs contain the ingress credential. Do not include them in application logs.
    options = json.loads(Path("/data/options.json").read_text(encoding="utf-8"))
    options["bridge_token"] = bridge_token(options, Path("/data/bridge_token"))
    backend = Backend(options, os.environ.get("SUPERVISOR_TOKEN", ""))
    logging.basicConfig(level=logging.INFO)
    web.run_app(create_app(backend), host="0.0.0.0", port=8099, access_log=None)
