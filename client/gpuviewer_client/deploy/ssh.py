"""SshSession：asyncssh 薄封装，实现 DeployWorkflow 所需的 Transport 协议。

认证与连接姿态与 daemon probe/runner.py 一致：密码认证、出错即断连重连；主机密钥
采用 TOFU——首次连接把对方公钥记到 ~/.gpuviewer/known_hosts，之后严格校验（对端
密钥变化即拒绝，密码不再发给任意应答该 IP 的主机）。惰性 import asyncssh，客户端
未装该依赖时其余功能不受影响。
"""
import asyncio
import os
from pathlib import Path

KNOWN_HOSTS = Path.home() / ".gpuviewer" / "known_hosts"


def _host_known(kh: Path, label: str) -> bool:
    """known_hosts 里是否已有这台主机的记录（OpenSSH 格式：`label key-type ...`）。
    按"这台主机"而不是"文件是否存在"判断首次：向导先后连多台新机器时，第二台不能
    因为文件里只有第一台的密钥就被拒绝。"""
    try:
        return any(line.split(" ", 1)[0] == label
                   for line in kh.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        return False


class SshSession:
    SFTP_TIMEOUT = 60.0        # 单次 SFTP 操作上限——连接异常时必须报错而非永久挂死

    def __init__(self, host: str, port: int = 22, user: str = "", password: str = "",
                 connect_timeout: float = 15.0):
        self.host = host
        self.port = port or 22
        self.user = user
        self.password = password
        self._connect_timeout = connect_timeout
        self._conn = None
        self._sftp = None

    async def _ensure(self):
        if self._conn is None:
            import asyncssh
            kh = KNOWN_HOSTS
            known = _host_known(kh, self._label())
            kwargs = dict(
                known_hosts=[str(kh)] if known else None,    # 这台已记录过 → 严格校验；否则首次：接受并记录
                connect_timeout=self._connect_timeout,
                # 不读 ~/.ssh/config：asyncssh 以系统默认编码打开它，中文
                # Windows（GBK）下解析含 UTF-8 注释的 config 直接
                # UnicodeDecodeError——连接未开始即炸（实测 byte 0xa8 卡死）
                config=[])
            self._conn = await asyncssh.connect(self.host, port=self.port, username=self.user,
                                                password=self.password, **kwargs)
            if not known:
                self._record_host_key(self._conn)
        return self._conn

    def _label(self) -> str:
        return self.host if self.port == 22 else "[%s]:%d" % (self.host, self.port)

    def _record_host_key(self, conn) -> None:
        """TOFU：首次连接把对方主机公钥记下来，之后严格校验。记录失败不影响本次连接。"""
        try:
            key = conn.get_server_host_key()
            if key is None or _host_known(KNOWN_HOSTS, self._label()):
                return
            line = "%s %s" % (self._label(), key.export_public_key("openssh").decode().strip())
            KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
            existing = KNOWN_HOSTS.read_text(encoding="utf-8") if KNOWN_HOSTS.exists() else ""
            if line not in existing:
                fd = os.open(str(KNOWN_HOSTS), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:                                    # noqa: BLE001
            pass

    async def _sftp_client(self):
        if self._sftp is None:
            self._sftp = await (await self._ensure()).start_sftp_client()
        return self._sftp

    async def run(self, cmd: str, timeout: float = 60.0) -> tuple[int, str, str]:
        conn = await self._ensure()
        try:
            res = await asyncio.wait_for(conn.run(cmd, timeout=timeout), timeout + 10)
        except Exception as e:                                   # noqa: BLE001
            await self.close()
            raise RuntimeError(f"SSH 执行失败（{type(e).__name__}: {e}）") from e
        code = res.exit_status
        # 被信号杀死（pip 被 OOM-kill、bash 被 SIGTERM）时 exit_status 为 None：
        # 原先 `or 0` 把它当成成功，安装失败却报"部署完成"
        return (code if code is not None else -1), res.stdout or "", res.stderr or ""

    async def exists(self, path: str) -> bool:
        import asyncssh
        sftp = await self._sftp_client()
        try:
            await asyncio.wait_for(sftp.stat(path), self.SFTP_TIMEOUT)
            return True
        except asyncssh.SFTPError:
            return False
        except asyncio.TimeoutError:
            await self.close()
            raise RuntimeError(f"SFTP 超时（{self.SFTP_TIMEOUT}s）：stat {path}，连接已重置")

    async def read_file(self, path: str) -> bytes | None:
        import asyncssh
        sftp = await self._sftp_client()
        try:
            async with sftp.open(path, "rb") as f:
                return await asyncio.wait_for(f.read(), self.SFTP_TIMEOUT)
        except asyncssh.SFTPError:
            return None
        except asyncio.TimeoutError:
            await self.close()
            raise RuntimeError(f"SFTP 超时（{self.SFTP_TIMEOUT}s）：read {path}，连接已重置")

    async def write_file(self, path: str, data: bytes, mode: int = 0o644) -> None:
        import asyncssh
        sftp = await self._sftp_client()
        parts = path.strip("/").split("/")
        cur = ""
        for p in parts[:-1]:                     # 逐级 mkdir，已存在忽略
            cur += "/" + p
            try:
                await asyncio.wait_for(sftp.mkdir(cur), self.SFTP_TIMEOUT)
            except asyncssh.SFTPError:
                pass
        # 大文件（数据库备份 ~500MB）按内容大小放宽超时
        timeout = max(self.SFTP_TIMEOUT, len(data) / 2e6)
        async with sftp.open(path, "wb") as f:
            await asyncio.wait_for(f.write(data), timeout)
        await asyncio.wait_for(sftp.chmod(path, mode), self.SFTP_TIMEOUT)

    async def close(self) -> None:
        if self._sftp is not None:
            try:
                self._sftp.exit()
            except Exception:                                    # noqa: BLE001
                pass
            self._sftp = None
        if self._conn is not None:
            self._conn.close()
            await self._conn.wait_closed()
            self._conn = None
