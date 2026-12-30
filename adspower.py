"""AdsPower Local API and recoverable, single-worker profile creation."""
import json
import logging
import re
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import keychain
import ein
import confirmations

CONNECTION_ERROR = "无法连接 AdsPower，请打开客户端并检查本地 API 端口。"
KERNEL_WAIT_SECONDS = 300
KERNEL_POLL_SECONDS = 10


class AdsError(Exception):
    """A definite rejection from the API."""


class Indeterminate(AdsError):
    """A request did not return a trustworthy application response."""


class KernelInstalling(AdsError):
    """The existing profile is waiting for the client's kernel installation."""


def kernel_installing(message):
    text = str(message).lower()
    if any(word in text for word in ("failed", "failure", "cannot", "error", "失败")):
        return False
    browser = any(word in text for word in ("sunbrowser", "browser", "kernel", "内核"))
    pending = re.search(r"\b(?:being installed|being downloaded|installing|downloading)\b", text)
    return browser and bool(pending or ("正在" in text and any(word in text for word in ("安装", "下载"))))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def rejection(message):
    rules = [
        (("api key", "api-key", "token", "unauthorized", "authentication", "鉴权", "密钥"), "AdsPower 鉴权失败，请检查 API Key。"),
        (("group", "分组"), "AdsPower 环境分组不可用，请在工作区设置中更新分组 ID，再重试此任务。"),
        (("limit", "quota", "balance", "套餐", "上限", "余额"), "AdsPower 已达到调用或环境额度，请检查客户端的额度提示。"),
        (("permission", "forbidden", "权限"), "当前 AdsPower 账号没有执行此操作的权限。"),
        (("kernel", "browser version", "内核", "download"), "浏览器内核尚未就绪，请检查 AdsPower 的内核下载状态。"),
        (("proxy", "代理"), "AdsPower 未能应用代理，请核对协议和代理配置。"),
        (("log in", "login", "登录"), "请登录 AdsPower 客户端后重试。"),
        (("frequency", "frequent", "频繁"), "AdsPower 调用过于频繁，请稍后重试。"),
    ]
    lower = str(message).lower()
    return next((hint for terms, hint in rules if any(v in lower for v in terms)),
                "AdsPower 拒绝了请求，请在客户端查看提示后重试。")


class Client:
    def __init__(self, port, token):
        self.base = f"http://127.0.0.1:{port}"
        self.headers = {"Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = "Bearer " + token
        self.http = build_opener(ProxyHandler({}), NoRedirect())

    def call(self, path, body=None, timeout=15):
        req = Request(self.base + path, headers=self.headers,
                      data=json.dumps(body).encode() if body is not None else None)
        try:
            with self.http.open(req, timeout=timeout) as response:
                result = json.load(response)
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise AdsError("AdsPower 拒绝访问，请检查账号权限和 API Key。") from None
            if exc.code == 429:
                raise AdsError("AdsPower 请求频率超限，请稍后重试。") from None
            raise Indeterminate(f"本地 API 返回 HTTP {exc.code}，请核对环境。") from None
        except (URLError, OSError, HTTPException, ValueError):
            raise Indeterminate(CONNECTION_ERROR) from None
        if not isinstance(result, dict) or "code" not in result:
            raise Indeterminate("本地 API 响应格式异常，请检查端口。")
        if str(result["code"]) != "0":
            if kernel_installing(result.get("msg", "")):
                raise KernelInstalling("AdsPower 正在安装浏览器内核，请等待安装完成。")
            raise AdsError(rejection(result.get("msg", "")))
        return result.get("data") or {}


def open_start_page(connection, url):
    """Use only the local debug port returned for this specific AdsPower profile."""
    if not url:
        return
    address = connection.get("ws", {}).get("selenium")
    if not address and connection.get("debug_port"):
        address = "127.0.0.1:" + str(connection["debug_port"])
    try:
        endpoint = urlsplit("http://" + (address or ""))
        if endpoint.hostname not in ("127.0.0.1", "localhost", "::1") or not endpoint.port:
            raise ValueError
        base = f"http://127.0.0.1:{endpoint.port}"
    except ValueError:
        raise AdsError("窗口已打开，但未取得该环境的本机调试端口，请重试。") from None
    http = build_opener(ProxyHandler({}), NoRedirect())
    try:
        for attempt in range(3):
            with http.open(base + "/json/list", timeout=5) as response:
                targets = json.load(response)
            if any(tab.get("type") == "page" and tab.get("url") == url for tab in targets):
                return
            if attempt < 2:
                time.sleep(0.6)
        request = Request(base + "/json/new?" + quote(url, safe=""), method="PUT")
        with http.open(request, timeout=15) as response:
            target = json.load(response)
        if not target.get("id") or target.get("type") != "page":
            raise ValueError
    except (OSError, HTTPException, ValueError, AttributeError, TypeError):
        raise AdsError("窗口已打开，但启动页未能打开，请重试此任务。") from None


class Worker:
    def __init__(self, store):
        self.store = store
        self.signal = threading.Event()
        self.pace = threading.Lock()
        self.next_call = 0.0

    def client(self):
        cfg = self.store.settings()
        return Client(cfg["api_port"], keychain.read(cfg["api_secret"]))

    def call(self, client, path, body=None, timeout=15):
        with self.pace:
            time.sleep(max(0, self.next_call - time.monotonic()))
            self.next_call = time.monotonic() + 1.05
        return client.call(path, body, timeout)

    def health(self):
        self.call(self.client(), "/status", timeout=4)

    def groups(self):
        client = self.client()
        groups = []
        page = 1
        while True:
            params = urlencode({"page": page, "page_size": 100})
            result = self.call(client, "/api/v1/group/list?" + params)
            batch = result.get("list")
            if not isinstance(batch, list):
                raise AdsError("无法读取 AdsPower 分组列表。")
            groups.extend({"id": str(row["group_id"]), "name": row.get("group_name", "")}
                          for row in batch if row.get("group_id") is not None)
            if len(batch) < 100:
                return groups
            page += 1

    def profiles(self, client, payload):
        data = self.call(client, "/api/v2/browser-profile/list", payload)
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise Indeterminate("AdsPower 环境列表响应不完整，请稍后核对。")
        return data["list"]

    def match(self, client, job):
        page = 1
        while True:
            filters = {"page": page, "limit": 100}
            if job["group_id"]:
                filters["group_id"] = job["group_id"]
            rows = self.profiles(client, filters)
            for row in rows:
                if row.get("name") == job["name"] and row.get("profile_id"):
                    return row
            if len(rows) < 100:
                raise Indeterminate("尚未找到同名环境。请在 AdsPower 核对后再次匹配。")
            page += 1

    def start(self, client, profile_id, restore_tabs=False, waiting=None):
        deadline = None
        while True:
            remaining = deadline - time.monotonic() if deadline is not None else 150
            if remaining <= 0:
                raise AdsError("浏览器内核安装等待超时，请检查 AdsPower 后重试原环境。")
            try:
                return self.call(client, "/api/v2/browser-profile/start", {
                    "profile_id": profile_id, "last_opened_tabs": "1" if restore_tabs else "0",
                }, timeout=min(150, remaining))
            except KernelInstalling:
                if deadline is None:
                    deadline = time.monotonic() + KERNEL_WAIT_SECONDS
                if waiting:
                    waiting()
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(KERNEL_POLL_SECONDS, remaining))
            except AdsError as exc:
                # A timed-out launch or a restart may already have opened the same profile.
                try:
                    status = self.call(client, "/api/v1/browser/active?" + urlencode({"user_id": profile_id}))
                    if status.get("status") == "Active":
                        return status
                except AdsError:
                    pass
                raise exc

    def execute(self, job):
        jid = job["id"]
        failure = "uncertain" if job["state"] == "matching" else "failed"
        try:
            client = self.client()
            self.call(client, "/status", timeout=4)
            profile_id, number = job["profile_id"], job["profile_no"]
            if job["state"] == "matching":
                data = self.match(client, job)
                profile_id, number = data.get("profile_id"), data.get("profile_no")
            elif not profile_id:
                payload = {
                    "name": job["name"], "group_id": self.store.settings()["group_id"],
                    "fingerprint_config": {
                        "random_ua": {"ua_browser": ["chrome"], "ua_system_version": ["Mac OS X"]},
                        "browser_kernel_config": {"type": "chrome", "version": "ua_auto"},
                        "screen_resolution": "1440_900",
                    },
                    "tabs": [job["url"]] if job["url"] else [],
                    "user_proxy_config": {
                        "proxy_soft": "other", "proxy_type": job["protocol"], "proxy_host": job["host"],
                        "proxy_port": job["port"], "proxy_user": job["username"],
                        "proxy_password": keychain.read(job["secret"]),
                    },
                }
                self.store.mark(jid, "creating", group_id=payload["group_id"])
                failure = "uncertain"
                try:
                    data = self.call(client, "/api/v2/browser-profile/create", payload, timeout=60)
                except Indeterminate:
                    raise
                except AdsError:
                    failure = "failed"
                    raise
                if not isinstance(data, dict) or not data.get("profile_id"):
                    raise Indeterminate("创建响应缺少环境 ID，请核对同名环境。")
                profile_id, number = data["profile_id"], data.get("profile_no")
            self.store.mark(jid, "starting", profile_id=str(profile_id), profile_no=number or None)
            failure = "failed"
            if not number:
                rows = self.profiles(client, {"profile_id": [str(profile_id)], "limit": 1})
                number = next((r.get("profile_no") for r in rows if str(r.get("profile_id")) == str(profile_id)), None)
                if not number:
                    raise AdsError("环境已创建，编号尚未同步，请重试此任务。")
                self.store.mark(jid, "starting", profile_no=str(number))
            restore_tabs = ein.download_pending(self.store, jid) or ein.submission_pending(self.store, jid)
            def waiting():
                self.store.mark(jid, "waiting_kernel")
                with self.store.db(True) as db:
                    db.execute("""UPDATE ein_applications SET step='等待浏览器内核安装',updated=?
                        WHERE window_id=? AND state='pending' AND submitted_at=''""", (ein.stamp(), jid))
            connection = self.start(client, str(profile_id), restore_tabs=restore_tabs, waiting=waiting)
            if not restore_tabs:
                open_start_page(connection, job["url"])
            self.store.mark(jid, "done")
            ein.resume_environment(self.store, jid)
            ein.run_for_window(self.store, jid, connection)
        except (AdsError, RuntimeError) as exc:
            self.store.mark(jid, failure, str(exc))
            ein.window_failure(self.store, jid, failure, str(exc))
        except Exception as exc:
            logging.error("Window %d: %s", jid, type(exc).__name__)
            self.store.mark(jid, failure, "执行中断，请检查 AdsPower 后重试此任务。")
            ein.window_failure(self.store, jid, failure, "窗口启动中断，请检查 AdsPower。")

    def run(self):
        while True:
            self.signal.clear()
            job = self.store.claim()
            if job:
                self.execute(job)
            uploaded = confirmations.process_one(self.store)
            if not job and not uploaded:
                self.signal.wait(3)
