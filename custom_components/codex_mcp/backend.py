"""Native Home Assistant inventory and Codex request lifecycle."""

import asyncio
import json
from pathlib import Path
import secrets
from time import monotonic

from homeassistant.core import Context
from homeassistant.config import AUTOMATION_CONFIG_PATH, SCRIPT_CONFIG_PATH
from homeassistant.helpers import area_registry, device_registry, entity_registry
from homeassistant.helpers.json import json_dumps
from homeassistant.helpers.storage import Store
from homeassistant.util.yaml import load_yaml

from .binary import Binary, InstallError
from .control import Control
from .login import Login
from .runner import CodexError, run_codex

JOB_LIFETIME = 1800
MAX_JOBS = 24
MAX_SCRIPT_REQUESTS = 100
MAX_CONTEXT_MESSAGES = 12


def read_editable(automation_file, script_file):
    automations = load_yaml(str(automation_file)) if automation_file.is_file() else []
    scripts = load_yaml(str(script_file)) if script_file.is_file() else {}
    values = {"automation": {}, "script": {}}
    if isinstance(automations, list):
        for item in automations:
            if isinstance(item, dict) and item.get("id") is not None:
                values["automation"][str(item["id"])] = item
    if isinstance(scripts, dict):
        values["script"] = {key: item for key, item in scripts.items() if isinstance(key, str) and isinstance(item, dict)}
    return json.loads(json_dumps(values))


class Backend:
    def __init__(self, hass, entry):
        self.hass = hass
        storage = Path(hass.config.path(".storage", "codex_mcp"))
        self.binary = Binary(storage)
        self.options = dict(entry.options)
        self.login = Login(self.options.get("openai_api_key", ""), storage / "account", self.binary.path)
        self.jobs = {}
        self.script_tasks = {}
        self.script_store = Store(hass, 1, "codex_mcp.request_history", private=True, atomic_writes=True)
        self.script_records = None
        self.script_store_lock = asyncio.Lock()
        self.active_asks = 0
        self.slots = asyncio.Semaphore(2)

    async def snapshot(self):
        hass = self.hass
        configs = await hass.async_add_executor_job(
            read_editable, Path(hass.config.path(AUTOMATION_CONFIG_PATH)),
            Path(hass.config.path(SCRIPT_CONFIG_PATH)),
        )
        areas = area_registry.async_get(hass)
        devices = device_registry.async_get(hass)
        entities = entity_registry.async_get(hass)
        inventory = {}
        for state in hass.states.async_all():
            item = {"entity_id": state.entity_id, "name": state.name}
            entry = entities.async_get(state.entity_id)
            if entry:
                device = devices.async_get(entry.device_id) if entry.device_id else None
                room = entry.area_id or (device.area_id if device else None)
                if room and (area := areas.async_get_area(room)):
                    item["area"] = area.name
            inventory[state.entity_id] = item
        for entry in entities.entities.values():
            kind = entry.domain
            if kind not in configs or entry.platform != kind or entry.unique_id not in configs[kind]:
                continue
            item = inventory.setdefault(entry.entity_id, {
                "entity_id": entry.entity_id,
                "name": entry.name or entry.original_name or entry.entity_id,
            })
            item["config_key"] = entry.unique_id
        return {"entities": list(inventory.values()), "configs": configs, "keys": {k: list(v) for k, v in configs.items()}}

    async def ask_image(self, command, prompt, image):
        """Process a JPEG without home context or control tools."""
        try:
            return await self.ask(command, prompt, image=image)
        except (InstallError, CodexError) as err:
            raise ValueError(str(err)) from err

    async def ask(self, command, prompt, history=None, *, chat=False, control_context=None, image=None):
        if self.slots.locked():
            raise CodexError("Codex занят. Повторите запрос через некоторое время.")
        async with self.slots:
            async with self.login.lock:
                if not self.login.api_key and not self.login.signed_in:
                    raise CodexError("Откройте панель Codex и войдите через ChatGPT.")
                self.active_asks += 1
            try:
                await self.binary.ensure(self.hass)
                snapshot = await self.snapshot() if chat or control_context else None
                if snapshot is not None:
                    snapshot["can_edit"] = chat
                control = Control(self.hass, control_context) if control_context else None
                try:
                    return await run_codex(
                        self.options, command, prompt, history, snapshot, self.login.home, self.binary.path, control,
                        **({"image": image} if image is not None else {}),
                    )
                except CodexError as err:
                    if control and control.actions:
                        return {
                            "answer": f"{err} Проверьте результаты уже отправленных действий.",
                            "actions": control.actions,
                            "failed": True,
                        }
                    raise
            finally:
                self.active_asks -= 1

    @staticmethod
    def stop_task(task):
        if not task.done() and not task.cancelling():
            task.cancel()

    async def after_cancel(self, previous, command, prompt, history=None, **kwargs):
        if previous:
            await asyncio.shield(asyncio.gather(*previous, return_exceptions=True))
        return await self.ask(command, prompt, history, **kwargs)

    async def script_history(self):
        if self.script_records is None:
            self.script_records = await self.script_store.async_load() or []
        return self.script_records

    async def run_script_request(self, previous, command, prompt, context, allow_control, request_id):
        if previous:
            await asyncio.shield(asyncio.gather(*previous, return_exceptions=True))

        owner = context.user_id
        history = []
        if request_id:
            async with self.script_store_lock:
                records = await self.script_history()
                record = next((record for record in records if record["id"] == request_id and record["owner"] == owner), None)
                if record is None:
                    raise CodexError("Запрос с таким ID не найден или больше недоступен.")
                history = record["history"]

        result = await self.ask(
            command, prompt, history, control_context=context if allow_control else None
        )
        if result.get("failed"):
            return result

        reply_id = secrets.token_urlsafe(18)
        question = f"Команда: {command}\nЗапрос: {prompt}" if command else prompt
        messages = [*history, {"role": "user", "text": question[:8000]},
                    {"role": "assistant", "text": result["answer"][:8000]}]
        async with self.script_store_lock:
            records = await self.script_history()
            updated = [*records[-(MAX_SCRIPT_REQUESTS - 1):], {
                "id": reply_id, "owner": owner, "history": messages[-MAX_CONTEXT_MESSAGES:],
            }]
            await self.script_store.async_save(updated)
            self.script_records = updated
        return {**result, "request_id": reply_id}

    async def ask_from_script(self, command, prompt, context, allow_control, request_id=None):
        owner = context.user_id
        if not owner:
            return await self.run_script_request((), command, prompt, context, allow_control, request_id)

        pending = self.script_tasks.setdefault(owner, set())
        for task in pending:
            self.stop_task(task)
        task = self.hass.async_create_background_task(
            self.run_script_request(tuple(pending), command, prompt, context, allow_control, request_id),
            "Codex MCP script"
        )
        pending.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise CodexError("Запрос отменён новым запросом.") from None
        finally:
            pending.discard(task)
            if not pending:
                self.script_tasks.pop(owner, None)

    def start(self, owner, command, prompt, history, allow_control=False):
        now = monotonic()
        self.jobs = {
            key: job for key, job in self.jobs.items()
            if not job[1].done() or now - job[2] < JOB_LIFETIME
        }
        if len(self.jobs) >= MAX_JOBS:
            oldest = next((key for key, job in self.jobs.items() if job[1].done()), None)
            if oldest is None:
                raise CodexError("Очередь чата заполнена.")
            del self.jobs[oldest]
        previous = tuple(task for user, task, _ in self.jobs.values() if user == owner and not task.done())
        for task in previous:
            self.stop_task(task)
        key = secrets.token_urlsafe(24)
        task = self.hass.async_create_background_task(
            self.after_cancel(
                previous, command, prompt, history, chat=True,
                control_context=Context(user_id=owner) if allow_control else None,
            ),
            "Codex MCP chat"
        )
        task.add_done_callback(self.observe)
        self.jobs[key] = (owner, task, now)
        return {"job": key}

    @staticmethod
    def observe(task):
        if not task.cancelled():
            task.exception()

    def job_task(self, owner, key):
        job = self.jobs.get(key)
        if job is None or job[0] != owner or monotonic() - job[2] >= JOB_LIFETIME:
            raise CodexError("Запрос больше недоступен.")
        return job[1]

    def cancel(self, owner, key):
        self.stop_task(self.job_task(owner, key))
        return {"cancelled": True}

    def result(self, owner, key):
        task = self.job_task(owner, key)
        if task.cancelled() or task.cancelling():
            return {"cancelled": True}
        return task.result() if task.done() else {"pending": True}

    async def account(self, owner, action):
        async with self.login.lock:
            state = self.login.status(owner)
            if action == "login" and state["state"] == "signed_out":
                await self.binary.ensure(self.hass)
                return self.login.start(owner)
            if action == "logout" and state["state"] == "pending":
                if not state["own_session"]:
                    raise CodexError("Вход уже запустил другой администратор.")
                await self.login.cancel()
            if action == "logout" and state["state"] == "signed_in":
                if self.active_asks:
                    raise CodexError("Дождитесь завершения текущих запросов Codex.")
                await self.binary.ensure(self.hass)
                try:
                    if not await self.login.logout():
                        raise CodexError("Не удалось завершить сеанс ChatGPT.")
                except (OSError, TimeoutError) as err:
                    raise CodexError("Не удалось завершить сеанс ChatGPT.") from err
            return self.login.status(owner)

    async def close(self):
        await self.login.cancel()
        tasks = [job[1] for job in self.jobs.values()]
        tasks.extend(task for pending in self.script_tasks.values() for task in pending)
        for task in tasks:
            self.stop_task(task)
        await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
