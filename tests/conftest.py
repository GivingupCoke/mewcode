import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml


@pytest.fixture
def split_config(tmp_path, monkeypatch):
    """Write existing config fixtures into separate user providers/settings files."""
    default_home = tmp_path / "user-home"
    provider_dir = default_home / ".mewcode"
    provider_dir.mkdir(parents=True, exist_ok=True)
    (provider_dir / "providers.yaml").write_text(
        "providers:\n  - name: test\n    protocol: openai\n"
        "    base_url: https://api.example.invalid\n    model: test\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: default_home)

    def write(path, content, *, encoding="utf-8"):
        raw = yaml.safe_load(content)
        providers = raw.pop("providers")
        home = path.parent.parent if path.parent.name == ".mewcode" else default_home
        directory = home / ".mewcode"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "providers.yaml").write_text(
            yaml.safe_dump({"providers": providers}, sort_keys=False), encoding=encoding
        )
        monkeypatch.setattr(Path, "home", lambda: home)
        return path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding=encoding)

    return write


@pytest.fixture
def fake_process_ownership(monkeypatch):
    """Interpreter/permission unit tests mock execution, including ownership.

    Real subprocess ownership is covered by test_process_lifecycle instead.
    """
    async def spawn(argv, **kwargs):
        return await asyncio.create_subprocess_exec(*argv, **kwargs), None

    monkeypatch.setattr("mewcode.sandbox.executor.spawn_process", spawn)
    monkeypatch.setattr("mewcode.sandbox.executor.wait_process_tree_exit", lambda process, **_: process.wait())
    monkeypatch.setattr("mewcode.sandbox.executor.terminate_process_tree", AsyncMock(return_value=True))
