"""pmon 自适应开关 + 探针耗时可观测性。

背景（2026-12-01 线上事故）：共享机 L40 上 nvidia-smi 被训练任务挤占，探针
单次 1.5~2.5s 超过 1s 采样间隔；其中 pmon 占 0.7~1.7s，而它采的逐进程
利用率因驱动未开 accounting 模式恒为空。修复：首探确认无数据即停跑 pmon，
定期重探；探针耗时快慢切换写日志。
"""
import asyncio
import sys

import pytest
from gpuviewer_daemon.probe import runner


# ---------------------------------------------------------------- pmon 开关
def test_pmon_gate_first_probe_always_runs():
    """未决策前恒放行——首探必须跑一次才能知道驱动支不支持。"""
    g = runner._PmonGate()
    assert g.want(now=0.0) is True


def test_pmon_gate_disables_when_no_data_and_rechecks_later():
    """首探无数据 → 关闭；到重探时间放行一次；仍有数据则保持开启。"""
    g = runner._PmonGate()
    now = 1000.0
    msg = g.observe({"pmon_ran": True, "pmon_ok": False}, now)
    assert "accounting" in msg                         # 首次决策告知原因
    assert g.want(now=now + 1) is False                # 已关闭
    assert g.want(now=now + g.RECHECK_S) is True       # 到期放行重探
    # 重探仍无数据：状态未变，不再刷日志
    assert g.observe({"pmon_ran": True, "pmon_ok": False}, now + g.RECHECK_S) is None
    assert g.want(now=now + g.RECHECK_S + 1) is False  # 重探后再次关闭


def test_pmon_gate_stays_on_when_data_present_then_reports_disable():
    """有数据时保持开启；之后驱动关掉 accounting → 记录状态变化。"""
    g = runner._PmonGate()
    assert "开启" in g.observe({"pmon_ran": True, "pmon_ok": True}, 0.0)
    assert g.want(now=5.0) is True
    assert g.observe({"pmon_ran": True, "pmon_ok": True}, 6.0) is None   # 无变化
    msg = g.observe({"pmon_ran": True, "pmon_ok": False}, 7.0)
    assert "已停跑" in msg and g.want(now=8.0) is False


def test_pmon_gate_ignores_snapshots_where_pmon_did_not_run():
    """pmon 未执行的那次快照不能被误判成"无数据"（否则会自我锁死）。"""
    g = runner._PmonGate()
    assert g.observe({"pmon_ran": False, "pmon_ok": False}, 0.0) is None
    assert g._decided is False and g.want(now=1.0) is True


def test_worker_bootstrap_reads_source_until_sentinel():
    """常驻 worker 的引导程序从 stdin 读到哨兵行为止再 exec；哨兵不得出现在探针源码里。"""
    import gpuviewer_daemon.probe.runner as runner
    assert runner._SENTINEL == "__GV_END__" and runner._SENTINEL not in runner._PROBE_SRC
    assert "sys.stdin.readline" in runner._BOOT and repr(runner._SENTINEL + chr(10)) in runner._BOOT


def test_worker_main_answers_each_request_line(monkeypatch):
    """worker 模式：每行一个 JSON 请求、回一行快照；stdin 结束即退出。"""
    import io
    import json

    import gpuviewer_daemon.probe.probe_script as ps
    seen = []

    def fake_collect(**kw):
        seen.append(kw)
        return {"ts": 1.0, "pmon_ran": kw.get("pmon_text") is not None}

    monkeypatch.setattr(ps, "collect", fake_collect)
    monkeypatch.setattr(sys, "argv", ["probe", "worker"])
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"top_n": 3, "pmon_b64": "QUJD"}' + chr(10) + "garbage" + chr(10)))
    ps.main()
    lines = out.getvalue().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["pmon_ran"] is True
    assert seen[0]["top_n"] == 3 and seen[0]["pmon_text"] == "ABC"
    assert seen[1]["top_n"] == 10 and seen[1]["pmon_text"] is None      # 坏行 → 默认请求


# ------------------------------------------------- 探针侧：pmon_has_data / argv
def test_pmon_has_data_detects_numeric_columns():
    from gpuviewer_daemon.probe.probe_script import pmon_has_data
    header = "# gpu   pid  type   sm   mem   enc   dec   command\n"
    assert pmon_has_data(header + "    0   111     C    87     4     0     0   python\n")
    assert pmon_has_data(header + "    0   111     C     -     4     0     0   python\n")
    # 未开 accounting：利用率列全是 "-"（线上实际输出）
    dashed = (header + "    0  4771     G     -     -     -     -   Xorg\n"
              "    0 1802221  C     -     -     -     -   VLLM::Worker_TP\n")
    assert not pmon_has_data(dashed)
    assert not pmon_has_data("") and not pmon_has_data(None)


def test_probe_main_decodes_pmon_argv(monkeypatch):
    """argv[2] 是 base64 的 pmon 输出；缺省 / "-" / "0" / "" 都表示没有。"""
    import base64
    import io
    import json

    import gpuviewer_daemon.probe.probe_script as ps
    seen = {}

    def fake_collect(**kw):
        seen.update(kw)
        return {"ts": 1.0, "pmon_ran": kw.get("pmon_text") is not None, "pmon_ok": False}

    monkeypatch.setattr(ps, "collect", fake_collect)
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    text = "# gpu pid type sm mem enc dec command\n 0 12 C 50 3 0 0 py\n"
    cases = ((["probe", "3"], None), (["probe", "3", "0"], None), (["probe", "3", "-"], None),
             (["probe", "3", base64.b64encode(text.encode()).decode()], text))
    for argv, expect in cases:
        seen.clear()
        buf.seek(0)
        buf.truncate()
        monkeypatch.setattr(sys, "argv", argv)
        ps.main()
        assert seen["pmon_text"] == expect and seen["top_n"] == 3, argv
        assert json.loads(buf.getvalue())["pmon_ran"] is (expect is not None)


def test_probe_main_via_real_subprocess_reports_pmon_flags():
    """真实子进程跑探针 main()：快照必含 pmon_ran/pmon_ok 两个键。

    这两个键是 daemon 侧 _PmonGate 的契约——缺键会被当成"未跑"，
    开关永不决策，pmon 永远照跑（事故场景原样复发）。
    """
    import json
    import subprocess
    from pathlib import Path
    script = Path(runner.__file__).parent / "probe_script.py"
    out = subprocess.run([sys.executable, str(script), "3", "0"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    snap = json.loads(out.stdout.decode("utf-8"))
    assert snap["pmon_ran"] is False          # 没送 pmon 输出 → 未合并
    assert isinstance(snap["pmon_ok"], bool)


def test_collect_never_launches_pmon(monkeypatch, tmp_path):
    """pmon 不再由探针启动（它要观测满 1s，是最慢的一环）：由 daemon 后台异步采样，
    输出经 pmon_text 送入。nvidia-smi 退路只起 query-gpu / compute-apps 两路。"""
    import subprocess

    import gpuviewer_daemon.probe.probe_script as ps
    created = []

    class FakePopen:
        def __init__(self, cmd, **kw):
            created.append(cmd[1])

        def communicate(self, timeout=None):
            return (b"", b"")

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(ps, "_nvml_load", lambda: None)
    pg, pp = ps._nvidia_launch(str(tmp_path))
    assert pg is not None and pp is not None
    assert "pmon" not in created
    snap = ps.collect(base=str(tmp_path), interval=0, top_n=1)
    assert snap["pmon_ran"] is False and snap["pmon_ok"] is False
    assert snap["gpu_source"] == "nvidia-smi"


def test_collect_merges_pmon_text_from_daemon(tmp_path):
    """daemon 送来的 pmon 输出按 pid 合并：sm%/带宽% 进程表可见，pmon_ran/pmon_ok 置位。"""
    import gpuviewer_daemon.probe.probe_script as ps
    text = ("# gpu pid type sm mem enc dec command\n"
            "    0   12345     C    77     5     0     0   python train.py\n")
    snap = ps.collect(base=str(tmp_path), interval=0, top_n=1, pmon_text=text)
    # tmp_path 没有 nvidia 数据：进程表为空，但合并逻辑与标志位可验证
    assert snap["pmon_ran"] is True and snap["pmon_ok"] is True


class _FakeNvml:
    """ctypes 风格的假 NVML 库：2 张卡，各 1 个进程；风扇不支持。"""

    def nvmlInit(self):
        return 0

    def nvmlDeviceGetCount(self, p):
        p._obj.value = 2
        return 0

    def nvmlDeviceGetHandleByIndex(self, i, p):
        p._obj.value = int(getattr(i, "value", i)) + 1
        return 0

    def nvmlDeviceGetUtilizationRates(self, h, p):
        p._obj.gpu, p._obj.memory = 10 * h.value, 20
        return 0

    def nvmlDeviceGetMemoryInfo(self, h, p):            # v1：used 含驱动预留
        p._obj.total, p._obj.free, p._obj.used = 1 << 30, (1 << 30) - (628 << 20), 628 << 20
        return 0

    def nvmlDeviceGetMemoryInfo_v2(self, h, p):         # v2：reserved 单列，used 与 nvidia-smi 一致
        p._obj.total, p._obj.reserved = 1 << 30, 611 << 20
        p._obj.free, p._obj.used = (1 << 30) - (628 << 20), 17 << 20
        return 0

    def nvmlDeviceGetTemperature(self, h, s, p):
        p._obj.value = 50
        return 0

    def nvmlDeviceGetPowerUsage(self, h, p):
        p._obj.value = 123000
        return 0

    def nvmlDeviceGetEnforcedPowerLimit(self, h, p):
        p._obj.value = 300000
        return 0

    def nvmlDeviceGetFanSpeed(self, h, p):
        return 1                                   # NVML_ERROR_NOT_SUPPORTED

    def nvmlDeviceGetName(self, h, buf, n):
        buf.value = b"Fake GPU"
        return 0

    def nvmlDeviceGetUUID(self, h, buf, n):
        buf.value = b"GPU-fake-%d" % h.value
        return 0

    def nvmlDeviceGetComputeRunningProcesses(self, h, cnt, arr):
        cnt._obj.value = 1
        arr[0].pid, arr[0].usedGpuMemory = 100 + h.value, 512 << 20
        return 0


def test_collect_uses_nvml_when_library_loads(monkeypatch, tmp_path):
    """NVML 可用时不碰 nvidia-smi：GPU 指标与进程显存来自驱动库（8 卡约 0.1s）。"""
    import gpuviewer_daemon.probe.probe_script as ps

    def no_launch(*a, **k):
        raise AssertionError("NVML 可用时不应启动 nvidia-smi")

    monkeypatch.setattr(ps, "_nvml_load", lambda: _FakeNvml())
    monkeypatch.setattr(ps, "_nvidia_launch", no_launch)
    snap = ps.collect(base=str(tmp_path), interval=0, top_n=1)
    g0, g1 = snap["gpus"]
    assert (g0["index"], g0["name"], g0["uuid"]) == (0, "Fake GPU", "GPU-fake-1")
    assert g0["utilization"] == 10.0 and g0["mem_utilization"] == 20.0
    assert g0["mem_used"] == 17.0 and g0["mem_total"] == 1024.0    # v2：不含驱动预留（611 MiB）

    assert g0["temperature"] == 50.0 and g0["power_draw"] == 123.0 and g0["power_limit"] == 300.0
    assert g0["fan_speed"] is None and g1["utilization"] == 20.0
    procs = snap["gpu_processes"]
    assert [p["pid"] for p in procs] == [101, 102]
    assert procs[0]["gpu_index"] == 0 and procs[0]["gpu_mem_mb"] == 512.0
    assert snap["gpu_source"] == "nvml"
    assert not [e for e in snap["errors"] if e.startswith(("nvml_gpus", "nvml_procs"))], snap["errors"]   # tmp 目录没有 /proc，主机项报错属正常


def test_collect_falls_back_when_nvml_unavailable(monkeypatch, tmp_path):
    """库找不到 / 初始化失败 → 退回 nvidia-smi 文本路径。"""
    import gpuviewer_daemon.probe.probe_script as ps

    class FakeProc:
        def __init__(self, text):
            self.text = text

        def communicate(self, timeout=None):
            return self.text.encode(), b""

        def kill(self):
            pass

    gpu_csv = "0, NVIDIA L40, GPU-aaaa, 87, 55, 34000, 46068, 45, 180.5, 300, 30\n"
    apps_csv = "GPU-aaaa, 12345, python, 33999\n"
    monkeypatch.setattr(ps, "_nvml_load", lambda: None)
    monkeypatch.setattr(ps, "_nvidia_launch", lambda base, want_pmon=True: (FakeProc(gpu_csv), FakeProc(apps_csv)))
    snap = ps.collect(base=str(tmp_path), interval=0, top_n=1)
    assert snap["gpu_source"] == "nvidia-smi"
    assert snap["gpus"][0]["name"] == "NVIDIA L40" and snap["gpus"][0]["utilization"] == 87.0
    assert snap["gpu_processes"][0]["pid"] == 12345


# ------------------------------------------------------ 调度器：耗时观测与日志
def _monitor(interval_s=1.0, probe_seconds=0.0, fail=False):
    """构造 ServerMonitor：runner 可控耗时/失败。"""
    import time as _t

    from gpuviewer_daemon.scheduler import ServerMonitor

    class R:
        pmon = None

        async def run(self, timeout=10.0):
            if fail:
                raise RuntimeError("ssh: boom")
            await asyncio.sleep(probe_seconds)
            return {"ts": _t.time(), "errors": [], "gpus": [], "net": [], "disks": [],
                    "cpu": {}, "memory": {}, "host": {}, "gpu_processes": [],
                    "top_cpu": [], "top_mem": []}

        async def close(self):
            pass

    class Store:
        def write_snapshot(self, *a, **k):
            pass

    class E:
        id, name, transport = "x", "X", "local"

    return ServerMonitor(E(), Store(), runner=R(), interval_s=interval_s)


@pytest.mark.asyncio
async def test_monitor_exposes_probe_ms_and_logs_slow(caplog):
    """探针耗时进 state()["probe_ms"]；持续慢于间隔 → 记 WARNING（含原因）。"""
    import logging

    m = _monitor(interval_s=0.2, probe_seconds=0.25)
    with caplog.at_level(logging.WARNING, logger="gpuviewer.monitor"):
        for _ in range(8):                            # EMA 收敛到 ~0.25s > 0.2*0.9
            await m.poll_once()
    assert m.state()["probe_ms"] is not None and m.state()["probe_ms"] >= 150
    slow_logs = [r for r in caplog.records if "探针耗时" in r.getMessage()]
    assert slow_logs and slow_logs[0].levelno == logging.WARNING
    assert "nvidia-smi" in slow_logs[0].getMessage()   # 日志里给出排查方向


@pytest.mark.asyncio
async def test_monitor_slow_log_is_rate_limited_not_dropped(caplog):
    """快慢反复切换：60s 窗口内只记一条（限流）；被拦下的切换保留 pending，
    窗口过后补记——不永久丢失。"""
    import logging
    m = _monitor(interval_s=0.2)
    with caplog.at_level(logging.INFO, logger="gpuviewer.monitor"):
        # 4 次切换都挤在同一时刻：只应记下第一条
        m._note_probe_time(0.25, now=1000.0)          # None→快→慢：记
        m._note_probe_time(0.0, now=1000.0)           # 慢→快：被限流，pending
        m._note_probe_time(0.25, now=1000.0)          # 快→慢：被限流，pending
    msgs = [r.getMessage() for r in caplog.records if "探针耗时" in r.getMessage()]
    assert len(msgs) == 1 and "已达采样间隔" in msgs[0]

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="gpuviewer.monitor"):
        m._note_probe_time(0.25, now=1000.0 + 30.0)   # 状态未变，窗口未到：不记
        assert not [r for r in caplog.records if "探针耗时" in r.getMessage()]
        m._note_probe_time(0.0, now=1000.0 + 61.0)    # 窗口已过：补记当前状态（快）
    msgs = [r.getMessage() for r in caplog.records if "探针耗时" in r.getMessage()]
    assert len(msgs) == 1 and "回落" in msgs[0]


@pytest.mark.asyncio
async def test_monitor_logs_offline_transition_once(caplog):
    """采集失败：由在线转离线记一条 WARNING（限流，不逐秒刷屏）。"""
    import logging
    m = _monitor(fail=True)
    with caplog.at_level(logging.WARNING, logger="gpuviewer.monitor"):
        for _ in range(20):
            await m.poll_once()
    logs = [r for r in caplog.records if "采集失败" in r.getMessage()]
    assert len(logs) == 1
    assert "ssh: boom" in logs[0].getMessage()
    assert m.state()["status"] == "offline"


@pytest.mark.asyncio
async def test_monitor_reports_pmon_gate_change(caplog):
    """runner.pmon 的状态变化原因被写入日志；观测后开关生效。"""
    import logging
    import time as _t
    m = _monitor()
    gate = runner._PmonGate()
    m.runner.pmon = gate

    class R(m.runner.__class__):
        async def run(self, timeout=10.0):
            base = await super().run(timeout)
            base.update({"pmon_ran": True, "pmon_ok": False})
            return base

    m.runner.__class__ = R
    with caplog.at_level(logging.INFO, logger="gpuviewer.monitor"):
        await m.poll_once()
    assert any("accounting" in r.getMessage() for r in caplog.records)
    assert gate.want(now=_t.time() + 1) is False       # 观测后关闭


# ============================ /proc 直读替代 ps（探针耗时优化）============================
def _fake_proc_tree(tmp_path, pids, *, page=4096, clk=100, uptime=100000.0, mem_total_kb=1000.0):
    """构造最小 /proc 布局：uptime / meminfo / passwd + 各 pid 的 stat/status/cmdline。
    starttime 设为 uptime - 存活秒数，使 etime 可预测。"""
    base = tmp_path / "proc"
    base.mkdir()
    (base / "uptime").write_text("%.2f 1.0\n" % uptime, encoding="utf-8")
    (base / "meminfo").write_text("MemTotal:       %d kB\n" % int(mem_total_kb), encoding="utf-8")
    (base / "passwd").write_text("root:x:0:0::/root:/bin/bash\njqf:x:1030:1000::/home/jqf:/bin/bash\n",
                                 encoding="utf-8")
    for pid, (uid, alive_s, utime_ticks, rss_pages, cmd) in pids.items():
        d = base / pid
        d.mkdir()
        start_ticks = int((uptime - alive_s) * clk)
        # /proc/<pid>/stat: pid (comm) state ... [11]=utime [12]=stime [19]=starttime [21]=rss
        fields = ["S"] + ["0"] * 10 + [str(utime_ticks), "0"] + ["0"] * 6 + [str(start_ticks)] \
            + ["0"] + [str(rss_pages)]
        (d / "stat").write_text("%s (my proc) %s\n" % (pid, " ".join(fields)), encoding="utf-8")
        (d / "status").write_text("Name:\tmy proc\nUid:\t%s\t%s\t%s\t%s\n" % (uid, uid, uid, uid),
                                  encoding="utf-8")
        (d / "cmdline").write_bytes(cmd.replace(" ", "\x00").encode() + b"\x00")
    return base


def test_proc_meta_matches_ps_semantics(tmp_path):
    """user/etime/cpu%/rss(KB)/pmem/command 与 ps 口径一致（确定性输入）。"""
    from gpuviewer_daemon.probe.probe_script import _proc_meta_from_proc

    # 存活 3600s，累计 CPU 3600 ticks（=36s）→ cpu% = 36/3600*100 = 1.0
    # rss 2560 页 × 4096 = 10 MiB = 10240 KB；mem_total 1024000 KB → pmem = 1.0
    pids = {"4242": ("1030", 3600, 3600, 2560, "python train.py --lr 3e-4")}
    base = _fake_proc_tree(tmp_path, pids, mem_total_kb=1024000.0)
    m = _proc_meta_from_proc(["4242"], str(base))["4242"]
    assert m["user"] == "jqf"                              # uid 1030 → passwd 映射
    assert m["command"] == "python train.py --lr 3e-4"
    assert m["elapsed"] == "01:00:00"                      # 3600s
    assert abs(m["cpu_pct"] - 1.0) < 0.05
    assert m["host_mem_kb"] == 10240.0                     # 页 → KB（不是字节、不是页）
    assert abs(m["host_mem_pct"] - 1.0) < 0.05


def test_proc_meta_etime_formats_like_ps(tmp_path):
    """etime 三种格式与 ps 一致：mm:ss / hh:mm:ss / d-hh:mm:ss。"""
    from gpuviewer_daemon.probe.probe_script import _proc_meta_from_proc

    pids = {"1": ("0", 65, 0, 1, "a"), "2": ("0", 3661, 0, 1, "b"),
            "3": ("0", 90061, 0, 1, "c"), "4": ("0", 59, 0, 1, "d")}
    base = _fake_proc_tree(tmp_path, pids)
    m = _proc_meta_from_proc(["1", "2", "3", "4"], str(base))
    assert m["1"]["elapsed"] == "01:05"
    assert m["2"]["elapsed"] == "01:01:01"
    assert m["3"]["elapsed"] == "1-01:01:01"
    assert m["4"]["elapsed"] == "00:59"


def test_proc_meta_skips_dead_or_mismatched_pids(tmp_path):
    """已退出（目录缺失）的 pid 与 stat 首字段不符的 pid 不进结果。"""
    from gpuviewer_daemon.probe.probe_script import _proc_meta_from_proc

    pids = {"10": ("0", 10, 0, 1, "live")}
    base = _fake_proc_tree(tmp_path, pids)
    # 伪造 pid 不匹配：目录叫 20 但 stat 写的是别的 pid
    d = base / "20"
    d.mkdir()
    (d / "stat").write_text("999 (x) S 0\n", encoding="utf-8")
    m = _proc_meta_from_proc(["10", "20", "30"], str(base))   # 30 目录不存在
    assert list(m) == ["10"]


def test_read_gpu_processes_uses_proc_and_skips_ps(tmp_path, monkeypatch):
    """实机路径（无 ps-gpu.txt）：走 /proc 直读，不再调用 ps 子进程。"""
    import gpuviewer_daemon.probe.probe_script as ps

    (tmp_path / "nvidia-smi-compute-apps.txt").write_text(
        "GPU-abc, 4242, python, 4096\n", encoding="utf-8")
    base = _fake_proc_tree(tmp_path, {"4242": ("0", 60, 60, 1, "VLLM::Worker")})
    # compute-apps fixture 落在 tmp_path 根；/proc 树在其子目录——把 base 指向树，
    # 并让 nvidia 文本经参数直接传入以绕开文件定位
    called = []

    def no_ps(*a, **k):
        called.append(a)
        return ""

    monkeypatch.setattr(ps, "_run_or_read", no_ps)
    gpus = [{"uuid": "GPU-abc", "index": 0}]
    procs = ps.read_gpu_processes(str(base), gpus, text="GPU-abc, 4242, python, 4096\n",
                                  pmon_text="")
    assert called == []                             # ps 未被调用
    assert procs[0]["pid"] == 4242 and procs[0]["command"] == "VLLM::Worker"
    assert procs[0]["elapsed"] == "01:00"


def test_read_gpu_processes_falls_back_to_ps_for_missing(tmp_path, monkeypatch):
    """/proc 读不到的 pid（已退出/无权限）→ 回退 ps 路径补齐，不丢行。"""
    import gpuviewer_daemon.probe.probe_script as ps

    base = _fake_proc_tree(tmp_path, {"1": ("0", 5, 0, 1, "alive")})
    monkeypatch.setattr(ps, "_run_or_read", lambda *a, **k: (
        "2 someone 00:30 5.0 1.0 2048 gone-but-listed\n"))
    procs = ps.read_gpu_processes(
        str(base), [{"uuid": "G", "index": 0}],
        text="G, 1, python, 100\nG, 2, python, 200\n", pmon_text="")
    by_pid = {p["pid"]: p for p in procs}
    assert by_pid[1]["command"] == "alive" and by_pid[1]["elapsed"] == "00:05"
    assert by_pid[2]["user"] == "someone" and by_pid[2]["cpu_pct"] == 5.0
    assert by_pid[2]["command"] == "gone-but-listed"


def test_proc_meta_degrades_gracefully_when_proc_files_missing(tmp_path):
    """/proc/uptime、meminfo 不可读（容器/权限受限）→ 不抛异常：
    全部 pid 落空（交给调用方回退 ps），而非整个探针崩溃。"""
    from gpuviewer_daemon.probe.probe_script import _proc_meta_from_proc

    base = _fake_proc_tree(tmp_path, {"1": ("0", 5, 0, 1, "x")})
    (base / "uptime").unlink()
    (base / "meminfo").unlink()
    assert _proc_meta_from_proc(["1"], str(base)) == {}      # 安静落空

    # 目录完全不存在（回归：线上某次测试用 /nonexistent 触发过 FileNotFoundError）
    assert _proc_meta_from_proc(["1"], "/nonexistent/__gv__") == {}


def test_proc_meta_pmem_none_when_meminfo_unreadable(tmp_path):
    """meminfo 读不到但 uptime 正常 → 其余字段照常，仅 pmem 为 None。"""
    from gpuviewer_daemon.probe.probe_script import _proc_meta_from_proc

    base = _fake_proc_tree(tmp_path, {"1": ("0", 5, 0, 1, "x")})
    (base / "meminfo").unlink()
    m = _proc_meta_from_proc(["1"], str(base))["1"]
    assert m["host_mem_pct"] is None and m["host_mem_kb"] == 4.0
    assert m["elapsed"] == "00:05" and m["command"] == "x"


def test_nvml_meminfo_falls_back_to_v1_without_reserved(tmp_path):
    """驱动没有 v2 接口时退回 v1：used 会含驱动预留（空闲卡显示 0.6G），这是旧驱动口径。"""
    import ctypes

    import gpuviewer_daemon.probe.probe_script as ps

    class V1Only(_FakeNvml):
        nvmlDeviceGetMemoryInfo_v2 = None            # 显式去掉 v2

        def nvmlDeviceGetMemoryInfo(self, h, p):     # v1 口径：used = 真实 + 预留
            p._obj.total, p._obj.free, p._obj.used = 1 << 30, (1 << 30) - (628 << 20), 628 << 20
            return 0

    h = ctypes.c_void_p(1)
    used, total = ps._nvml_meminfo(V1Only(), h)
    assert used == 628.0 and total == 1024.0
