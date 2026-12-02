import sys
from pathlib import Path

import pytest
from gpuviewer_daemon.config import AppConfig, DaemonConfig, ServerEntry, load_config, save_config


def test_ssh_entry_requires_host_user():
    with pytest.raises(Exception):
        ServerEntry(id="x", name="x", transport="ssh")
    ServerEntry(id="y", name="y", transport="ssh", host="1.2.3.4", user="u")


def test_roundtrip(tmp_path: Path):
    cfg = AppConfig(daemon=DaemonConfig(token="secret", db_path=str(tmp_path / "x.db")),
                    servers=[ServerEntry(id="l40", name="L40", transport="local"),
                             ServerEntry(id="s2", name="4090", transport="ssh",
                                         host="192.168.1.11", user="user2",
                                         password="pw", auth="password")])
    p = tmp_path / "config.toml"
    save_config(p, cfg)
    assert "password = \"pw\"" in p.read_text(encoding="utf-8")
    cfg2 = load_config(p)
    assert cfg2.servers[1].host == "192.168.1.11"
    assert cfg2.daemon.token == "secret"
    assert cfg2 == cfg


def test_defaults(tmp_path: Path):
    p = tmp_path / "c.toml"
    p.write_text("[daemon]\n", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.daemon.listen_port == 7421
    assert cfg.servers == []


def test_save_config_survives_disk_full(tmp_path: Path, monkeypatch):
    """写盘中途失败（模拟磁盘满）不得破坏现有 config.toml，也不留临时文件。

    旧实现 write_text 先截断原文件：daemon 主机磁盘满时 token 与全部服务器配置
    会被写成空文件，daemon 重启起不来。"""
    import os

    p = tmp_path / "config.toml"
    save_config(p, AppConfig(daemon=DaemonConfig(token="t1"),
                             servers=[ServerEntry(id="a", name="A")]))
    before = p.read_bytes()

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        save_config(p, AppConfig(daemon=DaemonConfig(token="t2")))
    assert p.read_bytes() == before
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 权限位")
def test_save_config_creates_0600(tmp_path: Path):
    p = tmp_path / "config.toml"
    save_config(p, AppConfig())
    assert p.stat().st_mode & 0o777 == 0o600


def test_save_config_servers_override_keeps_object(tmp_path: Path):
    """servers 覆盖参数：落盘的是新列表，传入对象不变——调用方据此"先落盘、后改内存"。"""
    p = tmp_path / "config.toml"
    cfg = AppConfig(servers=[ServerEntry(id="a", name="A")])
    new = cfg.servers + [ServerEntry(id="b", name="B")]
    save_config(p, cfg, servers=new)
    assert [s.id for s in load_config(p).servers] == ["a", "b"]
    assert [s.id for s in cfg.servers] == ["a"]


def test_crud_writes_disk_before_memory(tmp_path: Path, monkeypatch):
    """落盘失败时内存配置不变（否则 API 报错但服务器"重启后复活/消失"）。"""
    import asyncio

    from gpuviewer_daemon import app as app_mod

    cfg_path = tmp_path / "config.toml"
    save_config(cfg_path, AppConfig(daemon=DaemonConfig(token="t"),
                                    servers=[ServerEntry(id="a", name="A")]))
    d = app_mod.Daemon(cfg_path)
    before = cfg_path.read_bytes()

    def boom(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(app_mod, "save_config", boom)
    entry = ServerEntry(id="b", name="B")
    for coro in (d.add_server(entry), d.remove_server("a")):
        with pytest.raises(OSError):
            asyncio.run(coro)
    assert [s.id for s in d.config.servers] == ["a"]
    assert cfg_path.read_bytes() == before
