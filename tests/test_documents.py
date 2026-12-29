import io
import sqlite3
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from documents import (DocumentError, FIELDS, associate_first, document_data, history,
                       import_file, preview, record_application_result)
from workspace import Store


def file_bytes(book):
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def workbook(kind, rows):
    book = Workbook()
    sheet = book.active
    sheet.append([labels[0] for labels in FIELDS[kind].values()])
    for row in rows:
        sheet.append(row)
    return book


class ImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name))

    def test_original_headers_order_types_and_formatted_zip(self):
        book = Workbook()
        sheet = book.active
        sheet.append([])
        fields = list(reversed(FIELDS["fedex"]))
        headers = [" 收货目的地 " if k == "destination_country" else FIELDS["fedex"][k][0] for k in fields]
        sheet.append([*headers, "附注"])
        values = dict(postal_code=123, recipient_name="测试收件人", package_count="2", shipped_at=datetime(2026, 10, 1, 9),
                      phone="001-000-0000", declared_value="10.500", weight=1.25, destination_country="US")
        sheet.append([*(values.get(key) for key in fields), "仅供测试"])
        sheet.cell(3, fields.index("postal_code") + 1).number_format = '00000'
        result = import_file(self.store, "fedex", "测试运单.xlsx", file_bytes(book))
        reopened = Store(self.store.path.parent)
        with reopened.db() as db:
            row = db.execute("SELECT * FROM fedex_shipments").fetchone()
            self.assertEqual((row["source_row"], row["postal_code"], row["phone"]), (3, "00123", "001-000-0000"))
            self.assertEqual((row["shipped_at"], row["package_count"], row["declared_value"], row["weight"]),
                             ("2026-10-01 09:00:00", 2, 10.5, 1.25))
            self.assertEqual(db.execute("SELECT count(*) FROM hissn_records").fetchone()[0], 0)
        shown = preview(reopened, result["id"], None, 1)
        self.assertEqual([c["header"] for c in shown["columns"]], [*headers, "附注", "申请状态"])
        self.assertEqual(shown["rows"][0][len(fields)], "仅供测试")
        country = fields.index("destination_country")
        self.assertEqual(shown["columns"][country]["field_key"], "destination_country")
        self.assertEqual(shown["rows"][0][country], "US")

    def test_multiple_sheets_dates_pagination_and_ssn_mask(self):
        data = ["Example", "Test", "Example Rd", "Test City", "HI", "00123", "000-00-0101", date(2001, 5, 2)]
        book = workbook("hissn", [data] * 25)
        book.epoch = CALENDAR_MAC_1904
        other = book.create_sheet("其他资料")
        other.append([labels[0] for labels in FIELDS["hissn"].values()])
        other.append([*data[:6], 202, "12/8/69"])
        other["G2"].number_format = '000"-"00"-"0000'
        hidden = book.create_sheet("隐藏备注")
        hidden.append(["内部备注"])
        hidden.sheet_state = "hidden"
        result = import_file(self.store, "hissn", "测试资料.xlsx", file_bytes(book))
        self.assertEqual(result["row_count"], 26)
        first = preview(self.store, result["id"], None, 2)
        self.assertEqual(len(first["rows"]), 5)
        self.assertEqual(first["rows"][0][6:8], ["***-**-0101", "2001-05-02"])
        self.assertEqual(len(first["sheets"]), 2)
        second = preview(self.store, result["id"], first["sheets"][1]["id"], 1)
        self.assertEqual(second["rows"][0][6:8], ["***-**-0202", "12/8/69"])
        self.assertNotIn(data[6], str(first))
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT ssn FROM hissn_records ORDER BY sheet_id DESC LIMIT 1").fetchone()[0],
                             "000-00-0202")

    def test_concurrent_retries_reuse_one_batch(self):
        content = file_bytes(workbook("hissn", [["示例"]]))
        def submit(i):
            return import_file(self.store, "hissn", f"样本{i}.xlsx", content)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit, range(4)))
        self.assertEqual(sum(not r["duplicate"] for r in results), 1)
        self.assertEqual(len({r["id"] for r in results}), 1)
        self.assertEqual(history(self.store, 1)["count"], 1)

    def test_headerless_hissn_keeps_first_row_and_marks_template_headers(self):
        book = Workbook()
        values = ["Example", "Test", "Example Street", "Test City", "HI", "00123", "000-00-0101", "5/2/2001"]
        book.active.append(values)
        book.active.append([*values[:-1], "12/8/69"])
        result = import_file(self.store, "hissn", "无表头.xlsx", file_bytes(book))
        data = preview(self.store, result["id"], None, 1)
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(data["sheets"][0]["header_row"], 0)
        self.assertEqual(data["rows"][0][5:8], ["00123", "***-**-0101", "2001-05-02"])
        self.assertEqual(data["rows"][1][7], "12/8/69")
        with self.store.db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT source_row FROM hissn_records")], [1, 2])
        book.active["G1"] = "SSN"
        with self.assertRaisesRegex(DocumentError, "表头不符"):
            import_file(self.store, "hissn", "不完整表头.xlsx", file_bytes(book))

    def test_invalid_legacy_file_fails_without_a_batch(self):
        with self.assertRaisesRegex(DocumentError, "无法读取"):
            import_file(self.store, "fedex", "损坏.xls", b"invalid xls file")
        self.assertEqual(history(self.store, 1)["count"], 0)

    def test_data_tabs_page_across_imports_and_keep_local_sheet_headers(self):
        def record(number):
            return [str(number), "测试", "示例街", "示例市", "HI", "00123", "000-00-0101", "12/8/69"]

        older = workbook("hissn", [record(1), record(2), record(3)])
        import_file(self.store, "hissn", "第一批.xlsx", file_bytes(older))
        recent = workbook("hissn", [record(4), record(5)])
        another = recent.create_sheet("第二张")
        another.append([labels[0] for labels in FIELDS["hissn"].values()] + ["备注"])
        another.append(record(6) + ["附加值"])
        import_file(self.store, "hissn", "第二批.xlsx", file_bytes(recent))
        import_file(self.store, "fedex", "运单.xlsx", file_bytes(workbook("fedex", [["测试运单"]])))

        first = document_data(self.store, "hissn", 1, 5)
        self.assertEqual(first["counts"], {"fedex": 1, "hissn": 6})
        self.assertEqual([len(g["rows"]) for g in first["groups"]], [2, 1, 2])
        self.assertEqual([r[0] for g in first["groups"] for r in g["rows"]], ["4", "5", "6", "1", "2"])
        self.assertEqual(first["groups"][1]["columns"][8]["header"], "备注")
        self.assertEqual(first["groups"][1]["rows"][0][8], "附加值")
        self.assertEqual(first["groups"][0]["rows"][0][6], "***-**-0101")
        self.assertNotIn("000-00-0101", str(first))
        last = document_data(self.store, "hissn", 99, 5)
        self.assertEqual((last["page"], last["pages"], last["groups"][0]["row_numbers"]), (2, 2, [4]))
        fedex = document_data(self.store, "fedex", 1, 20)
        self.assertEqual(fedex["groups"][0]["rows"][0][0], "测试运单")
        self.assertEqual((fedex["pages"], fedex["count"]), (1, 1))

    def test_empty_data_tab_and_invalid_page_size(self):
        empty = document_data(self.store, "fedex", 9)
        self.assertEqual((empty["page"], empty["pages"], empty["count"], empty["groups"]), (1, 1, 0, []))
        with self.assertRaises(DocumentError):
            document_data(self.store, "fedex", 1, 999999)

    def test_existing_imports_gain_application_fields_without_changing_source_values(self):
        result = import_file(self.store, "hissn", "旧资料.xlsx", file_bytes(workbook("hissn", [
            ["Example", "Test", "Test Street", "Test City", "HI", "00123", "000-00-0101", "12/8/69"]])))
        with self.store.db(True) as db:
            db.execute("ALTER TABLE hissn_records DROP COLUMN application_phone")
            db.execute("ALTER TABLE hissn_records DROP COLUMN application_status")
            db.execute("ALTER TABLE fedex_shipments DROP COLUMN application_status")
        reopened = Store(self.store.path.parent)
        shown = preview(reopened, result["id"], None, 1)
        self.assertEqual([c["field_key"] for c in shown["columns"][-5:]],
                         ["application_phone", "application_status", "ein", "business_name", "confirmation_file"])
        self.assertEqual(shown["rows"][0][-5:], [None] * 5)
        self.assertEqual(shown["rows"][0][6], "***-**-0101")
        with reopened.db() as db:
            self.assertEqual(db.execute("SELECT ssn FROM hissn_records").fetchone()[0], "000-00-0101")
        Store(self.store.path.parent)

    def test_concurrent_pairing_uses_each_record_once_and_retries_keep_the_same_phone(self):
        import_file(self.store, "hissn", "资料.xlsx", file_bytes(workbook("hissn", [
            ["Example", str(number), "Test Street", "Test City", "HI", "00123", f"000-00-{number:04}"]
            for number in range(101, 104)])))
        fields = list(FIELDS["fedex"])
        shipments = []
        for number in range(3):
            values = {"order_status": "原运单状态", "phone": f"000-000-000{number}"}
            shipments.append([values.get(key) for key in fields])
        import_file(self.store, "fedex", "运单.xlsx", file_bytes(workbook("fedex", shipments)))
        repeated = str(uuid.uuid4())
        requests = [repeated] * 4 + [str(uuid.uuid4()), str(uuid.uuid4())]
        with ThreadPoolExecutor(max_workers=6) as pool:
            pairs = list(pool.map(lambda request: associate_first(self.store, request), requests))
        self.assertEqual(len({p["id"] for p in pairs}), 3)
        self.assertEqual(len({p["phone"] for p in pairs[:4]}), 1)
        with self.store.db() as db:
            reserved = list(db.execute("SELECT * FROM ein_applications ORDER BY id"))
            self.assertEqual([r["fedex_source_row"] for r in reserved], [2, 3, 4])
            self.assertEqual(db.execute("SELECT count(*) FROM hissn_records WHERE application_status<>''").fetchone()[0], 0)
        with self.assertRaisesRegex(DocumentError, "没有尚未关联"):
            associate_first(self.store, str(uuid.uuid4()))

    def test_application_results_commit_both_documents_atomically_and_protect_success(self):
        import_file(self.store, "hissn", "资料.xlsx", file_bytes(workbook("hissn", [[
            "Example", "Test", "Test Street", "Test City", "HI", "00123", "000-00-0101"]])))
        values = {"order_status": "原运单状态", "phone": "000-000-0000"}
        import_file(self.store, "fedex", "运单.xlsx", file_bytes(workbook("fedex", [[
            values.get(key) for key in FIELDS["fedex"]]])))
        pair = associate_first(self.store, str(uuid.uuid4()))
        with self.store.db(True) as db:
            db.execute("""CREATE TRIGGER fail_result BEFORE UPDATE OF application_status ON fedex_shipments
                BEGIN SELECT RAISE(ABORT,'test interrupted write'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            record_application_result(self.store, pair["id"], "成功", ein="00-0000000")
        with self.store.db(True) as db:
            self.assertEqual(db.execute("SELECT application_status FROM hissn_records").fetchone()[0], "")
            self.assertEqual(db.execute("SELECT state FROM ein_applications").fetchone()[0], "pending")
            db.execute("DROP TRIGGER fail_result")
        record_application_result(self.store, pair["id"], "失败", error="测试站点错误")
        record_application_result(self.store, pair["id"], "成功", ein="00-0000000")
        record_application_result(self.store, pair["id"], "成功", ein="00-0000000")
        with self.assertRaises(DocumentError):
            record_application_result(self.store, pair["id"], "失败", error="不得覆盖成功结果")
        hissn = document_data(self.store, "hissn", 1)["groups"][0]["rows"][0]
        fedex = document_data(self.store, "fedex", 1)["groups"][0]["rows"][0]
        self.assertEqual(hissn[8:12], ["000-000-0000", "成功", "00-0000000", "EXAMPLE TEST"])
        self.assertEqual((fedex[0], fedex[-1]), ("原运单状态", "成功"))

    def test_missing_phone_leaves_both_records_unassociated(self):
        import_file(self.store, "hissn", "资料.xlsx", file_bytes(workbook("hissn", [["Example"]])))
        import_file(self.store, "fedex", "运单.xlsx", file_bytes(workbook("fedex", [["原状态"]])))
        with self.assertRaisesRegex(DocumentError, "电话为空"):
            associate_first(self.store, str(uuid.uuid4()))
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ein_applications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT application_phone FROM hissn_records").fetchone()[0], "")

    def test_invalid_workbooks_leave_no_partial_records(self):
        good = workbook("fedex", [["确认订单", "包裹", 1]])
        no_header = workbook("fedex", [["测试"] + [None] * 15 + ["未命名列数据"]])
        duplicate = workbook("fedex", [["确认订单"]])
        duplicate.active.cell(1, 17, "状态")
        bad_sheet = good.create_sheet("第二页")
        bad_sheet.append([labels[0] for labels in FIELDS["fedex"].values()])
        bad_sheet.append(["确认订单", "包裹", "无效件数"])
        cases = [(file_bytes(good), "第二页"), (file_bytes(no_header), "缺少表头"),
                 (file_bytes(duplicate), "重复"), (file_bytes(workbook("hissn", [["示例"]])), "表头不符"),
                 (file_bytes(workbook("fedex", [])), "没有数据行"), (b"not an xlsx file", "无法读取")]
        for content, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(DocumentError, message):
                import_file(self.store, "fedex", "样本.xlsx", content)
        with self.store.db() as db:
            for table in ("document_imports", "document_sheets", "document_columns", "fedex_shipments"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
