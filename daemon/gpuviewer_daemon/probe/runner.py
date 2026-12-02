"""探针执行器：同一份 b64 载荷，local=子进程，ssh=asyncssh。"""
import asyncio
import base64
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

_PROBE_SRC = (Path(__file__).parent / "probe_script.py").read_text(encoding="utf-8")
PROBE_B64 = base64.b64encode(_PROBE_SRC.encode("utf-8")).decode("ascii")
_LOCAL_CODE = "import base64;exec(base64.b64decode('{b64}'))".format(b64=PROBE_B64)


def _now() -> float:
    return time.time()


def _remote_cmd(top_n: int, want_pmon: bool = True) -> str:
    # 管道后追加参数：python3 从 stdin(-) 读代码时，`-` 之后的 argv 透传给脚本
    return "echo {b64} | base64 -d | python3 - {n} {p}".format(
        b64=PROBE_B64, n=int(top_n), p="1" if want_pmon else "0")


class ProbeError(Exception):
    pass


log = logging.getLogger("gpuviewer.monitor")


def _decode(stdout: str) -> dict:
    try:
        data = json.loads(stdout)
    except ValueError:
        raise ProbeError("probe output is not JSON: %.80r" % stdout)
    if not isinstance(data, dict) or "ts" not in data:
        raise ProbeError("probe output missing ts")
    return data


class _PmonGate:
    """逐进程利用率（pmon）的开关：驱动未开 accounting 模式时 pmon 列恒为
    "-"，却是最慢的一次 nvidia-smi 调用。首探确认无数据即关闭；之后每隔
    RECHECK_S 周期性重探一次——管理员中途开启 accounting 能自动恢复。
    """

    RECHECK_S = 6 * 3600.0

    def __init__(self):
        self.enabled = True
        self._decided = False
        self._next_check = 0.0

    def want(self, now: float) -> bool:
        if not self._decided:
            return True
        if not self.enabled and now >= self._next_check:
            return True                      # 到重探时间：放行一次
        return self.enabled

    def observe(self, snap: dict, now: float) -> str | None:
        """回报状态变化原因（供日志），无变化返回 None。"""
        if not snap.get("pmon_ran"):
            return None
        has = bool(snap.get("pmon_ok"))
        was = self.enabled if self._decided else None
        self.enabled = has
        self._decided = True
        self._next_check = now + self.RECHECK_S
        if was is None or was != has:
            return ("pmon 有数据，逐进程利用率采样开启" if has else
                    "pmon 无数据（驱动未开 accounting 模式，需 root 执行 "
                    "nvidia-smi --accounting-mode=1），已停跑以省探针耗时，"
                    "%d 小时后重探" % int(self.RECHECK_S / 3600))
        return None


def _kill_tree(proc) -> None:
    """杀掉探针的整个进程组：超时时它可能正卡在 nvidia-smi 的等待里，只杀 python3
    会把 nvidia-smi 留成孤儿继续抢驱动锁（拥挤机器上形成正反馈，拖慢后续每一次采集）。
    非 POSIX 平台没有进程组，退回只杀本进程。"""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (AttributeError, OSError):
        proc.kill()


class LocalRunner:
    def __init__(self, top_n: int = 10):
        self._top_n = top_n
        self.pmon = _PmonGate()

    async def _exec(self, payload_code: str, timeout: float) -> str:
        # -c 代码后的 argv 会成为被 exec 探针的 sys.argv[1:]（top_n, want_pmon）
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", payload_code, str(self._top_n),
            "1" if self.pmon.want(_now()) else "0",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True)                 # 独立进程组：超时可整组清理
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            _kill_tree(proc)
            await proc.wait()                          # reap 子进程，消除 Proactor transport 未清理噪音
            raise ProbeError("probe timeout")
        if proc.returncode != 0:
            raise ProbeError("probe exit %d: %.200r" % (proc.returncode, err))
        return out.decode("utf-8", "replace")

    async def run(self, timeout: float = 10.0) -> dict:
        return _decode(await self._exec(_LOCAL_CODE, timeout))

    async def close(self):
        pass


def _host_label(entry) -> str:
    port = entry.port or 22
    return entry.host if port == 22 else "[%s]:%d" % (entry.host, port)


def _host_known(kh: Path, label: str) -> bool:
    """known_hosts 里是否已有这台主机的任意一条记录（OpenSSH 格式：`label key-type ...`）。"""
    try:
        return any(line.split(" ", 1)[0] == label
                   for line in kh.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        return False


class SshRunner:
    CONNECT_TIMEOUT = 12.0                    # 建连超时：原先无保护，对端失联可无限期挂起

    def __init__(self, entry, accept_host_keys: bool = True, top_n: int = 10,
                 known_hosts: str | None = None):
        self._entry = entry
        self._accept = accept_host_keys
        self._top_n = top_n
        self._known_hosts = known_hosts       # 应用自己的 known_hosts（TOFU）；None → 旧行为
        self._conn = None
        self._lock = asyncio.Lock()
        self.pmon = _PmonGate()

    async def _ensure_conn(self):
        if self._conn is None:
            import asyncssh
            e = self._entry
            kwargs = dict(host=e.host, port=e.port or 22, username=e.user,
                          login_timeout=self.CONNECT_TIMEOUT)
            kh = Path(self._known_hosts) if self._known_hosts else None
            if self._accept:
                # 按主机判断是否"首次"：文件里已有这台的密钥 → 严格校验；没有 → 接受并记录。
                # （不能按"文件是否存在"判断：两台机器同时首次连接时，后一台会被前一台
                # 刚写的文件拒绝，或者永远不被记录。）
                if kh is not None and _host_known(kh, _host_label(e)):
                    kwargs["known_hosts"] = [str(kh)]
                else:
                    kwargs["known_hosts"] = None  # 首次连接：接受，成功后记录（见 _record_host_key）
            # accept=False 时省略 known_hosts → asyncssh 默认 ~/.ssh/known_hosts 严格校验
            if e.auth == "key" and e.key_path:
                kwargs["client_keys"] = e.key_path
            else:
                kwargs["password"] = e.password
            # 不读 ~/.ssh/config：asyncssh 按系统默认编码打开它，GBK locale
            # 下解析含 UTF-8 注释的 config 会 UnicodeDecodeError（连接即炸）
            kwargs["config"] = []
            # login_timeout 只管认证阶段；TCP 连接与密钥交换另由 wait_for 兜底
            try:
                conn = await asyncio.wait_for(asyncssh.connect(**kwargs), self.CONNECT_TIMEOUT)
            except asyncssh.HostKeyNotVerifiable as e:
                raise ProbeError("主机密钥与首次记录的不一致（%s）；服务器重装后请删除 %s 中该主机的行"
                                 % (e, kh)) from None
            if kh is not None and self._accept:
                self._record_host_key(conn, e, kh)
            self._conn = conn
        return self._conn

    @staticmethod
    def _record_host_key(conn, entry, kh: Path) -> None:
        """TOFU：把首次连接拿到的主机公钥追加到 known_hosts，之后严格校验。

        记录失败只记日志：首次连接仍可用，下次再试。"""
        try:
            key = conn.get_server_host_key()
            if key is None:                    # GSS 密钥交换时为 None
                return
            line = "%s %s" % (_host_label(entry), key.export_public_key("openssh").decode().strip())
            kh.parent.mkdir(parents=True, exist_ok=True)
            if not _host_known(kh, _host_label(entry)):
                fd = os.open(str(kh), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                log.info("[%s] 首次连接，已记录主机密钥 → %s", entry.name, kh)
        except Exception:                      # noqa: BLE001
            log.warning("[%s] 记录主机密钥失败：%s", entry.name, kh, exc_info=True)

    async def run(self, timeout: float = 10.0) -> dict:
        async with self._lock:
            try:
                conn = await self._ensure_conn()
                # conn.run 自带 timeout；外层再留 2s 余量给其清理，超时统一转 ProbeError
                result = await asyncio.wait_for(
                    conn.run(_remote_cmd(self._top_n, self.pmon.want(_now())),
                             timeout=timeout), timeout + 2)
            except ProbeError:
                raise
            except asyncio.TimeoutError:
                await self._drop_conn()
                raise ProbeError("ssh: 探针执行超时（%.0fs）" % timeout)
            except Exception as e:                      # 含 asyncssh.* 与 OSError
                await self._drop_conn()
                raise ProbeError("ssh: %s" % e)
        if result.exit_status != 0:
            raise ProbeError("remote exit %d: %.200r" % (result.exit_status, result.stderr))
        return _decode(result.stdout)

    async def _drop_conn(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    async def close(self):
        await self._drop_conn()


def make_runner(entry, accept_host_keys: bool = True,
                top_n: int = 10, known_hosts: str | None = None) -> LocalRunner | SshRunner:
    return (LocalRunner(top_n=top_n) if entry.transport == "local"
            else SshRunner(entry, accept_host_keys, top_n=top_n, known_hosts=known_hosts))
