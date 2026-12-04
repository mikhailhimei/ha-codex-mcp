"""Install an official pinned Codex build into Home Assistant's private storage."""

import asyncio
import hashlib
from pathlib import Path
import platform
import shutil
import tarfile
import tempfile
from urllib.request import urlopen

VERSION = "0.174.0"
ASSETS = {
    "x86_64": "c354d08714521549f1b7f68de00c1eceab1672ef621f421e803ba056a7a51013",
    "aarch64": "9f1bb312a958178ac3e08a1cadb39a9f1a7eaa8db49de69108e53c4500a5e90a",
}

EXECUTABLES = (
    "bin/codex", "bin/codex-code-mode-host", "bin/codex-exec-server",
    "codex-path/rg", "codex-resources/bwrap",
)
PACKAGE_FILES = (*EXECUTABLES, "codex-package.json")


class InstallError(Exception):
    """Codex could not be installed."""


class Binary:
    def __init__(self, storage):
        self.arch = platform.machine()
        self.directory = storage / f"codex-package-{VERSION}-{self.arch}"
        self.path = self.directory / "bin" / "codex"
        self.lock = asyncio.Lock()

    async def ensure(self, hass):
        async with self.lock:
            if not await hass.async_add_executor_job(self.directory.is_dir):
                await hass.async_add_executor_job(self.install)

    def install(self):
        if platform.system() != "Linux" or self.arch not in ASSETS:
            raise InstallError("Codex поддерживает Home Assistant на Linux x86_64 и aarch64.")
        name = f"codex-package-{self.arch}-unknown-linux-musl"
        url = f"https://github.com/openai/codex/releases/download/rust-v{VERSION}/{name}.tar.gz"
        self.directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(dir=self.directory.parent) as tmp:
                archive = Path(tmp) / "codex.tar.gz"
                digest = hashlib.sha256()
                length = 0
                with urlopen(url, timeout=30) as source, archive.open("wb") as dest:
                    while chunk := source.read(1024 * 1024):
                        length += len(chunk)
                        if length > 220 * 1024 * 1024:
                            raise InstallError("Архив Codex превышает допустимый размер.")
                        digest.update(chunk)
                        dest.write(chunk)
                if digest.hexdigest() != ASSETS[self.arch]:
                    raise InstallError("Контрольная сумма Codex не совпала.")
                package = Path(tmp) / "package"
                with tarfile.open(archive) as bundle:
                    for filename in PACKAGE_FILES:
                        member = bundle.getmember(filename)
                        if not member.isfile():
                            raise InstallError("В пакете Codex отсутствует обязательный файл.")
                        target = package / filename
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with bundle.extractfile(member) as source, target.open("wb") as dest:
                            shutil.copyfileobj(source, dest)
                        target.chmod(0o700 if filename in EXECUTABLES else 0o600)
                package.replace(self.directory)
        except (OSError, tarfile.TarError, KeyError) as err:
            raise InstallError("Не удалось установить Codex. Проверьте доступ Home Assistant к GitHub.") from err
