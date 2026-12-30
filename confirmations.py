"""Validate confirmation ownership and manage an idempotent server upload queue."""
import hashlib
import io
import json
import re
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from pypdf import PdfReader

import keychain

MAX_PDF = 16 * 1024 * 1024


class ConfirmationError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def name_of(identity):
    values = dict(identity)
    return " ".join(" ".join(values.get(key) or "" for key in ("first_name", "middle_name", "last_name")).split()).upper()


def validate_pdf(content, expected_ein, expected_name):
    """Fail closed for unreadable/scanned/ambiguous letters. Never log PDF text."""
    if not 5 < len(content) <= MAX_PDF or not content.startswith(b"%PDF-") or not content.rstrip().endswith(b"%%EOF"):
        raise ConfirmationError("确认信文件格式或大小无效，请核对原窗口。")
    try:
        reader = PdfReader(io.BytesIO(content), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 20:
            raise ValueError
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        raise ConfirmationError("确认信无法解析，请人工核对后处理，尚未关联文件。") from None
    eins = {a + "-" + b for a, b in re.findall(r"(?<![0-9])([0-9]{2})\s*[-‐‑–]\s*([0-9]{7})(?![0-9])", text)}
    words = re.findall(r"[A-Z0-9]+", expected_name.upper())
    normalized = " ".join(re.findall(r"[A-Z0-9]+", text.upper()))
    name_present = bool(words) and re.search(r"\b" + r"\s+".join(map(re.escape, words)) + r"\b", normalized)
    if eins != {expected_ein} or not name_present:
        raise ConfirmationError("确认信中的姓名或 EIN 与本条资料不一致，文件未关联，请核对原窗口。")
    return dict(sha256=hashlib.sha256(content).hexdigest(), size=len(content))


def application(db, application_id):
    row = db.execute("""SELECT a.*,h.first_name,h.middle_name,h.last_name FROM ein_applications a JOIN hissn_records h
        ON h.sheet_id=a.hissn_sheet_id AND h.source_row=a.hissn_source_row WHERE a.id=?""", (application_id,)).fetchone()
    if not row or row["state"] != "succeeded":
        raise ConfirmationError("该申请尚未确认成功。")
    return row


def local_path(directory, row):
    if not row["confirmation_path"]:
        raise ConfirmationError("该申请尚未保存 EIN 确认信。")
    root = (directory / "confirmations" / str(row["id"])).resolve()
    path = (directory / row["confirmation_path"]).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != ".pdf" or not path.is_file():
        raise ConfirmationError("确认信文件不存在，请在原申请窗口补下载。")
    return path


def local_file(directory, row):
    path = local_path(directory, row)
    if not 5 < path.stat().st_size <= MAX_PDF:
        raise ConfirmationError("确认信文件损坏，请在原申请窗口补下载。")
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if row["confirmation_sha256"]:
        if digest != row["confirmation_sha256"] or len(content) != row["confirmation_size"]:
            raise ConfirmationError("确认信文件已变更，请在原申请窗口补下载。")
    else:
        validate_pdf(content, row["ein"], name_of(row))
    return path


def availability(directory, row, upload=None):
    try:
        local_file(directory, row)
        local = True
    except (ConfirmationError, OSError):
        local = False
    remote = bool(upload and upload["state"] == "stored" and upload["file_id"]
                  and upload["sha256"] == row["confirmation_sha256"] and upload["size"] == row["confirmation_size"])
    return local, remote


def settings(store):
    with store.db() as db:
        cfg = db.execute("SELECT * FROM confirmation_settings WHERE id=1").fetchone()
        return dict(endpoint=cfg["endpoint"], has_token=bool(cfg["secret"]))


def configure(store, endpoint, token="", clear_token=False):
    endpoint = endpoint.strip().rstrip("/")
    try:
        url = urlsplit(endpoint)
        valid = (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")))
        if endpoint and (not valid or not url.hostname or url.username is not None or url.query or url.fragment
                         or url.port == 0 or any(c.isspace() or c == "\\" for c in endpoint)):
            raise ValueError
        if not isinstance(token, str) or len(token) > 4096 or any(ord(c) < 32 for c in token):
            raise ValueError
    except ValueError:
        raise ConfirmationError("确认信服务器须为无查询参数的 HTTPS 接口地址。") from None
    with store.db(True) as db:
        cfg = db.execute("SELECT * FROM confirmation_settings WHERE id=1").fetchone()
        secret = keychain.save("confirmation-storage", token) if token else ("" if clear_token else cfg["secret"])
        db.execute("UPDATE confirmation_settings SET endpoint=?,secret=? WHERE id=1", (endpoint, secret))
        db.execute("""UPDATE confirmation_uploads SET endpoint=?,secret=?,state=?,next_retry=0,error='',updated=?
            WHERE state IN ('unconfigured','pending','failed')""",
                   (endpoint, secret, "pending" if endpoint else "unconfigured", stamp()))


def enqueue(db, application_id, digest, size):
    cfg = db.execute("SELECT * FROM confirmation_settings WHERE id=1").fetchone()
    db.execute("""INSERT INTO confirmation_uploads(application_id,endpoint,secret,state,sha256,size,updated)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(application_id) DO UPDATE SET
        endpoint=excluded.endpoint,secret=excluded.secret,state=excluded.state,file_id='',sha256=excluded.sha256,
        size=excluded.size,attempts=0,next_retry=0,error='',updated=excluded.updated
        WHERE confirmation_uploads.sha256<>excluded.sha256 OR confirmation_uploads.state='missing'""",
               (application_id, cfg["endpoint"], cfg["secret"], "pending" if cfg["endpoint"] else "unconfigured", digest, size, stamp()))


def invalidate_local(db, row):
    db.execute("""UPDATE ein_applications SET confirmation_path='',confirmation_sha256='',confirmation_size=0
        WHERE id=?""", (row["id"],))
    db.execute("UPDATE hissn_records SET confirmation_file='' WHERE sheet_id=? AND source_row=?",
               (row["hissn_sheet_id"], row["hissn_source_row"]))
    db.execute("""UPDATE confirmation_uploads SET state='missing',error='本地确认信缺失，须补下载。',updated=?
        WHERE application_id=? AND state<>'stored'""", (stamp(), row["id"]))


def queue_upload(store, application_id):
    with store.db(True) as db:
        row = application(db, application_id)
        path = local_file(store.path.parent, row)
        info = validate_pdf(path.read_bytes(), row["ein"], name_of(row))
        db.execute("UPDATE ein_applications SET confirmation_sha256=?,confirmation_size=? WHERE id=?",
                   (info["sha256"], info["size"], application_id))
        enqueue(db, application_id, info["sha256"], info["size"])
        upload = db.execute("SELECT * FROM confirmation_uploads WHERE application_id=?", (application_id,)).fetchone()
        if upload["state"] in ("stored", "uploading", "pending"):
            return
        cfg = db.execute("SELECT * FROM confirmation_settings WHERE id=1").fetchone()
        if not cfg["endpoint"]:
            raise ConfirmationError("确认信服务器尚未配置，本地文件已保留。")
        db.execute("""UPDATE confirmation_uploads SET state='pending',endpoint=?,secret=?,next_retry=0,error='',updated=?
            WHERE application_id=?""", (cfg["endpoint"], cfg["secret"], stamp(), application_id))


def transport(secret):
    token = keychain.read(secret) if secret else ""
    headers = {"Authorization": "Bearer " + token} if token else {}
    return build_opener(ProxyHandler({}), NoRedirect()), headers


def process_one(store):
    """One durable queue item. A lost response repeats the same PUT object key."""
    with store.db(True) as db:
        row = db.execute("""SELECT * FROM confirmation_uploads WHERE state='pending'
            OR (state='failed' AND next_retry<=?) ORDER BY updated,application_id LIMIT 1""", (int(time.time()),)).fetchone()
        if not row:
            return False
        job = dict(row)
        db.execute("UPDATE confirmation_uploads SET state='uploading',attempts=attempts+1,error='',updated=? WHERE application_id=?",
                   (stamp(), job["application_id"]))
    try:
        with store.db() as db:
            app = application(db, job["application_id"])
        content = local_file(store.path.parent, app).read_bytes()
        info = validate_pdf(content, app["ein"], name_of(app))
        if info != dict(sha256=job["sha256"], size=job["size"]):
            raise ConfirmationError("待上传确认信已变更，请核对后重新下载。")
        http, headers = transport(job["secret"])
        object_key = app["request_id"] + "-" + job["sha256"]
        headers.update({"Content-Type": "application/pdf", "Idempotency-Key": object_key,
                        "X-Content-SHA256": job["sha256"], "X-Application-ID": app["request_id"]})
        request = Request(job["endpoint"] + "/" + object_key, method="PUT", data=content, headers=headers)
        with http.open(request, timeout=30) as response:
            if response.status not in (200, 201):
                raise ConfirmationError("服务器未确认文件已持久保存，将重试上传。")
            receipt = json.loads(response.read(16385))
        if (not isinstance(receipt, dict) or receipt.get("durable") is not True
                or receipt.get("sha256") != job["sha256"] or type(receipt.get("size")) is not int
                or receipt["size"] != job["size"] or not isinstance(receipt.get("file_id"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", receipt["file_id"])):
            raise ConfirmationError("服务器保存回执不完整或文件校验不符，将重试上传。")
        with store.db(True) as db:
            changed = db.execute("""UPDATE confirmation_uploads SET state='stored',file_id=?,error='',next_retry=0,updated=?
                WHERE application_id=? AND sha256=? AND state='uploading'""",
                                 (receipt["file_id"], stamp(), job["application_id"], job["sha256"])).rowcount
            if changed:
                db.execute("UPDATE hissn_records SET confirmation_file=? WHERE sheet_id=? AND source_row=?",
                           ("server:" + receipt["file_id"], app["hissn_sheet_id"], app["hissn_source_row"]))
    except Exception as exc:
        message = str(exc) if isinstance(exc, ConfirmationError) else "确认信上传失败，将自动重试。"
        if isinstance(exc, HTTPError):
            message = f"确认信服务器返回 HTTP {exc.code}，将自动重试。"
        delay = min(3600, 60 * 2 ** min(job["attempts"], 6))
        with store.db(True) as db:
            db.execute("""UPDATE confirmation_uploads SET state='failed',error=?,next_retry=?,updated=?
                WHERE application_id=? AND sha256=?""", (message, int(time.time()) + delay, stamp(), job["application_id"], job["sha256"]))
    return True


def read_confirmation(store, application_id):
    with store.db() as db:
        app = application(db, application_id)
        upload = db.execute("SELECT * FROM confirmation_uploads WHERE application_id=?", (application_id,)).fetchone()
    if upload and upload["state"] == "stored":
        try:
            http, headers = transport(upload["secret"])
            with http.open(Request(upload["endpoint"] + "/" + quote(upload["file_id"], safe=""), headers=headers), timeout=30) as response:
                if response.status != 200:
                    raise ConfirmationError("服务器未返回完整确认信，请稍后重试。")
                content = response.read(MAX_PDF + 1)
            info = validate_pdf(content, app["ein"], name_of(app))
            if info != dict(sha256=upload["sha256"], size=upload["size"]):
                raise ConfirmationError("服务器确认信校验不符，已停止打开。")
            return content
        except ConfirmationError:
            raise
        except Exception:
            raise ConfirmationError("服务器确认信暂时无法读取，请稍后重试。") from None
    return local_file(store.path.parent, app).read_bytes()
