"""客户端更新检查——第一档：只提醒，不自动替换。

查 GitHub 最新 Release → 与本地版本比较 → 给出"有新版 / 已是最新 / 开发版"。
更新的落地由用户完成（到发布页下载、覆盖旧程序）。

隐私：只向 api.github.com 发一个 GET，不带本机与服务器的任何信息。
daemon 与被监控服务器不参与，也不需要联网。
"""
import requests

from gpuviewer_client import __version__

OWNER_REPO = "LinYuan-iMc/gpuviewer"
RELEASES_LATEST_URL = "https://api.github.com/repos/%s/releases/latest" % OWNER_REPO
RELEASES_PAGE_URL = "https://github.com/%s/releases" % OWNER_REPO
REQUEST_TIMEOUT_S = 5.0                 # 检查失败就失败，不能让"检查更新"无限期挂着
CHECK_INTERVAL_S = 24 * 3600            # 自动检查最多每天一次（未登录限额 60 次/小时）


class UpdateCheckError(Exception):
    """检查失败（网络不通、限流、返回异常）。str(e) 即可直接展示给用户的说明。"""


def parse_version(text):
    """'v2.0.3' / '2.0.3' / '2.0.3-beta.1' → (2, 0, 3)；两段版本末段补 0。

    预发布/构建元数据后缀（-beta.1、+build.7）不参与比较。无法解析返回 None。
    """
    if not text:
        return None
    core = str(text).strip().lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def parse_release(payload):
    """GitHub releases/latest 的 JSON → 精简字典；草稿/预发布/缺字段返回 None。

    只保留界面用得上的字段（不透传作者等无关信息）。
    """
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        return None
    tag = payload.get("tag_name")
    if not tag or parse_version(tag) is None:
        return None
    return {
        "version": str(tag).strip().lstrip("vV"),
        "name": payload.get("name") or tag,
        "published_at": payload.get("published_at") or "",
        "notes": payload.get("body") or "",
        "html_url": payload.get("html_url") or RELEASES_PAGE_URL,
        "assets": [{"name": a.get("name"), "size": a.get("size"),
                    "url": a.get("browser_download_url")}
                   for a in (payload.get("assets") or []) if isinstance(a, dict)],
    }


def evaluate(local_version, release: dict) -> dict:
    """比较本地版本与最新发布版本。

    返回 {status, local, latest}，status 取值：
      update_available  有新版本
      up_to_date        与最新发布相同
      newer_local       本地高于最新发布（开发版）——既不报"已最新"，也不提示降级
    """
    lv = parse_version(local_version)
    rv = parse_version((release or {}).get("version"))
    if lv is None:
        raise UpdateCheckError("本地版本号无法解析：%r" % (local_version,))
    if rv is None:
        raise UpdateCheckError("发布版本号无法解析：%r" % ((release or {}).get("version"),))
    status = ("update_available" if rv > lv else
              "newer_local" if rv < lv else "up_to_date")
    return {"status": status, "local": str(local_version).strip().lstrip("vV"), "latest": release}


def fetch_latest_release(timeout: float = REQUEST_TIMEOUT_S) -> dict:
    """读取 GitHub 最新稳定版 Release；失败统一抛 UpdateCheckError（信息可直接展示）。"""
    try:
        r = requests.get(RELEASES_LATEST_URL, timeout=timeout,
                         headers={"Accept": "application/vnd.github+json",
                                  "User-Agent": "GPUViewer/%s" % __version__})
    except requests.RequestException as e:
        raise UpdateCheckError("无法连接 GitHub（离线或网络受限）：%s" % type(e).__name__)
    if r.status_code == 404:
        raise UpdateCheckError("GitHub 上还没有发布任何版本")
    if r.status_code in (403, 429):
        raise UpdateCheckError("GitHub 的请求次数已达上限，请稍后再试")
    if r.status_code != 200:
        raise UpdateCheckError("GitHub 返回 HTTP %d" % r.status_code)
    try:
        payload = r.json()
    except ValueError:
        raise UpdateCheckError("GitHub 返回的内容无法解析")
    release = parse_release(payload)
    if release is None:
        raise UpdateCheckError("GitHub 返回的发布信息不完整")
    return release


__all__ = ["UpdateCheckError", "parse_version", "parse_release", "evaluate",
           "fetch_latest_release", "RELEASES_LATEST_URL", "RELEASES_PAGE_URL",
           "REQUEST_TIMEOUT_S", "CHECK_INTERVAL_S"]
