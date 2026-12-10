from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.title_doc_service import get_doc
from app.services.tmdb_people import get_person, search_person
from app.core.http_cache import DETAIL_CACHE, LIST_CACHE

router = APIRouter()


@router.get("/search", dependencies=[LIST_CACHE])
async def search(query: str):
    return await run_in_threadpool(search_person, query)


@router.get("/{id}", dependencies=[DETAIL_CACHE])
async def person(id: int):
    return await run_in_threadpool(get_person, id, "")


@router.get("/{id}/info", dependencies=[DETAIL_CACHE])
async def full_actor_info(id: int, db: Session = Depends(get_db)):
    # The stored page (title_doc), credits already sorted by popularity.
    return await run_in_threadpool(get_doc, db, "person", id)
