"""更新检查的纯逻辑：版本号解析与比较、GitHub 返回解析、结果判定、请求层的错误归类。

一律不发真实网络请求：请求层用替身。
"""
import pytest
from gpuviewer_client import updater


# ---------------------------------------------------------------- 版本号
@pytest.mark.parametrize("text,expected", [
    ("v2.0.3", (2, 0, 3)),
    ("2.0.3", (2, 0, 3)),
    ("  v2.0.3  ", (2, 0, 3)),
    ("V2.0.3", (2, 0, 3)),
    ("2.1", (2, 1, 0)),                      # 两段版本：末段补 0
    ("v2.0.3-beta.1", (2, 0, 3)),            # 预发布后缀不影响主版本比较
    ("2.0.3+build.7", (2, 0, 3)),
    ("2.0.0", (2, 0, 0)),
    ("0.1.0", (0, 1, 0)),
])
def test_parse_version(text, expected):
    assert updater.parse_version(text) == expected


@pytest.mark.parametrize("text", ["", None, "v", "latest", "2.x.1", "2.0.3.1", "abc", "2..3", "-1.2.3"])
def test_parse_version_rejects_garbage(text):
    assert updater.parse_version(text) is None


# ---------------------------------------------------------------- 结果判定
def _rel(version="2.0.3", **kw):
    """形状与 parse_release 的输出一致（版本号不带 v 前缀）。"""
    base = {"version": version.lstrip("vV"), "name": "x",
            "published_at": "2026-12-02T09:00:00Z",
            "notes": "notes", "html_url": "https://example.invalid/r", "assets": []}
    base.update(kw)
    return base


def test_evaluate_newer_release_available():
    r = updater.evaluate("v2.0.2", _rel("v2.0.3"))
    assert r["status"] == "update_available"
    assert r["local"] == "2.0.2" and r["latest"]["version"] == "2.0.3"


def test_evaluate_up_to_date():
    assert updater.evaluate("2.0.3", _rel("v2.0.3"))["status"] == "up_to_date"


def test_evaluate_local_is_development_build():
    """本地版本高于最新发布（开发版）：不能误报"已是最新"，也不能提示降级。"""
    assert updater.evaluate("2.1.0", _rel("v2.0.3"))["status"] == "newer_local"


def test_evaluate_ordering_across_fields():
    assert updater.evaluate("2.0.9", _rel("v2.0.10"))["status"] == "update_available"
    assert updater.evaluate("2.1.0", _rel("v2.0.99"))["status"] == "newer_local"
    assert updater.evaluate("3.0.0", _rel("v2.99.99"))["status"] == "newer_local"


def test_evaluate_rejects_unparseable_versions():
    with pytest.raises(updater.UpdateCheckError):
        updater.evaluate("not-a-version", _rel("v2.0.3"))
    with pytest.raises(updater.UpdateCheckError):
        updater.evaluate("2.0.2", _rel("banana"))


# ---------------------------------------------------------------- GitHub 返回解析
def _real_payload(**over):
    """取自真实 releases/latest 返回的裁剪样本。"""
    payload = {
        "tag_name": "v2.0.3", "name": "v2.0.3 — 示例标题",
        "draft": False, "prerelease": False,
        "published_at": "2026-12-02T09:00:00Z",
        "html_url": "https://github.com/LinYuan-iMc/gpuviewer/releases/tag/v2.0.3",
        "body": "# GPUViewer v2.0.3\n\n## 修复\n- 示例条目",
        "assets": [{"name": "GPUViewer.exe", "size": 71000000,
                    "browser_download_url": "https://github.com/LinYuan-iMc/gpuviewer/releases/download/v2.0.3/GPUViewer.exe"}],
        "author": {"login": "someone"}, "id": 123, "node_id": "abc",
    }
    payload.update(over)
    return payload


def test_parse_release_extracts_fields():
    rel = updater.parse_release(_real_payload())
    assert rel["version"] == "2.0.3"
    assert rel["name"] == "v2.0.3 — 示例标题"
    assert rel["published_at"] == "2026-12-02T09:00:00Z"
    assert rel["notes"] == "# GPUViewer v2.0.3\n\n## 修复\n- 示例条目"
    assert rel["html_url"].endswith("/releases/tag/v2.0.3")
    assert rel["assets"][0]["name"] == "GPUViewer.exe"
    assert rel["assets"][0]["url"].endswith("/GPUViewer.exe")
    assert "author" not in rel and "node_id" not in rel   # 只留用得上的字段


def test_parse_release_rejects_draft_prerelease_and_junk():
    assert updater.parse_release(_real_payload(draft=True)) is None
    assert updater.parse_release(_real_payload(prerelease=True)) is None
    assert updater.parse_release({"message": "Not Found"}) is None
    assert updater.parse_release(None) is None
    assert updater.parse_release(["x"]) is None
    assert updater.parse_release(_real_payload(tag_name="not-a-version")) is None


def test_parse_release_falls_back_to_releases_page():
    rel = updater.parse_release({k: v for k, v in _real_payload().items() if k != "html_url"})
    assert rel["html_url"] == updater.RELEASES_PAGE_URL


# ---------------------------------------------------------------- 请求层
class _Resp:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


def _patch_get(monkeypatch, responses):
    calls = []

    def fake_get(url, timeout=None, headers=None, **kw):
        calls.append({"url": url, "timeout": timeout, "headers": headers})
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(updater.requests, "get", fake_get)
    return calls


def test_fetch_hits_github_latest_release(monkeypatch):
    calls = _patch_get(monkeypatch, [_Resp(200, _real_payload())])
    rel = updater.fetch_latest_release()
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.github.com/repos/LinYuan-iMc/gpuviewer/releases/latest"
    assert calls[0]["timeout"] and 0 < calls[0]["timeout"] <= 10   # 必须有超时，不能无限等
    assert rel["version"] == "2.0.3"


@pytest.mark.parametrize("status,message", [
    (404, "还没有发布"),
    (403, "上限"),
    (429, "上限"),
    (500, "HTTP 500"),
])
def test_fetch_classifies_http_errors(monkeypatch, status, message):
    _patch_get(monkeypatch, [_Resp(status, {})])
    with pytest.raises(updater.UpdateCheckError) as ei:
        updater.fetch_latest_release()
    assert message in str(ei.value)


def test_fetch_reports_network_failure_readably(monkeypatch):
    _patch_get(monkeypatch, [updater.requests.ConnectionError("boom")])
    with pytest.raises(updater.UpdateCheckError) as ei:
        updater.fetch_latest_release()
    assert "无法连接" in str(ei.value) and "boom" not in str(ei.value)   # 不把底层噪音抛给用户


def test_fetch_reports_bad_json_and_incomplete_payload(monkeypatch):
    _patch_get(monkeypatch, [_Resp(200, None, json_error=True)])
    with pytest.raises(updater.UpdateCheckError, match="无法解析"):
        updater.fetch_latest_release()
    _patch_get(monkeypatch, [_Resp(200, {"tag_name": "garbage"})])
    with pytest.raises(updater.UpdateCheckError, match="不完整"):
        updater.fetch_latest_release()


def test_end_to_end_evaluate_against_fetched_payload(monkeypatch):
    _patch_get(monkeypatch, [_Resp(200, _real_payload())])
    assert updater.evaluate("v2.0.2", updater.fetch_latest_release())["status"] == "update_available"
