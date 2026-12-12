import copy
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import unittest
from unittest.mock import Mock, patch

from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
import httplib2

from application_manager import (
    ApplicationManager, BASE_SCOPE, EPOCH, FIELDS, HEADERS, JAKARTA, ManagerError,
    build_service, main,
)


OPTIONS = {
    "type": ["Internship", "Full-time", "Contract", "Part-time", "Graduate Program", "Bootcamp", "Freelance"],
    "work_mode": ["WFO", "Hybrid", "Remote", "Unknown"],
    "priority": ["High", "Medium", "Low"],
    "status": ["Draft", "Applied", "Screening", "Technical Test", "Assessment", "Interview",
               "Final Interview", "Offer", "Accepted", "Rejected", "Withdrawn", "Closed", "On Hold"],
}


def sheet_row(row, **values):
    cells = [{} for _ in FIELDS]
    for field, options in OPTIONS.items():
        cells[FIELDS.index(field)]["dataValidation"] = {
            "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in options]},
            "showCustomUi": True,
        }
    for field in ("next_date", "time_alert"):
        cells[FIELDS.index(field)]["userEnteredValue"] = {"formulaValue": f'=IF(A{row}="";"";L{row})'}
    for field, value in values.items():
        cell = {"numberValue" if isinstance(value, (int, float)) else "stringValue": value}
        cells[FIELDS.index(field)].update(userEnteredValue=cell, effectiveValue=cell.copy())
    return {"values": cells}


def snapshot(*records):
    rows = [{"values": [{"effectiveValue": {"stringValue": h}} for h in HEADERS]}]
    rows.extend(records)
    rows.extend(sheet_row(i) for i in range(5 + len(records), 9))
    return {"properties": {"timeZone": "Asia/Jakarta", "locale": "in_ID"}, "sheets": [{
        "properties": {"title": "Applications", "gridProperties": {"rowCount": 1000, "columnCount": 26}},
        "data": [{"startRow": 3, "rowData": rows}],
    }]}


def cells_at(data, row):
    return data["sheets"][0]["data"][0]["rowData"][row - 4]["values"]


class ApplicationManagerTests(unittest.TestCase):
    def setUp(self):
        self.data = snapshot(sheet_row(5, company="Contoh Grab", position="Engineer", status="Applied", type="Internship"))
        self.service = Mock()
        self.service.spreadsheets().get().execute.side_effect = lambda: copy.deepcopy(self.data)
        self.writer = Mock()
        self.manager = ApplicationManager(self.service, "test-id", write_service=self.writer)

    def error_code(self, code, function, *args, **kwargs):
        with self.assertRaises(ManagerError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def writes(self):
        body = self.writer.spreadsheets().values().batchUpdate.call_args.kwargs["body"]
        self.assertEqual(body["valueInputOption"], "RAW")
        return {item["range"]: item["values"][0][0] for item in body["data"]}

    def test_list_skips_empty_formula_rows_and_preserves_missing_optional_fields(self):
        records = self.manager.list_applications()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["company"], "Contoh Grab")
        self.assertIsNone(records[0]["interview_date"])
        self.assertEqual(records[0]["row"], 5)

    def test_list_filters_case_and_whitespace(self):
        self.assertEqual(len(self.manager.list_applications(company=" CONTOH GRAB ", status=" applied ", type="INTERNSHIP")), 1)
        self.assertEqual(self.manager.list_applications(status="Rejected"), [])

    def test_explicit_empty_strings_are_empty_rows(self):
        self.data = snapshot(sheet_row(5, company="", position="", notes=""))
        self.assertEqual(self.manager.list_applications(), [])
        self.assertEqual(self.manager.create_application({"company": "Acme", "position": "Engineer"})["row"], 5)

    def test_cell_errors_are_reported_without_a_traceback(self):
        cells_at(self.data, 5)[FIELDS.index("status")]["effectiveValue"] = {"errorValue": {"type": "REF", "message": "private details"}}
        self.error_code("sheet_error", self.manager.get_application_summary)

    def test_find_returns_multiple_candidates(self):
        self.data = snapshot(sheet_row(5, company="Contoh Grab", position="Engineer"), sheet_row(6, company="Contoh Grab", position="Analyst"))
        self.assertEqual(len(self.manager.find_application("contoh gRaB")), 2)
        self.assertEqual(self.manager.find_application("contoh grab", " analyst ")[0]["row"], 6)

    def test_find_normalizes_internal_whitespace(self):
        self.data = snapshot(sheet_row(5, company="Acme  Corp", position="Backend   Engineer"))
        self.assertEqual(len(self.manager.find_application(" acme\tcorp ", "backend engineer")), 1)

    def test_find_missing(self):
        self.assertEqual(self.manager.find_application("Missing"), [])

    def test_find_rejects_empty_selectors(self):
        for company, position in [(" ", None), ("Contoh Grab", " "), (None, None)]:
            self.error_code("validation_error", self.manager.find_application, company, position)

    def test_create_reuses_prepared_row_and_writes_only_explicit_fields(self):
        result = self.manager.create_application({"company": " Acme  Corp ", "position": "Engineer", "status": " applied "})
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["row"], 6)
        self.assertEqual(self.writes(), {"Applications!A6": "Acme Corp", "Applications!B6": "Engineer", "Applications!G6": "Applied"})

    def test_create_duplicate_never_updates_existing(self):
        result = self.manager.create_application({"company": " CONTOH GRAB ", "position": " engineer "})
        self.assertEqual(result["status"], "duplicate")
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_create_same_company_different_position(self):
        self.assertEqual(self.manager.create_application({"company": "Contoh Grab", "position": "Analyst"})["status"], "created")

    def test_create_rejects_invalid_fields_and_dates(self):
        invalid = [
            {}, {"company": " "}, {"company": 123, "position": "Engineer"},
            {"company": "Acme", "position": ""},
            {"company": "Acme", "position": "Engineer", "applied_date": "03/12/2026"},
            {"company": "Acme", "position": "Engineer", "applied_date": "2026-02-30"},
            {"company": "Acme", "position": "Engineer", "interview_date": "2026-12-04T10:00:00+07:00"},
            {"company": "Acme", "position": "Engineer", "notes": 3},
            {"company": "Acme", "position": "Engineer", "notes": "\x00"},
            {"company": "Acme", "position": "Engineer", "unrecognized": "value"},
        ]
        for data in invalid:
            with self.subTest(data=data):
                self.error_code("validation_error", self.manager.create_application, data)

    def test_all_dropdown_fields_validated_from_actual_target(self):
        for field in OPTIONS:
            with self.subTest(field=field):
                self.error_code("validation_error", self.manager.update_application, "Contoh Grab", {field: "INVALID"})
        cells_at(self.data, 5)[FIELDS.index("status")]["dataValidation"]["condition"]["values"] = [{"userEnteredValue": "Custom"}]
        result = self.manager.update_application("Contoh Grab", {"status": "custom"})
        self.assertEqual(result["changes"], {"status": "Custom"})

    def test_native_dates_written_as_serials(self):
        self.manager.update_application("Contoh Grab", {"interview_date": "2026-12-04"})
        self.assertEqual(self.writes(), {"Applications!I5": (datetime(2026, 12, 4) - EPOCH).days})

    def test_partial_update_leaves_other_fields_and_last_update_untouched(self):
        self.manager.update_application("Contoh Grab", {"status": "Interview", "notes": "Confirmed"}, "Engineer")
        self.assertEqual(self.writes(), {"Applications!G5": "Interview", "Applications!T5": "Confirmed"})

    def test_optional_field_can_be_cleared_with_null(self):
        self.manager.update_application("Contoh Grab", {"notes": None, "interview_date": None})
        self.assertEqual(self.writes(), {"Applications!T5": "", "Applications!I5": ""})

    def test_primary_keys_cannot_be_cleared(self):
        for field in ("company", "position"):
            self.error_code("validation_error", self.manager.update_application, "Contoh Grab", {field: None})

    def test_formula_fields_are_read_only(self):
        for field in ("next_date", "time_alert"):
            self.error_code("validation_error", self.manager.update_application, "Contoh Grab", {field: "2026-12-04"})
            self.error_code("validation_error", self.manager.create_application, {"company": "Acme", "position": "Engineer", field: "x"})

    def test_unexpected_formula_is_protected(self):
        cells_at(self.data, 5)[FIELDS.index("notes")]["userEnteredValue"] = {"formulaValue": "=1+1"}
        self.error_code("conflict", self.manager.update_application, "Contoh Grab", {"notes": "overwrite"})

    def test_literal_text_prevents_formula_injection(self):
        for text in ('=IMPORTXML("https://example.com","//x")', "+1+1", "@SUM(A1)", "\t=1+1", "-2+3"):
            with self.subTest(text=text):
                self.manager.update_application("Contoh Grab", {"notes": text})
                self.assertEqual(self.writes()["Applications!T5"], text)

    def test_ambiguous_update_does_not_write(self):
        self.data = snapshot(sheet_row(5, company="Contoh Grab", position="Engineer"), sheet_row(6, company="Contoh Grab", position="Analyst"))
        result = self.manager.update_application("Contoh Grab", {"status": "Interview"})
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_missing_update_does_not_write(self):
        self.assertEqual(self.manager.update_application("Missing", {"notes": "x"})["status"], "not_found")
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_update_rename_prevents_duplicate(self):
        self.data = snapshot(sheet_row(5, company="Contoh Grab", position="Engineer"), sheet_row(6, company="Acme", position="Engineer"))
        self.assertEqual(self.manager.update_application("Contoh Grab", {"company": "Acme"})["status"], "duplicate")
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_no_change_and_empty_target_rejected(self):
        self.error_code("validation_error", self.manager.update_application, "Contoh Grab", {})
        self.error_code("validation_error", self.manager.update_application, " ", {"notes": "x"})

    def test_partial_rows_not_reused(self):
        self.data = snapshot(sheet_row(5, notes="Do not overwrite"))
        result = self.manager.create_application({"company": "Acme", "position": "Engineer"})
        self.assertEqual(result["row"], 6)
        self.assertEqual(len(self.manager.list_applications()), 1)

    def test_no_auto_expansion_when_prepared_rows_full(self):
        self.data = snapshot(*(sheet_row(i, company=f"Company{i}", position="Engineer") for i in range(5, 9)))
        self.error_code("capacity_error", self.manager.create_application, {"company": "Acme", "position": "Engineer"})

    def test_unprepared_empty_rows_not_reused(self):
        for row in range(6, 9):
            cells_at(self.data, row)[FIELDS.index("next_date")] = {}
        self.error_code("capacity_error", self.manager.create_application, {"company": "Acme", "position": "Engineer"})

    def test_create_and_update_dry_run_have_no_write_or_write_credentials(self):
        manager = ApplicationManager(self.service, "test-id", credential_path="never-read.json")
        with patch("application_manager.build_service") as build_mock:
            self.assertEqual(manager.create_application({"company": "Acme", "position": "Engineer"}, dry_run=True)["status"], "dry_run")
            self.assertEqual(manager.update_application("Contoh Grab", {"status": "Interview"}, dry_run=True)["status"], "dry_run")
            build_mock.assert_not_called()

    def test_sort_between_reads_aborts_update(self):
        changed = snapshot(sheet_row(5, company="Other", position="Analyst"), sheet_row(6, company="Contoh Grab", position="Engineer"))
        self.service.spreadsheets().get().execute.side_effect = [self.data, changed]
        self.assertEqual(self.manager.update_application("Contoh Grab", {"notes": "x"})["status"], "conflict")
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_manual_edit_between_reads_aborts_update(self):
        changed = copy.deepcopy(self.data)
        cells_at(changed, 5)[FIELDS.index("notes")]["userEnteredValue"] = {"stringValue": "Manual edit"}
        self.service.spreadsheets().get().execute.side_effect = [self.data, changed]
        self.assertEqual(self.manager.update_application("Contoh Grab", {"notes": "x"})["status"], "conflict")
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_occupied_target_between_reads_aborts_create(self):
        changed = snapshot(sheet_row(5, company="Contoh Grab", position="Engineer"), sheet_row(6, notes="Manual edit"))
        self.service.spreadsheets().get().execute.side_effect = [self.data, changed]
        self.assertEqual(self.manager.create_application({"company": "Acme", "position": "Engineer"})["status"], "conflict")
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_concurrent_duplicate_aborts_create(self):
        changed = snapshot(sheet_row(5, company="Contoh Grab", position="Engineer"), sheet_row(6, company="Acme", position="Engineer"))
        self.service.spreadsheets().get().execute.side_effect = [self.data, changed]
        self.assertEqual(self.manager.create_application({"company": "Acme", "position": "Engineer"})["status"], "duplicate")
        self.writer.spreadsheets().values().batchUpdate.assert_not_called()

    def test_volatile_formula_results_do_not_cause_false_conflict(self):
        changed = copy.deepcopy(self.data)
        cells_at(changed, 5)[FIELDS.index("time_alert")]["effectiveValue"] = {"stringValue": "TODAY"}
        self.service.spreadsheets().get().execute.side_effect = [self.data, changed]
        self.assertEqual(self.manager.update_application("Contoh Grab", {"notes": "x"})["status"], "updated")

    def test_schema_change_fails_closed(self):
        self.data["sheets"][0]["data"][0]["rowData"][0]["values"][0]["effectiveValue"] = {"stringValue": "Renamed"}
        self.error_code("schema_error", self.manager.list_applications)

    def test_timezone_change_fails_closed(self):
        self.data["properties"]["timeZone"] = "America/New_York"
        self.error_code("schema_error", self.manager.list_applications)

    def test_missing_or_unsupported_validation_fails_closed(self):
        cell = cells_at(self.data, 5)[FIELDS.index("status")]
        del cell["dataValidation"]
        self.error_code("schema_error", self.manager.update_application, "Contoh Grab", {"status": "Applied"})
        cell["dataValidation"] = {"condition": {"type": "ONE_OF_RANGE"}}
        self.error_code("schema_error", self.manager.update_application, "Contoh Grab", {"status": "Applied"})

    def test_summary_uses_actual_records_and_missing_values(self):
        self.data = snapshot(sheet_row(5, company="A", position="P", status="Applied", type="Internship"),
                             sheet_row(6, company="B", position="P", status="Interview", type="Internship"),
                             sheet_row(7, company="C", position="P"))
        self.assertEqual(self.manager.get_application_summary(), {
            "total": 3, "by_status": {"Applied": 1, "Interview": 1, "Unspecified": 1},
            "by_type": {"Internship": 2, "Unspecified": 1},
        })

    def test_empty_summary(self):
        self.data = snapshot()
        self.assertEqual(self.manager.get_application_summary(), {"total": 0, "by_status": {}, "by_type": {}})

    def test_upcoming_dates_sorted_boundaries_closed_status_and_no_invented_time(self):
        self.data = snapshot(
            sheet_row(5, company="A", position="P", interview_date="2026-12-04", test_deadline="2026-12-05", follow_up_date="2026-12-03"),
            sheet_row(6, company="B", position="P", interview_date="2026-12-10", test_deadline="2026-12-11", follow_up_date="2026-12-02"),
            sheet_row(7, company="C", position="P", status="Rejected", interview_date="2026-12-04"),
        )
        deadlines = self.manager.get_upcoming_deadlines(now=datetime(2026, 12, 3, 12, tzinfo=JAKARTA))
        self.assertEqual([d["date"] for d in deadlines], ["2026-12-03", "2026-12-04", "2026-12-05", "2026-12-10"])
        self.assertEqual({d["kind"] for d in deadlines}, {"interview_date", "test_deadline", "follow_up_date"})
        self.assertTrue(all(d["datetime"] is None and d["precision"] == "date" for d in deadlines))

    def test_fractional_serial_retains_actual_time_and_filters_past_time(self):
        serial = (datetime(2026, 12, 3) - EPOCH).days
        self.data = snapshot(sheet_row(5, company="A", position="P", interview_date=serial + 0.5, test_deadline=serial + 0.25, follow_up_date=serial))
        # 04:00 UTC = 11:00 Jakarta: the 06:00 test is already past.
        events = self.manager.get_upcoming_deadlines(days=0, now=datetime(2026, 12, 3, 4, tzinfo=timezone.utc))
        self.assertEqual(len(events), 2)
        timed = next(d for d in events if d["precision"] == "datetime")
        self.assertEqual(timed["datetime"], "2026-12-03T12:00:00+07:00")

    def test_invalid_deadline_range_and_naive_now(self):
        for days in (-1, True, 1.5, 3651):
            self.error_code("validation_error", self.manager.get_upcoming_deadlines, days)
        self.error_code("validation_error", self.manager.get_upcoming_deadlines, now=datetime(2026, 12, 3))

    def test_explicit_datetime_format_preserves_midnight(self):
        serial = (datetime(2026, 12, 4) - EPOCH).days
        self.data = snapshot(sheet_row(5, company="A", position="P", interview_date=serial))
        cells_at(self.data, 5)[FIELDS.index("interview_date")]["effectiveFormat"] = {"numberFormat": {"type": "DATE_TIME"}}
        event = self.manager.get_upcoming_deadlines(now=datetime(2026, 12, 3, tzinfo=JAKARTA))[0]
        self.assertEqual(event["datetime"], "2026-12-04T00:00:00+07:00")
        self.assertEqual(event["precision"], "datetime")

    def test_invalid_existing_date_is_reported(self):
        cells_at(self.data, 5)[FIELDS.index("interview_date")]["effectiveValue"] = {"stringValue": "nonsense"}
        self.error_code("validation_error", self.manager.get_upcoming_deadlines)

    def test_api_errors_are_sanitized(self):
        errors = [HttpError(httplib2.Response({"status": "403"}), b'{"error":{"message":"PRIVATE_TOKEN"}}'),
                  RefreshError("PRIVATE_TOKEN"), OSError("PRIVATE_TOKEN")]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.service.spreadsheets().get().execute.side_effect = error
                with self.assertRaises(ManagerError) as caught:
                    self.manager.list_applications()
                self.assertEqual(caught.exception.code, "api_error")
                self.assertNotIn("PRIVATE_TOKEN", str(caught.exception))

    def test_write_error_does_not_retry_and_reports_uncertain_result(self):
        self.writer.spreadsheets().values().batchUpdate().execute.side_effect = OSError("PRIVATE_TOKEN")
        with self.assertRaises(ManagerError) as caught:
            self.manager.update_application("Contoh Grab", {"notes": "x"})
        self.assertIn("belum dipastikan", str(caught.exception))
        self.assertNotIn("PRIVATE_TOKEN", str(caught.exception))
        self.writer.spreadsheets().values().batchUpdate().execute.assert_called_once()


class ConfigurationAndCliTests(unittest.TestCase):
    def test_credentials_use_only_requested_sheets_scope(self):
        with patch("application_manager.Credentials.from_service_account_file") as credentials, patch("application_manager.build"):
            build_service("outside.json")
            self.assertEqual(credentials.call_args.kwargs["scopes"], [BASE_SCOPE + ".readonly"])
            build_service("outside.json", write=True)
            self.assertEqual(credentials.call_args.kwargs["scopes"], [BASE_SCOPE])

    def test_default_path_uses_localappdata_and_only_read_client_at_start(self):
        with patch("application_manager.load_dotenv"), patch.dict("os.environ", {
            "CAREERPILOT_SPREADSHEET_ID": "test", "LOCALAPPDATA": "C:/Example/Local",
        }, clear=True), patch("application_manager.build_service") as builder:
            manager = ApplicationManager.from_env()
            self.assertTrue(str(manager.credential_path).replace("\\", "/").endswith("hermes/profiles/careerpilot/credentials/google-service-account.json"))
            builder.assert_called_once_with(manager.credential_path)

    def test_explicit_spreadsheet_id_overrides_environment(self):
        with patch("application_manager.load_dotenv"), patch.dict("os.environ", {
            "CAREERPILOT_SPREADSHEET_ID": "from-env", "LOCALAPPDATA": "C:/Example/Local",
        }, clear=True), patch("application_manager.build_service"):
            self.assertEqual(ApplicationManager.from_env(spreadsheet_id=" verified ").spreadsheet_id, "verified")

    def test_configuration_errors_are_sanitized(self):
        with patch("application_manager.Credentials.from_service_account_file", side_effect=ValueError("PRIVATE_KEY")):
            with self.assertRaises(ManagerError) as caught:
                build_service("missing.json")
            self.assertNotIn("PRIVATE_KEY", str(caught.exception))

    def test_cli_errors_are_json(self):
        for args in (["unknown"], ["deadlines", "--days", "abc"], ["create"]):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(args), 2)
            self.assertEqual(json.loads(output.getvalue())["status"], "error")

    def test_cli_read_commands_dispatch_and_json(self):
        for args, method in [(["list"], "list_applications"), (["find", "--company", "Contoh Grab"], "find_application"),
                             (["summary"], "get_application_summary"), (["deadlines", "--days", "3"], "get_upcoming_deadlines")]:
            with self.subTest(args=args), patch("application_manager.ApplicationManager.from_env") as factory:
                getattr(factory.return_value, method).return_value = []
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(output.getvalue()), {"status": "ok", "data": []})
                getattr(factory.return_value, method).assert_called_once()

    def test_cli_update_distinguishes_selector_from_rename(self):
        with patch("application_manager.ApplicationManager.from_env") as factory:
            factory.return_value.update_application.return_value = {"status": "dry_run"}
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["update", "--company", "Contoh Grab", "--new-company", "Acme", "--notes", "", "--dry-run"]), 0)
            factory.return_value.update_application.assert_called_once_with("Contoh Grab", {"company": "Acme", "notes": ""}, None, dry_run=True)


if __name__ == "__main__":
    unittest.main()
