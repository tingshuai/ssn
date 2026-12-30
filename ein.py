"""Run the recorded EIN workflow in an AdsPower profile and persist its outcome."""
import json
import logging
import re
import time
import csv
import io
import uuid
import shutil
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import documents
import keychain
import confirmations

OFFICIAL_HOST = "sa.www4.irs.gov"
DEFAULTS = {
    "start_month": "December", "start_year": "2026", "county": "",
    "role": "owner", "designee_first_name": "", "designee_last_name": "", "designee_phone": "",
    "designee_street": "", "designee_city": "", "designee_state": "", "designee_zip": "",
    "designee_authorized": "",
}


class NeedsInput(Exception):
    pass


class BrowserError(Exception):
    pass


class NetworkError(BrowserError):
    """A recognized browser transport error; never a form validation failure."""


NETWORK_RETRY_DELAYS = (2, 5)
TRANSIENT_NETWORK_ERRORS = re.compile(
    r"\bERR_(?:EMPTY_RESPONSE|CONNECTION_(?:RESET|CLOSED|REFUSED|TIMED_OUT|ABORTED)|"
    r"TIMED_OUT|NETWORK_CHANGED|PROXY_CONNECTION_FAILED|TUNNEL_CONNECTION_FAILED|"
    r"SOCKS_CONNECTION_FAILED|NAME_NOT_RESOLVED|INTERNET_DISCONNECTED)\b")


def browser_network_error(text):
    error = TRANSIENT_NETWORK_ERRORS.search(text)
    if error:
        return NetworkError(f"IRS 页面连接失败（{error.group()}），请检查该环境的代理连接。")
    return None


class Rejected(BrowserError):
    pass


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def business_name(identity):
    return confirmations.name_of(identity)


def phone_digits(value):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise NeedsInput("关联的电话号码须为有效的十位美国电话号码。")
    return digits


def queue_batch(store, data):
    try:
        request_id = str(uuid.UUID(str(data.get("request_id"))))
    except ValueError:
        raise documents.DocumentError("申请请求标识无效。") from None
    kind = data.get("kind", "fedex")
    if kind not in ("fedex", "hissn"):
        raise documents.DocumentError("所选资料类型无效。")
    label = "HISSN 资料" if kind == "hissn" else "FedEx 运单"
    selected = data.get("rows")
    if not isinstance(selected, list) or not 1 <= len(selected) <= 100:
        raise documents.DocumentError(f"请勾选 1 至 100 条 {label}。")
    references = []
    for row in selected:
        if not isinstance(row, list) or len(row) != 2 or any(type(v) is not int or v < 1 for v in row):
            raise documents.DocumentError("所选资料的来源编号无效。")
        references.append(tuple(row))
    if len(set(references)) != len(references):
        raise documents.DocumentError("所选资料包含重复记录。")
    provided = data.get("options", {})
    if not isinstance(provided, dict) or any(key not in DEFAULTS for key in provided):
        raise documents.DocumentError("申请配置字段无效。")
    options = dict(DEFAULTS, **provided)
    if any(not isinstance(value, str) or len(value) > 256 or any(ord(c) < 32 for c in value)
           for value in options.values()):
        raise documents.DocumentError("申请配置含无效字符或超出长度限制。")
    options = {key: value.strip() for key, value in options.items()}
    if options["role"] not in ("owner", "third_party"):
        raise documents.DocumentError("请选择经营者本人或受委托第三方。")
    if options["designee_authorized"] not in ("", "yes", "no"):
        raise documents.DocumentError("第三方授权确认选项无效。")
    if options["start_month"] not in ("January", "February", "March", "April", "May", "June",
                                       "July", "August", "September", "October", "November", "December"):
        raise documents.DocumentError("开业月份无效。")
    if not re.fullmatch(r"[12][0-9]{3}", options["start_year"]):
        raise documents.DocumentError("开业年份须为四位数字。")
    batch_payload = dict(rows=selected, options=options)
    if kind == "hissn":
        batch_payload["kind"] = kind
    payload = json.dumps(batch_payload, sort_keys=True, ensure_ascii=False)
    with store.db(True) as db:
        batch = db.execute("SELECT * FROM ein_batches WHERE request_id=?", (request_id,)).fetchone()
        if batch:
            if batch["payload_json"] != payload:
                raise documents.DocumentError("同一请求标识已用于另一组资料或配置。")
            return dict(ids=json.loads(batch["application_ids_json"]), duplicate=True)
        cfg = db.execute("SELECT url FROM settings WHERE id=1").fetchone()
        target = urlsplit(cfg["url"])
        if target.scheme != "https" or target.hostname != OFFICIAL_HOST or not target.path.startswith("/applyein"):
            raise documents.DocumentError("请先将启动网址配置为 IRS 官方 EIN 申请页。")
        ids = []
        for sheet_id, source_row in references:
            existing = db.execute(f"SELECT * FROM ein_applications WHERE {kind}_sheet_id=? AND {kind}_source_row=?",
                                  (sheet_id, source_row)).fetchone()
            if kind == "hissn":
                identity = db.execute("SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?",
                                      (sheet_id, source_row)).fetchone()
                if not identity:
                    raise documents.DocumentError("找不到所选 HISSN 资料，请刷新列表。")
                if not existing:
                    used = db.execute("""SELECT 1 FROM ein_applications a JOIN hissn_records h
                        ON h.sheet_id=a.hissn_sheet_id AND h.source_row=a.hissn_source_row
                        WHERE replace(replace(h.ssn,'-',''),' ','')=replace(replace(?,'-',''),' ','') LIMIT 1""",
                                      (identity["ssn"],)).fetchone()
                    if identity["application_status"] or used:
                        raise documents.DocumentError(f"HISSN 原行 {source_row} 已有结果或同一 SSN 已关联申请，请查看原记录。")
                shipment = (db.execute("SELECT * FROM fedex_shipments WHERE sheet_id=? AND source_row=?",
                                       (existing["fedex_sheet_id"], existing["fedex_source_row"])).fetchone()
                            if existing else documents.unassigned_shipment(db))
                if not shipment:
                    raise documents.DocumentError("未关联的 FedEx 电话记录数量不足，请减少所选 HISSN 资料或导入运单。")
            else:
                shipment = db.execute("SELECT * FROM fedex_shipments WHERE sheet_id=? AND source_row=?",
                                      (sheet_id, source_row)).fetchone()
                if not shipment:
                    raise documents.DocumentError("找不到所选 FedEx 运单，请刷新列表。")
            try:
                phone_digits(shipment["phone"])
            except NeedsInput as exc:
                raise documents.DocumentError(f"FedEx 工作表 {shipment['sheet_id']} 原行 {shipment['source_row']} 的电话无效。{exc}") from None
            if existing and existing["state"] in ("running", "succeeded", "uncertain"):
                raise documents.DocumentError(f"原行 {source_row} 的申请已执行或正在核对，请查看该行进度。")
            if existing and existing["state"] == "pending" and not existing["error"]:
                raise documents.DocumentError(f"原行 {source_row} 的申请已经排队，请等待执行。")
            if existing:
                application_id, window_id = existing["id"], existing["window_id"]
                if window_id:
                    window = db.execute("SELECT state FROM windows WHERE id=?", (window_id,)).fetchone()
                    if window["state"] in ("checking", "creating", "starting", "waiting_kernel", "matching", "uncertain"):
                        raise documents.DocumentError("该关联的窗口正在启动或等待核对，请稍后重试。")
                    db.execute("UPDATE windows SET state='queued',error='',updated=? WHERE id=?", (stamp(), window_id))
                else:
                    window_id = store.reserve_window(db, existing["request_id"], data.get("revision"))
            else:
                if kind == "fedex":
                    identity = documents.unassigned_identity(db)
                    if not identity:
                        raise documents.DocumentError("未关联的 HISSN 资料数量不足，请减少所选运单或导入资料。")
                seed = ("hissn:" if kind == "hissn" else "") + f"{sheet_id}:{source_row}"
                application_request = str(uuid.uuid5(uuid.UUID(request_id), seed))
                window_id = store.reserve_window(db, application_request, data.get("revision"))
                application_id = db.execute("""INSERT INTO ein_applications(request_id,hissn_sheet_id,hissn_source_row,
                    fedex_sheet_id,fedex_source_row,phone,window_id,created,updated) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (application_request, identity["sheet_id"], identity["source_row"], shipment["sheet_id"], shipment["source_row"],
                     shipment["phone"].strip(), window_id, stamp(), stamp())).lastrowid
                db.execute("""UPDATE hissn_records SET application_phone=?,business_name=?
                    WHERE sheet_id=? AND source_row=?""", (shipment["phone"].strip(), business_name(identity),
                        identity["sheet_id"], identity["source_row"]))
            db.execute("""UPDATE ein_applications SET state='pending',step='排队中',error='',submitted_at='',window_id=?,
                uncertainty_scope='',config_json=?,updated=? WHERE id=?""", (window_id, json.dumps(options, ensure_ascii=False), stamp(), application_id))
            if existing:
                current_identity = db.execute("SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?",
                    (existing["hissn_sheet_id"], existing["hissn_source_row"])).fetchone()
                db.execute("UPDATE hissn_records SET application_status='',business_name=? WHERE sheet_id=? AND source_row=?",
                           (business_name(current_identity), existing["hissn_sheet_id"], existing["hissn_source_row"]))
                db.execute("UPDATE fedex_shipments SET application_status='' WHERE sheet_id=? AND source_row=?",
                           (existing["fedex_sheet_id"], existing["fedex_source_row"]))
            ids.append(application_id)
        db.execute("INSERT INTO ein_batches VALUES(?,?,?)", (request_id, payload, json.dumps(ids)))
    return dict(ids=ids, duplicate=False)


def county_from_zip(directory, postal_code, proxy_settings=None):
    """Resolve unambiguous counties from a public nationwide file, without sending an address."""
    postal_code = re.sub(r"\D", "", postal_code)
    path = directory / "county-zcta2020.txt"
    if not path.exists():
        url = "https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt"
        openers = [build_opener(ProxyHandler({}))]
        if proxy_settings and proxy_settings["protocol"] in ("http", "https"):
            password = keychain.read(proxy_settings["secret"])
            proxy = (proxy_settings["protocol"] + "://" + quote(proxy_settings["username"], safe="") + ":"
                     + quote(password, safe="") + "@" + proxy_settings["host"] + ":" + proxy_settings["port"])
            openers.append(build_opener(ProxyHandler({"https": proxy})))
        for http in openers:
            try:
                request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with http.open(request, timeout=30) as response:
                    content = response.read(12 * 1024 * 1024)
                header = next(csv.reader(io.StringIO(content.decode("utf-8-sig")), delimiter="|"))
                if not {"GEOID_ZCTA5_20", "NAMELSAD_COUNTY_20"}.issubset(header):
                    raise ValueError
                temporary = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
                temporary.write_bytes(content)
                temporary.replace(path)
                break
            except Exception:
                continue
        else:
            raise NeedsInput("County 缺失，公共县区资料暂不可用。请在申请设置中填写实际所在县。") from None
    matches = {row["NAMELSAD_COUNTY_20"] for row in csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig")), delimiter="|")
               if row["GEOID_ZCTA5_20"] == postal_code[:5]}
    if len(matches) != 1:
        raise NeedsInput("County 缺失，邮编对应多个县或未收录，请填写实际所在县。")
    return matches.pop().removesuffix(" County")


class DevTools:
    def __init__(self, address):
        import websocket
        endpoint = urlsplit(address)
        if endpoint.scheme != "ws" or endpoint.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise BrowserError("浏览器调试连接须位于本机。")
        self.socket = websocket.create_connection(address, timeout=15, suppress_origin=True, http_proxy_host=None,
                                                  http_no_proxy=["127.0.0.1", "localhost", "::1"])
        self.sequence = 0
        self.events = deque(maxlen=1000)

    def close(self):
        self.socket.close()

    def call(self, method, params=None):
        self.sequence += 1
        self.socket.send(json.dumps(dict(id=self.sequence, method=method, params=params or {})))
        while True:
            message = json.loads(self.socket.recv())
            if message.get("method"):
                self.events.append(message)
            if message.get("id") == self.sequence:
                if "error" in message:
                    if method == "Page.navigate":
                        failure = browser_network_error(str(message["error"].get("message", "")))
                        if failure:
                            raise failure
                    raise BrowserError("浏览器自动化接口未能执行操作。")
                result = message.get("result", {})
                if method == "Page.navigate" and result.get("errorText"):
                    failure = browser_network_error(str(result["errorText"]))
                    if failure:
                        raise failure
                    raise BrowserError("IRS 页面导航失败，请核对该窗口。")
                return result

    def event(self, timeout):
        import websocket
        if self.events:
            return self.events.popleft()
        self.socket.settimeout(timeout)
        try:
            return json.loads(self.socket.recv())
        except websocket.WebSocketTimeoutException:
            return {}


class Page(DevTools):
    def __init__(self, connection):
        self.start_url = "https://sa.www4.irs.gov/applyein/"
        address = connection.get("ws", {}).get("selenium", "")
        if not address and connection.get("debug_port"):
            address = "127.0.0.1:" + str(connection["debug_port"])
        endpoint = urlsplit("http://" + address)
        if endpoint.hostname not in ("127.0.0.1", "localhost", "::1") or not endpoint.port:
            raise BrowserError("AdsPower 未返回有效的本机调试端口。")
        self.debug_port = endpoint.port
        http = build_opener(ProxyHandler({}))
        with http.open(f"http://127.0.0.1:{endpoint.port}/json/list", timeout=10) as response:
            targets = json.load(response)
        candidates = [target for target in targets if target.get("type") == "page"
                      and urlsplit(target.get("url", "")).hostname == OFFICIAL_HOST]
        if len(candidates) != 1:
            raise BrowserError("该环境需有且仅有一个 IRS EIN 申请标签页，请核对窗口后重试。")
        super().__init__(candidates[0]["webSocketDebuggerUrl"])

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", dict(expression=expression, returnByValue=True, awaitPromise=True))
        if "exceptionDetails" in result:
            raise BrowserError("页面结构与预期不同，请核对当前申请步骤。")
        return result.get("result", {}).get("value")

    def snapshot(self):
        return self.evaluate("""(() => ({
            url: location.href, text: document.body?.innerText || '',
            controls: Array.from(document.querySelectorAll('input,select,button,a[id]')).map(e => ({
                tag: e.tagName, id: e.id, name: e.name, type: e.type, value: e.value,
                text: e.innerText || '', checked: e.checked,
                label: e.labels ? Array.from(e.labels).map(l => l.innerText).join(' ') : '',
                options: e.tagName === 'SELECT' ? Array.from(e.options).map(o => ({text: o.text, value: o.value})) : []
            })),
            errors: Array.from(document.querySelectorAll('[role="alert"],.usa-alert--error')).map(e => e.innerText)
        }))()""")

    def ready(self, expected=None, timeout=50):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.snapshot()
            body = state["text"]
            if urlsplit(state["url"]).hostname == OFFICIAL_HOST or state["url"].startswith("chrome-error://chromewebdata/"):
                failure = browser_network_error(body)
                if failure:
                    raise failure
            if urlsplit(state["url"]).hostname != OFFICIAL_HOST:
                raise BrowserError("申请页离开了 IRS 官网，已暂停该任务。")
            if re.search(r"unable to (?:provide you with|assign).*EIN", body, re.I):
                raise Rejected("IRS 明确未分配 EIN，请查看官网的参考编号及处理说明。")
            if "sessionExpired" in state["url"] or "serviceUnavailable" in state["url"]:
                raise BrowserError("IRS 会话已过期或当前服务不可用，请查看该窗口。")
            if "ERR_" in body or "This site can’t be reached" in body:
                raise BrowserError("IRS 页面连接失败，请检查该环境的代理连接后重试。")
            if re.search(r"captcha|verify you are human|security challenge", body, re.I):
                raise NeedsInput("官网要求人工完成验证，请在对应 AdsPower 窗口处理后重试。")
            if state["errors"]:
                raise NeedsInput("官网提示需补充或修正信息，请检查对应 AdsPower 窗口。")
            if body.strip() and body.strip() != "Loading..." and "Your application is being processed" not in body:
                if not expected or expected in body or expected in state["url"]:
                    return state
            time.sleep(0.25)
        raise BrowserError("等待 IRS 申请页面响应超时。")

    def click(self, text):
        self.ready()
        return self.evaluate("""(() => {
            const text = """ + json.dumps(text.lower()) + """;
            const matches = Array.from(document.querySelectorAll('a,button')).filter(e =>
                e.innerText.trim().toLowerCase() === text && e.getClientRects().length && !e.disabled);
            if (matches.length !== 1) throw new Error('ambiguous action');
            matches[0].click(); return true;
        })()""")

    def radio(self, name, value):
        self.ready()
        self.evaluate("""(() => {
            const matches = Array.from(document.querySelectorAll('input[type="radio"]')).filter(e =>
                e.name === """ + json.dumps(name) + """ && e.value === """ + json.dumps(value) + """);
            if (matches.length !== 1) throw new Error('missing radio');
            matches[0].click(); return true;
        })()""")

    def choose(self, label):
        controls = self.ready()["controls"]
        matches = [control for control in controls if control["type"] == "radio"
                   and control["label"].strip().lower().startswith(label.lower())]
        if len(matches) != 1:
            raise NeedsInput("官网选项与录制流程不同，请核对当前页面。")
        self.radio(matches[0]["name"], matches[0]["value"])

    def fill(self, label, value, *, by_name=False):
        self.ready()
        self.evaluate("""(() => {
            const normalize = text => text.replace(/\\*/g, '').replace(/\\s+/g, ' ').trim().toLowerCase();
            const label = normalize(""" + json.dumps(label) + """);
            const matches = Array.from(document.querySelectorAll('input,select')).filter(e =>
                """ + ("(e.name === " + json.dumps(label) + " || e.id === " + json.dumps(label) + ")" if by_name
                         else "e.labels && Array.from(e.labels).some(l => normalize(l.innerText) === label)") + """);
            if (matches.length !== 1) throw new Error('missing field');
            const field = matches[0], value = """ + json.dumps(str(value)) + """;
            let selected = value;
            if (field.tagName === 'SELECT') {
                const option = Array.from(field.options).find(o => normalize(o.value) === normalize(value) ||
                    normalize(o.text) === normalize(value) || normalize(o.text).replace(/\\s*\\([^)]*\\)$/, '') === normalize(value));
                if (!option) throw new Error('missing option');
                selected = option.value;
            }
            const prototype = field.tagName === 'SELECT' ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
            Object.getOwnPropertyDescriptor(prototype, 'value').set.call(field, selected);
            field.dispatchEvent(new Event('input', {bubbles:true}));
            field.dispatchEvent(new Event('change', {bubbles:true}));
            field.dispatchEvent(new Event('blur', {bubbles:true}));
            return true;
        })()""")

    def next(self, expected=None):
        previous = self.ready()
        self.click("Continue")
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            state = self.ready()
            if "The following error has occurred" in state["text"]:
                raise NeedsInput("官网校验未通过，请检查对应窗口中的字段提示。")
            if expected and expected in state["url"]:
                return state
            if not expected and (state["url"] != previous["url"] or state["text"] != previous["text"]):
                return state
            time.sleep(0.25)
        raise NeedsInput("当前步骤尚未通过，请核对页面提示及填写内容。")

    def download(self, directory, timeout=40):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        attempt = directory / ("download-" + uuid.uuid4().hex)
        attempt.mkdir(mode=0o700)
        session, guid, completed = None, None, False
        try:
            http = build_opener(ProxyHandler({}))
            with http.open(f"http://127.0.0.1:{self.debug_port}/json/version", timeout=10) as response:
                session = DevTools(json.load(response)["webSocketDebuggerUrl"])
            frame = self.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
            session.call("Browser.setDownloadBehavior", dict(behavior="allowAndName", downloadPath=str(attempt), eventsEnabled=True))
            self.click("Download EIN Confirmation Letter (PDF)")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                event = session.event(min(1, max(.01, deadline - time.monotonic())))
                params = event.get("params", {})
                if event.get("method") == "Browser.downloadWillBegin" and params.get("frameId") == frame:
                    candidate = params.get("guid", "")
                    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate) or (guid and guid != candidate):
                        raise BrowserError("本次确认信下载事件不唯一，请核对原窗口。")
                    guid = candidate
                if event.get("method") != "Browser.downloadProgress" or not guid or params.get("guid") != guid:
                    continue
                if params.get("state") == "canceled":
                    raise BrowserError("确认信下载已取消，可在原窗口补下载。")
                if params.get("state") == "completed":
                    source = attempt / guid
                    if not source.is_file() or not 5 < source.stat().st_size <= confirmations.MAX_PDF:
                        raise BrowserError("浏览器未保存完整确认信，可在原窗口补下载。")
                    path = attempt / "confirmation.pdf"
                    source.replace(path)
                    path.chmod(0o600)
                    completed = True
                    return path
            raise BrowserError("EIN 已分配，确认信下载超时，可在原窗口补下载。")
        finally:
            if session:
                try:
                    session.socket.settimeout(2)
                    if guid and not completed:
                        session.call("Browser.cancelDownload", dict(guid=guid))
                    session.call("Browser.setDownloadBehavior", dict(behavior="default", eventsEnabled=False))
                except Exception:
                    pass
                session.close()
            if not completed:
                shutil.rmtree(attempt, ignore_errors=True)


def progress(store, application_id, step):
    with store.db(True) as db:
        db.execute("UPDATE ein_applications SET step=?,updated=? WHERE id=?", (step, stamp(), application_id))


def confirmation_file(store, application_id):
    with store.db() as db:
        try:
            row = confirmations.application(db, application_id)
            return confirmations.local_file(store.path.parent, row)
        except (confirmations.ConfirmationError, OSError) as exc:
            raise documents.DocumentError(str(exc)) from None


def attach_confirmation(store, application_id, path):
    root = (store.path.parent / "confirmations" / str(application_id)).resolve()
    path = path.resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != ".pdf" or not path.is_file():
        raise BrowserError("确认信保存位置无效。")
    if not 5 < path.stat().st_size <= confirmations.MAX_PDF:
        raise BrowserError("确认信文件大小无效。")
    relative = str(path.relative_to(store.path.parent.resolve()))
    with store.db(True) as db:
        application = db.execute("SELECT * FROM ein_applications WHERE id=? AND state='succeeded'", (application_id,)).fetchone()
        if not application:
            raise documents.DocumentError("须先核对 EIN 分配结果。")
        identity = db.execute("SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?",
                              (application["hissn_sheet_id"], application["hissn_source_row"])).fetchone()
        info = confirmations.validate_pdf(path.read_bytes(), application["ein"], business_name(identity))
        db.execute("""UPDATE ein_applications SET confirmation_path=?,confirmation_sha256=?,confirmation_size=?,
            error='',updated=? WHERE id=?""", (relative, info["sha256"], info["size"], stamp(), application_id))
        db.execute("UPDATE hissn_records SET confirmation_file=? WHERE sheet_id=? AND source_row=?",
                   (relative, application["hissn_sheet_id"], application["hissn_source_row"]))
        confirmations.enqueue(db, application_id, info["sha256"], info["size"])
        upload = db.execute("SELECT state,file_id FROM confirmation_uploads WHERE application_id=?", (application_id,)).fetchone()
        if upload["state"] == "stored":
            db.execute("UPDATE hissn_records SET confirmation_file=? WHERE sheet_id=? AND source_row=?",
                       ("server:" + upload["file_id"], application["hissn_sheet_id"], application["hissn_source_row"]))


def preflight(store, identity, application):
    options = dict(DEFAULTS, **json.loads(application["config_json"]))
    required = ("first_name", "last_name", "street", "city", "state", "postal_code", "ssn")
    missing = [documents.FIELDS["hissn"][key][0] for key in required if not identity[key]]
    if options["role"] == "third_party":
        labels = dict(designee_first_name="代理人名", designee_last_name="代理人姓", designee_phone="代理人电话",
                      designee_street="代理人街道", designee_city="代理人城市", designee_state="代理人州", designee_zip="代理人邮编")
        missing.extend(label for key, label in labels.items() if not options[key])
        if options["designee_authorized"] != "yes":
            missing.append("申请人签署的第三方授权确认")
    if missing:
        raise NeedsInput("缺少" + "、".join(missing) + "。请补充后在原关联上继续。")
    if len(re.sub(r"\D", "", identity["ssn"])) != 9:
        raise NeedsInput("HISSN 记录的 SSN 格式无效，请修正资料。")
    phone_digits(application["phone"])
    if options["role"] == "third_party":
        phone_digits(options["designee_phone"])
    options["county"] = options["county"] or county_from_zip(store.path.parent, identity["postal_code"], store.settings())
    return options


def verify_assignment(page, identity, expected_ein=""):
    assignment = page.ready("einAssignment", timeout=150)
    match = re.search(r"EIN assigned\s+([0-9]{2}-[0-9]{7})", assignment["text"], re.I)
    if not match or "successfully assigned" not in assignment["text"].lower():
        raise BrowserError("官网尚未返回可核对的 EIN 分配结果，请核对原窗口。")
    legal_name = re.search(r"Legal name\s+([^\r\n]+)", assignment["text"], re.I)
    normalize = lambda value: " ".join(re.findall(r"[A-Z0-9]+", value.upper()))
    if not legal_name or normalize(business_name(identity)) != normalize(legal_name.group(1)):
        raise BrowserError("分配页姓名与本条 HISSN 资料不一致，文件未下载，需要核对。")
    if expected_ein and match.group(1) != expected_ein:
        raise BrowserError("分配页 EIN 与已记录结果不一致，文件未下载，需要核对。")
    return match.group(1)


def workflow(page, identity, application, options, update, submitting):
    """Use visible form controls for each recorded step."""
    name = business_name(identity)
    page.call("Page.navigate", dict(url=page.start_url))
    page.ready("Begin Application Now")
    page.click("Begin Application Now")
    page.ready("legalStructure")
    update("1 Legal Structure")
    page.radio("legalStructureInput", "SOLE_PROPRIETOR")
    page.radio("solePropStructureInput", "SOLE_PROPRIETOR")
    page.radio("reasonForApplyingInputControl", "NEW_BUSINESS")
    page.next("identityOfEntities")

    update("2 Identity")
    ssn = re.sub(r"\D", "", identity["ssn"])
    formatted_ssn = f"{ssn[:3]}-{ssn[3:5]}-{ssn[5:]}"
    for field, value in (("responsibleSsn", formatted_ssn), ("responsibleFirstName", identity["first_name"].upper()),
                         ("responsibleMiddleName", (identity.get("middle_name") or "").upper()),
                         ("responsibleLastName", identity["last_name"].upper())):
        page.fill(field, value, by_name=True)
    page.radio("entityRoleRadioInput", "yes" if options["role"] == "owner" else "no")
    page.next()
    if options["role"] == "third_party":
        page.ready("thirdPartyEntries")
        page.radio("thirdPartyDesigneeInput", "yes")
        page.radio("thirdPartyComplianceInput", "yes")
        for field, key in (("responsibleFirstName", "designee_first_name"), ("responsibleLastName", "designee_last_name"),
                           ("physicalStreet", "designee_street"), ("physicalCity", "designee_city"),
                           ("physicalState", "designee_state"), ("physicalZipCode", "designee_zip")):
            page.fill(field, options[key].upper(), by_name=True)
        page.fill("thePhone", phone_digits(options["designee_phone"]), by_name=True)
        page.next("addAddresses")

    update("3 Addresses")
    page.ready("addAddresses")
    for field, key in (("physicalStreet", "street"), ("physicalCity", "city"),
                       ("physicalState", "state"), ("physicalZipCode", "postal_code")):
        value = re.sub(r"\D", "", identity[key]) if key == "postal_code" else identity[key]
        page.fill(field, value, by_name=True)
    page.fill("thePhone", phone_digits(application["phone"]), by_name=True)
    page.choose("No")
    page.next()
    state = page.ready()
    if "verifyAddresses" in state["url"]:
        raise NeedsInput("官网要求核对或标准化地址，请在该窗口确认实际地址后继续。")
    page.ready("additionalDetails")

    update("4 Additional Details")
    for field, value in (("dbaNameInput", name), ("countyInput", options["county"]), ("stateInput", identity["state"]),
                         ("startDateMonthInput", options["start_month"]), ("startDateYearInput", options["start_year"])):
        page.fill(field, value, by_name=True)
    for question in ("highwayVehiclesInput", "gamblingWagerInput", "fileForm720Input", "atfInput", "hasEmployeesInput"):
        page.radio(question, "no")
    page.next("activityAndServices")
    page.choose("Retail")
    page.choose("Selling goods exclusively over the Internet")
    page.next("reviewAndSubmit")

    update("5 Review & Submit")
    page.choose("Receive letter digitally in the next step")
    review = page.ready()["text"]
    normalized = re.sub(r"[^A-Z0-9]", "", review.upper())
    expected = (name, identity["street"], identity["postal_code"], phone_digits(application["phone"]),
                re.sub(r"\D", "", identity["ssn"])[-4:], options["county"],
                "INTERNET SALES", "STARTED A NEW BUSINESS", options["start_month"] + options["start_year"])
    if any(re.sub(r"[^A-Z0-9]", "", value.upper()) not in normalized for value in expected):
        raise NeedsInput("提交前汇总信息与关联资料或视频选项不一致，请核对该窗口。")
    submitting()
    page.click("Submit EIN Request")
    return verify_assignment(page, identity)


def workflow_with_recovery(page, identity, application, options, update, submitting):
    """Restart only unsubmitted steps, keeping the same page and source records."""
    submitted = False
    last_step = "打开官网"

    def checkpoint(step):
        nonlocal last_step
        last_step = step
        update(step)

    def submit_once():
        nonlocal submitted
        submitted = True
        submitting()

    for attempt in range(len(NETWORK_RETRY_DELAYS) + 1):
        try:
            return workflow(page, identity, application, options, checkpoint, submit_once)
        except NetworkError as exc:
            if submitted:
                raise
            if attempt == len(NETWORK_RETRY_DELAYS):
                raise NetworkError("网络连接重试后仍失败，原资料和环境已保留。" + str(exc)) from None
            update(f"网络异常 · {last_step} · 第 {attempt + 1}/{len(NETWORK_RETRY_DELAYS)} 次重试")
            time.sleep(NETWORK_RETRY_DELAYS[attempt])


def run_for_window(store, window_id, connection, page_factory=None):
    with store.db(True) as db:
        row = db.execute("SELECT * FROM ein_applications WHERE window_id=?", (window_id,)).fetchone()
        if not row or row["state"] in ("running", "uncertain") or (row["state"] == "pending" and row["error"]):
            return
        application = dict(row)
        identity = dict(db.execute("SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?",
                                  (row["hissn_sheet_id"], row["hissn_source_row"])).fetchone())
        application.update(first_name=identity["first_name"], middle_name=identity["middle_name"], last_name=identity["last_name"])
        download_only = row["state"] == "succeeded"
        if download_only:
            upload = db.execute("SELECT * FROM confirmation_uploads WHERE application_id=?", (row["id"],)).fetchone()
            if row["download_job_state"] == "running":
                return
            if any(confirmations.availability(store.path.parent, application, upload)):
                db.execute("UPDATE ein_applications SET download_job_state='' WHERE id=?", (row["id"],))
                return
            confirmations.invalidate_local(db, row)
            db.execute("UPDATE ein_applications SET download_job_state='running',updated=? WHERE id=?", (stamp(), row["id"]))
        if not download_only:
            db.execute("UPDATE ein_applications SET state='running',error='',submitted_at='',updated=? WHERE id=?", (stamp(), row["id"]))
    page = None
    try:
        if not download_only:
            options = preflight(store, identity, application)
        page = (page_factory or Page)(connection)
        if not download_only:
            def submitting():
                with store.db(True) as db:
                    db.execute("UPDATE ein_applications SET submitted_at=?,updated=? WHERE id=?", (stamp(), stamp(), row["id"]))
            assigned = workflow_with_recovery(page, identity, application, options,
                                lambda step: progress(store, row["id"], step), submitting)
            documents.record_application_result(store, row["id"], "成功", ein=assigned)
            application["ein"] = assigned
            with store.db(True) as db:
                db.execute("UPDATE ein_applications SET download_job_state='running' WHERE id=?", (row["id"],))
        verify_assignment(page, identity, application["ein"])
        progress(store, row["id"], "6 EIN Assignment · 下载确认信")
        path = page.download(store.path.parent / "confirmations" / str(row["id"]))
        attach_confirmation(store, row["id"], path)
        progress(store, row["id"], "EIN 已成功 · 确认信已下载")
        page.click("Exit Application")
    except Exception as exc:
        known = isinstance(exc, (NeedsInput, BrowserError, confirmations.ConfirmationError))
        message = str(exc) if known else "执行中断，请检查该 AdsPower 窗口后继续。"
        if not known:
            logging.error("EIN application %s: %s", row["id"], type(exc).__name__)
        with store.db() as db:
            current = dict(db.execute("SELECT * FROM ein_applications WHERE id=?", (row["id"],)).fetchone())
        if current["state"] == "succeeded":
            state = "succeeded"
        elif isinstance(exc, Rejected):
            documents.record_application_result(store, row["id"], "失败", error=message)
            state = "failed"
        elif current["submitted_at"]:
            state = "uncertain"
            message = "提交结果待核对。" + message
        elif isinstance(exc, NeedsInput):
            state = "pending"
        else:
            documents.record_application_result(store, row["id"], "失败", error=message)
            state = "failed"
        with store.db(True) as db:
            db.execute("UPDATE ein_applications SET state=?,uncertainty_scope=?,error=?,updated=? WHERE id=?",
                       (state, "submission" if state == "uncertain" else "", message, stamp(), row["id"]))
    finally:
        with store.db(True) as db:
            db.execute("UPDATE ein_applications SET download_job_state='' WHERE id=? AND download_job_state='running'", (row["id"],))
        if page:
            page.close()


def queue_download(store, application_id):
    with store.db(True) as db:
        try:
            row = confirmations.application(db, application_id)
        except confirmations.ConfirmationError as exc:
            raise documents.DocumentError(str(exc)) from None
        upload = db.execute("SELECT * FROM confirmation_uploads WHERE application_id=?", (application_id,)).fetchone()
        if any(confirmations.availability(store.path.parent, row, upload)):
            return
        if row["download_job_state"] in ("queued", "running"):
            return
        window = db.execute("SELECT state FROM windows WHERE id=?", (row["window_id"],)).fetchone()
        if not window:
            raise documents.DocumentError("该申请尚未关联 AdsPower 窗口。")
        if window["state"] not in ("done", "failed"):
            raise documents.DocumentError("该窗口正在处理，请稍后重试。")
        confirmations.invalidate_local(db, row)
        db.execute("UPDATE windows SET state='queued',error='',updated=? WHERE id=?", (stamp(), row["window_id"]))
        db.execute("UPDATE ein_applications SET download_job_state='queued',error='',step='补下载确认信',updated=? WHERE id=?", (stamp(), application_id))


def download_pending(store, window_id):
    with store.db() as db:
        row = db.execute("SELECT * FROM ein_applications WHERE window_id=? AND state='succeeded'", (window_id,)).fetchone()
        if not row:
            return False
        row = confirmations.application(db, row["id"])
        upload = db.execute("SELECT * FROM confirmation_uploads WHERE application_id=?", (row["id"],)).fetchone()
        return not any(confirmations.availability(store.path.parent, row, upload))


def submission_pending(store, window_id):
    with store.db() as db:
        return bool(db.execute("""SELECT 1 FROM ein_applications WHERE window_id=? AND state='uncertain'
            AND (submitted_at<>'' OR uncertainty_scope='submission')""", (window_id,)).fetchone())


def resume_environment(store, window_id):
    with store.db(True) as db:
        db.execute("""UPDATE ein_applications SET state='pending',uncertainty_scope='',error='',
            step='环境已核对，排队中',updated=? WHERE window_id=? AND state='uncertain'
            AND uncertainty_scope='environment' AND submitted_at=''
            AND EXISTS(SELECT 1 FROM windows WHERE id=? AND state='done' AND profile_id IS NOT NULL)""",
                   (stamp(), window_id, window_id))


def window_failure(store, window_id, state, error):
    with store.db() as db:
        application = db.execute("SELECT * FROM ein_applications WHERE window_id=?", (window_id,)).fetchone()
    if not application or application["state"] == "succeeded":
        return
    if state == "failed" and not application["submitted_at"]:
        documents.record_application_result(store, application["id"], "失败", error=error)
    else:
        with store.db(True) as db:
            scope = "submission" if application["submitted_at"] else "environment"
            db.execute("UPDATE ein_applications SET state='uncertain',uncertainty_scope=?,error=?,updated=? WHERE id=?",
                       (scope, error, stamp(), application["id"]))
