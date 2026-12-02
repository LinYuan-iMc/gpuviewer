"""更新对话框：正在检查 / 有新版本 / 已是最新 / 开发版 / 检查失败。

- 调用方用 open()（窗口模态）而非 exec()：检查在后台线程进行，对话框出现后界面不冻结
- 所有文本按纯文本展示：发布说明来自远端，不当富文本解释（不渲染其中的标签或图片）
- 第一档更新方式：只给"打开发布页"入口，不做应用内下载与替换
"""
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
)

from gpuviewer_client import updater


def _date(iso: str) -> str:
    """'2026-12-02T09:00:00Z' → '2026-12-02'。"""
    return (iso or "")[:10]


class UpdateDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("GPUViewer 更新")
        self.setMinimumWidth(480)
        self._url = updater.RELEASES_PAGE_URL
        lay = QVBoxLayout(self)
        self.heading = QLabel("")
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setStyleSheet("font-size:14pt; font-weight:600;")
        self.detail = QLabel("")
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        self.notes = QPlainTextEdit()
        self.notes.setReadOnly(True)
        self.notes.setMaximumHeight(220)
        self.notes.hide()
        self.buttons = QDialogButtonBox()
        self.open_btn = self.buttons.addButton(
            "打开发布页", QDialogButtonBox.ButtonRole.ActionRole)
        self.open_btn.clicked.connect(self._open_page)
        close_btn = self.buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        close_btn.clicked.connect(self.reject)
        lay.addWidget(self.heading)
        lay.addWidget(self.detail)
        lay.addWidget(self.notes, 1)
        lay.addWidget(self.buttons)

    # ---- 各状态 ----
    def show_checking(self, local_version: str):
        self._url = updater.RELEASES_PAGE_URL
        self.heading.setText("正在检查最新版本…")
        self.detail.setText("当前版本 v%s" % local_version)
        self.notes.hide()
        self.open_btn.setEnabled(False)              # 检查中还没有可打开的页面

    def show_result(self, result: dict):
        status = result.get("status")
        latest = result.get("latest") or {}
        local = result.get("local", "")
        self._url = latest.get("html_url") or updater.RELEASES_PAGE_URL
        self.open_btn.setEnabled(True)
        if status == "update_available":
            self.heading.setText("发现新版本 v%s" % latest.get("version", "?"))
            self.detail.setText("当前版本 v%s → 最新版本 v%s · 发布于 %s" % (
                local, latest.get("version", "?"), _date(latest.get("published_at"))))
        elif status == "newer_local":
            # 本地高于最新发布（开发版）：不报"已是最新"，也不提示降级
            self.heading.setText("当前运行的是开发版")
            self.detail.setText("当前版本 v%s 高于最新发布 v%s" % (
                local, latest.get("version", "?")))
        else:
            self.heading.setText("已是最新版本")
            self.detail.setText("当前版本 v%s · 发布于 %s" % (
                local, _date(latest.get("published_at"))))
        notes = (latest.get("notes") or "").strip()
        if status == "update_available" and notes:
            self.notes.setPlainText(notes)
            self.notes.show()
        else:
            self.notes.hide()

    def show_error(self, message: str):
        self._url = updater.RELEASES_PAGE_URL
        self.heading.setText("检查失败")
        # 把地址写出来：离线或受限网络下，用户可以换网络/换机器后手动访问
        self.detail.setText("%s\n\n也可以稍后手动访问发布页：\n%s" % (
            message, updater.RELEASES_PAGE_URL))
        self.notes.hide()
        self.open_btn.setEnabled(True)

    def _open_page(self):
        QDesktopServices.openUrl(QUrl(self._url))
