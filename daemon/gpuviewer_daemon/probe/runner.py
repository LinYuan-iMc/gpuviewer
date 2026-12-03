"""探针执行器：同一份 b64 载荷，local=子进程，ssh=asyncssh。"""
import asyncio
import base64
import contextlib
import json
import logging
import os
import shlex
import signal
import sys
import time
from pathlib import Path

_PROBE_SRC = (Path(__file__).parent / "probe_script.py").read_text(encoding="utf-8")
PROBE_B64 = base64.b64encode(_PROBE_SRC.encode("utf-8")).decode("ascii")
_LOCAL_CODE = "import base64;exec(base64.b64decode('{b64}'))".format(b64=PROBE_B64)

# 常驻探针 worker 的引导。源码经 stdin 送入（探针已超过 30KB，塞进 -c 或 argv 会撞
# Windows 32K 的命令行上限）：引导程序从 stdin 读到哨兵行为止、exec 之，随后进入
# worker_main——同一条 stdin 上按行收请求、按行回快照。worker 只启动一次，
# nvmlInit（负载高时 0.8s）与 python 启动不再每次采样都付。
_SENTINEL = "__GV_END__"
_BOOT = ("import sys;sys.argv=['probe','worker'];"
         "exec(compile(''.join(iter(sys.stdin.readline,%r)),'probe_script.py','exec'))"
         % (_SENTINEL + "\n"))


def _now() -> float:
    return time.time()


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


def _pmon_has_data(text) -> bool:
    """与 probe_script.pmon_has_data 同口径：pmon 输出里是否存在数值型利用率列。"""
    if not text:
        return False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split(None, 4)
        if len(parts) >= 5 and parts[1].isdigit() and parts[3].strip("-").isdigit():
            return True
    return False


class _PmonSampler:
    """后台异步跑 `nvidia-smi pmon -c 1`，输出供下一次探针合并。

    pmon 要观测满 1s（负载高时 2~3s），原先由探针自己跑，是最慢的一环，直接决定了
    采样节奏。现在探针走 NVML 拿 GPU 指标（8 卡约 0.1s），pmon 在旁边按 INTERVAL_S
    跑，最近一次输出经 argv 送进探针：逐进程 SM%/带宽% 最多晚一个采样周期。
    门控（驱动未开 accounting 时停跑、6 小时重探）沿用 _PmonGate。"""
    INTERVAL_S = 3.0
    STALE_S = 15.0             # 这么久没拿到新输出就不再送，宁缺毋滥
    TIMEOUT_S = 10.0

    def __init__(self, run_once, gate: "_PmonGate", name: str = ""):
        self._run_once = run_once             # async () -> str | None
        self.gate = gate
        self.name = name
        self.text: str | None = None
        self.ts = 0.0
        self._task: asyncio.Task | None = None

    def start(self):
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def _loop(self):
        try:
            while True:
                if self.gate.want(_now()):
                    try:
                        text = await asyncio.wait_for(self._run_once(), self.TIMEOUT_S)
                    except Exception:                       # noqa: BLE001
                        text = None
                    if text is not None:
                        self.text, self.ts = text, time.time()
                        msg = self.gate.observe({"pmon_ran": True, "pmon_ok": _pmon_has_data(text)}, _now())
                        if msg:
                            log.info("[%s] %s", self.name, msg)
                await asyncio.sleep(self.INTERVAL_S)
        except asyncio.CancelledError:
            return                                          # 关停：立即结束，不让事件循环收尾卡住

    def b64(self) -> str:
        if self.text is None or time.time() - self.ts > self.STALE_S:
            return "-"
        return base64.b64encode(self.text.encode("utf-8", "replace")).decode("ascii")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(self._task, return_exceptions=True), 5)
            except asyncio.TimeoutError:                   # 兜底：关停不能被采样器卡死
                pass
            self._task = None


class LocalRunner:
    def __init__(self, top_n: int = 10):
        self._top_n = top_n
        self.pmon = _PmonGate()
        self._sampler = _PmonSampler(self._pmon_once, self.pmon, "local")
        self._proc = None                          # 常驻探针 worker（见 _ensure_worker）

    async def _pmon_once(self):
        proc = await asyncio.create_subprocess_exec(
            "nvidia-smi", "pmon", "-c", "1", stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self._sampler.TIMEOUT_S)
        except asyncio.TimeoutError:
            _kill_tree(proc)
            await proc.wait()
            return None
        except asyncio.CancelledError:
            # 被取消（daemon 关停）时先杀掉 nvidia-smi 再退出：否则 communicate 的取消路径
            # 会等子进程自己结束，关停被卡住（Windows Proactor 上实测挂死）
            _kill_tree(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 3)
            raise
        return out.decode("utf-8", "replace") if proc.returncode == 0 else None

    async def _ensure_worker(self):
        proc = self._proc
        if proc is not None and proc.returncode is None:
            return proc
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _BOOT, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)                 # 独立进程组：超时可整组清理
        proc.stdin.write((_PROBE_SRC + "\n" + _SENTINEL + "\n").encode("utf-8"))
        await proc.stdin.drain()
        self._proc = proc
        return proc

    async def run(self, timeout: float = 10.0) -> dict:
        self._sampler.start()
        proc = await self._ensure_worker()
        req = json.dumps({"top_n": self._top_n, "pmon_b64": self._sampler.b64()}) + "\n"
        try:
            proc.stdin.write(req.encode("utf-8"))
            await proc.stdin.drain()
            line = await asyncio.wait_for(proc.stdout.readline(), timeout)
        except asyncio.TimeoutError:
            await self._kill_worker()               # 卡死的 worker 整组清掉，下次重建
            raise ProbeError("probe timeout")
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            await self._kill_worker()
            raise ProbeError("probe worker: %s" % e)
        if not line:
            await self._kill_worker()
            raise ProbeError("probe worker exited")
        return _decode(line.decode("utf-8", "replace"))

    async def _kill_worker(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        _kill_tree(proc)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 3)

    async def close(self):
        await self._sampler.stop()
        await self._kill_worker()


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
        self._sampler = _PmonSampler(self._pmon_once, self.pmon, getattr(entry, "name", "") or "ssh")
        self._proc = None                          # 常驻探针 worker（见 _ensure_worker）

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

    async def _pmon_once(self):
        """pmon 在同一条 SSH 连接上另开通道并行执行（asyncssh 支持多路复用），
        不占用探针那次 conn.run。"""
        conn = await self._ensure_conn()
        r = await conn.run("nvidia-smi pmon -c 1", timeout=self._sampler.TIMEOUT_S)
        return r.stdout if r.exit_status == 0 and r.stdout else None

    async def _ensure_worker(self):
        """常驻 worker 在 SSH 连接上以 create_process 启动：源码经其 stdin 送入（到哨兵行），
        之后同一条 stdin 按行收请求、stdout 按行回快照。连接断开时 worker 随之消失，重建即可。"""
        proc = self._proc
        if proc is not None and proc.exit_status is None:
            return proc
        conn = await self._ensure_conn()
        proc = await conn.create_process("python3 -c " + shlex.quote(_BOOT))
        proc.stdin.write(_PROBE_SRC + "\n" + _SENTINEL + "\n")
        await proc.stdin.drain()
        self._proc = proc
        return proc

    async def run(self, timeout: float = 10.0) -> dict:
        async with self._lock:
            try:
                self._sampler.start()
                proc = await self._ensure_worker()
                req = json.dumps({"top_n": self._top_n, "pmon_b64": self._sampler.b64()}) + "\n"
                proc.stdin.write(req)
                await proc.stdin.drain()
                line = await asyncio.wait_for(proc.stdout.readline(), timeout + 2)
            except ProbeError:
                raise
            except asyncio.TimeoutError:
                await self._drop_conn()                # 卡死的 worker 随连接一起丢弃，下次重建
                raise ProbeError("ssh: 探针执行超时（%.0fs）" % timeout)
            except Exception as e:                      # 含 asyncssh.* 与 OSError
                await self._drop_conn()
                raise ProbeError("ssh: %s" % e)
        if not line:
            await self._drop_conn()
            raise ProbeError("ssh: probe worker exited")
        return _decode(line)

    async def _drop_conn(self):
        self._proc = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    async def close(self):
        await self._sampler.stop()
        await self._drop_conn()


def make_runner(entry, accept_host_keys: bool = True,
                top_n: int = 10, known_hosts: str | None = None) -> LocalRunner | SshRunner:
    return (LocalRunner(top_n=top_n) if entry.transport == "local"
            else SshRunner(entry, accept_host_keys, top_n=top_n, known_hosts=known_hosts))
