import csv
import math
from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal
from typing import NamedTuple


WWB_MIN_HZ = 25_000


class Point(NamedTuple):
    db: float
    step: float
    samples: int


@dataclass
class Capture:
    time: str
    points: dict[float, Point]
    complete: bool


def parse_capture(lines, *, expected_hops: int, bandwidth: int, downsample: int, crop: float = 0) -> Capture:
    points = {}
    segments = set()
    timestamp = ""
    valid = True

    for row in csv.reader(lines, skipinitialspace=True):
        try:
            date, time = row[:2]
            low, high, reported, samples = map(float, row[2:6])
            if not all(map(math.isfinite, (low, high, reported, samples))):
                raise ValueError("Non-finite FFT geometry")
            if not (high > low > 0 and reported > 0 and samples > 0 and downsample > 0):
                raise ValueError("Invalid FFT geometry")
            estimate = bandwidth / downsample / reported
            if not 1 <= estimate <= 262_145:
                raise ValueError("Invalid FFT size")
            count = 2 ** round(math.log2(estimate))
            step = bandwidth / count / downsample
            trim = int(count * crop / 2)
            reported_width = 2 * int(step * int(count * (1 - crop)) / 2)
            if abs(step - reported) > 0.00501 or abs(high - low - reported_width) > 2.01:
                raise ValueError("Inconsistent FFT geometry")
            if len(row) != 7 + count - 2 * trim:
                raise ValueError("Incomplete FFT row")
            values = [float(value) for value in row[6:-1]]
        except (ValueError, OverflowError):
            valid = False
            continue

        stamp = f"{date} {time}"
        if timestamp and stamp != timestamp:
            valid = False
            continue
        timestamp = stamp
        segments.add((low, high))
        center = (int(low) + int(high)) // 2

        # rtl_power copies the neighboring power into DC and repeats the last value at the end.
        for index, value in enumerate(values, start=trim):
            if count > 1 and index == count // 2:
                continue
            if not math.isfinite(value):
                valid = False
                continue
            hz = center if count == 1 else center + (index - count // 2) * step
            frequency = round(hz, 6)
            point = Point(value, step, int(samples))
            if frequency not in points or value > points[frequency].db:
                points[frequency] = point

    ordered = sorted(segments)
    contiguous = all(abs(right - next_left) <= 2.01 for (_, right), (next_left, _) in zip(ordered, ordered[1:]))
    return Capture(timestamp, points, valid and contiguous and len(segments) == expected_hops and bool(points))


def pack(points: dict[float, Point]):
    return [[hz, *point] for hz, point in sorted(points.items())]


def unpack(rows):
    return {hz: Point(db, step, samples) for hz, db, step, samples in rows}


def floor_level(values):
    ordered = sorted(values)
    return ordered[int((len(ordered) - 1) * 0.2)]


class Waterfall:
    def __init__(self, bands):
        width = sum(high - low for low, high in bands) / 800 if bands else 1
        self.edges = []
        self.sections = []
        for low, high in bands:
            if not self.edges or low > self.edges[-1]:
                self.edges.append(low)
            count = max(1, math.ceil((high - low) / width))
            step = (high - low) / count
            self.sections.append((low, high, step, count, len(self.edges) - 1))
            self.edges.extend(low + (i + 1) * step for i in range(count - 1))
            self.edges.append(high)
        self.frames = deque(maxlen=50)

    def cells(self, points):
        values = [None] * (len(self.edges) - 1)
        sorted_points = iter(sorted(points.items()))
        item = next(sorted_points, None)
        for low, high, step, count, offset in self.sections:
            while item is not None and item[0] < high:
                hz, point = item
                if hz >= low - 0.5:
                    index = offset + min(count - 1, max(0, int((hz - low) / step)))
                    if values[index] is None or point.db > values[index]:
                        values[index] = point.db
                item = next(sorted_points, None)
        return values

    def append(self, time, points, complete):
        self.frames.append((time, self.cells(points), complete))

    def data(self, correction, pending):
        frames = list(self.frames)
        if pending:
            time, points, complete = pending
            frames = frames[-49:] + [(time, self.cells(points), complete)]
        return {
            "x": [edge / 1e6 for edge in self.edges] if frames else [],
            "y": [f"{i + 1} · {time[11:]}{' *' if not complete else ''}"
                  for i, (time, _, complete) in enumerate(frames)],
            "z": [[None if value is None else round(value + correction, 2) for value in row]
                  for _, row, _ in frames],
        }


class Spectrum:
    def __init__(self, bands):
        self.band_count = len(bands)
        self.current = {}
        self.peak = {}
        self.totals = {}
        self.waterfall = Waterfall(bands)
        self.baseline = {}
        self.warnings = {}
        self.cycle = 0
        self.complete_cycles = 0
        self.current_time = ""
        self.pending = {}
        self.completed_bands = set()
        self.revision = 0

    def add(self, cycle, band, capture: Capture):
        if cycle != self.cycle:
            self.finish_cycle()
            self.cycle = cycle
        for hz, point in capture.points.items():
            if hz not in self.peak or point.db > self.peak[hz].db:
                self.peak[hz] = point
            power, samples, _ = self.totals.get(hz, (0.0, 0, point.step))
            self.totals[hz] = (
                power + 10 ** (point.db / 10) * point.samples, samples + point.samples, point.step,
            )
        self.pending.update(capture.points)
        if capture.complete:
            self.completed_bands.add(band)
        if len(capture.points) >= 16 and capture.complete:
            levels = [point.db for point in capture.points.values()]
            floor = floor_level(levels)
            baseline = min(floor, self.baseline.get(band, floor))
            self.baseline[band] = baseline
            if floor - baseline >= 6:
                self.warnings[band] = round(floor - baseline, 1)
        if len(self.completed_bands) == self.band_count and self.pending:
            self.current = self.pending.copy()
            self.complete_cycles += 1
            self.current_time = capture.time
        self.pending_time = capture.time
        self.revision += 1

    def finish_cycle(self):
        if self.pending:
            self.waterfall.append(self.pending_time, self.pending, len(self.completed_bands) == self.band_count)
        self.pending = {}
        self.completed_bands = set()

    def reset_peak(self):
        self.peak.clear()
        self.revision += 1

    def average(self):
        return {
            hz: Point(10 * math.log10(total / samples), step, samples)
            for hz, (total, samples, step) in self.totals.items() if total > 0
        }

    def waterfall_data(self, correction):
        pending = None
        if self.pending:
            pending = (self.pending_time, self.pending, len(self.completed_bands) == self.band_count)
        return self.waterfall.data(correction, pending)


def analyze(points, threshold, correction, bands):
    signals = []
    summaries = []
    masks = []
    for low, high in bands:
        bins = [
            (max(low, hz - p.step / 2), min(high, hz + p.step / 2), p.db + correction)
            for hz, p in sorted(points.items()) if low - 0.5 <= hz < high
        ]
        groups = []
        for start, end, db in bins:
            busy = db >= threshold
            if groups and groups[-1][2] == busy and start <= groups[-1][1] + 2.01:
                groups[-1][1] = max(groups[-1][1], end)
                groups[-1][3] = max(groups[-1][3], db)
            else:
                groups.append([start, end, busy, db])
        occupied = sum(end - start for start, end, busy, _ in groups if busy)
        covered = sum(end - start for start, end, _, _ in groups)
        summaries.append({
            "start": low / 1e6, "end": high / 1e6,
            "occupancy": round(100 * occupied / covered, 1) if covered else None,
            "coverage": min(100, round(100 * covered / (high - low), 1)),
        })
        for start, end, busy, db in groups:
            masks.append([start / 1e6, end / 1e6, busy])
            if busy:
                signals.append({
                    "center": (start + end) / 2e6, "start": start / 1e6, "end": end / 1e6,
                    "width": (end - start) / 1e3, "level": round(db, 2),
                })
    signals.sort(key=lambda signal: signal["level"], reverse=True)
    return summaries, signals, masks


def noise_trace(points, correction):
    windows = defaultdict(list)
    for hz, point in points.items():
        windows[int(hz / 2_000_000)].append(point.db)
    floors = {window: floor_level(levels) for window, levels in windows.items()}
    return {hz: point._replace(db=floors[int(hz / 2_000_000)] + correction) for hz, point in points.items()}


def format_wwb(points, correction):
    selected = {}
    for hz, point in sorted(points.items(), key=lambda item: (-item[1].db, item[0])):
        bucket = int(hz // WWB_MIN_HZ)
        if any(abs(hz - selected[neighbor]) < WWB_MIN_HZ
               for neighbor in (bucket - 1, bucket, bucket + 1) if neighbor in selected):
            continue
        selected[bucket] = hz
    contents = "".join(
        f"{hz / 1e6:.9f},{points[hz].db + correction:.2f}\n"
        for hz in sorted(selected.values())
    )
    validate_wwb(contents)
    return contents


def validate_wwb(contents):
    last = None
    count = 0
    for line in contents.splitlines():
        try:
            frequency, level = line.split(",")
            mhz, db = Decimal(frequency), Decimal(level)
        except (ValueError, ArithmeticError) as error:
            raise ValueError("WWB CSV: ожидаются две числовые колонки.") from error
        if not (mhz.is_finite() and db.is_finite() and mhz > 0):
            raise ValueError("WWB CSV: недопустимое измерение.")
        if last is not None and mhz - last < Decimal("0.025"):
            raise ValueError("WWB CSV: частоты должны возрастать с интервалом от 25 кГц.")
        last = mhz
        count += 1
    if not count:
        raise ValueError("WWB CSV: нет измерений.")
    return count
