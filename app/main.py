from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.database import engine, run_migrations
from app.models import Base
from app.routers import tasks, workouts, admin, presets, undo
from app.routers import push as push_router
from app.services import scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title="Life Organiser", lifespan=lifespan)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Refuse a change (POST, PUT, DELETE and so on) that another site's page started.

    The app has no login, so without this any web page open in Ross's browser
    on the tailnet could submit the admin forms and change or delete tasks
    (VulnLLM flags, 2026-12-12). Browsers send Sec-Fetch-Site and Origin;
    scripts, Hermes and the Go client send neither, so they are not affected.
    """
    if request.method not in SAFE_METHODS:
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return JSONResponse({"detail": "this request came from another site"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
            return JSONResponse({"detail": "this request came from another site"}, status_code=403)
    return await call_next(request)


# Create database tables
Base.metadata.create_all(bind=engine)
run_migrations(engine)

# Static files and templates
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")


@app.get("/sw.js")
async def service_worker():
    return FileResponse("app/static/sw.js", media_type="application/javascript")


@app.get("/")
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


# Include routers
app.include_router(tasks.router, prefix="/tasks", tags=["tasks"])
app.include_router(workouts.router, prefix="/workouts", tags=["workouts"])
app.include_router(admin.router, prefix="/admin", tags=["admin"])
app.include_router(presets.router, prefix="/presets", tags=["presets"])
app.include_router(undo.router, prefix="/undo", tags=["undo"])
app.include_router(push_router.router, prefix="/push", tags=["push"])


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8888, reload=True)
