"""本地持久化失败不能变成成功回执，Windows 打包脚本同样如此。"""

import os
from pathlib import Path

import pytest

from agentluo_lite.infrastructure.platform.secrets import SecretError, SecretStore

URL = "https://example.test"


@pytest.mark.parametrize("operation", ["save", "delete", "clear"])
def test_secret_replace_failure_cannot_leak_into_later_save(paths, monkeypatch, operation):
    store = SecretStore(paths.secrets_dir)
    store.save("chat", "original", URL)
    with monkeypatch.context() as patch:
        def denied(*args):
            raise PermissionError

        patch.setattr(os, "replace", denied)
        with pytest.raises(PermissionError):
            if operation == "save":
                store.save("chat", "uncommitted", URL)
            elif operation == "delete":
                store.delete("chat")
            else:
                store.clear()
    assert store.load("chat", URL) == "original"
    store.save("image", "another", URL)
    reopened = SecretStore(paths.secrets_dir)
    assert reopened.load("chat", URL) == "original"
    assert reopened.load("image", URL) == "another"


def test_reappearing_secret_file_is_not_overwritten(paths):
    first = SecretStore(paths.secrets_dir)
    restored = SecretStore(paths.secrets_dir)
    restored.save("chat", "original", URL)
    with pytest.raises(SecretError, match="重启"):
        first.save("image", "another", URL)
    assert SecretStore(paths.secrets_dir).load("chat", URL) == "original"


def test_unreadable_secrets_cannot_be_overwritten(paths, monkeypatch):
    old = SecretStore(paths.secrets_dir)
    old.save("chat", "original", URL)
    before = old.path.read_bytes()

    def denied(*args, **kwargs):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", denied)
        store = SecretStore(paths.secrets_dir)
    with pytest.raises(SecretError, match="禁止覆盖"):
        store.save("image", "another", URL)
    with pytest.raises(SecretError):
        store.clear()
    assert before == old.path.read_bytes()
    assert SecretStore(paths.secrets_dir).load("chat", URL) == "original"
