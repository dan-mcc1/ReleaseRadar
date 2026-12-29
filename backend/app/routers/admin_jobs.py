"""Running and watching background jobs from the admin Jobs page."""
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.subscription import require_admin
from app.services import admin_jobs_service

logger = logging.getLogger(__name__)

router = APIRouter()


class RunJob(BaseModel):
    task: str
    show_id: int | None = None


@router.get("/jobs")
def get_jobs(user_id: str = Depends(require_admin), db: Session = Depends(get_db)):
    return admin_jobs_service.overview(db)


@router.get("/jobs/shows")
def find_shows(
    search: str = Query(min_length=1, max_length=100),
    user_id: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return admin_jobs_service.search_shows(db, search)


@router.post("/jobs/run")
def run_job(body: RunJob, user_id: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Queue a job. queued is false when it was already waiting or running."""
    try:
        queued = admin_jobs_service.run(db, body.task, body.show_id)
    except admin_jobs_service.JobRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    logger.info("admin %s ran %s show=%s queued=%s", user_id, body.task, body.show_id, queued)
    return {"queued": queued}


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: int, user_id: str = Depends(require_admin), db: Session = Depends(get_db)):
    try:
        queued = admin_jobs_service.retry(db, job_id)
    except admin_jobs_service.JobRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    logger.info("admin %s retried job %s queued=%s", user_id, job_id, queued)
    return {"queued": queued}
