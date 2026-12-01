"""客户端入口的可观测性：Qt 致命消息落盘 + 主线程卡顿自记录。

背景：
- Qt 的 qFatal 直接 abort，不经过 Python 异常体系。此前两次闪退
  （Windows 事件 0xC0000409 @ Qt6Core.dll）client.log 里零痕迹。
- 用户报"切换页面极其卡顿"时，是新实例无法复现的长时间运行后退化。

崩溃会终止整个进程，故验证在子进程中进行，并断言真实日志文件内容。
"""
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

CLIENT = Path(__file__).resolve().parents[2] / "client"

# Qt qFatal → abort() 的退出码因平台而异（按无符号 32 位表示）：
#   Windows：快速失败异常 STATUS_STACK_BUFFER_OVERRUN = 0xC0000409
#   Linux：进程被 SIGABRT 终止，subprocess 返回 -6 → 0xFFFFFFFA
# 两者都确指"被 abort"，其它任何退出码（如 1 = Python 异常）都不算。
ABORT_EXIT_CODES = frozenset({0xC0000409, 0xFFFFFFFA})


def _run_isolated(body: str, log_path: Path) -> tuple[int, str, str]:
    """子进程执行 body，返回 (退出码, 日志文本, stdout)。日志重定向到 log_path。"""
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(textwrap.dedent(body))
        path = f.name
    try:
        p = subprocess.run([sys.executable, path], capture_output=True, text=True,
                           timeout=120, cwd=str(CLIENT))
    finally:
        os.unlink(path)
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    return p.returncode & 0xFFFFFFFF, text, p.stdout + p.stderr


# ============================ Qt 致命消息落盘 ============================
def _entry(log_path: Path) -> str:
    """子进程公共头：导入入口模块并把日志重定向到临时文件（不碰真实 client.log）。"""
    return textwrap.dedent("""
        import sys, time
        sys.path.insert(0, {client!r})
        import gpuviewer_client.__main__ as m
        import pathlib
        m.LOG_PATH = pathlib.Path({log!r})
        m.setup_logging()
        from PySide6.QtCore import QObject, QEventLoop, QTimer, QtMsgType, qDebug, qWarning, QThread
        from PySide6.QtWidgets import QApplication, QStackedWidget
        app = QApplication([])
    """).format(client=str(CLIENT), log=str(log_path))


def test_qt_fatal_message_is_written_to_log(tmp_path):
    """Qt 致命断言 → 进程被 abort（Windows 0xC0000409 / Linux SIGABRT），
    但日志里必须留下断言文本。"""
    log = tmp_path / "client.log"
    code = _entry(log) + textwrap.dedent("""
        m._install_qt_message_handler()

        class T(QThread):
            def run(self): time.sleep(3)
        t = T(); t.start(); time.sleep(0.1)
        del t                        # 制造 "QThread: Destroyed while thread is still running"
        time.sleep(1.5)
    """)
    exit_code, text, _ = _run_isolated(code, log)
    assert exit_code in ABORT_EXIT_CODES, "期望被 Qt abort，实际 0x%08X" % exit_code
    assert "QThread: Destroyed while thread" in text, "致命消息未落盘"
    assert "QtFATAL" in text


def test_qt_handler_ignores_debug_noise(tmp_path):
    """QtDebugMsg 量大且无价值：不写日志（否则刷爆轮转文件）。"""
    log = tmp_path / "client.log"
    code = _entry(log) + textwrap.dedent("""
        m._install_qt_message_handler()
        qDebug("debug-noise-should-not-appear")
        qWarning("a-warning-should-appear")
    """)
    exit_code, text, _ = _run_isolated(code, log)
    assert exit_code == 0
    assert "debug-noise-should-not-appear" not in text
    assert "a-warning-should-appear" in text and "QtWARNING" in text


def test_handler_reference_is_kept_alive():
    """qInstallMessageHandler 的返回值必须被持有——被 GC 后处理器静默失效。"""
    sys.path.insert(0, str(CLIENT))
    import gpuviewer_client.__main__ as m
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    before = len(m._KEEPERS)
    m._install_qt_message_handler()
    try:
        assert len(m._KEEPERS) == before + 1 and m._KEEPERS[-1] is not None
    finally:
        m._KEEPERS.pop()


def test_appusermodelid_declared_on_windows():
    """任务栏身份（AUMID）必须在模块导入时声明——否则固定到任务栏的是裸 pythonw。"""
    src = (CLIENT / "gpuviewer_client" / "__main__.py").read_text(encoding="utf-8")
    assert "SetCurrentProcessExplicitAppUserModelID" in src


# ============================ 主线程卡顿自记录 ============================
# 首版看门狗用"工作线程心跳"测卡顿，实测测不出（Qt 合并排队的同类信号，
# 主线程阻塞 600ms 时心跳间隔最大仅 63ms）。故测试必须断言"测得的时长与真实
# 阻塞同量级"，而不只是"有日志"。

_WD = textwrap.dedent("""
    class FakeWin(QObject):                 # 须是 QObject：看门狗定时器以主窗为父
        pages = QStackedWidget()

    def block_for(seconds):
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < seconds:   # 硬阻塞：主线程完全无法处理事件
            pass
""")


def test_stall_watchdog_measures_block_duration(tmp_path):
    """主线程被占住 600ms → 记录的卡顿时长必须与真实阻塞同量级（500~900ms），
    并含页面/运行时长/CPU 字段。"""
    log = tmp_path / "client.log"
    code = _entry(log) + _WD + textwrap.dedent("""
        wd = m.StallWatchdog(FakeWin())
        loop = QEventLoop()
        QTimer.singleShot(1500, loop.quit)
        QTimer.singleShot(150, lambda: block_for(0.6))
        loop.exec()
        wd.stop()
    """)
    exit_code, text, out = _run_isolated(code, log)
    assert exit_code == 0, "退出码 0x%08X\n%s" % (exit_code, out[-400:])
    lines = [ln for ln in text.splitlines() if "主线程卡顿 " in ln and "ms |" in ln]
    assert lines, "未记录卡顿:\n%s" % text[-300:]
    ms = int(lines[0].split("主线程卡顿 ")[1].split("ms")[0])
    assert 500 <= ms <= 900, "测得 %dms，与真实阻塞 600ms 相差过大" % ms
    for field in ("页面=", "已运行", "进程 CPU"):
        assert field in lines[0], "缺字段 %s: %s" % (field, lines[0])
    cpu = float(lines[0].split("进程 CPU 累计 ")[1].split("s")[0])
    assert cpu >= 0.0, "CPU 时间读取失败(%s)——该字段用于判断累积退化，不可为 -1" % cpu


def test_stall_watchdog_ignores_short_hitches(tmp_path):
    """低于阈值（200ms）的抖动不记录——正常运行不刷日志。"""
    log = tmp_path / "client.log"
    code = _entry(log) + _WD + textwrap.dedent("""
        wd = m.StallWatchdog(FakeWin())
        loop = QEventLoop()
        QTimer.singleShot(1000, loop.quit)
        QTimer.singleShot(200, lambda: block_for(0.08))    # 80ms：低于阈值
        QTimer.singleShot(500, lambda: block_for(0.08))
        loop.exec()
        wd.stop()
    """)
    exit_code, text, out = _run_isolated(code, log)
    assert exit_code == 0, out[-300:]
    assert "主线程卡顿 " not in text, text[-300:]


def test_stall_watchdog_rate_limits(tmp_path):
    """1 分钟内超过 MAX_PER_MIN 次 → 明细恰好 MAX_PER_MIN 条，且立即写一条汇总。

    汇总必须即时写出：若等"下次放行"再补说，持续卡顿到用户直接关掉程序时，
    最该留下的信息反而丢了。"""
    log = tmp_path / "client.log"
    code = _entry(log) + _WD + textwrap.dedent("""
        m.StallWatchdog.MAX_PER_MIN = 3
        wd = m.StallWatchdog(FakeWin())
        loop = QEventLoop()
        QTimer.singleShot(3200, loop.quit)
        for at in range(150, 3000, 330):                    # ~9 次卡顿
            QTimer.singleShot(at, lambda: block_for(0.25))
        loop.exec()
        wd.stop()
    """)
    exit_code, text, out = _run_isolated(code, log)
    assert exit_code == 0, out[-300:]
    detailed = [ln for ln in text.splitlines() if "主线程卡顿 " in ln and "ms |" in ln]
    assert len(detailed) == 3, "应恰记 MAX_PER_MIN 条明细，实际 %d" % len(detailed)
    summary = [ln for ln in text.splitlines() if "持续卡顿" in ln]
    assert len(summary) == 1, "应恰有 1 条汇总，实际 %d" % len(summary)


def test_stall_watchdog_stop_is_idempotent_and_quiet(tmp_path):
    """stop() 后不再记录；可重复调用；定时器确实停止。"""
    log = tmp_path / "client.log"
    code = _entry(log) + _WD + textwrap.dedent("""
        wd = m.StallWatchdog(FakeWin())
        loop = QEventLoop()
        QTimer.singleShot(300, loop.quit)
        loop.exec()
        wd.stop()
        wd.stop()                                           # 二次调用不应抛
        QTimer.singleShot(100, lambda: block_for(0.5))      # stop 之后再卡顿
        loop2 = QEventLoop()
        QTimer.singleShot(700, loop2.quit)
        loop2.exec()
        print("ACTIVE=" + str(wd._timer.isActive()))
    """)
    exit_code, text, out = _run_isolated(code, log)
    assert exit_code == 0, out[-300:]
    assert "主线程卡顿 " not in text, "stop 后仍在记录:\n%s" % text[-300:]
    assert "ACTIVE=False" in out, out[-300:]
