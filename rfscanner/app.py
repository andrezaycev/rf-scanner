import asyncio
import math
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

import plotly
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .scanner import ACTIVE, Overlay, ReceiverError, ScanSettings, Scanner
from .spectrum import analyze, format_wwb, noise_trace


ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("RFSCANNER_DATA", ROOT / "scans")).resolve()
scanner = Scanner(DATA)
EXPORTS = {"peak": "Peak-Hold", "average": "Average", "current": "Last-Full-Pass"}


@asynccontextmanager
async def lifespan(_app):
    yield
    if scanner.active and scanner.active.metadata["status"] in ACTIVE:
        scanner.stop()
    await scanner.wait()


app = FastAPI(title="RF Scanner", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.middleware("http")
async def local_requests(request: Request, call_next):
    if request.method in {"POST", "PUT", "DELETE"}:
        origin = request.headers.get("origin")
        if origin and origin != f"http://{request.headers.get('host')}":
            return JSONResponse({"detail": "Запрос должен исходить из локального интерфейса."}, status_code=403)
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
async def home():
    return FileResponse(ROOT / "static" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/vendor/plotly.js")
async def plotly_js():
    return FileResponse(
        Path(plotly.__file__).parent / "package_data" / "plotly.min.js",
        media_type="text/javascript", headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/device")
async def device():
    return await scanner.device()


@app.get("/api/live")
async def live():
    return scanner.active.state() if scanner.active else None


@app.get("/api/history")
async def history():
    return await asyncio.to_thread(scanner.history)


@app.post("/api/scans", status_code=201)
async def start(settings: ScanSettings):
    try:
        return (await scanner.start(settings)).state()
    except ReceiverError as error:
        raise HTTPException(503, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@app.post("/api/stop")
async def stop():
    try:
        return scanner.stop().state()
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


async def get_run(run_id):
    if scanner.active and scanner.active.path.name == run_id:
        return scanner.active
    try:
        return await asyncio.to_thread(scanner.load, run_id)
    except FileNotFoundError as error:
        raise HTTPException(404, "Замер не найден.") from error


@app.get("/api/scans/{run_id}")
async def scan_state(run_id: str):
    return (await get_run(run_id)).state()


def trace(points, correction):
    return [[round(hz / 1e6, 9), round(point.db + correction, 2), round(point.step / 1000, 6)]
            for hz, point in sorted(points.items())]


@app.get("/api/scans/{run_id}/spectrum")
async def spectrum(run_id: str, threshold: float | None = Query(None, ge=-250, le=150)):
    run = await get_run(run_id)
    data = run.spectrum
    settings = run.settings
    correction = settings.correction
    if threshold is None:
        threshold = run.metadata.get("threshold", settings.threshold)
    average = data.average()
    reference = data.peak or data.current or average
    summaries, signals, masks = analyze(reference, threshold, correction, run.bands)
    return {
        "traces": {
            "current": trace(data.current, correction),
            "peak": trace(data.peak, correction),
            "average": trace(average, correction),
            "noise": trace(noise_trace(data.current or average, correction), 0),
        },
        "waterfall": data.waterfall_data(correction),
        "bands": summaries,
        "signals": signals, "mask": masks, "threshold": threshold,
        "steps_khz": sorted({round(point.step / 1000, 6) for point in reference.values()}),
        "warnings": [
            f"Диапазон {index + 1}: шумовой фон вырос на {delta:g} дБ. Возможны широкополосная помеха или перегрузка. Повторите замер с меньшим усилением."
            for index, delta in sorted(data.warnings.items())
        ],
        "current_time": data.current_time,
    }


@app.post("/api/scans/{run_id}/reset")
async def reset(run_id: str):
    async with scanner.lock:
        run = await get_run(run_id)
        run.record({"reset_peak": True})
        return run.state()


class Annotations(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    threshold: float = Field(ge=-250, le=150)
    overlays: list[Overlay] = Field(max_length=80)


@app.put("/api/scans/{run_id}/annotations")
async def annotations(run_id: str, update: Annotations):
    async with scanner.lock:
        run = await get_run(run_id)
        run.metadata.update(threshold=update.threshold, overlays=[overlay.model_dump() for overlay in update.overlays])
        run.save()
        return run.state()


@app.get("/api/scans/{run_id}/compare/{reference_id}")
async def compare(run_id: str, reference_id: str):
    run, reference = await asyncio.gather(get_run(run_id), get_run(reference_id))
    if run.settings.agc or reference.settings.agc:
        raise HTTPException(409, "Для сравнения нужны два замера с ручным усилением.")
    if not any(start < other_end and other_start < end
               for start, end in run.bands for other_start, other_end in reference.bands):
        raise HTTPException(409, "Диапазоны замеров не пересекаются.")
    if not reference.spectrum.peak:
        raise HTTPException(409, "В выбранном замере нет данных Peak Hold.")
    warnings = []
    if run.metadata["effective_gain"] != reference.metadata["effective_gain"]:
        warnings.append("Замеры сделаны с разным фактическим усилением.")
    if run.settings.calibrated != reference.settings.calibrated or not math.isclose(
        run.settings.correction, reference.settings.correction,
    ):
        warnings.append("В замерах различаются калибровочные настройки.")
    if run.metadata.get("fft_crop_percent", 0) != reference.metadata.get("fft_crop_percent", 0):
        warnings.append("Замеры сделаны с разной обрезкой краёв FFT.")
    return {
        "trace": trace(reference.spectrum.peak, reference.settings.correction),
        "venue": reference.settings.venue, "started_at": reference.metadata["started_at"],
        "warnings": warnings, "id": reference_id,
    }


class ExportRequest(BaseModel):
    variant: Literal["peak", "average", "current"] = "peak"
    acknowledge_relative: bool = False


@app.post("/api/scans/{run_id}/export")
async def export(run_id: str, request: ExportRequest):
    async with scanner.lock:
        run = await get_run(run_id)
        return write_export(run, request)


def write_export(run, request):
    if not run.settings.calibrated and not request.acknowledge_relative:
        raise HTTPException(409, "Для экспорта без опорной калибровки подтвердите относительные уровни.")
    spectrum = run.spectrum
    points = {"peak": spectrum.peak, "current": spectrum.current}.get(request.variant)
    if request.variant == "average":
        points = spectrum.average()
    if not points:
        raise HTTPException(409, "В выбранной серии пока нет измерений.")
    try:
        details = format_wwb(points, run.settings.correction)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    units = "dBm-estimate" if run.settings.calibrated else "relative"
    filename = f"RF-{timestamp}-{EXPORTS[request.variant]}-{units}-{uuid4().hex[:6]}.csv"
    path = run.path / "exports" / filename
    path.write_text(details, encoding="ascii")
    run.metadata["exports"][filename] = {"variant": request.variant, "units": units, "points": details.count("\n")}
    run.save()
    return FileResponse(path, filename=filename, media_type="text/csv", headers={"X-Scan-Points": str(details.count("\n"))})


@app.get("/api/scans/{run_id}/exports/{filename}")
async def download(run_id: str, filename: str):
    run = await get_run(run_id)
    if filename not in run.metadata["exports"]:
        raise HTTPException(404, "CSV не найден.")
    return FileResponse(run.path / "exports" / filename, filename=filename, media_type="text/csv")
