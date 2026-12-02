from gpuviewer_client.models import LRUCache, ProcessTableModel


def test_lru_evicts():
    c = LRUCache(2)
    c.put("a", 1)
    c.put("b", 2)
    assert c.get("a") == 1          # a 变新
    c.put("c", 3)                   # 淘汰 b
    assert c.get("b") is None
    assert c.get("c") == 3


def test_process_model_diff():
    from PySide6.QtCore import QAbstractTableModel
    m = ProcessTableModel(["PID", "CPU%"], [(1, 5.0), (2, 6.0)])
    assert m.rowCount() == 2
    m.set_rows([(1, 5.0), (2, 7.0)])          # 行内变化，行数不变
    assert m.rowCount() == 2
    assert m.data(m.index(1, 1)) == "7.0"
    m.set_rows([(9, 1.0)])
    assert m.rowCount() == 1
    assert m.data(m.index(0, 0)) == "9"
    assert isinstance(m, QAbstractTableModel)


def test_process_model_notifies_changed_rows_once(qapp):
    """行数不变、内容变化：只发一次 dataChanged（整段），不重置模型。
    视图对每次 dataChanged 都可能同步重算，逐行发射会把刷新拖到上百毫秒。"""
    m = ProcessTableModel(["PID", "CPU%"], [(1, 5.0), (2, 6.0), (3, 7.0)])
    seen = []
    m.dataChanged.connect(lambda a, b: seen.append((a.row(), b.row())))
    m.modelReset.connect(lambda: seen.append("reset"))
    m.set_rows([(1, 5.0), (2, 6.5), (3, 7.5)])
    assert seen == [(1, 2)]                     # 一段通知，覆盖变化的行
    m.set_rows([(1, 5.0), (2, 6.5), (3, 7.5)])  # 没变：不通知
    assert seen == [(1, 2)]
