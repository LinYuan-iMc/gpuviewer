"""客户端数据结构：LRU 缓存、表格模型。"""
import collections

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt


class LRUCache:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self._d: collections.OrderedDict = collections.OrderedDict()

    def get(self, key):
        if key in self._d:
            self._d.move_to_end(key)
            return self._d[key]
        return None

    def put(self, key, value) -> None:
        self._d[key] = value
        self._d.move_to_end(key)
        if len(self._d) > self.capacity:
            self._d.popitem(last=False)


class ProcessTableModel(QAbstractTableModel):
    def __init__(self, headers: list[str], rows=None, parent=None):
        super().__init__(parent)
        self._headers = headers
        self._rows: list[tuple] = list(rows or [])

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self._headers)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        if role in (Qt.DisplayRole, Qt.ToolTipRole):
            try:
                return str(self._rows[index.row()][index.column()])
            except IndexError:
                return None
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self._headers[section]
        return None

    def set_rows(self, rows: list[tuple]) -> None:
        if len(rows) != len(self._rows):
            self.beginResetModel()
            self._rows = list(rows)
            self.endResetModel()
            return
        changed = [i for i, (a, b) in enumerate(zip(self._rows, rows)) if a != b]
        self._rows = list(rows)
        if changed:
            # 一次通知整段：视图对每次 dataChanged 都可能同步重算列宽/几何，逐行发
            # 会让 20 行的表刷新一次要 140ms（2026-12-02 实测），比整段重绘贵得多
            self.dataChanged.emit(self.index(min(changed), 0),
                                  self.index(max(changed), len(self._headers) - 1))
