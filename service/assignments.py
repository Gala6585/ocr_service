from .names import card_name


def update_assignment(db, job, number, new_row, fio):
    job_id = job["id"]
    if fio is not None:
        # Ручное назначение освобождает прежнюю автоматическую пару.
        db.execute(
            """UPDATE matches SET row_no=NULL,fio=NULL,score=0,needs_review=true
                      WHERE job_id=%s AND row_no=%s AND card_no<>%s""",
            (job_id, new_row, number),
        )
        db.execute(
            """UPDATE matches SET row_no=%s,fio=%s,score=1,needs_review=false
                      WHERE job_id=%s AND card_no=%s""",
            (new_row, fio.strip(), job_id, number),
        )
    used = set()
    for item in db.execute(
        """SELECT card_no,filename,fio,output_file FROM cards
                              JOIN matches USING(job_id,card_no)
                              WHERE job_id=%s ORDER BY card_no""",
        (job_id,),
    ).fetchall():
        name = card_name(
            item["filename"],
            item["fio"],
            job["qualification"],
            job["expiry_date"],
            job["document_type"],
            used,
        )
        if name != item["output_file"]:
            db.execute(
                "UPDATE matches SET output_file=%s WHERE job_id=%s AND card_no=%s",
                (name, job_id, item["card_no"]),
            )
