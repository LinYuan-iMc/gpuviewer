"""部署向导的 SSH 封装：被信号杀死的远端命令不算成功；主机密钥 TOFU 记录。"""
import asyncio

from gpuviewer_client.deploy import ssh as S


class _Res:
    exit_status = None            # asyncssh：进程被信号终止时为 None
    stdout = b""
    stderr = b""


class _Conn:
    async def run(self, cmd, timeout=None):
        return _Res()


def test_signal_exit_is_not_success():
    """原先 `exit_status or 0` 把被 OOM-kill / SIGTERM 的安装当成成功。"""
    s = S.SshSession("h", user="u", password="p")
    s._conn = _Conn()
    code, out, err = asyncio.run(S.SshSession.run(s, "true", timeout=1))
    assert code == -1


def test_record_host_key_tofu(tmp_path, monkeypatch):
    import asyncssh

    monkeypatch.setattr(S, "KNOWN_HOSTS", tmp_path / "known_hosts")
    key = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()

    class C:
        def get_server_host_key(self):
            return key

    s = S.SshSession("h", user="u", password="p")
    s._record_host_key(C())
    s._record_host_key(C())                                    # 不重复追加
    text = (tmp_path / "known_hosts").read_text(encoding="utf-8")
    assert text.startswith("h ssh-ed25519 ") and text.count("\n") == 1
    S.SshSession("h", port=2222)._record_host_key(C())
    assert "[h]:2222 ssh-ed25519" in (tmp_path / "known_hosts").read_text(encoding="utf-8")


def test_second_host_is_still_trusted_on_first_use(tmp_path, monkeypatch):
    """文件里只有第一台的密钥时，第二台首次连接仍要接受并记录（不能因文件已存在而拒绝）。"""
    import asyncssh

    monkeypatch.setattr(S, "KNOWN_HOSTS", tmp_path / "known_hosts")
    key = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()

    class C:
        def get_server_host_key(self):
            return key

    S.SshSession("h1")._record_host_key(C())
    assert S._host_known(S.KNOWN_HOSTS, "h1") and not S._host_known(S.KNOWN_HOSTS, "h2")
    S.SshSession("h2")._record_host_key(C())
    assert S._host_known(S.KNOWN_HOSTS, "h2")
