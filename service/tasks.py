"""Исполнение одной версии задания с публикацией файлов перед фиксацией в БД."""

from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
import fcntl
import json
import logging
import os
import shutil

import pymupdf
from psycopg.types.json import Jsonb

from .assignments import update_assignment
from .names import protocol_title
from . import core
from .common import FAILED_TTL, RESULT_TTL, database, digest, job_dir, job_file, relative
from .maintenance import LOCK_KEY


@lru_cache(maxsize=1)
def reader():
    import easyocr
    import torch

    torch.set_num_threads(max(1, int(os.getenv("OMP_NUM_THREADS", 2))))
    folder = Path(os.getenv("EASYOCR_MODULE_PATH", "/models"))
    folder.mkdir(parents=True, exist_ok=True)
    # Несколько воркеров могут одновременно впервые загрузить одни и те же веса.
    with (folder / "download.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return easyocr.Reader(
            ["ru"], gpu=False, model_storage_directory=str(folder / "model"), verbose=False
        )


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def first_pass(job, source, scratch, ocr, progress):
    result = core.run_pipeline(
        source,
        job["protocol_start"],
        job["protocol_end"],
        job["expiry_date"],
        job["qualification"],
        output_root=scratch,
        fio_column=job["fio_column"],
        reader=ocr,
        progress=progress,
        document_type=job["document_type"],
        export_cards=False,
    )
    run = Path(result["run_dir"])
    recognised = {r["Строка протокола"]: r for r in result["protocol_df"].to_dict("records")}
    rows = []
    for i, raw in enumerate(read_json(run / "protocol/ocr_rows.json")):
        entry = recognised.get(i, {})
        rows.append(
            (
                i,
                raw["page"],
                raw["kind"],
                Jsonb(raw),
                entry.get("ФИО"),
                raw["kind"] == "review" or entry.get("Проверить строку") == "Да",
            )
        )
    protocol = run / "protocol/protocol_pages.pdf"
    with pymupdf.open(protocol) as pdf:
        title = None
        for page in pdf:
            title = protocol_title(page.get_text(sort=True)[:1600])
            if not title:
                header = core.pdf_page_to_bgr(page, 150)
                title = protocol_title(
                    " ".join(ocr.readtext(header[: max(1, header.shape[0] // 2)], detail=0))
                )
            if title:
                break
    if not title:
        result["warnings"].append(
            "Не удалось определить номер и дату протокола. Файл сохранён как Протокол.pdf."
        )
    return run, result["cards"], rows, result["kernel_diagnostics"], result["warnings"], title or "Протокол"


def finish_pending_correction(db, job):
    # Задание могло попасть в очередь пересборки до обновления сервиса.
    with db.transaction():
        for edit in db.execute(
            """SELECT card_no,after_value FROM corrections
                                  WHERE job_id=%s AND revision>%s ORDER BY revision""",
            (job["id"], job["published_revision"]),
        ).fetchall():
            value = edit["after_value"]
            update_assignment(db, job, edit["card_no"], value["row_no"], value["fio"])
        db.execute(
            """UPDATE jobs SET status='COMPLETED',stage='Готово',progress=100,
                      completed_at=now(),expires_at=now()+%s*interval '1 second' WHERE id=%s""",
            (RESULT_TTL, job["id"]),
        )


def publish_files(job, source, run, cards, diagnostics, title):
    # Только владелец advisory lock пишет эту ревизию. При повторе после сбоя
    # её незавершённые файлы ещё не видны через API.
    dest = job_dir(job["id"]) / "revisions" / str(job["revision"])
    output = dest / "output"
    output.mkdir(parents=True, exist_ok=True)
    for number, card in enumerate(cards, 1):
        card["card_no"] = number
    kernels = {k["page"]: k for k in diagnostics}
    pages = []
    with pymupdf.open(source) as pdf, pymupdf.open(run / "protocol/protocol_pages.pdf") as subset:
        for number, page in enumerate(pdf, 1):
            dpi = 200 if job["protocol_start"] <= number <= job["protocol_end"] else 150
            if dpi == 200:
                page = subset[number - job["protocol_start"]]
            rect = (page.rect * pymupdf.Matrix(dpi / 72, dpi / 72)).irect
            width, height = rect.width, rect.height
            preview_path = None
            pages.append(
                (number, width, height, dpi, page.rotation, Jsonb(kernels.get(number)), preview_path)
            )
    protocol = output / (title + ".pdf")
    excel = output / "report.xlsx"
    shutil.copyfile(run / "protocol/protocol_pages.pdf", protocol)
    shutil.copyfile(run / "report.xlsx", excel)
    artifacts = [
        (kind, relative(path), mime, digest(path))
        for kind, path, mime in (
            ("protocol", protocol, "application/pdf"),
            ("report", excel, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        )
    ]
    return pages, artifacts


def save_result(db, job, cards, rows, pages, artifacts, matches, warnings):
    key, rev = job["id"], job["revision"]
    with db.transaction(), db.cursor() as cur:
        if not job["published_revision"]:
            cur.executemany(
                "INSERT INTO protocol_rows(job_id,row_no,page_number,kind,raw,fio,needs_review) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                [(key, *r) for r in rows],
            )
        cur.executemany(
            """INSERT INTO pages VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT(job_id,page_number) DO UPDATE SET preview_relative_path=excluded.preview_relative_path""",
            [(key, *p) for p in pages],
        )
        cur.executemany(
            """INSERT INTO cards(job_id,card_no,page_number,filename,bbox,detected_xywh,warnings,crop_relative_path)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(job_id,card_no)
                           DO UPDATE SET crop_relative_path=excluded.crop_relative_path""",
            [
                (
                    key,
                    c["card_no"],
                    c["page"],
                    c["filename"],
                    Jsonb(c["bbox_crop_xyxy"]),
                    Jsonb(c["bbox_detected_xywh"]),
                    Jsonb(c["warnings"]),
                    None,
                )
                for c in cards
            ],
        )
        cur.executemany(
            """INSERT INTO annotations(job_id,card_no,geometry,source,status,version)
                           VALUES (%s,%s,%s,'auto','draft',1) ON CONFLICT DO NOTHING""",
            [(key, c["card_no"], Jsonb(c["bbox_crop_xyxy"])) for c in cards],
        )
        cur.execute("DELETE FROM matches WHERE job_id=%s", (key,))
        cur.executemany(
            "INSERT INTO matches VALUES (%s,%s,%s,%s,%s,%s,%s)",
            [
                (
                    key,
                    i,
                    int(m["protocol_row_id"]) if m["protocol_row_id"] is not None else None,
                    m["fio"],
                    m["score"],
                    m["needs_review"],
                    m["output_file"],
                )
                for i, m in enumerate(matches, 1)
            ],
        )
        cur.executemany(
            "INSERT INTO artifacts(job_id,revision,kind,relative_path,media_type,sha256) VALUES (%s,%s,%s,%s,%s,%s)",
            [(key, rev, *a) for a in artifacts],
        )
        cur.execute(
            """UPDATE jobs SET status='COMPLETED',stage='Готово',progress=100,published_revision=%s,
                    warnings=%s,completed_at=now(),expires_at=now()+%s*interval '1 second' WHERE id=%s""",
            (rev, Jsonb(warnings), RESULT_TTL, key),
        )


def process_job(job_id, revision):
    with database(autocommit=True) as db:
        db.execute(f"SELECT pg_advisory_lock({LOCK_KEY})", (job_id,))
        job = db.execute(
            "SELECT j.*,d.source_relative_path FROM jobs j JOIN documents d ON j.id=d.job_id "
            "WHERE j.id=%s",
            (job_id,),
        ).fetchone()
        if not job or job["revision"] != revision or job["status"] not in ("QUEUED", "RUNNING"):
            return

        def progress(percent, stage):
            db.execute(
                "UPDATE jobs SET status='RUNNING',progress=%s,stage=%s WHERE id=%s",
                (percent, stage, job_id),
            )

        try:
            if job["published_revision"]:
                finish_pending_correction(db, job)
                return
            progress(5, "Подготовка модели EasyOCR")
            ocr = reader()
            source = job_file(job_id, job["source_relative_path"])
            with TemporaryDirectory(prefix=".work-", dir=job_dir(job_id)) as tmp:
                scratch = Path(tmp)
                result = first_pass(job, source, scratch, ocr, progress)
                run, cards, rows, diagnostics, warnings, title = result
                progress(88, "Подготовка данных для проверки")
                pages, artifacts = publish_files(job, source, run, cards, diagnostics, title)
                save_result(
                    db, job, cards, rows, pages, artifacts, read_json(run / "matches.json"), warnings
                )
        except Exception as exc:
            logging.exception("Ошибка при обработке задания %s", job_id)
            db.execute(
                """UPDATE jobs SET status='FAILED',stage='Ошибка обработки',error=%s,completed_at=now(),
                       expires_at=now()+%s*interval '1 second' WHERE id=%s""",
                (f"{type(exc).__name__}: {exc}"[:600], FAILED_TTL, job_id),
            )
            raise
