"""Manage the Codex CLI device login stored in the add-on's private data."""

import asyncio
from contextlib import suppress
import os
import re

DEVICE_URL = "https://auth.openai.com/codex/device"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
CODE = re.compile(r"[A-Z0-9]{3,8}(?:-[A-Z0-9]{3,8})+")


def cli_environment(home, codex_home, binary):
    return {
        "PATH": os.pathsep.join((str(binary.parent), os.environ["PATH"])),
        "HOME": str(home),
        "CODEX_HOME": str(codex_home),
        "LANG": "C.UTF-8",
    }


class Login:
    def __init__(self, api_key, home, binary):
        self.api_key = bool(api_key.strip())
        self.home = home
        self.binary = binary
        self.task = None
        self.owner = None
        self.code = None
        self.error = None
        self.lock = asyncio.Lock()

    @property
    def signed_in(self):
        return (self.home / "auth.json").is_file()

    def status(self, user):
        if self.api_key:
            return {"state": "api_key"}
        if self.task and not self.task.done():
            result = {"state": "pending", "own_session": self.owner == user}
            if self.code and self.owner == user:
                result.update(url=DEVICE_URL, code=self.code)
            return result
        if self.signed_in:
            return {"state": "signed_in"}
        return {"state": "signed_out", "error": self.error if self.owner == user else None}

    def start(self, user):
        if self.status(user)["state"] == "signed_out":
            self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.owner = user
            self.code = None
            self.error = None
            self.task = asyncio.create_task(self.device_login())
        return self.status(user)

    async def device_login(self):
        proc = None
        try:
            async with asyncio.timeout(16 * 60):
                proc = await asyncio.create_subprocess_exec(
                    str(self.binary), "-c", 'cli_auth_credentials_store="file"', "login", "--device-auth",
                    env=cli_environment(self.home, self.home, self.binary),
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                saw_url = False
                async for raw_line in proc.stdout:
                    line = ANSI.sub("", raw_line.decode(errors="replace")).strip()
                    if line == DEVICE_URL:
                        saw_url = True
                    elif saw_url and CODE.fullmatch(line):
                        self.code = line
                if await proc.wait() or not self.signed_in:
                    self.error = (
                        "Вход не завершён. Если код не появился, проверьте, включён ли "
                        "вход по коду устройства в настройках безопасности ChatGPT."
                    )
        except TimeoutError:
            self.error = "Время входа истекло. Запросите новый код."
        except (OSError, ValueError):
            self.error = "Не удалось запустить вход Codex."
        finally:
            self.code = None
            if proc and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    async def logout(self):
        proc = await asyncio.create_subprocess_exec(
            str(self.binary), "-c", 'cli_auth_credentials_store="file"', "logout",
            env=cli_environment(self.home, self.home, self.binary),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=15)
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        return not self.signed_in
