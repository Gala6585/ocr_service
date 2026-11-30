from time import monotonic
from flask import Blueprint, Response, abort, g, request
import pymupdf

from .common import DOWNLOAD_TTL, database, digest, job_dir, job_file, relative
from .export import build_archive
from .http import owned_job, revision_input

files = Blueprint("files", __name__)


@files.get("/api/jobs/<uuid:job_id>/pages/<int:number>/preview")
def preview(job_id, number):
    with database() as db:
        job = owned_job(db, job_id, ready=True, lock=True)
        if not 1 <= number <= job["page_count"]:
            abort(404, "Страница отсутствует")
        path = job["source_relative_path"]
        index = number - 1
        if job["protocol_start"] <= number <= job["protocol_end"]:
            path = db.execute(
                "SELECT relative_path FROM artifacts WHERE job_id=%s AND revision=%s AND kind='protocol'",
                (job_id, job["published_revision"]),
            ).fetchone()["relative_path"]
            index = number - job["protocol_start"]
        with pymupdf.open(job_file(job_id, path)) as pdf:
            page = pdf[index]
            scale = min(2, 1200 / max(page.rect.width, page.rect.height))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale))
            response = Response(pix.pil_tobytes(format="WEBP", quality=80), mimetype="image/webp")
    response.cache_control.no_store = True
    return response


@files.post("/api/jobs/<uuid:job_id>/downloads")
def download(job_id):
    with database() as db:
        job = owned_job(db, job_id, ready=True, lock=True)
        if request.is_json:
            revision_input(job)
        item = db.execute(
            "SELECT id,relative_path FROM artifacts WHERE job_id=%s AND revision=%s AND kind='zip'",
            (job_id, job["revision"]),
        ).fetchone()
        if not item:
            inputs = {
                row["kind"]: job_file(job_id, row["relative_path"])
                for row in db.execute(
                    "SELECT kind,relative_path FROM artifacts WHERE job_id=%s AND revision=%s",
                    (job_id, job["published_revision"]),
                )
            }
            cards = db.execute(
                """SELECT c.card_no,c.page_number,c.bbox,c.manual_row_no,p.dpi,
                                         m.output_file,m.fio,m.score,m.needs_review FROM cards c
                                  JOIN matches m USING(job_id,card_no) JOIN pages p USING(job_id,page_number)
                                  WHERE c.job_id=%s ORDER BY c.card_no""",
                (job_id,),
            ).fetchall()
            output = job_dir(job_id) / "revisions" / str(job["revision"]) / "output" / "export"
            archive = build_archive(
                job_file(job_id, job["source_relative_path"]),
                inputs["protocol"],
                inputs["report"],
                output,
                cards,
            )
            item = db.execute(
                """INSERT INTO artifacts(job_id,revision,kind,relative_path,media_type,sha256)
                                 VALUES (%s,%s,'zip',%s,'application/zip',%s) RETURNING id,relative_path""",
                (job_id, job["revision"], relative(archive), digest(archive)),
            ).fetchone()
        path = job_file(job_id, item["relative_path"])
        event = db.execute(
            """INSERT INTO download_events(job_id,user_id,artifact_id,download_lease_until)
                     VALUES (%s,%s,%s,now()+interval '5 minutes') RETURNING id""",
            (job_id, g.user["id"], item["id"]),
        ).fetchone()["id"]
        db.execute(
            "UPDATE jobs SET last_download_requested_at=now(),expires_at=now()+%s*interval '1 second' WHERE id=%s",
            (DOWNLOAD_TTL, job_id),
        )
        file = path.open("rb")

    def chunks():
        renewed = monotonic()
        while chunk := file.read(256 * 1024):
            if monotonic() - renewed >= 60:
                with database() as db:
                    db.execute(
                        "UPDATE download_events SET download_lease_until=now()+interval '5 minutes' WHERE id=%s",
                        (event,),
                    )
                renewed = monotonic()
            yield chunk

    response = Response(chunks(), mimetype="application/zip")
    response.content_length = path.stat().st_size
    response.headers["Content-Disposition"] = f'attachment; filename="result-{job_id}.zip"'
    response.cache_control.no_store = True

    @response.call_on_close
    def release():
        file.close()
        with database() as db:
            db.execute("UPDATE download_events SET download_lease_until=NULL WHERE id=%s", (event,))

    return response
