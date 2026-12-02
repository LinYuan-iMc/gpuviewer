"""GPUViewer 客户端入口：轮转日志 + 应用装配。"""
import logging
import sys
import time
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtWidgets import QApplication

from gpuviewer_client import __version__
from gpuviewer_client.settings import AppSettings
from gpuviewer_client.ui.main_window import MainWindow

LOG_PATH = Path.home() / ".gpuviewer" / "client.log"

if sys.platform == "win32":
    # 显式 AppUserModelID：让任务栏把窗口归到 GPUViewer 名下而非
    # pythonw.exe——否则固定到任务栏的是"裸 Python"（无启动参数，
    # 点击起不来），图标也是通用 Python 图标。
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "LinYuan-iMc.GPUViewer")
    except Exception:
        pass


def setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024,
                                  backupCount=3, encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[handler],
        force=True)
    logging.getLogger("PySide6").setLevel(logging.WARNING)

    class _StderrTee:
        """stderr 同步镜像到日志（pythonw 下 stderr 不可见；PySide6 的
        "Error calling Python override" 类异常走 stderr，不接住即无声）。"""

        def __init__(self, original):
            self._orig = original

        def write(self, s):
            if s.strip():
                logging.getLogger("gpuviewer.stderr").error(s.rstrip())
            try:
                self._orig.write(s)
            except Exception:
                pass

        def flush(self):
            try:
                self._orig.flush()
            except Exception:
                pass

    sys.stderr = _StderrTee(sys.stderr)

    def _hook(t, v, tb):
        logging.getLogger("gpuviewer.fatal").error(
            "未捕获异常:\n%s", "".join(traceback.format_exception(t, v, tb)))

    sys.excepthook = _hook


def _install_qt_message_handler():
    """Qt 致命消息（qFatal）落盘。

    Qt 的 qFatal 不经过 Python 异常体系：它直接 abort()，excepthook/stderr
    tee 都够不到——此前两次闪退（Windows 事件 0xC0000409 @ Qt6Core）日志
    里零痕迹。消息处理器是 abort 前的最后一道钩子，实测能拿到完整文本
    （如 "QThread: Destroyed while thread is still running"）。

    必须同步直写文件并 flush：处理器返回后进程即被终止，任何延迟写入都丢失。
    返回值必须持有引用，否则包装对象被 GC 后处理器失效。
    """
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler

    def handler(kind, context, message):
        try:
            level = {QtMsgType.QtFatalMsg: "FATAL", QtMsgType.QtCriticalMsg: "CRITICAL",
                     QtMsgType.QtWarningMsg: "WARNING"}.get(kind, "DEBUG")
            if level == "DEBUG":
                return                      # QtDebugMsg 量大且无诊断价值
            src = "%s:%d " % (context.file, context.line) if context.file else ""
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write("%s Qt%s gpuviewer.qt %s%s\n" % (
                    logging.Formatter().formatTime(
                        logging.LogRecord("qt", 40, "", 0, "", None, None)),
                    level, src, message))
        except Exception:                   # noqa: BLE001  处理器自身绝不能抛
            pass

    _KEEPERS.append(qInstallMessageHandler(handler))


_KEEPERS: list = []


class StallWatchdog:
    """主线程卡顿自记录：用户报"卡顿"时日志里自带现场，不必事后靠推测。

    做法：主线程自己持一个 16ms 精确定时器，每次触发比较 wall-clock——
    主线程被占住期间定时器停摆，恢复后第一次触发的间隔即卡顿时长。
    超过 STALL_S 记一条 WARNING：时长、当前页、已运行时长、进程累计 CPU——
    足以区分"随运行时长累积的退化"与"一次性重活"。

    为什么不用工作线程心跳：Qt 的队列连接会合并排队的同类信号，主线程
    阻塞 600ms 时实测心跳间隔最大仅 63ms——完全测不出卡顿（首版即踩此坑，
    由子进程测试抓出）。主线程定时器方案无额外线程，也就没有悬挂线程风险。

    纪律：每分钟最多记 MAX_PER_MIN 条，超出则计数、下次记录时补一句汇总。
    """

    STALL_S = 0.2
    MAX_PER_MIN = 12

    def __init__(self, window):
        from PySide6.QtCore import Qt, QTimer

        self._window = window
        self._last = None
        self._t0 = time.perf_counter()
        self._logged: list = []
        self._suppressed = 0
        self._timer = QTimer(window)            # 以主窗为父：随主窗销毁
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

    def _on_tick(self):
        now = time.perf_counter()
        last, self._last = self._last, now
        if last is None or now - last < self.STALL_S:
            return
        gap = now - last
        wall = time.time()
        self._logged = [x for x in self._logged if wall - x < 60]
        if len(self._logged) >= self.MAX_PER_MIN:
            # 超出配额：立即写一条汇总（而非等下次放行时补说——持续卡顿到用户
            # 直接关掉程序时，"下次"永远不会来，最该留下的信息反而丢了）。
            self._suppressed += 1
            if self._suppressed == 1:
                self._logged.append(wall)       # 汇总本身占一个配额，天然限流
                logging.getLogger("gpuviewer.stall").warning(
                    "主线程持续卡顿：本分钟配额已用完，后续卡顿不再逐条记录")
            return
        self._logged.append(wall)
        self._suppressed = 0
        try:
            page = self._window.pages.currentIndex()
        except RuntimeError:                    # 主窗已在销毁
            page = -1
        logging.getLogger("gpuviewer.stall").warning(
            "主线程卡顿 %.0fms | 页面=%d | 已运行 %.1f 小时 | 进程 CPU 累计 %.0fs",
            gap * 1000, page, (time.perf_counter() - self._t0) / 3600, _process_cpu_s())

    def stop(self):
        self._timer.stop()                      # 幂等：QTimer.stop 可重复调用


def _process_cpu_s() -> float:
    """本进程累计 CPU 时间（所有线程，用户+内核，秒）。

    直接用标准库：Windows 上其底层即 GetProcessTimes()。曾手写 Win32 调用，
    但 GetCurrentProcess() 的 64 位伪句柄被 ctypes 默认按 32 位截断，
    传入后成了无效句柄 → 恒返回失败（测试抓出"CPU 累计 -1s"）。
    """
    return time.process_time()


def main():
    setup_logging()
    log = logging.getLogger("gpuviewer.client")
    log.info("客户端启动 v%s", __version__)
    app = QApplication(sys.argv)
    _install_qt_message_handler()          # 须在 QApplication 之后安装
    win = MainWindow(AppSettings())
    watchdog = StallWatchdog(win)
    win.show()
    win.maybe_show_wizard()          # 首启未配置 → 初始化向导（写好地址/token 再开始轮询）
    win.start_polling()
    # 退出时先停看门狗再停窗口：看门狗线程若在主窗销毁后仍投递心跳会触碰已失效对象。
    # 两个钩子的触发顺序不确定，故各自幂等。
    app.aboutToQuit.connect(watchdog.stop)
    app.aboutToQuit.connect(win.shutdown)
    code = app.exec()
    watchdog.stop()                  # 兜底：aboutToQuit 未触发（异常退出路径）时也保证线程已停
    log.info("客户端退出 code=%s", code)
    sys.exit(code)


def _guarded_main():
    """pythonw 无控制台，stderr 不可见——把一切未捕获异常落盘，杜绝无声死亡。"""
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("\n%s 客户端致命异常:\n%s\n" % (
                logging.Formatter().formatTime(
                    logging.LogRecord("fatal", 40, "", 0, "", None, None)),
                traceback.format_exc()))
        raise


if __name__ == "__main__":
    _guarded_main()
