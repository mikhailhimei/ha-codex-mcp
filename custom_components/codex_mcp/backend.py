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
from homeassistant.util.yaml import load_yaml

from .binary import Binary
from .control import Control
from .login import Login
from .runner import CodexError, run_codex

JOB_LIFETIME = 1800
MAX_JOBS = 24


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

    async def ask(self, command, prompt, history=None, *, chat=False, control_context=None):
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
                        self.options, command, prompt, history, snapshot, self.login.home, self.binary.path, control
                    )
                except CodexError as err:
                    if control and control.actions:
                        return {
                            "answer": f"{err} Проверьте результаты уже отправленных действий.",
                            "actions": control.actions,
                        }
                    raise
            finally:
                self.active_asks -= 1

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
        key = secrets.token_urlsafe(24)
        task = self.hass.async_create_background_task(
            self.ask(command, prompt, history, chat=True,
                     control_context=Context(user_id=owner) if allow_control else None),
            "Codex MCP chat"
        )
        task.add_done_callback(self.observe)
        self.jobs[key] = (owner, task, now)
        return {"job": key}

    @staticmethod
    def observe(task):
        if not task.cancelled():
            task.exception()

    def result(self, owner, key):
        job = self.jobs.get(key)
        if job is None or job[0] != owner or monotonic() - job[2] >= JOB_LIFETIME:
            raise CodexError("Запрос больше недоступен.")
        return job[1].result() if job[1].done() else {"pending": True}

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
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
