"""CareerPilot Phase 2.3: values-only access to the existing Applications sheet."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re

from dotenv import load_dotenv
from google.auth.exceptions import GoogleAuthError
from google.oauth2.service_account import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
import httplib2


HEADERS = (
    "Company", "Position", "Type", "Location", "Work mode", "Priority", "Status",
    "Applied date", "Interview date", "Test start", "Test deadline", "Follow-up date",
    "Next action", "Next date (auto)", "Time alert (auto)", "Offer / salary",
    "Source / Apply URL", "Recruiter / contact", "Last update", "Notes", "Result date",
)
FIELDS = (
    "company", "position", "type", "location", "work_mode", "priority", "status",
    "applied_date", "interview_date", "test_start", "test_deadline", "follow_up_date",
    "next_action", "next_date", "time_alert", "offer_salary", "source_url",
    "recruiter_contact", "last_update", "notes", "result_date",
)
FORMULA_FIELDS = {"next_date", "time_alert"}
WRITABLE = tuple(f for f in FIELDS if f not in FORMULA_FIELDS)
DATE_FIELDS = {
    "applied_date", "interview_date", "test_start", "test_deadline", "follow_up_date",
    "next_date", "last_update", "result_date",
}
DROPDOWN_FIELDS = {"type", "work_mode", "priority", "status"}
CLOSED_STATUSES = {"accepted", "rejected", "withdrawn", "closed"}
# Modern Jakarta uses UTC+7 without DST; avoid a tzdata dependency on Windows.
JAKARTA = timezone(timedelta(hours=7), "Asia/Jakarta")
EPOCH = datetime(1899, 12, 30)
BASE_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
GRID_FIELDS = (
    "properties(locale,timeZone),sheets(properties(title,gridProperties),"
    "data(startRow,rowData(values(userEnteredValue,effectiveValue,dataValidation,"
    "effectiveFormat(numberFormat)))))"
)


class ManagerError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def normalize(value):
    return " ".join(str(value or "").split()).casefold()


def parse_date(value, field):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ManagerError("validation_error", f"{field}: gunakan tanggal YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ManagerError("validation_error", f"{field}: tanggal tidak valid.") from None


def cell_value(cell):
    value = cell.get("effectiveValue", {})
    if "errorValue" in value:
        raise ManagerError("sheet_error", "Sel Google Sheets berisi error: " + value["errorValue"].get("type", "CELL_ERROR"))
    return next(iter(value.values()), None)


def date_value(value, field, number_format=None):
    """Decode native Sheets serials; preserve date-only precision in JSON."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise ManagerError("invalid_sheet_date", f"{field}: serial tanggal tidak valid.")
        try:
            decoded = EPOCH + timedelta(days=value)
        except (OverflowError, ValueError):
            raise ManagerError("invalid_sheet_date", f"{field}: serial tanggal di luar rentang.") from None
        if float(value).is_integer() and number_format != "DATE_TIME":
            return decoded.date().isoformat()
        return decoded.replace(tzinfo=JAKARTA).isoformat(timespec="seconds")
    if value is None or value == "":
        return None
    # Text dates are accepted only in unambiguous ISO form.
    return parse_date(value, field).isoformat()


def build_service(credential_path, write=False):
    try:
        credentials = Credentials.from_service_account_file(
            str(credential_path), scopes=[BASE_SCOPE if write else BASE_SCOPE + ".readonly"]
        )
        return build(
            "sheets", "v4", http=AuthorizedHttp(credentials, http=httplib2.Http(timeout=20)),
            cache_discovery=False,
        )
    except (OSError, ValueError, GoogleAuthError):
        raise ManagerError("configuration_error", "Credential service account tidak dapat dimuat.") from None


class ApplicationManager:
    def __init__(self, service, spreadsheet_id, *, write_service=None, credential_path=None):
        self.service = service
        self.spreadsheet_id = spreadsheet_id
        self.write_service = write_service
        self.credential_path = credential_path

    @classmethod
    def from_env(cls, spreadsheet_id=None):
        # spreadsheet_id is passed by the Hermes worker after it verified the target hash.
        load_dotenv(Path(__file__).with_name(".env"))
        spreadsheet_id = (spreadsheet_id or os.getenv("CAREERPILOT_SPREADSHEET_ID", "")).strip()
        if not spreadsheet_id:
            raise ManagerError("configuration_error", "CAREERPILOT_SPREADSHEET_ID belum dikonfigurasi.")
        configured = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        if configured:
            path = Path(os.path.expandvars(configured)).expanduser()
            if not path.is_absolute():
                path = Path(__file__).parent / path
        elif os.getenv("LOCALAPPDATA"):
            path = Path(os.environ["LOCALAPPDATA"]) / "hermes/profiles/careerpilot/credentials/google-service-account.json"
        else:
            raise ManagerError("configuration_error", "Konfigurasikan GOOGLE_APPLICATION_CREDENTIALS.")
        return cls(build_service(path), spreadsheet_id, credential_path=path)

    @staticmethod
    def _execute(request, *, writing=False):
        try:
            return request.execute()
        except HttpError as exc:
            status = exc.resp.status
            message = f"Google Sheets API HTTP {status}."
            if writing:
                message += " Baca ulang data sebelum mencoba lagi; hasil write belum dipastikan."
            raise ManagerError("api_error", message) from None
        except (GoogleAuthError, OSError, httplib2.HttpLib2Error):
            message = "Koneksi atau autentikasi Google Sheets gagal."
            if writing:
                message += " Baca ulang data sebelum mencoba lagi; hasil write belum dipastikan."
            raise ManagerError("api_error", message) from None

    def _snapshot(self):
        result = self._execute(self.service.spreadsheets().get(
            spreadsheetId=self.spreadsheet_id, ranges=["Applications!A4:U"], fields=GRID_FIELDS,
        ))
        if result.get("properties", {}).get("timeZone") != "Asia/Jakarta":
            raise ManagerError("schema_error", "Timezone spreadsheet harus Asia/Jakarta.")
        sheets = result.get("sheets", [])
        if len(sheets) != 1 or sheets[0]["properties"]["title"] != "Applications":
            raise ManagerError("schema_error", "Sheet Applications tidak ditemukan.")
        cells = {}
        for grid in sheets[0].get("data", []):
            for row, data in enumerate(grid.get("rowData", []), grid.get("startRow", 0) + 1):
                values = data.get("values", [])
                cells[row] = (values + [{}] * len(FIELDS))[:len(FIELDS)]
        if tuple(cell_value(c) for c in cells.get(4, [])) != HEADERS:
            raise ManagerError("schema_error", "Header A4:U4 berubah; periksa mapping sebelum melanjutkan.")
        return {r: values for r, values in cells.items() if r >= 5}

    @staticmethod
    def _occupied(cells):
        # Even a partially filled row or a formula outside N/O must never be reused.
        return any(
            "formulaValue" in cell.get("userEnteredValue", {}) or cell_value(cell) not in (None, "")
            or next(iter(cell.get("userEnteredValue", {}).values()), None) not in (None, "")
            for field, cell in zip(FIELDS, cells) if field in WRITABLE
        )

    @staticmethod
    def _record(row, cells):
        record = {"row": row}
        for field, cell in zip(FIELDS, cells):
            value = cell_value(cell)
            number_format = cell.get("effectiveFormat", {}).get("numberFormat", {}).get("type")
            record[field] = date_value(value, field, number_format) if field in DATE_FIELDS else value
        return record

    def _records(self, snapshot):
        return [self._record(row, cells) for row, cells in sorted(snapshot.items()) if self._occupied(cells)]

    @staticmethod
    def _matches(records, **filters):
        return [record for record in records if all(
            normalize(record[field]) == normalize(value)
            for field, value in filters.items() if value is not None
        )]

    def list_applications(self, company=None, status=None, type=None):
        return self._matches(self._records(self._snapshot()), company=company, status=status, type=type)

    def find_application(self, company, position=None):
        if not isinstance(company, str) or not normalize(company):
            raise ManagerError("validation_error", "company wajib diisi.")
        if position is not None and (not isinstance(position, str) or not normalize(position)):
            raise ManagerError("validation_error", "position tidak boleh kosong.")
        return self._matches(self.list_applications(), company=company, position=position)

    @staticmethod
    def _validate(data, cells, *, creating=False):
        if not isinstance(data, dict) or not data:
            raise ManagerError("validation_error", "Berikan field yang akan ditulis.")
        unknown = set(data) - set(WRITABLE)
        if unknown:
            raise ManagerError("validation_error", "Field tidak writable: " + ", ".join(sorted(unknown)))
        if creating and any(not data.get(f) for f in ("company", "position")):
            raise ManagerError("validation_error", "company dan position wajib diisi.")
        cleaned = {}
        for field, value in data.items():
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise ManagerError("validation_error", f"{field}: nilai harus berupa teks atau null.")
            if field in {"company", "position"}:
                value = " ".join(value.split())
                if not value:
                    raise ManagerError("validation_error", f"{field} wajib diisi.")
            elif field in DATE_FIELDS or field in DROPDOWN_FIELDS:
                value = value.strip()
            if len(value) > 50000 or "\x00" in value:
                raise ManagerError("validation_error", f"{field}: teks tidak valid atau terlalu panjang.")
            if field in DATE_FIELDS and value:
                parse_date(value, field)
            cell = cells[FIELDS.index(field)]
            if "formulaValue" in cell.get("userEnteredValue", {}):
                raise ManagerError("conflict", f"{field} pada target berisi formula; write dibatalkan.")
            rule = cell.get("dataValidation", {}).get("condition")
            if field in DROPDOWN_FIELDS and not rule:
                raise ManagerError("schema_error", f"Dropdown {field} tidak tersedia pada target.")
            if rule:
                if rule.get("type") != "ONE_OF_LIST":
                    raise ManagerError("schema_error", f"Aturan validasi {field} belum didukung.")
                options = [v["userEnteredValue"] for v in rule.get("values", [])]
                if value:
                    matches = [v for v in options if normalize(v) == normalize(value)]
                    if len(matches) != 1:
                        raise ManagerError("validation_error", f"{field}: pilih salah satu dari {options}.")
                    value = matches[0]
            cleaned[field] = value
        return cleaned

    @staticmethod
    def _prepared(cells):
        return all("formulaValue" in cells[FIELDS.index(f)].get("userEnteredValue", {}) for f in FORMULA_FIELDS) and all(
            cells[FIELDS.index(f)].get("dataValidation", {}).get("condition", {}).get("type") == "ONE_OF_LIST"
            for f in DROPDOWN_FIELDS
        )

    @staticmethod
    def _fingerprint(cells):
        # Compare inputs, formulas, and validation; volatile formula results may change safely.
        return [
            {k: cell[k] for k in ("userEnteredValue", "dataValidation", "effectiveFormat") if k in cell}
            for cell in cells
        ]

    def _write(self, row, data):
        if self.write_service is None:
            if self.credential_path is None:
                raise ManagerError("configuration_error", "Write client belum dikonfigurasi.")
            self.write_service = build_service(self.credential_path, write=True)
        ranges = []
        for field, value in data.items():
            if field in DATE_FIELDS and value:
                value = (parse_date(value, field) - EPOCH.date()).days
            column = chr(ord("A") + FIELDS.index(field))
            ranges.append({"range": f"Applications!{column}{row}", "values": [[value]]})
        # RAW keeps untrusted text literal, including strings beginning with '='.
        self._execute(self.write_service.spreadsheets().values().batchUpdate(
            spreadsheetId=self.spreadsheet_id, body={"valueInputOption": "RAW", "data": ranges},
        ), writing=True)

    def create_application(self, data, *, dry_run=False):
        snapshot = self._snapshot()
        # Validate primary keys even when no prepared row remains.
        if not isinstance(data, dict) or any(
            not isinstance(data.get(f), str) or not normalize(data[f]) for f in ("company", "position")
        ):
            raise ManagerError("validation_error", "company dan position wajib diisi.")
        matches = self._matches(self._records(snapshot), company=data["company"], position=data["position"])
        if matches:
            return {"status": "duplicate", "candidates": matches}
        target = next((r for r, c in sorted(snapshot.items()) if not self._occupied(c) and self._prepared(c)), None)
        if target is None:
            raise ManagerError("capacity_error", "Tidak ada baris kosong dengan formula dan dropdown yang siap pakai.")
        cleaned = self._validate(data, snapshot[target], creating=True)
        fresh = self._snapshot()
        matches = self._matches(self._records(fresh), company=cleaned["company"], position=cleaned["position"])
        if matches:
            return {"status": "duplicate", "candidates": matches}
        if target not in fresh or self._fingerprint(fresh[target]) != self._fingerprint(snapshot[target]):
            return {"status": "conflict", "message": "Baris target berubah; baca ulang dan coba lagi."}
        if not dry_run:
            self._write(target, cleaned)
        return {"status": "dry_run" if dry_run else "created", "row": target, "changes": cleaned}

    def update_application(self, company, changes, position=None, *, dry_run=False):
        if not isinstance(company, str) or not normalize(company) or (
            position is not None and (not isinstance(position, str) or not normalize(position))
        ):
            raise ManagerError("validation_error", "Target company/position tidak boleh kosong.")
        snapshot = self._snapshot()
        matches = self._matches(self._records(snapshot), company=company, position=position)
        if len(matches) != 1:
            return {"status": "ambiguous" if matches else "not_found", "candidates": matches}
        record = matches[0]
        target = record["row"]
        cleaned = self._validate(changes, snapshot[target])
        identity = {f: cleaned.get(f, record[f]) for f in ("company", "position")}
        fresh = self._snapshot()
        current = self._matches(self._records(fresh), company=company, position=position)
        if len(current) != 1 or current[0]["row"] != target or self._fingerprint(fresh[target]) != self._fingerprint(snapshot[target]):
            return {"status": "conflict", "message": "Target berubah atau berpindah; baca ulang dan coba lagi."}
        duplicates = [r for r in self._matches(self._records(fresh), **identity) if r["row"] != target]
        if duplicates:
            return {"status": "duplicate", "candidates": duplicates}
        if not dry_run:
            self._write(target, cleaned)
        return {"status": "dry_run" if dry_run else "updated", "row": target, "changes": cleaned}

    def get_application_summary(self):
        records = self.list_applications()
        return {
            "total": len(records),
            "by_status": dict(Counter(r["status"] or "Unspecified" for r in records)),
            "by_type": dict(Counter(r["type"] or "Unspecified" for r in records)),
        }

    def get_upcoming_deadlines(self, days=7, *, now=None):
        if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 3650:
            raise ManagerError("validation_error", "days harus bilangan bulat antara 0 dan 3650.")
        now = now or datetime.now(JAKARTA)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ManagerError("validation_error", "now harus menyertakan timezone.")
        now = now.astimezone(JAKARTA)
        end = now.date() + timedelta(days=days)
        deadlines = []
        for record in self.list_applications():
            if normalize(record["status"]) in CLOSED_STATUSES:
                continue
            for field in ("interview_date", "test_deadline", "follow_up_date"):
                value = record[field]
                if not value:
                    continue
                if not isinstance(value, str):
                    raise ManagerError("invalid_sheet_date", f"{field} baris {record['row']}: tanggal tidak valid.")
                timed = "T" in value
                dt = datetime.fromisoformat(value) if timed else None
                day = dt.date() if timed else date.fromisoformat(value)
                if not now.date() <= day <= end or (timed and dt < now):
                    continue
                deadlines.append({
                    "row": record["row"], "company": record["company"], "position": record["position"],
                    "kind": field, "date": day.isoformat(), "datetime": value if timed else None,
                    "precision": "datetime" if timed else "date", "timezone": "Asia/Jakarta",
                })
        return sorted(deadlines, key=lambda d: (d["date"], d["datetime"] or "", d["row"], d["kind"]))


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ManagerError("argument_error", message)


def main(argv=None):
    try:
        parser = JsonArgumentParser(description=__doc__)
        commands = parser.add_subparsers(dest="command", required=True, parser_class=JsonArgumentParser)
        listing = commands.add_parser("list")
        for field in ("company", "status", "type"):
            listing.add_argument("--" + field)
        finding = commands.add_parser("find")
        finding.add_argument("--company", required=True)
        finding.add_argument("--position")
        commands.add_parser("summary")
        deadlines = commands.add_parser("deadlines")
        deadlines.add_argument("--days", type=int, default=7)
        create = commands.add_parser("create")
        update = commands.add_parser("update")
        update.add_argument("--company", required=True, help="Company target (exact, case-insensitive)")
        update.add_argument("--position", help="Position target; wajib jika company ambigu")
        for command in (create, update):
            command.add_argument("--dry-run", action="store_true", help="Preview dengan scope read-only")
            for field in WRITABLE:
                flag = ("--new-" if command is update and field in {"company", "position"} else "--")
                flag += field.replace("_", "-")
                command.add_argument(flag, dest="value_" + field, default=argparse.SUPPRESS,
                                     required=command is create and field in {"company", "position"})
        args = vars(parser.parse_args(argv))
        command = args.pop("command")
        manager = ApplicationManager.from_env()
        if command in {"create", "update"}:
            data = {k.removeprefix("value_"): v for k, v in args.items() if k.startswith("value_")}
            if command == "create":
                result = manager.create_application(data, dry_run=args["dry_run"])
            else:
                result = manager.update_application(args["company"], data, args["position"], dry_run=args["dry_run"])
        else:
            operation = {"list": manager.list_applications, "find": manager.find_application,
                         "summary": manager.get_application_summary, "deadlines": manager.get_upcoming_deadlines}[command]
            result = {"status": "ok", "data": operation(**args)}
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0 if result["status"] in {"ok", "created", "updated", "dry_run"} else 1
    except ManagerError as exc:
        print(json.dumps({"status": "error", "error": {"code": exc.code, "message": str(exc)}}, ensure_ascii=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
