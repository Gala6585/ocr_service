from zipfile import ZIP_DEFLATED, ZipFile

import pymupdf
from openpyxl import load_workbook


def build_archive(source, protocol, template, output, cards):
    """Build a reviewed revision from saved assignments and original page pixels."""
    card_dir = output / "cards"
    card_dir.mkdir(parents=True, exist_ok=True)
    workbook = load_workbook(template)
    sheet = workbook.active
    headers = {cell.value: cell.column for cell in sheet[1]}
    archive = output / "result.zip"
    pending = archive.with_suffix(".part")
    with pymupdf.open(source) as pdf, ZipFile(pending, "w", ZIP_DEFLATED) as zipped:
        last_page = None
        for row, card in enumerate(cards, 2):
            if card["page_number"] != last_page:
                last_page = card["page_number"]
                pixels = pdf[last_page - 1].get_pixmap(dpi=card["dpi"], alpha=False)
            rect = pymupdf.IRect(card["bbox"])
            crop = pymupdf.Pixmap(pixels.colorspace, rect, False)
            crop.copy(pixels, rect)
            path = card_dir / card["output_file"]
            scale = 72 / card["dpi"]
            with pymupdf.open() as document:
                page = document.new_page(width=crop.width * scale, height=crop.height * scale)
                page.insert_image(page.rect, pixmap=crop)
                document.save(path, deflate=True)
            zipped.write(path, "cards/" + path.name)
            fields = {
                "Стало": path.name,
                "ФИО из протокола": card["fio"],
                "Оценка ФИО": card["score"],
                "Проверить ФИО/нарезку": "Да" if card["needs_review"] else "Нет",
                "Статус": "Сопоставлен" if card["fio"] else "ФИО не найдено",
            }
            if card["manual_row_no"] is not None:
                fields["Оценка альтернативы"] = None
            for label, value in fields.items():
                cell = sheet.cell(row, headers[label])
                cell.value = value
                if isinstance(value, str):
                    cell.data_type = "s"
        report = output / "report.xlsx"
        workbook.save(report)
        zipped.write(report, report.name)
        zipped.write(protocol, protocol.name)
    pending.replace(archive)
    return archive
