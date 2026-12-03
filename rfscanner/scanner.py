import asyncio
import json
import re
import shutil
import signal
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .device import probe_device
from .spectrum import Capture, Spectrum, pack, parse_capture, unpack


ACTIVE = {"running", "stopping"}
USB_FAILURE = re.compile(
    r"no supported devices|failed to open rtlsdr|libusb_(?:error_no_device|claim_interface)|"
    r"rtlsdr_read_sync.*(?:-4\b|error)|(?:usb|r82xx).*returned (?:-4|0)\b|device disconnected",
    re.IGNORECASE,
)
DROPPED = "Error: dropped samples."
CROP = 25
RUN_ID = re.compile(r"[0-9a-f]{12}")


class ReceiverError(RuntimeError):
    pass


class SettingsError(ValueError):
    pass


class Band(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    start: float = Field(ge=0.1, le=2200)
    end: float = Field(ge=0.1, le=2200)

    @property
    def hz(self):
        return round(self.start * 1e6), round(self.end * 1e6)


class Overlay(Band):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["exclude", "mic", "iem"]

    @model_validator(mode="after")
    def check_range(self):
        if self.hz[0] >= self.hz[1]:
            raise ValueError("Начало блока должно быть ниже его конца.")
        return self


class ScanSettings(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    bands: list[Band] = Field(default_factory=lambda: [Band(start=470, end=870)], min_length=1, max_length=12)
    step_khz: float = Field(default=25, ge=2, le=500)
    gain: float = Field(default=20, ge=-9.9, le=55)
    agc: bool = False
    interval: int = Field(default=10, ge=1, le=120)
    duration: int | None = Field(default=600, ge=1, le=86_400)
    correction: float = Field(default=0, ge=-150, le=100)
    calibrated: bool = False
    threshold: float = Field(default=-35, ge=-250, le=150)
    venue: str = Field(default="", max_length=100)
    comment: str = Field(default="", max_length=2000)
    scan_type: Literal["Background", "IEM Active", "Full System"] = "Background"
    overlays: list[Overlay] = Field(default_factory=list, max_length=80)

    @model_validator(mode="after")
    def check_bands(self):
        self.bands.sort(key=lambda band: band.start)
        ranges = [band.hz for band in self.bands]
        widths = [high - low for low, high in ranges]
        step = round(self.step_khz * 1000)
        if any(width < max(10_000, 2 * step) for width in widths):
            raise ValueError("Ширина диапазона должна быть не менее 10 кГц и двух запрошенных шагов.")
        if any(right > left for (_, right), (left, _) in zip(ranges, ranges[1:])):
            raise ValueError("Диапазоны измерения не должны перекрываться.")
        if 2 * sum(widths) / step > 180_000:
            raise ValueError("Для выбранной ширины увеличьте частотный шаг или сократите диапазоны.")
        return self


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def save_json(path, value):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


class Scan:
    def __init__(self, path, metadata):
        self.path = path
        self.metadata = metadata
        self.settings = ScanSettings.model_validate(metadata["settings"])
        self.bands = [band.hz for band in self.settings.bands]
        self.spectrum = Spectrum(self.bands)
        self.stop_requested = asyncio.Event()
        self.started = time.monotonic()

    def save(self):
        self.metadata["complete_cycles"] = self.spectrum.complete_cycles
        save_json(self.path / "metadata.json", self.metadata)

    def record(self, entry):
        with (self.path / "frames.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, separators=(",", ":"), allow_nan=False) + "\n")
        self.apply(entry)

    def apply(self, entry):
        if entry.get("reset_peak"):
            self.spectrum.reset_peak()
        else:
            capture = Capture(entry["time"], unpack(entry["bins"]), entry["complete"])
            self.spectrum.add(entry["cycle"], entry["band"], capture)

    def state(self):
        active = self.metadata["status"] in ACTIVE
        elapsed = time.monotonic() - self.started if active else self.metadata.get("elapsed", 0)
        return {
            **self.metadata, "elapsed": round(elapsed, 1),
            "revision": self.spectrum.revision, "complete_cycles": self.spectrum.complete_cycles,
            "has_current": bool(self.spectrum.current), "has_peak": bool(self.spectrum.peak),
            "has_average": bool(self.spectrum.totals),
        }


class Scanner:
    def __init__(self, root: Path, command=None):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.command = command or [shutil.which("rtl_power") or "rtl_power"]
        self.active = None
        self.task = None
        self.lock = asyncio.Lock()

    async def device(self):
        async with self.lock:
            if self.task and not self.task.done():
                return {**self.active.metadata["device"], "busy": True}
            return await asyncio.to_thread(probe_device)

    async def start(self, settings: ScanSettings):
        async with self.lock:
            if self.task and not self.task.done():
                raise SettingsError("Сканирование уже идёт.")
            device = await asyncio.to_thread(probe_device)
            if not device["connected"]:
                raise ReceiverError(device["error"])
            if device["ranges"]:
                for band in settings.bands:
                    low, high = band.hz
                    if not any(start <= low < high <= end for start, end in device["ranges"]):
                        raise SettingsError(f"Диапазон {band.start:g}–{band.end:g} МГц выходит за пределы тюнера.")
            run_id = uuid4().hex[:12]
            path = self.root / run_id
            path.mkdir()
            (path / "raw").mkdir()
            (path / "exports").mkdir()
            metadata = {
                "id": run_id, "status": "running", "device": device, "settings": settings.model_dump(),
                "started_at": now(), "ended_at": None, "effective_gain": None, "error": None,
                "active_band": None, "warnings": [], "exports": {}, "fft_crop_percent": CROP,
            }
            run = Scan(path, metadata)
            run.save()
            self.active = run
            self.task = asyncio.create_task(self.run(run))
            return run

    def stop(self):
        if self.active and self.active.metadata["status"] in ACTIVE:
            self.active.metadata["status"] = "stopping"
            self.active.stop_requested.set()
            return self.active
        raise SettingsError("Активного сканирования нет.")

    async def wait(self):
        if self.task:
            await self.task

    async def run(self, run: Scan):
        cycle = 0
        try:
            while not run.stop_requested.is_set():
                cycle += 1
                for index, (low, high) in enumerate(run.bands):
                    elapsed = time.monotonic() - run.started
                    remaining = None if run.settings.duration is None else run.settings.duration - elapsed
                    if run.stop_requested.is_set() or (remaining is not None and remaining <= 0):
                        return
                    interval = run.settings.interval if remaining is None else min(run.settings.interval, max(1, round(remaining)))
                    run.metadata["active_band"] = index
                    await self.capture(run, cycle, index, low, high, interval)
                run.spectrum.finish_cycle()
        except (ReceiverError, OSError, ValueError) as error:
            run.metadata.update(status="error", error=str(error))
        finally:
            run.spectrum.finish_cycle()
            if run.metadata["status"] != "error":
                run.metadata["status"] = "stopped" if run.stop_requested.is_set() else "completed"
            run.metadata.update(ended_at=now(), elapsed=round(time.monotonic() - run.started, 1), active_band=None)
            run.save()

    async def capture(self, run, cycle, band, low, high, interval):
        settings = run.settings
        command = [
            *self.command, "-f", f"{low}:{high}:{round(settings.step_khz * 1000)}",
            "-i", str(interval), "-c", f"{CROP / 100:g}", "-1",
        ]
        if not settings.agc:
            command.extend(("-g", str(settings.gain)))
        command.append("-")
        raw_path = run.path / "raw" / f"range-{band + 1:02}.csv"
        log_path = run.path / "rtl_power.log"
        diagnostics = {}
        failure = asyncio.Event()

        async def read_diagnostics(stream):
            dropped = 0
            with log_path.open("a", encoding="utf-8") as log:
                log.write(f"\n[{now()}] cycle={cycle}, band={band + 1}, interval={interval}s\n")
                while line := await stream.readline():
                    text = line.decode(errors="replace")
                    log.write(text)
                    if match := re.search(r"Cropping by: (\d+(?:\.\d+)?)", text):
                        diagnostics["crop"] = float(match[1]) / 100
                    if match := re.search(r"Tuner gain set to (-?\d+(?:\.\d+)?)", text):
                        run.metadata["effective_gain"] = float(match[1])
                    if match := re.search(r"(Number of frequency hops|Dongle bandwidth|Downsampling by): (\d+)", text):
                        diagnostics[match[1]] = int(match[2])
                    if USB_FAILURE.search(text):
                        diagnostics["usb"] = text.strip()
                        failure.set()
                    if DROPPED in text:
                        dropped += 1
                        diagnostics["dropped"] = dropped
                        if dropped >= 6:
                            failure.set()
                    if "PLL not locked" in text or "failed to tune" in text.lower():
                        diagnostics["tuning"] = text.strip()

        with raw_path.open("ab") as raw:
            offset = raw.tell()
            process = await asyncio.create_subprocess_exec(
                *command, cwd=run.path, stdout=raw, stderr=asyncio.subprocess.PIPE, start_new_session=True,
            )
            logs = asyncio.create_task(read_diagnostics(process.stderr))
            finished = asyncio.create_task(process.wait())
            stop_deadline = None
            timed_out = False
            deadline = time.monotonic() + interval + 35
            try:
                while not finished.done():
                    instant = time.monotonic()
                    if run.stop_requested.is_set() and stop_deadline is None:
                        # Give single-shot mode a short chance to flush the pass before sending SIGINT.
                        stop_deadline = instant + 4
                    if failure.is_set() or (stop_deadline is not None and instant >= stop_deadline):
                        break
                    if instant >= deadline:
                        timed_out = True
                        break
                    await asyncio.wait({finished}, timeout=0.2)
            finally:
                if process.returncode is None:
                    try:
                        process.send_signal(signal.SIGINT)
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(asyncio.shield(finished), 4)
                    except TimeoutError:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                        await finished
                await logs

        if diagnostics.get("usb") or diagnostics.get("dropped", 0) >= 6:
            raise ReceiverError("USB: RTL-SDR отключён, недоступен или перестал передавать данные. Подключите приёмник и повторите замер.")
        if timed_out:
            raise ReceiverError("rtl_power не закончил проход вовремя. Проверьте USB, диапазон и шаг.")
        if process.returncode and not run.stop_requested.is_set():
            raise ReceiverError(f"rtl_power завершился с кодом {process.returncode}. Подробности в rtl_power.log.")
        if diagnostics.get("dropped") or diagnostics.get("tuning"):
            warning = "Проход отброшен: ошибки USB-чтения или настройки тюнера. Проверьте rtl_power.log."
            if warning not in run.metadata["warnings"]:
                run.metadata["warnings"].append(warning)
            return

        hops = diagnostics.get("Number of frequency hops")
        bandwidth = diagnostics.get("Dongle bandwidth")
        downsample = diagnostics.get("Downsampling by")
        if not (hops and bandwidth and downsample):
            if run.stop_requested.is_set():
                return
            raise ReceiverError("rtl_power не сообщил геометрию FFT. Проверьте rtl_power.log.")

        def read_capture():
            with raw_path.open("rb") as file:
                file.seek(offset)
                lines = file.read().decode("ascii", errors="replace").splitlines()
            return parse_capture(
                lines, expected_hops=hops, bandwidth=bandwidth, downsample=downsample,
                crop=diagnostics.get("crop", 0),
            )

        capture = await asyncio.to_thread(read_capture)
        capture.points = {hz: point for hz, point in capture.points.items() if low - 0.5 <= hz < high}
        if capture.points:
            run.record({
                "cycle": cycle, "band": band, "time": capture.time,
                "complete": capture.complete, "bins": pack(capture.points),
            })
        if not capture.complete and not run.stop_requested.is_set():
            warning = "Получен неполный проход. Сохранены доступные отсчёты."
            if warning not in run.metadata["warnings"]:
                run.metadata["warnings"].append(warning)
        run.save()

    def history(self):
        items = []
        for path in self.root.glob("*/metadata.json"):
            try:
                metadata = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if metadata["status"] in ACTIVE and (not self.active or self.active.path != path.parent):
                metadata["status"] = "interrupted"
            items.append(metadata)
        return sorted(items, key=lambda item: item["started_at"], reverse=True)

    def load(self, run_id):
        if not RUN_ID.fullmatch(run_id):
            raise FileNotFoundError(run_id)
        if self.active and self.active.path.name == run_id:
            return self.active
        path = self.root / run_id
        metadata_stamp = (path / "metadata.json").stat().st_mtime_ns
        frames = path / "frames.jsonl"
        try:
            frames_stamp = frames.stat().st_mtime_ns
        except FileNotFoundError:
            frames_stamp = 0
        return read_archived(path, metadata_stamp, frames_stamp)


@lru_cache(maxsize=3)
def read_archived(path, metadata_stamp, frames_stamp):
    metadata = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
    if metadata["status"] in ACTIVE:
        metadata["status"] = "interrupted"
    run = Scan(path, metadata)
    if frames_stamp:
        with (path / "frames.jsonl").open(encoding="utf-8") as file:
            for line in file:
                if line.endswith("\n"):
                    run.apply(json.loads(line))
    run.spectrum.finish_cycle()
    return run
