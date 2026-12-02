"""「检查更新」功能（第一档：只提醒 + 打开发布页）的设置项、对话框与主窗口接入。

一律不发真实网络请求：主窗注入 update_fetch 替身；对话框的"打开发布页"被拦截。
"""
import time

import pytest
from gpuviewer_client import updater


def _pump(ms=1500, until=None):
    """跑事件循环 until() 为真或超时。until 为 None 时只跑满 ms 并返回 True。"""
    from PySide6.QtCore import QEventLoop, QTimer
    end = time.monotonic() + ms / 1000.0
    while True:
        if until is not None and until():
            return True
        if time.monotonic() >= end:
            return until is None
        loop = QEventLoop()
        QTimer.singleShot(20, loop.quit)
        loop.exec()


def _local():
    from gpuviewer_client import __version__
    return __version__


def _newer_version():
    a, b, c = updater.parse_version(_local())
    return "%d.%d.%d" % (a, b, c + 1)


def _release(version=None, **kw):
    rel = {"version": version or _newer_version(), "name": "GPUViewer %s" % (version or ""),
           "published_at": "2026-12-02T09:00:00Z",
           "notes": "# GPUViewer\n\n## 修复\n- 示例修复条目",
           "html_url": "https://example.invalid/releases/tag/v%s" % (version or "x"),
           "assets": []}
    rel.update(kw)
    return rel


# ================================================================ 设置项
def test_auto_check_defaults_on(make_settings):
    assert make_settings().auto_check_update is True
    assert make_settings().last_update_check == 0.0


def test_auto_check_bool_round_trips(make_settings):
    """布尔设置从持久化读回来必须还是布尔。

    QSettings 把 False 存成字符串 "false"，bool("false") 为 True——
    照 DEFAULTS 的 `type(v)(stored)` 通用转换会把"关掉自动检查"变成永远开着。"""
    s = make_settings(auto_check_update=False)
    s.save()
    assert make_settings().auto_check_update is False
    s2 = make_settings()
    s2.auto_check_update = True
    s2.save()
    assert make_settings().auto_check_update is True


def test_mark_update_check_writes_only_its_own_key(make_settings):
    """记录"上次检查时间"只写这一个键——不连带把内存里其它设置落盘。"""
    s = make_settings(token="never-saved-token")
    s.mark_update_check(1234.5)
    assert s.last_update_check == 1234.5
    reloaded = make_settings()
    assert reloaded.last_update_check == 1234.5
    assert reloaded.token == ""                      # 未保存的 token 没有被顺带写出去


# ================================================================ 更新对话框
def _dialog(qapp, monkeypatch):
    from gpuviewer_client.ui import update_dialog as ud
    opened = []
    monkeypatch.setattr(ud.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toString()) or True)
    return ud.UpdateDialog(), opened


def test_update_dialog_checking_state(qapp, monkeypatch):
    d, opened = _dialog(qapp, monkeypatch)
    d.show_checking("2.0.2")
    assert "正在检查" in d.heading.text()
    assert "2.0.2" in d.detail.text()
    assert d.notes.isHidden()


def test_update_dialog_update_available(qapp, monkeypatch):
    d, opened = _dialog(qapp, monkeypatch)
    rel = _release("2.0.3", notes="# v2.0.3\n\n- 修复闪退", html_url="https://example.invalid/r203")
    d.show_result({"status": "update_available", "local": "2.0.2", "latest": rel})
    assert "2.0.3" in d.heading.text()
    assert "2.0.2" in d.detail.text() and "2026-12-02" in d.detail.text()
    assert d.notes.toPlainText() == "# v2.0.3\n\n- 修复闪退" and not d.notes.isHidden()
    d.open_btn.click()
    assert opened == ["https://example.invalid/r203"]     # 打开的是这次发布的页面


def test_update_dialog_up_to_date_and_dev_build(qapp, monkeypatch):
    d, _ = _dialog(qapp, monkeypatch)
    d.show_result({"status": "up_to_date", "local": "2.0.3", "latest": _release("2.0.3")})
    assert "已是最新" in d.heading.text() and d.notes.isHidden()
    d.show_result({"status": "newer_local", "local": "2.1.0", "latest": _release("2.0.3")})
    assert "开发版" in d.heading.text() and "2.1.0" in d.detail.text() and "2.0.3" in d.detail.text()
    assert d.notes.isHidden()


def test_update_dialog_error_is_readable_and_offers_page(qapp, monkeypatch):
    d, opened = _dialog(qapp, monkeypatch)
    d.show_error("无法连接 GitHub（离线或网络受限）")
    assert "检查失败" in d.heading.text()
    assert "无法连接" in d.detail.text()
    assert updater.RELEASES_PAGE_URL in d.detail.text()      # 失败时给出可手动访问的地址
    d.open_btn.click()
    assert opened == [updater.RELEASES_PAGE_URL]


def test_update_dialog_takes_version_text_literally(qapp):
    """版本号/说明按纯文本展示：发布说明里的尖括号不被当成富文本解释。"""
    from gpuviewer_client.ui import update_dialog as ud
    d = ud.UpdateDialog()
    d.show_result({"status": "update_available", "local": "2.0.2",
                   "latest": _release("2.0.3", notes="<b>not bold</b> & <img src=x>")})
    assert "<b>" in d.notes.toPlainText() and "<img" in d.notes.toPlainText()


# ================================================================ 设置对话框
def test_settings_dialog_shows_version_and_update_controls(qapp, make_settings):
    from gpuviewer_client.ui.settings_dialog import SettingsDialog
    s = make_settings(auto_check_update=True)
    dlg = SettingsDialog(s)
    assert dlg.version_label.text() == "v" + _local()
    assert dlg.auto_check_box.isChecked()
    fired = []
    dlg.check_update_requested.connect(lambda: fired.append(1))
    dlg.check_update_btn.click()
    assert fired == [1]
    dlg.auto_check_box.setChecked(False)
    dlg._save()
    assert s.auto_check_update is False


def test_settings_check_button_does_not_close_settings(qapp, make_settings):
    """「检查更新」只是发出请求，不能让（模态的）设置对话框关闭。"""
    from gpuviewer_client.ui.settings_dialog import SettingsDialog
    dlg = SettingsDialog(make_settings())
    accepted = []
    dlg.accepted.connect(lambda: accepted.append(1))
    dlg.check_update_btn.click()
    assert accepted == []


# ================================================================ 主窗口接入
@pytest.fixture
def win(qapp, make_settings):
    from gpuviewer_client.ui import main_window as mw
    s = make_settings(auto_check_update=False)            # 测试里不触发每日自动检查
    w = mw.MainWindow(s, update_fetch=lambda: _release())
    yield w
    w.shutdown()


def _thread_done(w):
    t = w._update_thread
    return t is None or not t.isRunning()


def test_manual_check_shows_progress_then_new_version(win):
    win.update_fetch = lambda: _release(notes="- 修复闪退")
    win.check_for_updates(manual=True)
    dlg = win._update_dialog
    assert dlg is not None and "正在检查" in dlg.heading.text()
    assert _pump(until=lambda: "正在检查" not in dlg.heading.text())
    assert _newer_version() in dlg.heading.text()
    assert _local() in dlg.detail.text()
    assert dlg.notes.toPlainText() == "- 修复闪退"
    assert win.settings.last_update_check > 0


def test_manual_check_up_to_date_and_dev_build(win):
    win.update_fetch = lambda: _release(_local())
    win.check_for_updates(manual=True)
    assert _pump(until=lambda: "正在检查" not in win._update_dialog.heading.text())
    assert "已是最新" in win._update_dialog.heading.text()
    assert win.update_hint.isHidden()


def test_manual_check_failure_is_shown_in_dialog(win):
    def boom():
        raise updater.UpdateCheckError("无法连接 GitHub（离线或网络受限）")
    win.update_fetch = boom
    win.check_for_updates(manual=True)
    assert _pump(until=lambda: "正在检查" not in win._update_dialog.heading.text())
    assert "检查失败" in win._update_dialog.heading.text()
    assert updater.RELEASES_PAGE_URL in win._update_dialog.detail.text()
    assert win.update_hint.isHidden()                 # 失败不留"有新版本"的提示


def test_auto_check_is_silent_and_only_shows_hint(win):
    win.settings.auto_check_update = True
    win.settings.last_update_check = 0.0
    win._auto_check_updates()
    assert _pump(until=lambda: _thread_done(win)) and _pump(100)
    assert win._update_dialog is None                # 自动检查绝不弹窗
    assert not win.update_hint.isHidden()
    assert "有新版本" in win.update_hint.text() and _newer_version() in win.update_hint.text()


def test_auto_check_skipped_when_disabled_or_checked_recently(win):
    calls = []
    win.update_fetch = lambda: calls.append(1) or _release()
    win.settings.auto_check_update = False
    win._auto_check_updates()
    assert calls == []

    win.settings.auto_check_update = True
    win.settings.last_update_check = time.time() - 60       # 一分钟前刚查过
    win._auto_check_updates()
    assert calls == []

    win.settings.last_update_check = time.time() - updater.CHECK_INTERVAL_S - 1
    win._auto_check_updates()
    assert _pump(until=lambda: _thread_done(win))      # 请求在后台线程里发出
    assert len(calls) == 1


def test_auto_check_failure_stays_completely_silent(win):
    def boom():
        raise updater.UpdateCheckError("无法连接 GitHub")
    win.settings.auto_check_update = True
    win.settings.last_update_check = 0.0
    win.update_fetch = boom
    win._auto_check_updates()
    assert _pump(until=lambda: _thread_done(win)) and _pump(100)
    assert win._update_dialog is None and win.update_hint.isHidden()


def test_hint_click_opens_dialog_with_known_release(win):
    win.settings.auto_check_update = True
    win.settings.last_update_check = 0.0
    win._auto_check_updates()
    assert _pump(until=lambda: _thread_done(win)) and _pump(100)
    win.update_hint.linkActivated.emit("update")
    dlg = win._update_dialog
    assert dlg is not None and _newer_version() in dlg.heading.text()
    assert dlg.notes.toPlainText()                      # 发布说明一并展示


def test_manual_result_after_dialog_closed_does_not_repop(win):
    """用户在检查完成前关掉了对话框：结果到了不再弹窗；若有新版改为侧栏提示。"""
    def slow():
        time.sleep(0.4)
        return _release()
    win.update_fetch = slow
    win.check_for_updates(manual=True)
    win._update_dialog.reject()                        # 立刻关掉
    assert _pump(until=lambda: _thread_done(win)) and _pump(150)
    assert not win._update_dialog.isVisible()
    assert not win.update_hint.isHidden()


def test_concurrent_checks_are_not_duplicated(win):
    calls = []

    def slow():
        calls.append(1)
        time.sleep(0.4)
        return _release()
    win.update_fetch = slow
    win.check_for_updates(manual=False)
    win.check_for_updates(manual=False)
    assert _pump(until=lambda: _thread_done(win))
    assert len(calls) == 1


def test_shutdown_waits_for_in_flight_check(win):
    """检查进行中退出：主窗必须等这个线程结束，不能带着运行中的线程被销毁。"""
    def slow():
        time.sleep(0.5)
        return _release()
    win.update_fetch = slow
    win.check_for_updates(manual=False)
    t0 = time.monotonic()
    win.shutdown()
    assert time.monotonic() - t0 >= 0.45               # 确实等了
    assert _thread_done(win)


def test_settings_dialog_request_starts_a_check(qapp, make_settings, monkeypatch):
    from gpuviewer_client.ui import main_window as mw
    calls = []

    from PySide6.QtCore import Signal
    from PySide6.QtWidgets import QDialog

    class FakeDialog(QDialog):                      # 须是 QWidget：更新对话框会以它为父
        check_update_requested = Signal()

        def __init__(self, settings, parent=None):
            super().__init__(parent)

        def exec(self):
            self.check_update_requested.emit()         # 用户在设置里点了「检查更新」
            return 0                                  # 随后取消，不保存
    monkeypatch.setattr(mw, "SettingsDialog", FakeDialog)
    s = make_settings(auto_check_update=False)
    w = mw.MainWindow(s, update_fetch=lambda: calls.append(1) or _release())
    try:
        w.show_settings()
        assert _pump(until=lambda: calls) and _pump(until=lambda: _thread_done(w))
        assert calls == [1]
    finally:
        w.shutdown()
