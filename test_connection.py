
"""Manual read-only connection check; safe to import during unittest discovery."""

import os
from pathlib import Path

from dotenv import load_dotenv

from application_manager import ApplicationManager, ManagerError


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    if not os.getenv("CAREERPILOT_SPREADSHEET_ID"):
        os.environ["CAREERPILOT_SPREADSHEET_ID"] = input("Masukkan Spreadsheet ID: ").strip()
    try:
        manager = ApplicationManager.from_env()
        spreadsheet = manager._execute(manager.service.spreadsheets().get(
            spreadsheetId=manager.spreadsheet_id,
            fields="properties(title),sheets(properties(title))",
        ))
        print("\n[SUCCESS] Google Sheets API connected")
        print("Spreadsheet:", spreadsheet["properties"]["title"])
        print("\nAvailable sheets:")
        for sheet in spreadsheet["sheets"]:
            print("-", sheet["properties"]["title"])
        print("\nApplication data (up to 6 records):")
        for record in manager.list_applications()[:6]:
            print(record)
        return 0
    except ManagerError as exc:
        print(f"[ERROR] {exc.code}: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
