"""每服务器一个监控任务：探针→差分→写库→状态机；失败指数退避。"""
import asyncio
import contextlib
import logging
import time

from gpuviewer_daemon.config import ServerEntry
from gpuviewer_daemon.probe.runner import make_runner
from gpuviewer_daemon.storage import Storage

log = logging.getLogger("gpuviewer.monitor")

# 探针耗时滑动平均的衰减系数（每轮 *= 0.8 再混入新样本）：约 5 轮半衰
_PROBE_EMA_ALPHA = 0.2
# 慢探针判定：耗时达到间隔的这个比例即视为"跟不上"，需让出喘息
_SLOW_RATIO = 0.9
# 状态变化日志的限流窗口（秒）：拥挤机器上探针快慢反复横跳时不刷屏
_STATE_LOG_INTERVAL = 60.0
# 连续失败这么多次才标记离线：单次慢探针或 SSH 抖动原先立刻翻 offline，客户端横幅
# 随之闪现十几秒（线上 L40 每小时数次）；真正宕机只晚 2 个探针周期才显示离线
_OFFLINE_AFTER = 3


def _net_rates(prev_snap: dict | None, snap: dict) -> dict[str, tuple[float, float]]:
    if not prev_snap:
        return {}
    dt = snap["ts"] - prev_snap.get("ts", 0)
    if dt <= 0:
        return {}
    prev = {i["name"]: (i["rx_bytes"], i["tx_bytes"]) for i in prev_snap.get("net", [])}
    out = {}
    for i in snap.get("net", []):
        if i["name"] in prev:
            prx, ptx = prev[i["name"]]
            out[i["name"]] = (max(0.0, (i["rx_bytes"] - prx) / dt),
                              max(0.0, (i["tx_bytes"] - ptx) / dt))
    return out


def _conn_params(entry) -> tuple:
    """决定"要不要换连接"的字段；显示名/启用状态变化不需要重连。"""
    return (entry.transport, entry.host, entry.port, entry.user, entry.auth,
            entry.password, entry.key_path)


class ServerMonitor:
    def __init__(self, entry: ServerEntry, storage: Storage, interval_s: float = 5.0,
                 timeout_s: float = 10.0, runner=None, backoff_base: float = 5.0,
                 top_n: int = 10):
        self.entry = entry
        self.storage = storage
        self.interval_s = interval_s
        self.timeout_s = timeout_s
        self.backoff_base = backoff_base
        self.top_n = top_n
        self.runner = runner if runner is not None else make_runner(entry, top_n=top_n)
        self._prev: dict | None = None
        self._last_snap: dict | None = None
        self._last_ok_ts: float | None = None
        self._status = "offline"
        self._last_error: str | None = None
        self._stop = False
        # 探针耗时观测：拥挤的共享机上 nvidia-smi 会被其他训练任务挤占，
        # 探针可能慢过采样间隔——此时"背靠背采集"仍跟不上，实际节奏失速。
        # 记录滑动平均并在快慢状态切换时写日志，避免再次静默失速无从回溯。
        self._probe_ema: float | None = None
        self._slow = False
        self._last_state_log = 0.0
        self._last_offline_log = 0.0
        self._fails = 0                              # 连续采集失败次数（成功即清零）

    def state(self) -> dict:
        return {"id": self.entry.id, "name": self.entry.name,
                "status": self._status, "last_error": self._last_error,
                "last_success_ts": self._last_ok_ts, "snapshot": self._last_snap,
                "probe_ms": (round(self._probe_ema * 1000) if self._probe_ema is not None
                             else None)}

    def _note_probe_time(self, elapsed: float, now: float) -> None:
        """更新探针耗时滑动平均；快/慢状态切换时记一条日志（限流）。

        限流只推迟不丢弃：被限流拦下的切换保留 pending 标记，下一轮再记——
        否则状态已更新而日志丢失，那次切换永远不会再被记下来。
        """
        self._probe_ema = (elapsed if self._probe_ema is None else
                           (1 - _PROBE_EMA_ALPHA) * self._probe_ema + _PROBE_EMA_ALPHA * elapsed)
        slow = self._probe_ema >= self.interval_s * _SLOW_RATIO
        if slow != self._slow:
            self._slow = slow
            self._pending_slow_log = True
        if getattr(self, "_pending_slow_log", False) and now - self._last_state_log >= _STATE_LOG_INTERVAL:
            self._last_state_log = now
            self._pending_slow_log = False
            if slow:
                log.warning("[%s] 探针耗时 %.2fs 已达采样间隔 %.1fs 的 %d%%——实际采集"
                            "节奏将慢于设定值。常见原因：机器负载高、nvidia-smi 被"
                            "其他进程挤占、或 SSH 往返慢。", self.entry.name, self._probe_ema,
                            self.interval_s, int(100 * self._probe_ema / self.interval_s))
            else:
                log.info("[%s] 探针耗时回落至 %.2fs，采集节奏恢复。", self.entry.name,
                         self._probe_ema)

    async def poll_once(self) -> bool:
        t0 = time.monotonic()
        try:
            snap = await self.runner.run(timeout=self.timeout_s)
        except Exception as e:     # ProbeError/asyncio.TimeoutError 均为其子集
            self._fails += 1
            self._last_error = str(e)
            # 连续 _OFFLINE_AFTER 次失败才翻离线；从未成功过的（刚添加、凭据错）直接离线
            if self._fails >= _OFFLINE_AFTER or self._last_ok_ts is None:
                was_offline = self._status == "offline"
                self._status = "offline"
                now = time.time()
                # 由在线转离线时记一条（限流）：原先 daemon 日志对采集故障零痕迹
                if not was_offline or now - self._last_offline_log >= _STATE_LOG_INTERVAL:
                    self._last_offline_log = now
                    log.warning("[%s] 连续 %d 次采集失败，标记离线：%s",
                                self.entry.name, self._fails, e)
            else:
                log.info("[%s] 采集失败（%d/%d，尚未标记离线）：%s",
                         self.entry.name, self._fails, _OFFLINE_AFTER, e)
            return False
        probe_elapsed = time.monotonic() - t0
        self._fails = 0
        self._note_probe_time(probe_elapsed, time.time())
        note = getattr(self.runner, "pmon", None)
        if note is not None:
            msg = note.observe(snap, time.time())
            if msg:
                log.info("[%s] %s", self.entry.name, msg)
        rates = _net_rates(self._prev, snap)
        # 差分速率写回快照：API/客户端直接读 net[i]["rx_rate"/"tx_rate"]
        for i in snap.get("net", []):
            if i["name"] in rates:
                i["rx_rate"], i["tx_rate"] = rates[i["name"]]
        try:
            # 写库走工作线程：storage 锁可能被大历史查询持有数秒，
            # 在协程里同步抢锁会冻结整个事件循环。
            await asyncio.to_thread(self.storage.write_snapshot,
                                    self.entry.id, snap, rates)
        except Exception as e:                          # noqa: BLE001
            self._fails = _OFFLINE_AFTER              # 写库失败影响所有数据，不等滞回直接离线
            self._status = "offline"
            self._last_error = "storage: %s" % e
            return False
        self._status = "degraded" if snap.get("errors") else "online"
        self._last_error = "; ".join(snap["errors"]) if snap.get("errors") else None
        self._prev, self._last_snap, self._last_ok_ts = snap, snap, snap["ts"]
        return True

    async def run_forever(self):
        fails = 0
        while not self._stop:
            t0 = time.monotonic()
            ok = await self.poll_once()
            elapsed = time.monotonic() - t0
            fails = 0 if ok else fails + 1
            # 截止时间制：周期=间隔——探针耗时从睡眠中扣除（超时则背靠背采集），
            # 否则"跑完再睡满 N 秒"会让实际节奏 = N+探针时长，永远达不到设定值。
            # 失败后第一次只等 1s 就重试（SSH 抖动/慢探针通常下一次就好），之后指数退避。
            delay = (max(0.05, self.interval_s - elapsed) if ok else
                     min(60.0, 1.0 if fails == 1 else
                         self.backoff_base * (2 ** min(fails - 2, 10))))
            try:
                await asyncio.wait_for(self._sleep_event().wait(), delay)
            except asyncio.TimeoutError:
                pass

    def _sleep_event(self):
        if not hasattr(self, "_wake"):
            self._wake = asyncio.Event()
        return self._wake

    async def stop(self):
        self._stop = True
        self._sleep_event().set()
        await self.runner.close()


class Scheduler:
    """错峰启动各 ServerMonitor，并支持运行时增删（监控注册同步生效）。"""

    def __init__(self, daemon):
        self._daemon = daemon
        self.monitors: dict[str, ServerMonitor] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    async def start(self):
        entries = [e for e in self._daemon.config.servers if e.enabled]
        n = max(len(entries), 1)
        for i, e in enumerate(entries):
            self._spawn(e, stagger=i * self._daemon.config.daemon.interval_s / n)

    def _make_runner(self, entry: ServerEntry):
        return make_runner(entry,
                           accept_host_keys=self._daemon.config.daemon.accept_host_keys,
                           top_n=self._daemon.config.daemon.top_n,
                           known_hosts=getattr(self._daemon, "known_hosts_path", None))

    def _spawn(self, entry: ServerEntry, stagger: float = 0.0):
        # 同步注册 monitor（add_server 后立即对 snapshot_payload 可见），任务体仅做错峰+循环
        runner = self._make_runner(entry)
        m = ServerMonitor(entry, self._daemon.storage, runner=runner,
                          interval_s=self._daemon.config.daemon.interval_s,
                          timeout_s=self._daemon.config.daemon.probe_timeout_s,
                          top_n=self._daemon.config.daemon.top_n)
        self.monitors[entry.id] = m

        async def _run():
            if stagger:
                await asyncio.sleep(stagger)
            await m.run_forever()

        self._tasks[entry.id] = asyncio.create_task(_run())

    def add_server(self, entry: ServerEntry):
        if entry.enabled:                       # 与 start() 一致：禁用的条目不起任务
            self._spawn(entry)

    async def replace_server(self, entry: ServerEntry):
        """就地替换配置：保留监控任务的状态与最后快照。原先 remove+add 会让状态闪一下
        离线、重连 SSH（最长 12s）、丢网络速率基线——改个显示名也如此。"""
        m = self.monitors.get(entry.id)
        if m is None:
            self.add_server(entry)
            return
        if not entry.enabled:
            self.remove_server(entry.id)
            return
        old, m.entry = m.entry, entry
        if _conn_params(old) != _conn_params(entry):
            old_runner, m.runner = m.runner, self._make_runner(entry)
            await old_runner.close()            # 在途的那次探针会失败一次，滞回会吸收

    def remove_server(self, server_id: str):
        m = self.monitors.pop(server_id, None)
        t = self._tasks.pop(server_id, None)
        if t:
            t.cancel()
        if m:
            asyncio.create_task(m.stop())

    async def stop(self):
        for t in self._tasks.values():
            t.cancel()
        for m in self.monitors.values():
            await m.stop()
        for t in self._tasks.values():
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks.clear()
        self.monitors.clear()
