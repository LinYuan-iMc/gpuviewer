def test_dialog_save(qapp, make_settings):
    from gpuviewer_client.ui.settings_dialog import SettingsDialog
    s = make_settings()
    dlg = SettingsDialog(s)
    dlg.url_edit.setText("http://9.9.9.9:1")
    dlg.interval_spin.setValue(10.0)
    dlg.accept()                                   # 触发保存
    s2 = make_settings()
    assert s2.base_url == "http://9.9.9.9:1"
    assert s2.interval_s == 10.0


def test_interval_allows_one_second(qapp, make_settings):
    """1s 间隔合法：下限 0.5s，不得被范围钳到 2s（匹配 daemon 1s 采集）。"""
    from gpuviewer_client.ui.settings_dialog import SettingsDialog
    s = make_settings(interval_s=1.0)
    dlg = SettingsDialog(s)
    assert dlg.interval_spin.value() == 1.0        # 打开即显示真实值
    dlg.interval_spin.setValue(0.5)
    dlg._save()
    assert s.interval_s == 0.5


def test_dialog_cancel_keeps_old(qapp, make_settings):
    from gpuviewer_client.settings import AppSettings
    from gpuviewer_client.ui.settings_dialog import SettingsDialog
    s = make_settings(**AppSettings.DEFAULTS)
    s.save()
    dlg = SettingsDialog(s)
    dlg.url_edit.setText("http://9.9.9.9:1")
    dlg.reject()
    s2 = make_settings()
    assert s2.base_url == AppSettings.DEFAULTS["base_url"]


def test_main_window_settings_button(qapp, monkeypatch, client_payload, make_settings):
    from gpuviewer_client.ui.main_window import MainWindow
    s = make_settings()
    s.save()
    w = MainWindow(s)
    opened = []

    class _Sig:
        def connect(self, f):
            pass

    monkeypatch.setattr(
        "gpuviewer_client.ui.main_window.SettingsDialog",
        lambda settings, parent=None: (opened.append(1), type("D", (), {
            "exec": lambda self: 0,
            "check_update_requested": _Sig()})())[1])      # 主窗会连接「检查更新」请求信号
    w.show_settings()
    assert opened == [1]
    w.shutdown()


def test_settings_restart_does_not_block_on_old_poller(qapp, monkeypatch, make_settings):
    """保存设置后热重启轮询：旧 Poller 若卡在 HTTP 里（daemon 不可达——正是改地址的场景），
    主线程不得等它（原先 wait(4000) 让界面冻结最长 3~4s），而是退休保活、新线程立即启动。"""
    import gpuviewer_client.ui.main_window as mw
    s = make_settings()
    s.save()
    calls = []

    class _Sig:
        def connect(self, f):
            pass

    class FakePoller:
        snapshot_ready = _Sig()
        error = _Sig()

        def __init__(self, settings):
            self.running = False

        def start(self):
            self.running = True
            calls.append("start")

        def stop(self):
            calls.append("stop")

        def wait(self, ms):
            calls.append(("wait", ms))
            return True

        def isRunning(self):
            return self.running                # start 之后即"卡在 HTTP 请求里"

    class FakeDialog:
        check_update_requested = _Sig()           # 主窗会连接「检查更新」请求信号

        def __init__(self, settings, parent=None):
            pass

        def exec(self):
            return 1                        # 模拟"保存"

    monkeypatch.setattr(mw, "Poller", FakePoller)
    monkeypatch.setattr(mw, "SettingsDialog", FakeDialog)
    w = mw.MainWindow(s)
    w.start_polling()
    old = w._poller
    w.show_settings()
    assert not [c for c in calls if isinstance(c, tuple)], "主线程等待了旧轮询线程: %s" % calls
    assert calls == ["start", "stop", "start"]
    assert w._retired_pollers == [old]        # 旧线程保活到跑完
    w.shutdown()
