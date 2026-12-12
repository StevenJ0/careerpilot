"""TEST-ONLY in-memory stand-in for the Google Sheets API. Production code never imports this.

It implements just what ApplicationManager calls, so the real manager logic (dropdown
validation, duplicate/ambiguity detection, prepared-row reuse, write and readback) runs
unchanged on top of it:
  spreadsheets().get(spreadsheetId, ranges, fields).execute()
  spreadsheets().values().batchUpdate(spreadsheetId, body).execute()

Layout and dropdowns mirror the owner's sheet export (header on row 4, data from row 5).
`install_in_worker_process` is used only by the integration test's temporary sitecustomize.
"""
import copy
import json
import os
from pathlib import Path

from application_manager import FIELDS, HEADERS

OPTIONS = {
    "type": ["Internship", "Full-time", "Contract", "Part-time", "Graduate Program", "Bootcamp", "Freelance"],
    "work_mode": ["WFO", "Hybrid", "Remote", "Unknown"],
    "priority": ["High", "Medium", "Low"],
    "status": ["Draft", "Applied", "Screening", "Technical Test", "Assessment", "Interview",
               "Final Interview", "Offer", "Accepted", "Rejected", "Withdrawn", "Closed", "On Hold"],
}


def sheet_row(row, **values):
    """A prepared row (dropdowns + formula columns) with optional text values."""
    cells = [{} for _ in FIELDS]
    for field, options in OPTIONS.items():
        cells[FIELDS.index(field)]["dataValidation"] = {
            "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in options]},
        }
    for field in ("next_date", "time_alert"):
        cells[FIELDS.index(field)]["userEnteredValue"] = {"formulaValue": f'=IF(A{row}="";"";L{row})'}
    for field, value in values.items():
        cell = {"stringValue": value}
        cells[FIELDS.index(field)].update(userEnteredValue=cell, effectiveValue=dict(cell))
    return {"values": cells}


def grid(records, empty_rows=4):
    """Spreadsheet resource: `records` are dicts of field -> text, followed by prepared empty rows."""
    rows = [{"values": [{"effectiveValue": {"stringValue": h}} for h in HEADERS]}]
    rows += [sheet_row(5 + i, **r) for i, r in enumerate(records)]
    rows += [sheet_row(5 + len(records) + i) for i in range(empty_rows)]
    return {"properties": {"timeZone": "Asia/Jakarta", "locale": "in_ID"}, "sheets": [{
        "properties": {"title": "Applications", "gridProperties": {"rowCount": 1000, "columnCount": 26}},
        "data": [{"startRow": 3, "rowData": rows}],
    }]}


class _Request:
    def __init__(self, run):
        self.execute = run


class FakeSheets:
    """Stateful fake: writes change the grid, so the worker's readback sees them."""

    def __init__(self, resource):
        self.resource = resource
        self.writes = []            # every batchUpdate body, in order
        self.spreadsheet_ids = []   # every spreadsheetId the manager addressed

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, ranges, fields):
        self.spreadsheet_ids.append(spreadsheetId)
        return _Request(lambda: copy.deepcopy(self.resource))

    def batchUpdate(self, spreadsheetId, body):
        self.spreadsheet_ids.append(spreadsheetId)
        return _Request(lambda: self._apply(body))

    def _apply(self, body):
        self.writes.append(copy.deepcopy(body))
        rows = self.resource["sheets"][0]["data"][0]["rowData"]
        for item in body["data"]:
            ref = item["range"].split("!", 1)[1]           # e.g. "G6"
            column, row = ord(ref[0]) - ord("A"), int(ref[1:])
            value = item["values"][0][0]
            cell = rows[row - 4]["values"][column]
            if value == "":
                cell.pop("userEnteredValue", None); cell.pop("effectiveValue", None)
            else:
                kind = "numberValue" if isinstance(value, (int, float)) else "stringValue"
                cell["userEnteredValue"] = {kind: value}; cell["effectiveValue"] = {kind: value}
        return {}


def install_in_worker_process(state_path):
    """Called from a temporary sitecustomize in the integration test's worker subprocess.

    Pins the test's fake target fingerprints, hides the real .env, forbids real Sheets clients,
    and serves the manager from a FakeSheets whose state is saved back to `state_path` on exit.
    """
    import atexit
    import application_manager
    import careerpilot_tool_worker as worker

    state_file = Path(state_path)
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["installed"] += 1
    worker.TEST_ID_SHA256 = state["pins"]["TEST"]
    worker.PRODUCTION_ID_SHA256 = state["pins"]["PRODUCTION"]
    worker.ENV_FILE = Path(state["env_file"])
    sheets = FakeSheets(state["resource"])

    def no_real_client(*args, **kwargs):
        raise AssertionError("A real Google Sheets client was requested in an offline test.")

    def from_env(cls, spreadsheet_id=None):
        state["from_env"].append({"spreadsheet_id": spreadsheet_id,
                                  "variables": sorted(k for k in os.environ if k.startswith("CAREERPILOT_"))})
        return cls(sheets, spreadsheet_id, write_service=sheets)

    application_manager.build_service = no_real_client
    application_manager.ApplicationManager.from_env = classmethod(from_env)

    def save():
        state["resource"] = sheets.resource
        state["writes"] += sheets.writes
        state["spreadsheet_ids"] += sheets.spreadsheet_ids
        state_file.write_text(json.dumps(state), encoding="utf-8")

    atexit.register(save)
