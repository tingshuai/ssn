"""Import Excel workbooks into the local workspace and page through their original columns."""
import hashlib
import io
import json
import math
import os
import re
import struct
import unicodedata
import uuid
import zipfile
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from itertools import chain

import confirmations

MAX_FILE = 32 * 1024 * 1024
PAGE_SIZE = 20

# Only these application-defined names are used as SQL identifiers.
FIELDS = {
    "fedex": {
        "order_status": ("状态", "订单状态"),
        "package_type": ("包裹类型",),
        "package_count": ("包裹件数", "包裹数量"),
        "recipient_name": ("收货人名称", "收货人姓名", "收货人"),
        "destination_country": ("收货目的国", "收货目的国家", "收货目的地", "目的国", "目的国家",
                                "收货目的国/地区", "收货目的国家/地区", "收货目的地国家",
                                "收货国家", "收货国家/地区", "国家/地区", "国家"),
        "recipient_address": ("收货地址", "收货人地址"),
        "state_province": ("州/省", "州", "省/州"),
        "city": ("城市",),
        "postal_code": ("邮编", "邮政编码", "邮編", "郵編"),
        "phone": ("电话", "收货人电话", "联系电话"),
        "shipping_method": ("运输方式",),
        "shipped_at": ("出货时间", "发货时间"),
        "product_name_zh": ("中文品名",),
        "product_name_en": ("英文品名",),
        "declared_value": ("申报价值",),
        "weight": ("重量",),
    },
    "hissn": {
        "first_name": ("名", "名字", "First name", "first_name"),
        "last_name": ("姓", "姓氏", "Last name", "last_name", "Surname", "Family name"),
        "street": ("街道", "街道地址"),
        "city": ("城市",),
        "state": ("州", "州/省"),
        "postal_code": ("邮编", "邮政编码", "邮編", "郵編"),
        "ssn": ("SSN", "社会安全号码", "社会安全号"),
        "birth_date": ("出生日期", "生日"),
    },
}
# Keep the original eight-column, headerless layout independent of optional fields.
OPTIONAL_FIELDS = {"hissn": {"middle_name": ("中间名", "中間名", "Middle name", "middle_name", "Middle initial")}}
NAME_FIELDS = ("first_name", "middle_name", "last_name")
NAME_COLUMNS = {
    "middle_name": "TEXT NOT NULL DEFAULT ''",
    "original_first_name": "TEXT NOT NULL DEFAULT ''",
    "original_middle_name": "TEXT NOT NULL DEFAULT ''",
    "original_last_name": "TEXT NOT NULL DEFAULT ''",
    "name_revision": "INTEGER NOT NULL DEFAULT 0",
}
TABLES = {"fedex": "fedex_shipments", "hissn": "hissn_records"}
LABELS = {"fedex": "FedEx 运单", "hissn": "HISSN 资料"}
NUMERIC = {"package_count": "INTEGER", "declared_value": "NUMERIC", "weight": "NUMERIC"}
APPLICATION_COLUMNS = {
    "hissn": (
        ("application_phone", "申请电话号码", "TEXT NOT NULL DEFAULT ''"),
        ("application_status", "申请状态",
         "TEXT NOT NULL DEFAULT '' CHECK (application_status IN ('', '成功', '失败'))"),
        ("ein", "EIN", "TEXT NOT NULL DEFAULT ''"),
        ("business_name", "企业名称", "TEXT NOT NULL DEFAULT ''"),
        ("confirmation_file", "EIN 确认信", "TEXT NOT NULL DEFAULT ''"),
    ),
    "fedex": (
        ("application_status", "申请状态",
         "TEXT NOT NULL DEFAULT '' CHECK (application_status IN ('', '成功', '失败'))"),
    ),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS document_imports (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, filename TEXT NOT NULL,
    sha256 TEXT NOT NULL, created TEXT NOT NULL, row_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(kind, sha256)
);
CREATE TABLE IF NOT EXISTS document_sheets (
    id INTEGER PRIMARY KEY, import_id INTEGER NOT NULL REFERENCES document_imports(id),
    name TEXT NOT NULL, header_row INTEGER NOT NULL, row_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS document_sheets_import ON document_sheets(import_id);
CREATE TABLE IF NOT EXISTS document_columns (
    sheet_id INTEGER NOT NULL REFERENCES document_sheets(id), position INTEGER NOT NULL,
    field_key TEXT NOT NULL, header TEXT NOT NULL, PRIMARY KEY(sheet_id, position),
    UNIQUE(sheet_id, field_key)
);
"""
for kind, fields in FIELDS.items():
    definitions = ", ".join(f"{key} {NUMERIC.get(key, 'TEXT')}" for key in fields)
    if kind == "hissn":
        definitions += ", " + ", ".join(f"{key} {sql}" for key, sql in NAME_COLUMNS.items())
    definitions += ", " + ", ".join(f"{key} {sql}" for key, _, sql in APPLICATION_COLUMNS[kind])
    SCHEMA += f"""
    CREATE TABLE IF NOT EXISTS {TABLES[kind]} (
        sheet_id INTEGER NOT NULL REFERENCES document_sheets(id), source_row INTEGER NOT NULL,
        {definitions}, extra_json TEXT NOT NULL,
        PRIMARY KEY(sheet_id, source_row)
    ) WITHOUT ROWID;
    """
SCHEMA += """
CREATE TABLE IF NOT EXISTS ein_applications (
    id INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
    hissn_sheet_id INTEGER NOT NULL, hissn_source_row INTEGER NOT NULL,
    fedex_sheet_id INTEGER NOT NULL, fedex_source_row INTEGER NOT NULL,
    phone TEXT NOT NULL, window_id INTEGER UNIQUE REFERENCES windows(id),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'succeeded', 'failed', 'uncertain')),
    step TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', ein TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}', submitted_at TEXT NOT NULL DEFAULT '',
    confirmation_path TEXT NOT NULL DEFAULT '',
    confirmation_sha256 TEXT NOT NULL DEFAULT '', confirmation_size INTEGER NOT NULL DEFAULT 0,
    download_job_state TEXT NOT NULL DEFAULT '', uncertainty_scope TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '', last_result_at TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL, updated TEXT NOT NULL,
    UNIQUE(hissn_sheet_id, hissn_source_row), UNIQUE(fedex_sheet_id, fedex_source_row),
    FOREIGN KEY(hissn_sheet_id, hissn_source_row) REFERENCES hissn_records(sheet_id, source_row),
    FOREIGN KEY(fedex_sheet_id, fedex_source_row) REFERENCES fedex_shipments(sheet_id, source_row)
);
CREATE TABLE IF NOT EXISTS ein_batches (
    request_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL, application_ids_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS confirmation_settings (
    id INTEGER PRIMARY KEY CHECK(id=1), endpoint TEXT NOT NULL DEFAULT '', secret TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO confirmation_settings(id) VALUES(1);
CREATE TABLE IF NOT EXISTS confirmation_uploads (
    application_id INTEGER PRIMARY KEY REFERENCES ein_applications(id),
    endpoint TEXT NOT NULL DEFAULT '', secret TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'unconfigured', file_id TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL, size INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    next_retry INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL
);
"""


class DocumentError(ValueError):
    pass


class NameConflict(DocumentError):
    pass


def migrate_application_columns(db):
    existing = {row["name"] for row in db.execute("PRAGMA table_info(hissn_records)")}
    for key, definition in NAME_COLUMNS.items():
        if key not in existing:
            db.execute(f"ALTER TABLE hissn_records ADD COLUMN {key} {definition}")
            if key.startswith("original_"):
                source = key.removeprefix("original_")
                db.execute(f"UPDATE hissn_records SET {key}=COALESCE({source},'')")
    for kind, columns in APPLICATION_COLUMNS.items():
        existing = {row["name"] for row in db.execute(f"PRAGMA table_info({TABLES[kind]})")}
        for key, _, definition in columns:
            if key not in existing:
                db.execute(f"ALTER TABLE {TABLES[kind]} ADD COLUMN {key} {definition}")
    existing = {row["name"] for row in db.execute("PRAGMA table_info(ein_applications)")}
    for key, default in (("config_json", "{}"), ("submitted_at", ""), ("confirmation_path", ""),
                         ("confirmation_sha256", ""), ("download_job_state", ""), ("uncertainty_scope", ""),
                         ("last_result", ""), ("last_error", ""), ("last_result_at", "")):
        if key not in existing:
            db.execute(f"ALTER TABLE ein_applications ADD COLUMN {key} TEXT NOT NULL DEFAULT '{default}'")
    if "confirmation_size" not in existing:
        db.execute("ALTER TABLE ein_applications ADD COLUMN confirmation_size INTEGER NOT NULL DEFAULT 0")
    db.execute("""UPDATE ein_applications SET uncertainty_scope=CASE WHEN submitted_at<>'' THEN 'submission'
        ELSE 'environment' END WHERE state='uncertain' AND uncertainty_scope=''""")
    db.execute("""UPDATE ein_applications SET last_result=CASE WHEN state='succeeded' THEN '成功' ELSE '失败' END,
        last_error=error,last_result_at=updated WHERE state IN ('succeeded','failed') AND last_result=''""")


def normalize(label):
    return "".join(unicodedata.normalize("NFKC", label).strip("\ufeff").split()).casefold()


def match_columns(kind, cells, row_number):
    all_fields = dict(FIELDS[kind], **OPTIONAL_FIELDS.get(kind, {}))
    aliases = {normalize(label): key for key, labels in all_fields.items() for label in labels}
    columns = {}
    seen, mapped = set(), set()
    for index, cell in cells.items():
        label = cell.value
        if not isinstance(label, str) or len(label) > 256 or cell.data_type in ("f", "e"):
            raise DocumentError(f"第 {row_number} 行应为文字表头，请移除表头上方的说明行。")
        normalized = normalize(label)
        key = aliases.get(normalized, f"extra_{index + 1}")
        if normalized in seen or key in mapped:
            raise DocumentError(f"表头第 {index + 1} 列与其他列重复，请为每一列使用不同名称。")
        seen.add(normalized)
        mapped.add(key)
        columns[index] = (key, label)
    missing = [labels[0] for key, labels in FIELDS[kind].items()
               if key not in mapped]
    if missing:
        brief = "、".join(missing[:5]) + ("等" if len(missing) > 5 else "")
        raise DocumentError(f"与{LABELS[kind]}表头不符，缺少{brief}。请核对文件和上传入口。")
    return columns


def identifier_text(cell):
    value = cell.value
    if isinstance(value, (int, float)) and float(value).is_integer():
        digits = str(int(value))
        pattern = (cell.number_format or "").split(";")[0].replace("\\", "").replace('"', "")
        if re.fullmatch(r"0+(?:[- ]0+)*", pattern):
            width = pattern.count("0")
            if len(digits) <= width:
                padded = iter(digits.zfill(width))
                return "".join(next(padded) if c == "0" else c for c in pattern)
        return digits
    return str(value)


def date_text(cell, key, epoch):
    from openpyxl.utils.datetime import from_excel
    value = cell.value
    if isinstance(value, (int, float)):
        value = from_excel(value, epoch)
        if isinstance(value, time):
            raise ValueError
    if isinstance(value, datetime):
        return value.date().isoformat() if key == "birth_date" else value.isoformat(" ")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    # A two-digit year in a text cell has no reliable century. Retain the source text.
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed.date().isoformat() if key == "birth_date" else parsed.isoformat(" ")
    return text


def cell_value(cell, key, header, row_number, epoch):
    if cell.data_type in ("f", "e"):
        raise DocumentError(f"第 {row_number} 行「{header}」包含公式或错误值，请检查后粘贴为值再上传。")
    if key in NUMERIC:
        try:
            value = Decimal(str(cell.value).strip())
            if not value.is_finite() or not math.isfinite(float(value)):
                raise ValueError
            if key == "package_count":
                if value != value.to_integral_value() or not 0 <= value < 2 ** 63:
                    raise ValueError
                return int(value)
            return str(value)
        except (InvalidOperation, ValueError, OverflowError):
            raise DocumentError(f"第 {row_number} 行「{header}」须为有效{'非负整数' if key == 'package_count' else '数值'}。") from None
    if key in ("birth_date", "shipped_at"):
        try:
            return date_text(cell, key, epoch)
        except (ValueError, OverflowError):
            raise DocumentError(f"第 {row_number} 行「{header}」日期无效。") from None
    if isinstance(cell.value, datetime):
        return cell.value.isoformat(" ")
    return identifier_text(cell)


def sheet_rows(sheet):
    # Some exporters report A1 as the used range, others include thousands of styled blank cells.
    sheet.reset_dimensions()
    for number, row in enumerate(sheet.iter_rows(), 1):
        values = {i: cell for i, cell in enumerate(row)
                  if cell.value is not None and not (isinstance(cell.value, str) and not cell.value.strip())}
        if values:
            yield number, values


@dataclass
class LegacyCell:
    value: object
    data_type: str
    number_format: str


def legacy_rows(book, sheet):
    import xlrd
    for index in range(sheet.nrows):
        values = {}
        for col, cell in enumerate(sheet.row(index)):
            if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                continue
            value = cell.value
            if isinstance(value, str) and not value.strip():
                continue
            if cell.ctype == xlrd.XL_CELL_DATE:
                value = xlrd.xldate_as_datetime(value, book.datemode)
            elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                value = bool(value)
            xf = book.xf_list[sheet.cell_xf_index(index, col)]
            fmt = book.format_map.get(xf.format_key)
            values[col] = LegacyCell(value, "e" if cell.ctype == xlrd.XL_CELL_ERROR else "v",
                                     fmt.format_str if fmt else "General")
        if values:
            yield index + 1, values


def workbook_sheets(name, content):
    if name.lower().endswith(".xls"):
        import xlrd
        from xlrd.compdoc import CompDocError
        from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900
        try:
            with open(os.devnull, "w") as log, xlrd.open_workbook(file_contents=content, on_demand=True,
                    formatting_info=True, ragged_rows=True, logfile=log) as book:
                epoch = CALENDAR_MAC_1904 if book.datemode else CALENDAR_WINDOWS_1900
                for index in range(book.nsheets):
                    sheet = book.sheet_by_index(index)
                    if sheet.visibility == 0:
                        yield sheet.name, legacy_rows(book, sheet), epoch
                    book.unload_sheet(index)
        except (xlrd.XLRDError, CompDocError, struct.error) as exc:
            raise DocumentError("无法读取此 .xls 文件，请检查格式及打开密码后重试。") from exc
    else:
        from openpyxl import load_workbook
        check_archive(content)
        with closing(load_workbook(io.BytesIO(content), read_only=True, keep_links=False)) as book:
            for sheet in book.worksheets:
                if sheet.sheet_state == "visible":
                    yield sheet.title, sheet_rows(sheet), book.epoch


def matches_headerless_hissn(cells):
    # This fixed eight-column layout is the supplied HISSN template. Require
    # corroborating values so a partial/misspelled header cannot become a person.
    if set(cells) != set(range(8)) or any(cell.data_type in ("e", "f") for cell in cells.values()):
        return False
    if not all(isinstance(cells[i].value, str) for i in range(5)):
        return False
    dob = cells[7].value
    return (re.fullmatch(r"[A-Za-z]{2}", cells[4].value.strip()) is not None
            and re.fullmatch(r"[0-9]{5}(?:-?[0-9]{4})?", identifier_text(cells[5]).strip()) is not None
            and re.fullmatch(r"[0-9]{3}(?:-[0-9]{2}-|[0-9]{2})[0-9]{4}", identifier_text(cells[6]).strip()) is not None
            and (isinstance(dob, date) or re.fullmatch(r"(?:[0-9]{1,2}/[0-9]{1,2}/(?:[0-9]{4}|[0-9]{2})|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2})",
                                                       str(dob).strip()) is not None))


@dataclass
class SheetInfo:
    name: str
    header_row: int
    columns: dict
    count: int = 0


def stage_sheet(db, kind, sheet_number, name, rows, epoch):
    first = next(rows, None)
    if first is None:
        return None
    header_row, header_cells = first
    if kind == "hissn" and matches_headerless_hissn(header_cells):
        columns = {i: (key, labels[0]) for i, (key, labels) in enumerate(FIELDS[kind].items())}
        info = SheetInfo(name, 0, columns)
        rows = chain((first,), rows)
    else:
        info = SheetInfo(name, header_row, match_columns(kind, header_cells, header_row))
    optional = OPTIONAL_FIELDS.get(kind, {})
    keys = [*FIELDS[kind], *optional]
    placeholders = ",".join("?" for _ in range(len(keys) + 3))

    def records():
        for number, cells in rows:
            values, extras = {}, {}
            for i, cell in cells.items():
                if i not in info.columns:
                    raise DocumentError(f"第 {number} 行第 {i + 1} 列有数据但缺少表头，请先补全表头。")
                key, header = info.columns[i]
                target = values if key in keys else extras
                target[key] = cell_value(cell, key, header, number, epoch)
            info.count += 1
            yield (sheet_number, number, *(values.get(key, "" if key in optional else None) for key in keys),
                   json.dumps(extras, ensure_ascii=False))

    db.executemany(f"INSERT INTO pending_rows VALUES({placeholders})", records())
    return info


def check_archive(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        files = archive.infolist()
        if len(files) > 5000 or sum(f.file_size for f in files) > 256 * 1024 * 1024:
            raise DocumentError("工作簿展开后过大，请拆分后上传。")
        if any(f.flag_bits & 1 for f in files):
            raise DocumentError("请移除工作簿的打开密码后重新上传。")


def import_file(store, kind, name, content):
    if kind not in FIELDS:
        raise DocumentError("未知文档类型。")
    if not name or len(name) > 255 or re.search(r"[\x00-\x1f/\\]", name) or not name.lower().endswith((".xls", ".xlsx")):
        raise DocumentError("请选择 .xls 或 .xlsx 格式的 Excel 工作簿。")
    if not content or len(content) > MAX_FILE:
        raise DocumentError("请选择非空且不超过 32 MB 的工作簿。")
    digest = hashlib.sha256(content).hexdigest()
    with store.db() as db:
        lookup = "SELECT id,row_count FROM document_imports WHERE kind=? AND sha256=?"
        old = db.execute(lookup, (kind, digest)).fetchone()
        if old:
            return dict(old, duplicate=True)
        # A connection-private temporary table keeps XML parsing outside the workspace
        # write lock. The window worker can keep claiming tasks during a large import.
        fields = ",".join([*FIELDS[kind], *OPTIONAL_FIELDS.get(kind, {})])
        db.execute(f"""CREATE TEMP TABLE pending_rows (sheet_no INTEGER, source_row INTEGER,
                   {fields}, extra_json, PRIMARY KEY(sheet_no,source_row)) WITHOUT ROWID""")
        try:
            sheets = []
            with closing(workbook_sheets(name, content)) as workbook:
                for title, rows, epoch in workbook:
                    try:
                        info = stage_sheet(db, kind, len(sheets), title, rows, epoch)
                    except DocumentError as exc:
                        raise DocumentError(f"工作表「{title}」{exc}") from None
                    if info:
                        sheets.append(info)
        except ImportError:
            raise RuntimeError("Excel 解析组件缺失，请运行项目启动脚本安装。") from None
        except DocumentError:
            raise
        except (zipfile.BadZipFile, KeyError, IndexError, ValueError, TypeError, OSError, OverflowError,
                SyntaxError, EOFError, NotImplementedError):
            raise DocumentError("工作簿无法读取，请用 Excel 或腾讯文档重新导出为 .xlsx 后上传。") from None
        total = sum(s.count for s in sheets)
        if not total:
            raise DocumentError("可见工作表中没有数据行，请检查文件后重新上传。")
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(lookup, (kind, digest)).fetchone()
        if old:
            return dict(old, duplicate=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        import_id = db.execute("""INSERT INTO document_imports(kind,filename,sha256,created,row_count)
                               VALUES(?,?,?,?,?)""", (kind, name, digest, stamp, total)).lastrowid
        for number, sheet in enumerate(sheets):
            sheet_id = db.execute("""INSERT INTO document_sheets(import_id,name,header_row,row_count)
                                  VALUES(?,?,?,?)""", (import_id, sheet.name, sheet.header_row, sheet.count)).lastrowid
            db.executemany("INSERT INTO document_columns(sheet_id,position,field_key,header) VALUES(?,?,?,?)",
                           ((sheet_id, i + 1, key, label) for i, (key, label) in sheet.columns.items()))
            originals = ",original_first_name,original_middle_name,original_last_name" if kind == "hissn" else ""
            original_values = ",COALESCE(first_name,''),COALESCE(middle_name,''),COALESCE(last_name,'')" if kind == "hissn" else ""
            db.execute(f"""INSERT INTO {TABLES[kind]}(sheet_id,source_row,{fields},extra_json{originals})
                       SELECT ?,source_row,{fields},extra_json{original_values} FROM pending_rows WHERE sheet_no=?""", (sheet_id, number))
    return dict(id=import_id, row_count=total, duplicate=False)


def unassigned_identity(db):
    return db.execute("""SELECT h.* FROM hissn_records h
        JOIN document_sheets s ON s.id=h.sheet_id JOIN document_imports i ON i.id=s.import_id
        WHERE h.application_status='' AND NOT EXISTS (
            SELECT 1 FROM ein_applications a WHERE a.hissn_sheet_id=h.sheet_id AND a.hissn_source_row=h.source_row)
        AND NOT EXISTS (
            SELECT 1 FROM ein_applications a JOIN hissn_records used
                ON used.sheet_id=a.hissn_sheet_id AND used.source_row=a.hissn_source_row
            WHERE replace(replace(used.ssn,'-',''),' ','')=replace(replace(h.ssn,'-',''),' ',''))
        ORDER BY i.id DESC,s.id,h.source_row LIMIT 1""").fetchone()


def unassigned_shipment(db):
    return db.execute("""SELECT f.* FROM fedex_shipments f
        JOIN document_sheets s ON s.id=f.sheet_id JOIN document_imports i ON i.id=s.import_id
        WHERE f.application_status='' AND NOT EXISTS (SELECT 1 FROM ein_applications a
            WHERE a.fedex_sheet_id=f.sheet_id AND a.fedex_source_row=f.source_row)
        ORDER BY i.id DESC,s.id,f.source_row LIMIT 1""").fetchone()


def associate_first(store, request_id):
    """Reserve the first unused source rows together and keep retries on that pair."""
    try:
        request_id = str(uuid.UUID(str(request_id)))
    except ValueError:
        raise DocumentError("申请请求标识无效。") from None
    with store.db(True) as db:
        existing = db.execute("SELECT * FROM ein_applications WHERE request_id=?", (request_id,)).fetchone()
        if existing:
            return dict(existing)
        identity = unassigned_identity(db)
        if not identity:
            raise DocumentError("没有尚未关联申请的 HISSN 身份记录。")
        shipment = unassigned_shipment(db)
        if not shipment:
            raise DocumentError("没有尚未关联申请的 FedEx 运单。")
        phone = (shipment["phone"] or "").strip()
        if not phone:
            raise DocumentError(f"第一条未关联运单的电话为空（工作表 {shipment['sheet_id']}，原行 {shipment['source_row']}），请补充。")
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        application_id = db.execute("""INSERT INTO ein_applications(request_id,hissn_sheet_id,hissn_source_row,
            fedex_sheet_id,fedex_source_row,phone,created,updated) VALUES(?,?,?,?,?,?,?,?)""",
            (request_id, identity["sheet_id"], identity["source_row"], shipment["sheet_id"],
             shipment["source_row"], phone, stamp, stamp)).lastrowid
        db.execute("UPDATE hissn_records SET application_phone=? WHERE sheet_id=? AND source_row=?",
                   (phone, identity["sheet_id"], identity["source_row"]))
        return dict(db.execute("SELECT * FROM ein_applications WHERE id=?", (application_id,)).fetchone())


def record_application_result(store, application_id, status, *, ein="", error=""):
    """Commit a verified result to both reserved rows in one write transaction."""
    if status not in ("成功", "失败"):
        raise DocumentError("申请结果须为成功或失败。")
    if status == "成功" and not re.fullmatch(r"[0-9]{2}-[0-9]{7}", ein):
        raise DocumentError("成功申请须记录官网分配的 EIN。")
    if status == "失败" and (ein or not error.strip()):
        raise DocumentError("失败申请须填写失败原因。")
    with store.db(True) as db:
        application = db.execute("SELECT * FROM ein_applications WHERE id=?", (application_id,)).fetchone()
        if not application:
            raise DocumentError("找不到该申请关联。")
        if application["state"] == "succeeded":
            if status == "成功" and application["ein"] == ein:
                return
            raise DocumentError("该申请已经成功，无法覆盖已确认的结果。")
        identity = db.execute("SELECT first_name,middle_name,last_name FROM hissn_records WHERE sheet_id=? AND source_row=?",
                              (application["hissn_sheet_id"], application["hissn_source_row"])).fetchone()
        business_name = confirmations.name_of(identity)
        db.execute("""UPDATE hissn_records SET application_phone=?,application_status=?,ein=?,business_name=?
            WHERE sheet_id=? AND source_row=?""", (application["phone"], status,
                ein, business_name, application["hissn_sheet_id"], application["hissn_source_row"]))
        db.execute("UPDATE fedex_shipments SET application_status=? WHERE sheet_id=? AND source_row=?",
                   (status, application["fedex_sheet_id"], application["fedex_source_row"]))
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.execute("""UPDATE ein_applications SET state=?,ein=?,uncertainty_scope='',error=?,
            last_result=?,last_error=?,last_result_at=?,updated=? WHERE id=?""",
                   ("succeeded" if status == "成功" else "failed", ein, error, status, error, timestamp, timestamp, application_id))


def page_bounds(number, count, size=PAGE_SIZE):
    pages = max(1, (count + size - 1) // size)
    return min(max(number, 1), pages), pages


def history(store, requested_page):
    with store.db() as db:
        db.execute("BEGIN")
        count = db.execute("SELECT count(*) FROM document_imports").fetchone()[0]
        page, pages = page_bounds(requested_page, count)
        rows = db.execute("""SELECT id,kind,filename,created,row_count FROM document_imports
                             ORDER BY id DESC LIMIT ? OFFSET ?""", (PAGE_SIZE, (page - 1) * PAGE_SIZE))
        return dict(rows=[dict(r) for r in rows], count=count, page=page, pages=pages)


def identity_name_info(db, row):
    application = db.execute("""SELECT a.state,a.error,a.submitted_at,w.state AS window_state
        FROM ein_applications a LEFT JOIN windows w ON w.id=a.window_id
        WHERE a.hissn_sheet_id=? AND a.hissn_source_row=?""", (row["sheet_id"], row["source_row"])).fetchone()
    reason = ""
    if application:
        if application["submitted_at"] or application["state"] in ("running", "succeeded", "uncertain"):
            reason = "申请正在执行、已经提交或结果待核对，当前只能查看姓名。"
        elif ((application["state"] == "pending" and not application["error"])
              or application["window_state"] not in (None, "done", "failed")):
            reason = "申请已排队或窗口正在处理，当前只能查看姓名。"
    return dict(sheet_id=row["sheet_id"], source_row=row["source_row"], revision=row["name_revision"],
                **{key: row[key] or "" for key in NAME_FIELDS},
                original={key: row["original_" + key] for key in NAME_FIELDS},
                editable=not reason, edit_block_reason=reason)


def identity_name(store, sheet_id, source_row):
    with store.db() as db:
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?", (sheet_id, source_row)).fetchone()
        if not row:
            raise DocumentError("找不到该 HISSN 资料。")
        return identity_name_info(db, row)


def update_identity_name(store, sheet_id, source_row, data):
    """Edit only unsubmitted names; never enqueue a window or overwrite originals."""
    if set(data) != {*NAME_FIELDS, "revision"} or type(data.get("revision")) is not int or data["revision"] < 0:
        raise DocumentError("请同时提交名、中间名、姓及当前姓名版本。")
    names = {}
    labels = dict(first_name="名", middle_name="中间名", last_name="姓")
    for key in NAME_FIELDS:
        value = data[key]
        if (not isinstance(value, str) or len(value) > 35
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise DocumentError(f"{labels[key]}须为不超过 35 个字符的文字，不能包含控制字符。")
        names[key] = " ".join(value.split())
        if not names[key] and key != "middle_name":
            raise DocumentError(f"{labels[key]}不能为空。")
    with store.db(True) as db:
        row = db.execute("SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?", (sheet_id, source_row)).fetchone()
        if not row:
            raise DocumentError("找不到该 HISSN 资料。")
        info = identity_name_info(db, row)
        if not info["editable"]:
            raise NameConflict(info["edit_block_reason"])
        if row["name_revision"] != data["revision"]:
            raise NameConflict("姓名已在其他页面修改，请关闭后重新打开核对。")
        if any(names[key] != (row[key] or "") for key in NAME_FIELDS):
            db.execute("""UPDATE hissn_records SET first_name=?,middle_name=?,last_name=?,name_revision=name_revision+1
                WHERE sheet_id=? AND source_row=?""", (*(names[key] for key in NAME_FIELDS), sheet_id, source_row))
        updated = db.execute("SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?", (sheet_id, source_row)).fetchone()
        return identity_name_info(db, updated)


def sheet_slice(db, kind, sheet_id, limit, offset, directory):
    columns = [dict(c) for c in db.execute("""SELECT field_key,header FROM document_columns
        WHERE sheet_id=? ORDER BY position""", (sheet_id,))]
    if kind == "hissn" and not any(c["field_key"] == "middle_name" for c in columns):
        first = next(i for i, c in enumerate(columns) if c["field_key"] == "first_name")
        columns.insert(first + 1, dict(field_key="middle_name", header="中间名"))
    columns.extend(dict(field_key=key, header=label) for key, label, _ in APPLICATION_COLUMNS[kind])
    rows, row_numbers, identities = [], [], {}
    for row in db.execute(f"SELECT * FROM {TABLES[kind]} WHERE sheet_id=? ORDER BY source_row LIMIT ? OFFSET ?",
                          (sheet_id, limit, offset)):
        values = dict(row)
        values.update(json.loads(values.pop("extra_json")))
        if values.get("ssn"):
            digits = re.sub(r"\D", "", values["ssn"])
            values["ssn"] = "***-**-" + digits[-4:] if len(digits) >= 9 else "••••"
        for key, _, _ in APPLICATION_COLUMNS[kind]:
            values[key] = row[key] or None
        rows.append([values.get(c["field_key"]) for c in columns])
        row_numbers.append(row["source_row"])
        if kind == "hissn":
            identities[str(row["source_row"])] = identity_name_info(db, row)
    source_column = "fedex" if kind == "fedex" else "hissn"
    applications = {}
    for application in db.execute(f"""SELECT a.id,a.{source_column}_source_row AS source_row,
        a.state,a.step,a.error,a.ein,a.confirmation_path,a.confirmation_sha256,a.confirmation_size,
        a.download_job_state,a.uncertainty_scope,a.last_result,a.last_error,a.last_result_at,a.submitted_at,w.profile_no,
        h.first_name,h.middle_name,h.last_name FROM ein_applications a
        JOIN hissn_records h ON h.sheet_id=a.hissn_sheet_id AND h.source_row=a.hissn_source_row
        LEFT JOIN windows w ON w.id=a.window_id
        WHERE a.{source_column}_sheet_id=?""", (sheet_id,)):
        if application["source_row"] in row_numbers:
            upload = db.execute("SELECT * FROM confirmation_uploads WHERE application_id=?", (application["id"],)).fetchone()
            local, remote = confirmations.availability(directory, application, upload)
            shown = dict(application)
            shown.update(confirmation_available=local or remote, confirmation_local_available=local,
                         confirmation_storage_state=upload["state"] if upload else "",
                         confirmation_storage_error=upload["error"] if upload else "")
            applications[str(application["source_row"])] = shown
    return dict(sheet_id=sheet_id, columns=columns, rows=rows, row_numbers=row_numbers, applications=applications,
                identities=identities)


def document_data(store, kind, requested_page, size=PAGE_SIZE):
    if kind not in TABLES or size not in (5, 10, 20, 50, 100):
        raise DocumentError("请选择有效的文档类型和每页条数。")
    with store.db() as db:
        db.execute("BEGIN")
        counts = dict(db.execute("SELECT kind,SUM(row_count) FROM document_imports GROUP BY kind"))
        total = counts.get(kind, 0)
        page, pages = page_bounds(requested_page, total, size)
        offset, remaining = (page - 1) * size, size
        groups = []
        # Count across sheets, but keep each sheet's original column layout on the page.
        sheets = db.execute("""SELECT s.id,s.name,s.header_row,s.row_count,i.filename
            FROM document_imports i JOIN document_sheets s ON s.import_id=i.id
            WHERE i.kind=? AND s.row_count>0 ORDER BY i.id DESC,s.id""", (kind,))
        for sheet in sheets:
            if offset >= sheet["row_count"]:
                offset -= sheet["row_count"]
                continue
            take = min(remaining, sheet["row_count"] - offset)
            groups.append(dict(filename=sheet["filename"], name=sheet["name"], header_row=sheet["header_row"],
                               **sheet_slice(db, kind, sheet["id"], take, offset, store.path.parent)))
            remaining -= take
            if not remaining:
                break
            offset = 0
        return dict(counts=counts, count=total, page=page, pages=pages, page_size=size, groups=groups)


def preview(store, import_id, requested_sheet, requested_page):
    with store.db() as db:
        item = db.execute("SELECT id,kind,filename FROM document_imports WHERE id=?", (import_id,)).fetchone()
        if not item:
            raise DocumentError("找不到该导入记录。")
        sheets = [dict(s) for s in db.execute("SELECT id,name,row_count,header_row FROM document_sheets WHERE import_id=? ORDER BY id",
                                              (import_id,))]
        sheet = next((s for s in sheets if s["id"] == requested_sheet), None) if requested_sheet else sheets[0]
        if not sheet:
            raise DocumentError("找不到该工作表。")
        page, pages = page_bounds(requested_page, sheet["row_count"])
        data = sheet_slice(db, item["kind"], sheet["id"], PAGE_SIZE, (page - 1) * PAGE_SIZE, store.path.parent)
        return dict(item=dict(item), sheets=sheets, sheet_id=sheet["id"], columns=data["columns"], rows=data["rows"],
                    row_numbers=data["row_numbers"], applications=data["applications"], identities=data["identities"],
                    page=page, pages=pages, page_size=PAGE_SIZE)
