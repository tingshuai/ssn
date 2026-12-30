"""SQLite persistence and atomic window reservations using a shared proxy."""
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import keychain
from documents import SCHEMA as DOCUMENT_SCHEMA, migrate_application_columns

HOME = Path.home() / "Library/Application Support/SSN Desk"
WINDOWS_SCHEMA = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL UNIQUE,
    session TEXT NOT NULL DEFAULT '', host TEXT NOT NULL, port TEXT NOT NULL, username TEXT NOT NULL,
    secret TEXT NOT NULL, protocol TEXT NOT NULL, url TEXT NOT NULL,
    profile_id TEXT UNIQUE, profile_no TEXT, group_id TEXT,
    state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, updated TEXT NOT NULL
);
"""
WINDOW_COLUMNS = """id,request_id,name,session,host,port,username,secret,protocol,url,
                    profile_id,profile_no,group_id,state,error,created,updated"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK(id = 1), host TEXT DEFAULT '', port TEXT DEFAULT '',
    username TEXT DEFAULT '', secret TEXT DEFAULT '', protocol TEXT DEFAULT 'http',
    url TEXT DEFAULT '', api_port INTEGER DEFAULT 50325, api_secret TEXT DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '0', revision INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO settings(id) VALUES (1);
""" + WINDOWS_SCHEMA.format(name="IF NOT EXISTS windows") + """
CREATE INDEX IF NOT EXISTS windows_state_id ON windows(state, id);
"""
PUBLIC = """id,name,session,host,port,username,protocol,url,profile_id,profile_no,
            state,error,created,updated,group_id"""
STATES = ("queued", "checking", "creating", "starting", "waiting_kernel", "done", "failed", "uncertain", "matching")


class Invalid(ValueError):
    pass


class Conflict(Invalid):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def field(obj, key, limit=4096):
    value = obj.get(key, "")
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise Invalid("输入包含无效字符，或长度超出限制。")
    return value


def parse_proxy(raw):
    parts = raw.strip().split(":", 3)
    # Keep the original form (including passwords containing ':' or '@'),
    # and also accept the credentials@gateway form supplied by VertexIP.
    if len(parts) != 4 or not parts[1].isascii() or not parts[1].isdecimal():
        try:
            credentials, address = raw.strip().rsplit("@", 1)
            host, port = address.rsplit(":", 1)
            username, password = credentials.split(":", 1)
            parts = [host, port, username, password]
        except ValueError:
            raise Invalid("请填写 主机:端口:用户名:密码 或 用户名:密码@主机:端口。") from None
    if len(parts) != 4 or not all(parts):
        raise Invalid("请按 主机:端口:用户名:密码 填写完整代理地址。")
    host, port, username, password = parts
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", host) or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise Invalid("代理主机或端口无效。")
    if any(c.isspace() or ord(c) < 32 for c in username):
        raise Invalid("代理用户名不能包含空白或控制字符。")
    return host.lower(), str(int(port)), username, password


def valid_url(raw):
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        port = parsed.port
        if parsed.scheme in ("https", "http") and parsed.hostname and parsed.username is None and not any(c.isspace() or c == chr(92) for c in raw) and port != 0:
            return raw
    except ValueError:
        pass
    raise Invalid("启动网址须为完整的 HTTP 或 HTTPS 地址。")


class Store:
    def __init__(self, directory=HOME):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "workspace.sqlite3"
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + DOCUMENT_SCHEMA)
        with self.db(True) as db:
            if "group_id" not in {r[1] for r in db.execute("PRAGMA table_info(settings)")}:
                db.execute("ALTER TABLE settings ADD COLUMN group_id TEXT NOT NULL DEFAULT '0'")
            if "group_id" not in {r[1] for r in db.execute("PRAGMA table_info(windows)")}:
                db.execute("ALTER TABLE windows ADD COLUMN group_id TEXT")
            self.migrate_shared_proxy(db)
            migrate_application_columns(db)

    @staticmethod
    def migrate_shared_proxy(db):
        for index in db.execute("PRAGMA index_list(windows)").fetchall():
            if not index["unique"]:
                continue
            name = index["name"].replace('"', '""')
            columns = tuple(row["name"] for row in db.execute(f'PRAGMA index_info("{name}")'))
            if columns == ("host", "port", "username"):
                # SQLite cannot drop an inline UNIQUE constraint. Rebuild in the
                # same transaction so history and credential references survive.
                db.execute(WINDOWS_SCHEMA.format(name="windows_shared_proxy"))
                db.execute(f"INSERT INTO windows_shared_proxy({WINDOW_COLUMNS}) SELECT {WINDOW_COLUMNS} FROM windows")
                db.execute("DROP TABLE windows")
                db.execute("ALTER TABLE windows_shared_proxy RENAME TO windows")
                db.execute("CREATE INDEX windows_state_id ON windows(state, id)")
                break

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=12)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def settings(self):
        with self.db() as db:
            return dict(db.execute("SELECT * FROM settings").fetchone())

    def configure(self, data):
        protocol = field(data, "protocol")
        if protocol not in ("http", "https", "socks5"):
            raise Invalid("请选择有效的代理协议。")
        url = valid_url(field(data, "url").strip())
        port = data.get("api_port")
        if type(port) is not int or not 1 <= port <= 65535:
            raise Invalid("本地 API 端口须在 1 至 65535 之间。")
        group = field(data, "group_id", 32) or "0"
        if not re.fullmatch(r"[0-9]+", group):
            raise Invalid("环境分组 ID 必须为数字。")
        proxy, token = field(data, "proxy"), field(data, "api_key")
        parsed = parse_proxy(proxy) if proxy else None
        with self.db(True) as db:
            current = dict(db.execute("SELECT * FROM settings").fetchone())
            if current["revision"] != data.get("revision"):
                raise Conflict("配置已在其他页面更改，请重新打开设置。")
            if parsed:
                host, proxy_port, user, pwd = parsed
                current.update(host=host, port=proxy_port, username=user, secret=keychain.save("proxy", pwd))
            if token:
                current["api_secret"] = keychain.save("adspower", token)
            elif data.get("clear_api_key") is True:
                current["api_secret"] = ""
            current.update(protocol=protocol, url=url, api_port=port, group_id=group)
            db.execute("""UPDATE settings SET host=:host,port=:port,username=:username,
                secret=:secret,protocol=:protocol,url=:url,api_port=:api_port,api_secret=:api_secret,group_id=:group_id,
                revision=revision+1 WHERE id=1""", current)

    def overview(self):
        with self.db() as db:
            db.execute("BEGIN")
            cfg = dict(db.execute("SELECT * FROM settings").fetchone())
            counts = dict(db.execute("SELECT state,count(*) FROM windows GROUP BY state"))
            page_warnings = db.execute("SELECT count(*) FROM windows WHERE state='done' AND error<>''").fetchone()[0]
        return dict(host=cfg["host"], port=cfg["port"],
            proxy_configured=all(cfg[key] for key in ("host", "port", "username", "secret")),
            protocol=cfg["protocol"], url=cfg["url"], api_port=cfg["api_port"],
            group_id=cfg["group_id"], has_api_key=bool(cfg["api_secret"]), revision=cfg["revision"],
            counts=counts, page_warnings=page_warnings)

    def reserve(self, request_id, revision):
        with self.db(True) as db:
            return self.reserve_window(db, request_id, revision)

    def reserve_window(self, db, request_id, revision):
        """Reserve a window inside the caller's transaction."""
        try:
            request_id = str(uuid.UUID(str(request_id)))
        except ValueError:
            raise Invalid("任务请求标识无效。") from None
        row = db.execute("SELECT id FROM windows WHERE request_id=?", (request_id,)).fetchone()
        if row:
            return row[0]
        cfg = dict(db.execute("SELECT * FROM settings").fetchone())
        if revision != cfg["revision"]:
            raise Conflict("启动配置已变更，请刷新后创建。")
        if not all(cfg[key] for key in ("host", "port", "username", "secret")):
            raise Invalid("请先在启动配置中保存代理地址。")
        name = "SSN-" + uuid.uuid4().hex[:12].upper()
        while db.execute("SELECT 1 FROM windows WHERE name=?", (name,)).fetchone():
            name = "SSN-" + uuid.uuid4().hex[:12].upper()
        stamp = now()
        row = db.execute("""INSERT INTO windows(request_id,name,session,host,port,
            username,secret,protocol,url,state,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?,'queued',?,?)""",
            (request_id, name, "", cfg["host"], cfg["port"], cfg["username"],
             cfg["secret"], cfg["protocol"], cfg["url"], stamp, stamp))
        return row.lastrowid

    def records(self, query="", state="", page=1):
        if state and state not in STATES:
            raise Invalid("未知的任务状态。")
        with self.db() as db:
            db.execute("BEGIN")
            where = """WHERE (?='' OR state=?) AND (
                instr(lower(name),lower(?)) OR instr(session,?) OR instr(COALESCE(profile_no,''),?)
                OR instr(lower(COALESCE(profile_id,'')),lower(?))
                OR instr(lower(host || ':' || port),lower(?)) OR instr(lower(username),lower(?)))"""
            args = (state, state, query, query, query, query, query, query)
            count = db.execute("SELECT count(*) FROM windows " + where, args).fetchone()[0]
            page = max(1, min(page, (count + 11) // 12))
            rows = db.execute(f"SELECT {PUBLIC} FROM windows {where} ORDER BY id DESC LIMIT 12 OFFSET ?",
                              (*args, (page - 1) * 12))
            return dict(rows=[dict(r) for r in rows], count=count, page=page)

    def retry(self, job_id):
        with self.db(True) as db:
            row = db.execute("SELECT state FROM windows WHERE id=?", (job_id,)).fetchone()
            if not row or row[0] not in ("failed", "uncertain"):
                raise Conflict("此任务目前无法重试，请刷新记录。")
            state = "matching" if row[0] == "uncertain" else "queued"
            db.execute("UPDATE windows SET state=?,error='',updated=? WHERE id=?", (state, now(), job_id))
            app = db.execute("SELECT * FROM ein_applications WHERE window_id=?", (job_id,)).fetchone()
            if app and app["state"] == "failed" and not app["submitted_at"]:
                db.execute("""UPDATE ein_applications SET state='pending',error='',step='排队中',updated=?
                    WHERE id=?""", (now(), app["id"]))
                db.execute("UPDATE hissn_records SET application_status='' WHERE sheet_id=? AND source_row=?",
                           (app["hissn_sheet_id"], app["hissn_source_row"]))
                db.execute("UPDATE fedex_shipments SET application_status='' WHERE sheet_id=? AND source_row=?",
                           (app["fedex_sheet_id"], app["fedex_source_row"]))

    def recover(self):
        with self.db(True) as db:
            db.execute("""UPDATE ein_applications SET state='uncertain',error='提交后服务中断，请核对官网结果。',
                uncertainty_scope='submission',updated=? WHERE state='running' AND submitted_at<>''""", (now(),))
            db.execute("""UPDATE ein_applications SET state='pending',error='执行中断，可在原关联上继续。',
                updated=? WHERE state='running'""", (now(),))
            db.execute("""UPDATE ein_applications SET error='服务重启时确认信尚未保存，可在原窗口补下载。',
                updated=? WHERE state='succeeded' AND confirmation_path='' AND error=''
                AND window_id IN (SELECT id FROM windows WHERE state IN ('done','failed'))""", (now(),))
            db.execute("""UPDATE windows SET state='uncertain',error='服务在创建过程中中断，请核对已有环境。',
                       updated=? WHERE state='creating'""", (now(),))
            db.execute("""UPDATE ein_applications SET state='uncertain',uncertainty_scope='environment',
                error='环境创建结果待核对，请核对同名环境。',updated=? WHERE state='pending' AND submitted_at=''
                AND window_id IN (SELECT id FROM windows WHERE state='uncertain')""", (now(),))
            db.execute("""UPDATE ein_applications SET download_job_state='',error='确认信下载中断，可在原窗口补下载。',
                updated=? WHERE download_job_state='running'""", (now(),))
            db.execute("""UPDATE confirmation_uploads SET state='failed',next_retry=0,
                error='上传中断，将使用同一文件标识重试。',updated=? WHERE state='uploading'""", (now(),))
            db.execute("UPDATE windows SET state='queued',updated=? WHERE state IN ('checking','starting','waiting_kernel')", (now(),))

    def claim(self):
        with self.db(True) as db:
            row = db.execute("SELECT * FROM windows WHERE state IN ('queued','matching') ORDER BY id LIMIT 1").fetchone()
            if row and row["state"] == "queued":
                db.execute("UPDATE windows SET state='checking',updated=? WHERE id=?", (now(), row["id"]))
            return dict(row) if row else None

    def mark(self, job_id, state, error="", profile_id=None, profile_no=None, group_id=None):
        with self.db(True) as db:
            db.execute("""UPDATE windows SET state=?,error=?,updated=?,
                profile_id=COALESCE(?,profile_id),profile_no=COALESCE(?,profile_no),group_id=COALESCE(?,group_id) WHERE id=?""",
                (state, error, now(), profile_id, profile_no, group_id, job_id))
