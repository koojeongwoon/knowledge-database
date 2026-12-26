from fastapi import Depends, File, Form, Query, UploadFile
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from src.library import backup, maintenance


def add_maintenance_routes(router, session):
    @router.get("/status")
    def status(ws=Depends(session)):
        return maintenance.queue_status(ws)

    @router.get("/inspect")
    def inspect(
        after: str = Query("", max_length=512), limit: int = Query(30, ge=1, le=100), ws=Depends(session)
    ):
        return maintenance.inspect(ws, after, limit)

    @router.get("/inspect/releases")
    def inspect_releases(ws=Depends(session)):
        return maintenance.verify_releases(ws)

    @router.get("/backup")
    def export(ws=Depends(session)):
        data = backup.create(ws)

        def chunks():
            try:
                while block := data.read(256 * 1024):
                    yield block
            finally:
                data.close()

        return StreamingResponse(
            chunks(),
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="knowledge-personal.zip"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
            background=BackgroundTask(data.close),
        )

    @router.post("/backup/check")
    def check(file: UploadFile = File(...), ws=Depends(session)):
        return backup.uploaded(ws, file)

    @router.post("/backup/restore")
    def restore(
        file: UploadFile = File(...),
        proof: str = Form(..., pattern="^[a-f0-9]{64}$"),
        paths: list[str] = Form(..., min_length=1, max_length=100),
        allow_public: bool = Form(False),
        ws=Depends(session),
    ):
        return backup.uploaded(ws, file, proof=proof, paths=paths, allow_public=allow_public)
