from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.movie import Movie
from app.services.media_serializers import _movie_query_options, serialize_movie
from app.services.title_doc_service import get_doc
from app.services.tmdb_client import normalize_append
from app.services.tmdb_movies import fetch_movie_from_tmdb_cached
from app.core.http_cache import DETAIL_CACHE

router = APIRouter()


@router.get("/{id}", dependencies=[DETAIL_CACHE])
async def get_movie_info(
    id: int,
    append: str | None = Query(None, description="Comma-separated TMDB append fields"),
    db: Session = Depends(get_db),
):
    movie = await run_in_threadpool(
        lambda: db.query(Movie).options(*_movie_query_options()).filter(Movie.id == id).first()
    )
    if movie:
        return serialize_movie(movie)
    payload = await run_in_threadpool(
        fetch_movie_from_tmdb_cached, id, normalize_append(append)
    )
    if not payload:
        raise HTTPException(status_code=404, detail="Show not found")
    return payload


@router.get("/{id}/info", dependencies=[DETAIL_CACHE])
async def full_movie_info(
    id: int,
    db: Session = Depends(get_db),
):
    return await run_in_threadpool(_full_movie_info, db, id)


def _full_movie_info(db: Session, id: int) -> dict:
    # The stored page (title_doc): no TMDb call unless it's never been fetched.
    movie_data = get_doc(db, "movie", id)
    if not movie_data:
        raise HTTPException(status_code=404, detail="Show not found")

    db_movie = (
        db.query(Movie.backdrop_path, Movie.poster_path, Movie.logo_path)
        .filter(Movie.id == id)
        .first()
    )
    if db_movie:
        if db_movie.backdrop_path:
            movie_data["backdrop_path"] = db_movie.backdrop_path
        if db_movie.poster_path:
            movie_data["poster_path"] = db_movie.poster_path
        if db_movie.logo_path:
            movie_data["logo_path"] = db_movie.logo_path

    return movie_data
