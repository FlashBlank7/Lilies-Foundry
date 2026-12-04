"""Build a three-sheet upload using the original cached formula results."""
import argparse
from pathlib import Path

from openpyxl import Workbook, load_workbook


def prepare_upload(source, destination):
    workbook = load_workbook(source, read_only=True, data_only=True)
    selected = Workbook(write_only=True)
    try:
        for name in ("结款对账单", "订单核算明细", "线上售后"):
            sheet = selected.create_sheet(name)
            for row in workbook[name].values:
                sheet.append(row)
        with Path(destination).open("xb") as stream:
            selected.save(stream)
    finally:
        workbook.close()
        selected.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare_upload(args.source, args.destination)
