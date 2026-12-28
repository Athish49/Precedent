from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import func, select, text

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: str
    db: bool
    embedding_model: bool
    storage: bool
    # Project partitioning: the Postgres schema this project owns on the
    # shared database, and whether it exists there.
    db_schema: str
    db_schema_exists: bool
    # Own-org identity visibility (plan R4 fix item 5 / U8).
    own_org_configured: bool
    own_org_not_found_ingests: int


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    db_ok = False
    embedding_ok = False
    storage_ok = False
    db_schema = ""
    schema_ok = False
    own_org_configured = False
    own_org_not_found_ingests = 0

    try:
        from app.core.config import get_settings

        db_schema = get_settings().db_schema
    except Exception:
        pass

    try:
        from app.db.base import get_session_factory

        async with get_session_factory()() as session:
            await session.execute(text("SELECT 1"))
            db_ok = True

            # Own-org identity visibility (plan R4 fix item 5 / U8), on the
            # same session/round trip as the ping above. Runs before the
            # schema check below so that check stays the last `execute` of
            # this block (test_health.py asserts on its call_args).
            from app.core.config import get_settings as _get_settings
            from app.db.models.ingest_run import IngestRun
            from app.db.repositories import org_profile_repo

            own_org_configured = bool(
                await org_profile_repo.effective_own_names(session, _get_settings())
            )
            count_result = await session.execute(
                select(func.count())
                .select_from(IngestRun)
                .where(IngestRun.warnings.contains(["own_org_not_found"]))
            )
            own_org_not_found_ingests = count_result.scalar_one()

            if db_schema:
                from app.core.namespace import schema_exists

                schema_ok = await schema_exists(session, db_schema)
    except Exception:
        pass

    try:
        from app.core.embeddings import embed

        await embed(["health"])
        embedding_ok = True
    except Exception:
        pass

    try:
        from app.core.config import get_settings
        from app.core.storage import get_storage

        storage = get_storage(get_settings())
        storage.put("__health_check__", b"ok")
        storage.get("__health_check__")
        storage_ok = True
    except Exception:
        pass

    return HealthResponse(
        status="ok",
        db=db_ok,
        embedding_model=embedding_ok,
        storage=storage_ok,
        db_schema=db_schema,
        db_schema_exists=schema_ok,
        own_org_configured=own_org_configured,
        own_org_not_found_ingests=own_org_not_found_ingests,
    )
