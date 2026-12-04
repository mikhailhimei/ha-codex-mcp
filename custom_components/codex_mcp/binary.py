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
    "x86_64": "f724403204e9c42ce4d4f7d4a3de15b1d7aadb267cd0dd86e1f8d6e6da54aca1",
    "aarch64": "0e9d1672dababe7ff0acdb78126d44faefaba7481805e7f1adad6f96e371275f",
}


class InstallError(Exception):
    """Codex could not be installed."""


class Binary:
    def __init__(self, storage):
        self.arch = platform.machine()
        self.path = storage / f"codex-{VERSION}-{self.arch}"
        self.lock = asyncio.Lock()

    async def ensure(self, hass):
        async with self.lock:
            if not await hass.async_add_executor_job(self.path.is_file):
                await hass.async_add_executor_job(self.install)

    def install(self):
        if platform.system() != "Linux" or self.arch not in ASSETS:
            raise InstallError("Codex поддерживает Home Assistant на Linux x86_64 и aarch64.")
        name = f"codex-{self.arch}-unknown-linux-musl"
        url = f"https://github.com/openai/codex/releases/download/rust-v{VERSION}/{name}.tar.gz"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(dir=self.path.parent) as tmp:
                archive = Path(tmp) / "codex.tar.gz"
                digest = hashlib.sha256()
                length = 0
                with urlopen(url, timeout=30) as source, archive.open("wb") as dest:
                    while chunk := source.read(1024 * 1024):
                        length += len(chunk)
                        if length > 160 * 1024 * 1024:
                            raise InstallError("Архив Codex превышает допустимый размер.")
                        digest.update(chunk)
                        dest.write(chunk)
                if digest.hexdigest() != ASSETS[self.arch]:
                    raise InstallError("Контрольная сумма Codex не совпала.")
                target = Path(tmp) / "codex"
                with tarfile.open(archive) as bundle:
                    member = bundle.getmember(name)
                    if not member.isfile():
                        raise InstallError("В архиве Codex отсутствует исполняемый файл.")
                    with bundle.extractfile(member) as source, target.open("wb") as dest:
                        shutil.copyfileobj(source, dest)
                target.chmod(0o700)
                target.replace(self.path)
        except (OSError, tarfile.TarError, KeyError) as err:
            raise InstallError("Не удалось установить Codex. Проверьте доступ Home Assistant к GitHub.") from err
