import io
import json
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from openpyxl import Workbook

import documents
import ein
from adspower import Worker
from server import Handler
from workspace import Store
from pdf_fixture import pdf_bytes


class EinTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name))
        patcher = patch("keychain.save", return_value="test-secret-reference")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store.configure(dict(protocol="http", proxy="proxy.test:8080:test:example", url="https://sa.www4.irs.gov/applyein/",
                                  api_port=50325, group_id="0", revision=0))
        self.import_rows("hissn", [["Example " + str(n), "Test", "Example Street", "Example City", "HI", "96819",
                                    f"000-00-{1000+n:04d}", "2001-01-01"] for n in range(3)])
        fields = list(documents.FIELDS["fedex"])
        self.import_rows("fedex", [[{"phone": f"202555010{n}", "order_status": "原运单状态"}.get(key)
                                    for key in fields] for n in range(4)])
        with self.store.db() as db:
            self.fedex_sheet = db.execute("SELECT sheet_id FROM fedex_shipments LIMIT 1").fetchone()[0]
        self.options = dict(ein.DEFAULTS, role="owner", county="Honolulu")

    def import_rows(self, kind, rows):
        book = Workbook()
        book.active.append([labels[0] for labels in documents.FIELDS[kind].values()])
        for row in rows:
            book.active.append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        documents.import_file(self.store, kind, kind + ".xlsx", buffer.getvalue())

    def payload(self, rows=(2,), **kwargs):
        return dict(request_id=str(uuid.uuid4()), revision=1,
                    rows=[[self.fedex_sheet, row] for row in rows], options=self.options, **kwargs)

    def application(self, application_id):
        with self.store.db() as db:
            return dict(db.execute("SELECT * FROM ein_applications WHERE id=?", (application_id,)).fetchone())

    def hissn_payload(self, rows=(2,)):
        with self.store.db() as db:
            sheet = db.execute("SELECT sheet_id FROM hissn_records ORDER BY sheet_id LIMIT 1").fetchone()[0]
        return dict(request_id=str(uuid.uuid4()), kind="hissn", revision=1,
                    rows=[[sheet, row] for row in rows], options=self.options)

    def pdf(self, application_id):
        directory = self.store.path.parent / "confirmations" / str(application_id)
        directory.mkdir(parents=True, exist_ok=True)
        file = directory / "CP_575_G.pdf"
        file.write_bytes(pdf_bytes("EXAMPLE 0 TEST EIN 00-0000000"))
        return file

    def page(self, name="EXAMPLE 0 TEST", assigned="00-0000000"):
        page = Mock()
        page.ready.return_value = dict(url="https://sa.www4.irs.gov/applyein/einAssignment",
                                       text=f"Successfully assigned\nEIN assigned {assigned}\nLegal name {name}\nName control TEST")
        return page

    def test_selected_shipments_receive_distinct_first_available_identities_and_uppercase_names(self):
        payload = self.payload((3, 2))
        result = ein.queue_batch(self.store, payload)
        replay = ein.queue_batch(self.store, payload)
        self.assertEqual(result["ids"], replay["ids"])
        self.assertTrue(replay["duplicate"])
        applications = [self.application(i) for i in result["ids"]]
        self.assertEqual([a["hissn_source_row"] for a in applications], [2, 3])
        self.assertEqual([a["phone"] for a in applications], ["2025550101", "2025550100"])
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM windows").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT business_name FROM hissn_records ORDER BY source_row LIMIT 1").fetchone()[0], "EXAMPLE 0 TEST")
        with self.assertRaises(documents.DocumentError):
            ein.queue_batch(self.store, self.payload((3,)))

    def test_identity_shortage_rolls_back_the_entire_batch(self):
        with self.assertRaisesRegex(documents.DocumentError, "数量不足"):
            ein.queue_batch(self.store, self.payload((2, 3, 4, 5)))
        with self.store.db() as db:
            for table in ("windows", "ein_applications", "ein_batches"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM hissn_records WHERE application_phone<>''").fetchone()[0], 0)

    def test_missing_designee_is_reported_and_retry_preserves_the_pair(self):
        payload = self.payload()
        payload["options"] = dict(ein.DEFAULTS, role="third_party")
        application_id = ein.queue_batch(self.store, payload)["ids"][0]
        application = self.application(application_id)
        factory = Mock()
        ein.run_for_window(self.store, application["window_id"], {}, factory)
        factory.assert_not_called()
        paused = self.application(application_id)
        self.assertEqual(paused["state"], "pending")
        self.assertIn("代理人", paused["error"])
        retried = ein.queue_batch(self.store, self.payload())["ids"][0]
        self.assertEqual(retried, application_id)
        self.assertEqual(self.application(retried)["hissn_source_row"], application["hissn_source_row"])

    def test_default_owner_does_not_require_designee_information(self):
        payload = self.payload()
        payload['options'] = {'county': 'Honolulu'}
        application_id = ein.queue_batch(self.store, payload)['ids'][0]
        app = self.application(application_id)
        with self.store.db() as db:
            identity = dict(db.execute('SELECT * FROM hissn_records WHERE sheet_id=? AND source_row=?',
                (app['hissn_sheet_id'], app['hissn_source_row'])).fetchone())
        self.assertEqual(ein.preflight(self.store, identity, app)['role'], 'owner')

    def test_pre_submit_network_retry_reuses_page_identity_phone_and_window(self):
        application_id = ein.queue_batch(self.store, self.payload())['ids'][0]
        original = self.application(application_id)
        page = self.page()
        page.download.return_value = self.pdf(application_id)
        factory = Mock(return_value=page)
        with patch('ein.workflow', side_effect=[ein.NetworkError('ERR_EMPTY_RESPONSE'), '00-0000000']) as workflow, \
                patch('ein.time.sleep') as sleep:
            ein.run_for_window(self.store, original['window_id'], {}, factory)
        self.assertEqual(workflow.call_count, 2)
        factory.assert_called_once()
        self.assertIs(workflow.call_args_list[0].args[0], workflow.call_args_list[1].args[0])
        sleep.assert_called_once_with(2)
        current = self.application(application_id)
        self.assertEqual((current['state'], current['window_id'], current['phone']),
                         ('succeeded', original['window_id'], original['phone']))

    def test_network_failure_after_submit_is_uncertain_and_never_replayed(self):
        application_id = ein.queue_batch(self.store, self.payload())['ids'][0]
        app = self.application(application_id)
        def interrupted(page, identity, application, options, update, submitting):
            submitting()
            raise ein.NetworkError('ERR_EMPTY_RESPONSE')
        with patch('ein.workflow', side_effect=interrupted) as workflow, patch('ein.time.sleep') as sleep:
            ein.run_for_window(self.store, app['window_id'], {}, Mock(return_value=self.page()))
        workflow.assert_called_once()
        sleep.assert_not_called()
        current = self.application(application_id)
        self.assertEqual((current['state'], current['uncertainty_scope']), ('uncertain', 'submission'))
        self.assertTrue(current['submitted_at'])

    def test_network_retry_is_bounded_and_validation_is_not_retried(self):
        for exception, count, state in [(ein.NetworkError('ERR_EMPTY_RESPONSE'), 3, 'failed'),
                                        (ein.NeedsInput('官网字段需修正'), 1, 'pending')]:
            with self.subTest(exception=type(exception).__name__):
                application_id = ein.queue_batch(self.store, self.payload())['ids'][0]
                app = self.application(application_id)
                with patch('ein.workflow', side_effect=exception) as workflow, patch('ein.time.sleep'):
                    ein.run_for_window(self.store, app['window_id'], {}, Mock(return_value=self.page()))
                self.assertEqual(workflow.call_count, count)
                self.assertEqual(self.application(application_id)['state'], state)
                self.assertEqual(self.application(application_id)['window_id'], app['window_id'])

    def test_success_records_ein_name_phone_and_pdf_in_the_same_identity(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        page = self.page()
        page.download.return_value = self.pdf(application_id)
        with patch("ein.workflow", return_value="00-0000000"):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=page))
        shown = documents.document_data(self.store, "hissn", 1)["groups"][0]
        fields = dict(zip((c["field_key"] for c in shown["columns"]), shown["rows"][0]))
        self.assertEqual((fields["application_phone"], fields["application_status"], fields["ein"], fields["business_name"]),
                         ("2025550100", "成功", "00-0000000", "EXAMPLE 0 TEST"))
        self.assertEqual(fields["confirmation_file"], f"confirmations/{application_id}/CP_575_G.pdf")
        self.assertEqual(ein.confirmation_file(self.store, application_id), page.download.return_value.resolve())
        page.click.assert_called_once_with("Exit Application")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT order_status,application_status FROM fedex_shipments WHERE source_row=2").fetchone()[:],
                             ("原运单状态", "成功"))

    def test_ambiguous_submission_preserves_blank_results_and_blocks_reapplication(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        def interrupted(page, identity, app, options, update, submitting):
            submitting()
            raise ein.BrowserError("测试断线")
        with patch("ein.workflow", side_effect=interrupted):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=Mock()))
        self.assertEqual(self.application(application_id)["state"], "uncertain")
        with self.assertRaises(documents.DocumentError):
            ein.queue_batch(self.store, self.payload())
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT application_status FROM hissn_records WHERE source_row=2").fetchone()[0], "")
        Store(self.store.path.parent).recover()
        self.assertEqual(self.application(application_id)["state"], "uncertain")

    def test_confirmation_retry_downloads_without_submitting_a_second_application(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        page = self.page()
        page.download.side_effect = ein.BrowserError("测试下载失败")
        with patch("ein.workflow", return_value="00-0000000"):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=page))
        self.assertEqual(self.application(application_id)["state"], "succeeded")
        self.store.mark(application["window_id"], "done")
        ein.queue_download(self.store, application_id)
        downloaded = self.page()
        downloaded.download.return_value = self.pdf(application_id)
        with patch("ein.workflow") as apply:
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=downloaded))
        apply.assert_not_called()
        self.assertTrue(self.application(application_id)["confirmation_path"])

    def test_county_lookup_reports_ambiguous_zip_codes(self):
        (self.store.path.parent / "county-zcta2020.txt").write_text(
            '\ufeff"GEOID_ZCTA5_20"|"NAMELSAD_COUNTY_20"\n"96819"|"Honolulu County"\n"00123"|"One County"\n"00123"|"Two County"\n')
        self.assertEqual(ein.county_from_zip(self.store.path.parent, "96819"), "Honolulu")
        self.assertEqual(ein.county_from_zip(self.store.path.parent, "96819-1234"), "Honolulu")
        with self.assertRaises(ein.NeedsInput):
            ein.county_from_zip(self.store.path.parent, "00123")

    def test_confirmation_cannot_point_outside_the_download_directory(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        outside = self.store.path.parent / "outside.pdf"
        outside.write_bytes(b"%PDF-1.4")
        with self.store.db(True) as db:
            db.execute("UPDATE ein_applications SET confirmation_path='outside.pdf' WHERE id=?", (application_id,))
        with self.assertRaises(documents.DocumentError):
            ein.confirmation_file(self.store, application_id)

    def test_http_entry_points_return_updated_records_and_openable_pdf(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.store, server.worker = self.store, Mock()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        http = build_opener(ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"
        request = Request(base + "/api/applications", data=json.dumps(self.payload()).encode(),
                          headers={"Content-Type": "application/json"})
        with http.open(request) as response:
            self.assertEqual(response.status, 202)
            application_id = json.load(response)["ids"][0]
        application = self.application(application_id)
        page = self.page()
        page.download.return_value = self.pdf(application_id)
        with patch("ein.workflow", return_value="00-0000000"):
            ein.run_for_window(self.store, application["window_id"], {}, Mock(return_value=page))
        with http.open(base + "/api/data/hissn") as response:
            data = json.load(response)
        self.assertEqual(data["groups"][0]["applications"]["2"]["ein"], "00-0000000")
        with http.open(base + f"/api/applications/{application_id}/confirmation") as response:
            self.assertEqual(response.headers.get_content_type(), "application/pdf")
            self.assertTrue(response.read().startswith(b"%PDF-"))
        with self.assertRaises(HTTPError) as missing:
            http.open(base + "/api/applications/999/confirmation")
        self.assertEqual(missing.exception.code, 400)

    def test_window_failure_updates_both_linked_records(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        ein.window_failure(self.store, application["window_id"], "failed", "测试代理错误")
        with self.store.db() as db:
            for table in ("hissn_records", "fedex_shipments"):
                self.assertEqual(db.execute(f"SELECT application_status FROM {table} WHERE source_row=2").fetchone()[0], "失败")

    def test_download_retry_restores_assignment_tabs_and_preserves_the_current_page(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        documents.record_application_result(self.store, application_id, "成功", ein="00-0000000")
        self.store.mark(application["window_id"], "done", profile_id="test-profile", profile_no="6")
        ein.queue_download(self.store, application_id)
        worker = Worker(self.store)
        worker.call = Mock(side_effect=[{}, {"debug_port": "12345"}])
        with patch("keychain.read", return_value=""), patch("adspower.open_start_page") as open_page, patch("ein.run_for_window") as run:
            worker.execute(self.store.claim())
        start = worker.call.call_args_list[1]
        self.assertEqual(start.args[2]["last_opened_tabs"], "1")
        open_page.assert_not_called()
        run.assert_called_once()

    def test_restart_reports_unfinished_confirmation_download_and_preserves_the_ein(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        application = self.application(application_id)
        documents.record_application_result(self.store, application_id, "成功", ein="00-0000000")
        self.store.mark(application["window_id"], "done")
        self.store.recover()
        recovered = self.application(application_id)
        self.assertEqual((recovered["state"], recovered["ein"]), ("succeeded", "00-0000000"))
        self.assertIn("确认信", recovered["error"])
        ein.queue_download(self.store, application_id)
        self.assertEqual(self.application(application_id)["error"], "")

    def test_retry_rejects_other_assignment_without_downloading_or_overwriting_ein(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        app = self.application(application_id)
        documents.record_application_result(self.store, application_id, "成功", ein="00-0000000")
        for name, number in (("SAMPLE BETA", "00-0000000"), ("EXAMPLE 0 TEST", "00-0000001")):
            with self.subTest(name=name, number=number):
                page = self.page(name, number)
                ein.run_for_window(self.store, app["window_id"], {}, Mock(return_value=page))
                page.download.assert_not_called()
                current = self.application(application_id)
                self.assertEqual((current["state"], current["ein"], current["confirmation_path"]), ("succeeded", "00-0000000", ""))
                self.assertIn("不一致", current["error"])

    def test_pdf_identity_is_checked_independently_of_assignment_page(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        documents.record_application_result(self.store, application_id, "成功", ein="00-0000000")
        path = self.pdf(application_id)
        path.write_bytes(pdf_bytes("SAMPLE BETA EIN 00-0000001"))
        with self.assertRaisesRegex(ein.confirmations.ConfirmationError, "不一致"):
            ein.attach_confirmation(self.store, application_id, path)
        self.assertEqual(self.application(application_id)["confirmation_path"], "")

    def test_missing_pdf_can_be_requeued_idempotently_and_shown_as_unavailable(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        app = self.application(application_id)
        documents.record_application_result(self.store, application_id, "成功", ein="00-0000000")
        path = self.pdf(application_id)
        ein.attach_confirmation(self.store, application_id, path)
        path.unlink()
        shown = documents.document_data(self.store, "hissn", 1)["groups"][0]["applications"]["2"]
        self.assertFalse(shown["confirmation_available"])
        self.store.mark(app["window_id"], "done")
        ein.queue_download(self.store, application_id)
        ein.queue_download(self.store, application_id)
        self.assertEqual(self.application(application_id)["confirmation_path"], "")
        self.assertEqual(self.application(application_id)["download_job_state"], "queued")
        self.assertEqual(self.store.claim()["id"], app["window_id"])
        self.assertIsNone(self.store.claim())

    def test_recovered_profile_resumes_only_environment_uncertainty(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        app = self.application(application_id)
        ein.window_failure(self.store, app["window_id"], "uncertain", "模拟创建响应丢失")
        self.assertEqual(self.application(application_id)["uncertainty_scope"], "environment")
        self.store.mark(app["window_id"], "done", profile_id="test-profile")
        ein.resume_environment(self.store, app["window_id"])
        self.assertEqual(self.application(application_id)["state"], "pending")
        with self.store.db(True) as db:
            db.execute("UPDATE ein_applications SET state='uncertain',uncertainty_scope='submission',submitted_at='test' WHERE id=?", (application_id,))
        ein.resume_environment(self.store, app["window_id"])
        self.assertEqual(self.application(application_id)["state"], "uncertain")
        ein.window_failure(self.store, app["window_id"], "failed", "模拟窗口失败")
        self.assertEqual(self.application(application_id)["state"], "uncertain")

    def test_retry_separates_current_status_from_previous_failure(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        documents.record_application_result(self.store, application_id, "失败", error="模拟上次失败")
        self.store.mark(self.application(application_id)["window_id"], "failed")
        ein.queue_batch(self.store, self.payload())
        current = self.application(application_id)
        self.assertEqual((current["state"], current["last_result"], current["last_error"]), ("pending", "失败", "模拟上次失败"))
        with self.store.db() as db:
            for table in ("hissn_records", "fedex_shipments"):
                self.assertEqual(db.execute(f"SELECT application_status FROM {table} WHERE source_row=2").fetchone()[0], "")

    def test_window_retry_preserves_submission_tabs_and_never_restarts_application(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        app = self.application(application_id)
        with self.store.db(True) as db:
            db.execute("""UPDATE ein_applications SET state='uncertain',submitted_at='test',
                uncertainty_scope='submission',error='模拟提交响应丢失' WHERE id=?""", (application_id,))
        self.store.mark(app["window_id"], "failed", profile_id="test-profile", profile_no="6")
        self.store.retry(app["window_id"])
        worker = Worker(self.store)
        worker.call = Mock(side_effect=[{}, {"debug_port": "12345"}])
        with patch("keychain.read", return_value=""), patch("adspower.open_start_page") as open_page, patch("ein.Page") as page:
            worker.execute(self.store.claim())
        self.assertEqual(worker.call.call_args_list[1].args[2]["last_opened_tabs"], "1")
        open_page.assert_not_called()
        page.assert_not_called()
        self.assertEqual(self.application(application_id)["state"], "uncertain")

    def test_window_retry_clears_only_current_failed_status(self):
        application_id = ein.queue_batch(self.store, self.payload())["ids"][0]
        app = self.application(application_id)
        ein.window_failure(self.store, app["window_id"], "failed", "模拟窗口失败")
        self.store.mark(app["window_id"], "failed")
        self.store.retry(app["window_id"])
        current = self.application(application_id)
        self.assertEqual((current["state"], current["last_result"]), ("pending", "失败"))
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT application_status FROM fedex_shipments WHERE source_row=2").fetchone()[0], "")

    def test_selected_hissn_rows_keep_their_order_and_receive_first_unused_phones(self):
        payload = self.hissn_payload((4, 2))
        result = ein.queue_batch(self.store, payload)
        apps = [self.application(i) for i in result["ids"]]
        self.assertEqual([app["hissn_source_row"] for app in apps], [4, 2])
        self.assertEqual([app["fedex_source_row"] for app in apps], [2, 3])
        self.assertEqual([app["phone"] for app in apps], ["2025550100", "2025550101"])
        self.assertEqual(ein.queue_batch(self.store, payload)["ids"], result["ids"])
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT application_phone FROM hissn_records WHERE source_row=3").fetchone()[0], "")
        with self.assertRaises(documents.DocumentError):
            ein.queue_batch(self.store, dict(payload, kind="fedex"))

    def test_hissn_retry_reuses_original_phone_window_and_resets_both_results(self):
        application_id = ein.queue_batch(self.store, self.hissn_payload((4,)))["ids"][0]
        original = self.application(application_id)
        documents.record_application_result(self.store, application_id, "失败", error="模拟失败")
        self.store.mark(original["window_id"], "failed")
        self.assertEqual(ein.queue_batch(self.store, self.hissn_payload((4,)))["ids"], [application_id])
        current = self.application(application_id)
        self.assertEqual((current["phone"], current["window_id"]), (original["phone"], original["window_id"]))
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT application_status FROM hissn_records WHERE source_row=4").fetchone()[0], "")
            self.assertEqual(db.execute("SELECT application_status FROM fedex_shipments WHERE source_row=2").fetchone()[0], "")
        second = ein.queue_batch(self.store, self.hissn_payload((2,)))["ids"][0]
        self.assertEqual(self.application(second)["phone"], "2025550101")

    def test_hissn_phone_shortage_rolls_back_the_entire_batch(self):
        with self.store.db(True) as db:
            db.execute("DELETE FROM fedex_shipments WHERE source_row<>2")
        with self.assertRaisesRegex(documents.DocumentError, "FedEx 电话记录数量不足"):
            ein.queue_batch(self.store, self.hissn_payload((2, 3)))
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ein_applications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM windows").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM hissn_records WHERE application_phone<>''").fetchone()[0], 0)

    def test_hissn_selection_reports_invalid_first_phone_without_skipping_it(self):
        with self.store.db(True) as db:
            db.execute("UPDATE fedex_shipments SET phone='' WHERE source_row=2")
        with self.assertRaisesRegex(documents.DocumentError, "FedEx 工作表.*原行 2.*电话无效"):
            ein.queue_batch(self.store, self.hissn_payload())
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ein_applications").fetchone()[0], 0)

    def test_hissn_duplicate_identity_cannot_receive_another_phone(self):
        ein.queue_batch(self.store, self.hissn_payload((2,)))
        self.import_rows("hissn", [["Example 0", "Test", "Example Street", "Example City", "HI", "96819", "000-00-1000", "2001-01-01"]])
        with self.store.db() as db:
            sheet = db.execute("SELECT max(sheet_id) FROM hissn_records").fetchone()[0]
        payload = self.hissn_payload()
        payload["rows"] = [[sheet, 2]]
        with self.assertRaisesRegex(documents.DocumentError, "同一 SSN"):
            ein.queue_batch(self.store, payload)
