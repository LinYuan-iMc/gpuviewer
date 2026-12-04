"""探针的部分结果：nvidia-smi 超时不得拖垮整份快照。

背景（2026-12-02 线上）：L40 负载 30~55 时三个 nvidia-smi 一起变慢，各自等 6s
串行最坏 18s；外层 10s 超时一到，连已经读好的 CPU/内存/网络也一起作废，
daemon 标离线、客户端横幅闪现、历史曲线出现缺口——每小时数次。
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "daemon"))
import gpuviewer_daemon.probe.probe_script as probe  # noqa: E402
import gpuviewer_daemon.probe.runner as runner  # noqa: E402

FIX = Path(__file__).parents[1] / "fixtures" / "proc"


class _Hanging:
    """永不结束的 nvidia-smi：communicate 到点抛 TimeoutExpired，kill 只做记录。"""

    def __init__(self):
        self.timeouts = []
        self.killed = False

    def communicate(self, timeout=None):
        self.timeouts.append(timeout)
        raise subprocess.TimeoutExpired("nvidia-smi", timeout)

    def kill(self):
        self.killed = True


def test_nvidia_timeout_keeps_host_data(monkeypatch):
    procs = (_Hanging(), _Hanging())            # nvidia-smi 退路的两路查询
    monkeypatch.setattr(probe, "_nvml_load", lambda: None)       # 强制走 nvidia-smi 退路
    monkeypatch.setattr(probe, "_nvidia_launch", lambda base, want_pmon=True: procs)
    snap = probe.collect(str(FIX), interval=0, top_n=3)
    assert "nvidia-smi gpu: timeout" in snap["errors"]
    assert snap["gpus"] == [] and snap["gpu_processes"] == []
    assert snap["cpu"].get("cores"), "GPU 超时把主机数据也一起丢了"
    assert all(p.killed for p in procs), "超时的 nvidia-smi 没有被 kill"
    # 没拿到 pmon 输出不算"跑了但没数据"——否则 daemon 会当成驱动未开 accounting，停跑 6 小时
    assert snap["pmon_ran"] is False


def test_nvidia_waits_share_one_budget(monkeypatch):
    """三路 nvidia-smi 共用 NVIDIA_BUDGET_S：第一路把预算耗尽，后面只剩最小值。
    对照：旧实现各等 6s，本用例在旧实现下 seen == [6, 6]。"""
    clock = [1000.0]
    real = time

    class _FakeTime:
        monotonic = staticmethod(lambda: clock[0])
        time = staticmethod(real.time)
        sleep = staticmethod(real.sleep)

    monkeypatch.setattr(probe, "time", _FakeTime)
    seen = []

    def fake_collect(proc, timeout=6):
        seen.append(round(max(0.05, timeout), 2))
        clock[0] += max(0.05, timeout)              # 假装等满了这段时间
        return "", True

    monkeypatch.setattr(probe, "_nvidia_collect", fake_collect)
    monkeypatch.setattr(probe, "_nvml_load", lambda: None)
    monkeypatch.setattr(probe, "_nvidia_launch", lambda base, want_pmon=True: (1, 2))
    probe.collect(str(FIX), interval=0, top_n=3)
    assert len(seen) == 2
    assert probe.NVIDIA_BUDGET_S - 0.01 <= seen[0] <= probe.NVIDIA_BUDGET_S
    assert sum(seen) <= probe.NVIDIA_BUDGET_S + 0.2, "三路等待没有共用一个预算: %s" % seen


@pytest.mark.skipif(sys.platform == "win32", reason="进程组清理是 POSIX 语义")
async def test_worker_timeout_kills_children(tmp_path, monkeypatch):
    """worker 卡死不回答时，超时后整个进程组被清理：它派生的子进程不能残留。"""
    pid_file = tmp_path / "child.pid"
    monkeypatch.setattr(runner, "_PROBE_SRC",
                        "import subprocess, time, pathlib" + chr(10)
                        + "p = subprocess.Popen(['sleep', '100'])" + chr(10)
                        + "pathlib.Path(%r).write_text(str(p.pid))" % str(pid_file) + chr(10)
                        + "time.sleep(100)" + chr(10))
    r = runner.LocalRunner()
    r._sampler.start = lambda: None
    with pytest.raises(runner.ProbeError, match="timeout"):
        await r.run(timeout=1.5)
    pid = int(pid_file.read_text())
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail("worker 超时后子进程 sleep(%d) 仍存活——进程组没有被清理" % pid)
    await r.close()


def test_slow_read_top_still_lands_in_snapshot(monkeypatch):
    """read_top 放在线程里与 read_cpu 窗口并行，但必须等它结束再组装快照：
    漏掉 join 时 read_top 一慢（高负载机上 0.5s），TOP 进程表就是空的（线上 L40 实际发生）。"""
    import time as _t

    def slow_read_top(base, top_n):
        _t.sleep(0.5)                               # 比 read_cpu 的 0.2s 采样窗口慢
        return ([{"pid": 1, "user": "u", "cpu": 1.0, "mem": 1.0, "command": "init"}],
                [{"pid": 1, "user": "u", "cpu": 1.0, "mem": 1.0, "command": "init"}])

    monkeypatch.setattr(probe, "_nvml_load", lambda: None)
    monkeypatch.setattr(probe, "read_top", slow_read_top)
    monkeypatch.setattr(probe, "read_disks", lambda base: [])
    monkeypatch.setattr(probe, "read_net", lambda base: [])
    monkeypatch.setattr(probe, "_nvidia_launch", lambda base, want_pmon=True: (None, None))
    t0 = _t.monotonic()
    snap = probe.collect(base=str(FIX), interval=0.2, top_n=5)
    assert len(snap["top_cpu"]) == 1 and len(snap["top_mem"]) == 1
    assert _t.monotonic() - t0 >= 0.5                # 确实等了慢的那一步
