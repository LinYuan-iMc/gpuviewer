"""重绘开销控制：数值动画限帧 + 历史页不可见时不渲染。

背景（2026-12-02 事件级剖析）：每次切换页面后主线程要忙约 245ms，其中约
18 次整窗合成来自数值动画帧——QVariantAnimation 以约 60fps 重绘，而 1s 轮询
下数值每秒都变，等于每秒有 300ms 在全速重绘窗口。另有 86~216ms 的历史图表
渲染发生在页面不可见时（侧栏换机触发的预取）。
"""
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QStackedWidget, QWidget


def _pump(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


# ---------------------------------------------------------------- 数值动画限帧
def test_value_animation_is_frame_limited(qapp, monkeypatch):
    """一次 300ms 过渡的重绘帧数有上限（16ms 一帧 → 约 18 帧，不超过 24），
    且终值精确到位、单调逼近。"""
    from gpuviewer_client.ui.widgets import UsageBar

    bar = UsageBar()
    bar.show()                                   # 可见才动画（不可见时值直接到位）
    frames = []
    monkeypatch.setattr(bar, "update", lambda: frames.append(bar._disp))
    bar.set_value(80.0)
    _pump(450)
    assert bar._disp == 80.0
    assert 10 <= len(frames) <= 24, "重绘 %d 帧——动画帧率异常" % len(frames)
    assert frames == sorted(frames)


def test_unchanged_value_does_not_restart_animation(qapp, monkeypatch):
    """值没变（或变化小于显示精度）就不动：1s 轮询下 80 核机器多数指标每秒几乎不变，
    原先无条件重启动画——15 个控件各 6 帧、每帧连带父卡重绘，是详情页每秒约 300 次
    绘制、主线程卡顿 430ms 的来源。"""
    from gpuviewer_client.ui.widgets import UsageBar

    bar = UsageBar()
    bar.show()
    frames = []
    monkeypatch.setattr(bar, "update", lambda: frames.append(bar._disp))
    bar.set_value(80.0)
    _pump(450)
    n = len(frames)
    bar.set_value(80.0)                          # 同值
    bar.set_value(80.3)                          # 小于显示精度
    _pump(450)
    assert len(frames) == n, "值没变却又画了 %d 帧" % (len(frames) - n)
    assert bar._disp == 80.3


def test_hidden_widget_sets_value_without_animation(qapp):
    """不可见（非当前页/最小化）时不起动画，值直接到位——下次可见时按当前值绘制。"""
    from gpuviewer_client.ui.widgets import UsageBar

    bar = UsageBar()
    bar.set_value(80.0)
    assert bar._disp == 80.0 and not bar._anim.isActive()


def test_first_frame_is_immediate(qapp, monkeypatch):
    """set_value 后立即出第一帧（否则首个步长内还显示旧值，1s 轮询下会一直滞后）。"""
    from gpuviewer_client.ui.widgets import UsageBar

    bar = UsageBar()
    bar.show()
    seen = []
    monkeypatch.setattr(bar, "update", lambda: seen.append(bar._disp))
    bar.set_value(100.0)
    assert seen and seen[0] == 0.0            # 起点
    _pump(130)                                # Windows 粗定时器分辨率 15.6ms：首个步长可能落在 ~62ms
    assert 0.0 < bar._disp < 100.0            # 一步之后已经在动，且尚未到终点


def test_animation_follows_rapid_updates(qapp, monkeypatch):
    """数值连续变化（含反向）：每次都从当前显示值出发追赶，终值精确。"""
    from gpuviewer_client.ui.widgets import UsageBar

    bar = UsageBar()
    bar.show()
    monkeypatch.setattr(bar, "update", lambda: None)
    bar.set_value(100.0)
    _pump(160)
    mid = bar._disp
    assert 0 <= mid < 100
    bar.set_value(10.0)
    _pump(450)
    assert bar._disp == 10.0


def test_none_value_stops_animation(qapp):
    from gpuviewer_client.ui.widgets import UsageBar

    bar = UsageBar()
    bar.set_value(50.0)
    bar.set_value(None)
    _pump(400)
    assert bar._disp is None and not bar._anim.isActive()


def test_dot_breathes_only_when_visible(qapp):
    """状态点的呼吸定时器只在可见时运行：隐藏页面上的状态点原先照样每 66ms 触发一次
    整窗合成请求（90s 内 1350 次），纯空转。"""
    from gpuviewer_client.ui.widgets import Dot
    from PySide6.QtWidgets import QVBoxLayout

    d = Dot()
    assert not d._timer.isActive()
    host = QWidget()
    QVBoxLayout(host).addWidget(d)
    host.show()
    qapp.processEvents()
    assert d._timer.isActive()
    host.hide()
    qapp.processEvents()
    assert not d._timer.isActive()


# ---------------------------------------------------------------- 历史页渲染门控
class _Sig:
    def __init__(self):
        self._f = None

    def connect(self, f):
        self._f = f

    def emit(self, v):
        if self._f:
            self._f(v)




def _sync_fetcher(monkeypatch):
    """同步完成的 fetcher 替身；载荷带 server 名以便区分是哪台机器的数据。"""
    import gpuviewer_client.ui.history_page as hp

    def factory(base, token, sid, keys, t_from, t_to, max_points=500):
        f = type("F", (), {"done": _Sig(), "failed": _Sig()})()
        payload = {"server": sid, "keys": {k: [[0, 1], [1, 2]] for k in keys}}

        def start():
            f.done.emit(payload)
        f.start = start
        return f

    monkeypatch.setattr(hp, "HistoryFetcher", factory)
    return factory


def _stacked(qapp, make_settings, monkeypatch):
    from gpuviewer_client.ui.history_page import HistoryPage

    _sync_fetcher(monkeypatch)
    stack = QStackedWidget()
    other = QWidget()
    page = HistoryPage(make_settings())
    stack.addWidget(other)                       # index 0：别的页面
    stack.addWidget(page)                        # index 1：历史页
    stack.show()
    qapp.processEvents()
    return stack, page


def test_hidden_history_page_defers_render_until_shown(qapp, make_settings, monkeypatch):
    """页面不可见时到达的数据只入缓存不渲染；打开页面时才画。"""
    stack, page = _stacked(qapp, make_settings, monkeypatch)
    page.show_history("l40", 1)                  # 侧栏换机触发的预取：此时用户在看别的页
    assert page._last_payload is None and page._pending_render is True
    stack.setCurrentIndex(1)
    qapp.processEvents()
    assert page._last_payload is not None and page._last_payload["server"] == "l40"
    assert page._pending_render is False
    stack.close()


def test_visible_history_page_renders_immediately(qapp, make_settings, monkeypatch):
    stack, page = _stacked(qapp, make_settings, monkeypatch)
    stack.setCurrentIndex(1)
    qapp.processEvents()
    page.show_history("l40", 1)                  # 用户正在看：数据到了直接画
    assert page._last_payload is not None and page._last_payload["server"] == "l40"
    stack.close()


def test_shown_page_never_displays_another_servers_data(qapp, make_settings, monkeypatch):
    """看过 L40 的历史 → 切走 → 换到 4090（预取在隐藏状态下完成）→ 再打开：
    必须是 4090 的曲线，不能把 L40 的旧图留在 4090 的标题下。"""
    stack, page = _stacked(qapp, make_settings, monkeypatch)
    stack.setCurrentIndex(1)
    qapp.processEvents()
    page.show_history("l40", 1)
    assert page._last_payload["server"] == "l40"
    stack.setCurrentIndex(0)
    qapp.processEvents()
    page.show_history("rtx4090", 1)              # 隐藏状态：不渲染（旧曲线已清、记下待画）
    assert page._pending_render is True
    assert page._rendered_key == ("l40", 1)      # 还没有为 4090 画过
    stack.setCurrentIndex(1)
    qapp.processEvents()
    assert page._last_payload["server"] == "rtx4090"
    assert page._rendered_key == ("rtx4090", 1)
    stack.close()


def test_standalone_page_keeps_rendering(qapp, make_settings, monkeypatch):
    """不在页面容器里的历史页（测试/独立构造）保持原行为：直接渲染。"""
    from gpuviewer_client.ui.history_page import HistoryPage

    _sync_fetcher(monkeypatch)
    page = HistoryPage(make_settings())
    page.show_history("l40", 1)
    assert page._last_payload is not None


def test_render_keeps_crosshair_items(qapp, make_settings, monkeypatch):
    """渲染只增删曲线，不得清掉十字线/取值框：原先 plot.clear() 连它们一起清掉，
    悬停取值自第一次渲染起就失效。"""
    stack, page = _stacked(qapp, make_settings, monkeypatch)
    stack.setCurrentIndex(1)
    qapp.processEvents()
    page.show_history("l40", 1)
    for title, plot in page._plots.items():
        vline, tip = page._cross[title]
        assert vline in plot.getPlotItem().items and tip in plot.getPlotItem().items, title
    stack.close()


def test_render_is_incremental(qapp, make_settings, monkeypatch):
    """同样的序列再次渲染：复用曲线项只换数据；去掉一条序列才移除对应项。"""
    stack, page = _stacked(qapp, make_settings, monkeypatch)
    stack.setCurrentIndex(1)
    qapp.processEvents()
    page.show_history("l40", 1)
    title = next(iter(page._plots))
    before = {k: item for k, (item, _c) in page._curves[title].items()}
    assert before
    page._render(page._last_payload)                           # 同一份数据再渲染
    after = {k: item for k, (item, _c) in page._curves[title].items()}
    assert after == before, "曲线项被销毁重建——渲染不是增量的"
    first_key = next(iter(after))
    payload = {"server": "l40", "keys": {k: v for k, v in page._last_payload["keys"].items()
                                         if k != first_key}}
    page._render(payload)
    assert first_key not in page._curves[title]
    assert before[first_key] not in page._plots[title].getPlotItem().items
    stack.close()
