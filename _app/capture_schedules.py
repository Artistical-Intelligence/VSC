"""Exact capture grids, without third-party dependencies.

All scheduling arithmetic uses decimal rationals.  Seconds and minutes may be
combined; frame grids stay in source-frame space so variable frame rates never
silently change their meaning.  Optimization describes repeating grids, while
capture plans also respect the video's finite duration and each row's trims.

Screenshot counts match what the capture engines save: the schedule engine
keeps each source frame once, so requested times that land on the same frame
count once (estimated from the average frame rate). A single plain schedule
finer than the frame rate also goes through the schedule engine for that reason.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from heapq import heappop, heappush
from bisect import bisect_left
from math import gcd, isfinite
from random import Random
from typing import Iterable


MAX_OPTIMIZATION_POINTS = 100_000
MAX_OPTIMAL_MIDPOINTS = 2_048
MAX_COUNT_TERMS = 20_000
# The capture engine keeps the first frame at or after each requested time,
# allowing this much timestamp rounding (seconds).
CAPTURE_TOLERANCE = Fraction(1, 10**7)
MAX_FRAME_COUNT_POINTS = 300_000  # exact frame counting budget; beyond it, sample
FRAME_COUNT_SAMPLES = 4_096


def _fraction(value, label: str) -> Fraction:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number.")
    try:
        result = Fraction(str(value).strip())
    except (ValueError, TypeError, ZeroDivisionError, OverflowError):
        raise ValueError(f"{label} must be a finite number.") from None
    # Canonical settings use JSON numbers, and Python floats have finite bounds.
    try:
        finite = isfinite(float(result))
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"{label} must be a finite number.")
    return result


def _blank_zero(value):
    """An empty offset box means 0."""
    return 0 if value is None or (isinstance(value, str) and not value.strip()) else value


def _number(value: Fraction):
    return int(value) if value.denominator == 1 else float(value)


def normalize_schedules(schedules=None, unit="seconds", value=30, offset=0,
                        end_offset=0, *, require_capture=False) -> list[dict]:
    """Validate and return JSON-friendly schedule rows.

    ``offset`` is the start position; ``end_offset`` trims the end.  Both use
    their row's unit.  A capture=False row describes screenshots already held
    and excludes its exact timestamps from the newly generated set.
    """
    if schedules is None:
        schedules = [{"unit": unit, "value": value, "offset": offset,
                      "end_offset": end_offset, "capture": True}]
    if not isinstance(schedules, (list, tuple)) or not schedules:
        raise ValueError("Add at least one screenshot schedule.")
    result = []
    for index, row in enumerate(schedules, 1):
        if not isinstance(row, dict):
            raise ValueError(f"Schedule {index} must contain screenshot settings.")
        row_unit = str(row.get("unit", "seconds")).strip().lower()
        if row_unit not in {"seconds", "minutes", "frames"}:
            raise ValueError(f"Schedule {index}: choose seconds, minutes, or frames.")
        interval = _fraction(row.get("value", 30), f"Schedule {index} interval")
        start = _fraction(_blank_zero(row.get("offset", 0)), f"Schedule {index} start offset")
        end = _fraction(_blank_zero(row.get("end_offset", 0)), f"Schedule {index} end trim")
        if interval <= 0:
            raise ValueError(f"Schedule {index}: the interval must be greater than zero.")
        if start < 0 or end < 0:
            raise ValueError(f"Schedule {index}: start offset and end trim cannot be negative.")
        if row_unit == "frames" and any(x.denominator != 1 for x in (interval, start, end)):
            raise ValueError(f"Schedule {index}: frame intervals and offsets must be whole numbers.")
        capture = row.get("capture", True)
        if not isinstance(capture, bool):
            raise ValueError(f"Schedule {index}: the capture setting must be true or false.")
        result.append({"unit": row_unit, "value": _number(interval),
                       "offset": _number(start), "end_offset": _number(end),
                       "capture": capture})
    domains = {"frames" if r["unit"] == "frames" else "time" for r in result}
    if len(domains) > 1:
        raise ValueError("Use seconds/minutes together, or use frames for every row. Mixing frames with time is unreliable for variable-frame-rate videos.")
    if require_capture and not any(r["capture"] for r in result):
        raise ValueError("Enable Capture for at least one schedule. Existing-only rows do not create screenshots.")
    return result


def _scale(row: dict) -> Fraction:
    return Fraction(60) if row["unit"] == "minutes" else Fraction(1)


def _grid(row: dict) -> tuple[Fraction, Fraction, Fraction]:
    scale = _scale(row)
    return (_fraction(row["value"], "Interval") * scale,
            _fraction(row["offset"], "Start offset") * scale,
            _fraction(row["end_offset"], "End trim") * scale)


def _lcm(a: int, b: int) -> int:
    return abs(a // gcd(a, b) * b) if a and b else 0


def rational_gcd(a: Fraction, b: Fraction) -> Fraction:
    """GCD for finite rational intervals, e.g. gcd(0.4, 0.6) == 0.2."""
    denominator = _lcm(a.denominator, b.denominator)
    return Fraction(gcd(int(a * denominator), int(b * denominator)), denominator)


def rational_lcm(a: Fraction, b: Fraction) -> Fraction:
    return abs(a * b / rational_gcd(a, b))


@dataclass(frozen=True)
class _Progression:
    first: Fraction
    step: Fraction
    count: int

    @property
    def last(self) -> Fraction:
        return self.first + (self.count - 1) * self.step


def _progression(first: Fraction, step: Fraction, last: Fraction):
    if last < first:
        return None
    count = int((last - first) // step) + 1
    return _Progression(first, step if count > 1 else Fraction(1), count)


def _frame_total(details: dict) -> int:
    try:
        total = int(details.get("frame_count") or 0)
        if total > 0:
            return total
        duration = _fraction(details.get("duration") or 0, "Duration")
        fps = _fraction(details.get("fps") or 0, "Frame rate")
        return max(1, int(round(duration * fps))) if duration > 0 and fps > 0 else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _row_progressions(details: dict, rows: list[dict]) -> list[tuple[_Progression, bool]]:
    return [(prog, capture) for prog, capture, _stop in _row_plans(details, rows)]


def _row_plans(details: dict, rows: list[dict]) -> list[tuple[_Progression, bool, Fraction]]:
    """(progression, capture, stop) per row; stop is where the row's trimmed range ends."""
    result = []
    frames = rows[0]["unit"] == "frames"
    total_frames = _frame_total(details) if frames else 0
    duration = _fraction(details.get("duration") or 0, "Video duration")
    fps = _fraction(details.get("fps") or 0, "Frame rate")
    epsilon = min(Fraction(1, 20), Fraction(1, 2) / fps) if fps > 0 else Fraction(1, 1000)
    for row in rows:
        interval, start, end = _grid(row)
        if frames:
            stop = Fraction(total_frames) - end
            if stop <= 0:
                continue
            last = stop - 1
        else:
            stop = duration - end
            if stop <= 0:
                continue
            # Match the legacy usable end estimate, including an actual frame
            # at 0 for tiny positive durations. Never capture at duration.
            last = max(Fraction(0), stop - epsilon)
        prog = _progression(start, interval, last)
        if prog is not None:
            result.append((prog, row["capture"], stop))
    return result


def _contains(prog: _Progression, value: Fraction) -> bool:
    return prog.first <= value <= prog.last and (value - prog.first) % prog.step == 0


def _iter_union(progs: Iterable[_Progression]):
    heap = []
    for index, prog in enumerate(progs):
        heappush(heap, (prog.first, index, 0, prog))
    previous = None
    while heap:
        value, index, position, prog = heappop(heap)
        if value != previous:
            yield value
            previous = value
        position += 1
        if position < prog.count:
            heappush(heap, (prog.first + position * prog.step, index, position, prog))


def build_capture_plan_exact(details: dict, schedules) -> list[Fraction]:
    rows = normalize_schedules(schedules)
    if rows[0]["unit"] == "frames":
        raise ValueError("Use build_frame_plan for schedules measured in source frames.")
    progs = _row_progressions(details, rows)
    active = [p for p, capture in progs if capture]
    refs = [p for p, capture in progs if not capture]
    return [t for t in _iter_union(active) if not any(_contains(p, t) for p in refs)]


class _PlanView:
    """A read-only list of one schedule's times, worked out on demand, so even a
    very dense schedule on a very long video needs no memory for its plan."""

    __slots__ = ("_first", "_step", "_den", "_count", "_exact")

    def __init__(self, prog: _Progression, exact: bool):
        self._den = _lcm(prog.first.denominator, prog.step.denominator)
        self._first = int(prog.first * self._den)
        self._step = int(prog.step * self._den)
        self._count = prog.count
        self._exact = exact

    def __len__(self) -> int:
        return self._count

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(self._count))]
        if index < 0:
            index += self._count
        if not 0 <= index < self._count:
            raise IndexError("schedule index out of range")
        numerator = self._first + index * self._step
        return Fraction(numerator, self._den) if self._exact else numerator / self._den

    def __iter__(self):
        for index in range(self._count):
            yield self[index]


def capture_plan_view(details: dict, schedules, exact: bool = True):
    """The capture plan as a list-like object. One capturing schedule with nothing
    marked already captured is computed on demand; anything else is a list."""
    rows = normalize_schedules(schedules)
    if rows[0]["unit"] == "frames":
        raise ValueError("Use build_frame_plan for schedules measured in source frames.")
    progs = _row_progressions(details, rows)
    active = [p for p, capture in progs if capture]
    if len(active) == 1 and len(progs) == 1:
        return _PlanView(active[0], exact)
    plan = build_capture_plan_exact(details, rows)
    return plan if exact else [float(t) for t in plan]


def build_capture_plan(details: dict, schedules) -> list[float]:
    """Chronological requested seconds, with exact grid collisions removed."""
    return [float(t) for t in build_capture_plan_exact(details, schedules)]


def build_frame_plan(details: dict, schedules) -> list[int]:
    """Chronological source frame numbers, never an average-fps conversion."""
    rows = normalize_schedules(schedules)
    if rows[0]["unit"] != "frames":
        raise ValueError("Use build_capture_plan for schedules measured in time.")
    progs = _row_progressions(details, rows)
    active = [p for p, capture in progs if capture]
    refs = [p for p, capture in progs if not capture]
    return [int(t) for t in _iter_union(active) if not any(_contains(p, t) for p in refs)]


@lru_cache(maxsize=8_192)
def _intersection(a: _Progression, b: _Progression):
    lower, upper = max(a.first, b.first), min(a.last, b.last)
    if upper < lower:
        return None
    denominator = 1
    for value in (a.first, a.step, b.first, b.step, lower, upper):
        denominator = _lcm(denominator, value.denominator)
    x, p = int(a.first * denominator), int(a.step * denominator)
    y, q = int(b.first * denominator), int(b.step * denominator)
    divisor = gcd(p, q)
    if (y - x) % divisor:
        return None
    modulus = q // divisor
    multiplier = (((y - x) // divisor) * pow(p // divisor, -1, modulus)) % modulus if modulus > 1 else 0
    step = _lcm(p, q)
    residue = (x + p * multiplier) % step
    lo, hi = int(lower * denominator), int(upper * denominator)
    first = residue + ((lo - residue + step - 1) // step) * step
    return _progression(Fraction(first, denominator), Fraction(step, denominator), Fraction(hi, denominator))


def _union_count(progs: list[_Progression]) -> int:
    # Inclusion/exclusion intersections are arithmetic progressions themselves.
    # Combining identical terms keeps ordinary multi-row settings very small,
    # regardless of whether the video contains 10 or 10 million timestamps.
    terms = {}
    for prog in dict.fromkeys(progs):
        additions = {prog: 1}
        for existing, coefficient in terms.items():
            overlap = _intersection(existing, prog)
            if overlap is not None:
                additions[overlap] = additions.get(overlap, 0) - coefficient
        for key, coefficient in additions.items():
            updated = terms.get(key, 0) + coefficient
            if updated:
                terms[key] = updated
            else:
                terms.pop(key, None)
        if len(terms) > MAX_COUNT_TERMS:
            # Bounded memory fallback for exceptionally complex collections.
            return sum(1 for _ in _iter_union(progs))
    return sum(prog.count * coefficient for prog, coefficient in terms.items())


def _rows_key(rows: list[dict]):
    return tuple((r["unit"], str(r["value"]), str(r["offset"]), str(r["end_offset"]), r["capture"]) for r in rows)


def uses_schedule_engine(rows, fps=None) -> bool:
    """One plain capturing row uses the single-schedule engine; anything else
    (offsets, end trims, several rows, already-captured rows) uses the schedule
    engine, which saves each source frame once. With the frame rate known, a
    plain row finer than one frame uses the schedule engine too, so the same
    frame is never saved twice."""
    if len(rows) != 1:
        return True
    row = rows[0]
    plain = (row["capture"] and _fraction(_blank_zero(row.get("offset", 0)), "Start offset") == 0
             and _fraction(_blank_zero(row.get("end_offset", 0)), "End trim") == 0)
    return not plain or finer_than_frame(row, fps)


def finer_than_frame(row: dict, fps) -> bool:
    """True when a time schedule asks for screenshots closer together than one frame."""
    if row.get("unit") not in {"seconds", "minutes"}:
        return False
    rate = _frame_rate(fps)
    if rate is None:
        return False
    scale = 60 if row["unit"] == "minutes" else 1
    return _fraction(row["value"], "Interval") * scale * rate < 1


def _frame_rate(fps) -> Fraction | None:
    """The average frame rate as a small exact fraction (29.97... -> 30000/1001)."""
    try:
        value = float(fps)
    except (TypeError, ValueError):
        return None
    if not isfinite(value) or value <= 0:
        return None
    return Fraction(value).limit_denominator(10_010)


@lru_cache(maxsize=512)
def _cached_counts(duration: str, fps: str, frame_count: int, key) -> tuple[int, int]:
    """(requested times, screenshots saved)."""
    details = {"duration": duration, "fps": fps, "frame_count": frame_count}
    rows = [dict(zip(("unit", "value", "offset", "end_offset", "capture"), row)) for row in key]
    plans = _row_plans(details, rows)
    # |capturing union minus existing union| = |all union| - |existing union|.
    requested = (_union_count([p for p, _c, _s in plans])
                 - _union_count([p for p, capture, _s in plans if not capture]))
    if rows[0]["unit"] == "frames" or not uses_schedule_engine(rows, fps) or requested <= 0:
        # Frame schedules are exact frames already; the single-schedule engine
        # saves one image per requested time, at least a frame apart.
        return requested, requested
    rate = _frame_rate(fps)
    if rate is None:
        return requested, requested
    if frame_count <= 0:
        # Containers such as MKV/WebM often omit the frame count; the duration
        # normally runs to the end of the last frame.
        frame_count = round(_fraction(duration, "Video duration") * rate)
    return requested, _distinct_frame_count(plans, rate, frame_count)


def _count_key(details: dict, schedules):
    rows = normalize_schedules(schedules)
    return (str(details.get("duration") or 0), str(details.get("fps") or 0),
            int(details.get("frame_count") or 0), _rows_key(rows))


def _ceil(value: Fraction) -> int:
    return -((-value.numerator) // value.denominator)


def _min_gap(a: _Progression, b: _Progression) -> Fraction:
    """Smallest non-zero distance two points of these grids could have."""
    step = rational_gcd(a.step, b.step)
    remainder = (a.first - b.first) % step
    return step if remainder == 0 else min(remainder, step - remainder)


def _distinct_frame_count(plans, rate: Fraction, frame_count: int = 0) -> int:
    """Screenshots the schedule engine saves: the first frame at or after each
    requested time, kept once, and only if that frame starts before its row's
    end (and exists). Frames are modelled at the average frame rate."""
    captures, existing = [], []
    for prog, capture, stop in plans:
        if not capture:
            existing.append(prog)
            continue
        last_frame = _ceil(stop * rate) - 1
        if frame_count > 0:
            last_frame = min(last_frame, frame_count - 1)
        if last_frame < 0:
            continue
        latest = Fraction(last_frame) / rate + CAPTURE_TOLERANCE
        if latest < prog.first:
            continue
        count = min(prog.count, int((latest - prog.first) // prog.step) + 1)
        captures.append(_Progression(prog.first, prog.step if count > 1 else Fraction(1), count))
    if not captures:
        return 0
    frame = 1 / rate
    close = any(prog.count > 1 and prog.step < frame for prog in captures) or any(
        _min_gap(a, b) < frame for index, a in enumerate(captures) for b in captures[index + 1:])
    if not close:
        # Requested times are at least a frame apart, so each one has its own frame.
        return _union_count(captures + existing) - _union_count(existing)
    return _FrameCounter(captures, existing, rate).count()


class _FrameCounter:
    """Counts distinct frames when requested times can share a frame.

    Frame k covers requested times in ((k-1)/rate + tol, k/rate + tol]. Frames
    where a schedule starts or ends are checked one by one; between those, the
    pattern of hit frames repeats, so one repeat is counted and multiplied.
    Integer arithmetic on a common denominator keeps this fast.
    """

    def __init__(self, captures, existing, rate: Fraction):
        frame = 1 / rate
        scale = frame.denominator
        for value in (CAPTURE_TOLERANCE, *(x for p in (*captures, *existing) for x in (p.first, p.step))):
            scale = _lcm(scale, value.denominator)
        self.frame = int(frame * scale)
        self.tolerance = int(CAPTURE_TOLERANCE * scale)
        self.captures = [self._row(p, scale) for p in captures]
        self.existing = [self._row(p, scale) for p in existing]
        self.budget = MAX_FRAME_COUNT_POINTS
        self.patterns = {}

    def _row(self, prog: _Progression, scale: int):
        first, step = int(prog.first * scale), int(prog.step * scale)
        return (first, step, prog.count, self.frame_of(first), self.frame_of(first + (prog.count - 1) * step), prog)

    def frame_of(self, time: int) -> int:
        return -((self.tolerance - time) // self.frame)

    def _excluded(self, time: int, existing) -> bool:
        return any(time >= first and (time - first) % step == 0 and (time - first) // step < count
                   for first, step, count, *_rest in existing)

    def _hit(self, k: int, captures, existing) -> bool:
        low, high = self.frame * (k - 1) + self.tolerance, self.frame * k + self.tolerance
        for first, step, count, *_rest in captures:
            start = max(0, (low - first) // step + 1)
            end = min(count - 1, (high - first) // step)
            if start > end:
                continue
            if not existing or end - start > 1024:
                return True
            if any(not self._excluded(first + n * step, existing) for n in range(start, end + 1)):
                return True
        return False

    def _frames_hit(self, k1: int, k2: int, captures, existing) -> set:
        low, high = self.frame * (k1 - 1) + self.tolerance, self.frame * k2 + self.tolerance
        hits = set()
        for first, step, count, *_rest in captures:
            start = max(0, (low - first) // step + 1)
            end = min(count - 1, (high - first) // step)
            time = first + start * step
            for _n in range(start, end + 1):
                if not existing or not self._excluded(time, existing):
                    hits.add(-((self.tolerance - time) // self.frame))
                time += step
        return hits

    def count(self) -> int:
        rows = self.captures + self.existing
        edges = sorted({row[3] for row in rows} | {row[4] for row in rows})
        total = sum(self._hit(k, self.captures, self.existing) for k in edges)
        for before, after in zip(edges, edges[1:]):
            if after - before > 1:
                total += self._run(before + 1, after - 1)
        return total

    def _run(self, u: int, v: int) -> int:
        """Hit frames in u..v, where every row either covers the whole span or none of it."""
        captures = [row for row in self.captures if row[3] < u and row[4] > v]
        if not captures:
            return 0
        existing = [row for row in self.existing if row[3] < u and row[4] > v]
        length = v - u + 1
        for row in captures:
            # A schedule at most one frame apart reaches every frame it spans.
            if row[1] <= self.frame and not any(_intersection(row[5], other[5]) for other in existing):
                return length
        key = (tuple(row[5] for row in captures), tuple(row[5] for row in existing))
        if key not in self.patterns:
            period = self.frame
            for row in captures + existing:
                period = _lcm(period, row[1])
            period //= self.frame  # frames before the pattern repeats
            window = min(period, length)
            work = sum(window * self.frame // row[1] + 2 for row in captures)
            if work > self.budget:
                self.patterns[key] = None
            else:
                self.budget -= work
                hits = self._frames_hit(u, u + window - 1, captures, existing)
                if length < period:
                    return len(hits)
                self.patterns[key] = (period, sorted(k % period for k in hits))
        pattern = self.patterns[key]
        if pattern is None:
            return self._sample(u, v, captures, existing)
        period, residues = pattern
        full, rest = divmod(length, period)
        total = full * len(residues)
        if rest:
            start = u % period
            end = start + rest
            total += bisect_left(residues, min(end, period)) - bisect_left(residues, start)
            if end > period:
                total += bisect_left(residues, end - period)
        return total

    def _sample(self, u: int, v: int, captures, existing) -> int:
        length = v - u + 1
        if length <= FRAME_COUNT_SAMPLES:
            return sum(self._hit(k, captures, existing) for k in range(u, v + 1))
        rng = Random(u * 1_000_003 + v)  # the same answer every time
        picks = [u + rng.randrange(length) for _ in range(FRAME_COUNT_SAMPLES)]
        return round(length * sum(self._hit(k, captures, existing) for k in picks) / len(picks))


def count_captures(details: dict, schedules) -> int:
    """Screenshots the capture will save."""
    return _cached_counts(*_count_key(details, schedules))[1]


def count_requested_times(details: dict, schedules) -> int:
    """Distinct requested times (before several times share one frame)."""
    return _cached_counts(*_count_key(details, schedules))[0]


def _format(value) -> str:
    number = _fraction(value, "Value")
    if number.denominator == 1:
        return str(number.numerator)
    return format(float(number), ".12g")


def _quantity(value, unit: str) -> str:
    singular = unit[:-1] if _fraction(value, "Value") == 1 and unit.endswith("s") else unit
    return f"{_format(value)} {singular}"


def schedules_label(schedules) -> str:
    rows = normalize_schedules(schedules, require_capture=False)
    labels = []
    for row in rows:
        text = f"Every {_quantity(row['value'], row['unit'])}"
        extras = []
        if row["offset"]:
            extras.append(f"start +{_quantity(row['offset'], row['unit'])}")
        if row["end_offset"]:
            extras.append(f"trim last {_quantity(row['end_offset'], row['unit'])}")
        if extras:
            text += " (" + ", ".join(extras) + ")"
        if not row["capture"]:
            text = "Existing: " + text[0].lower() + text[1:]
        labels.append(text)
    return " + ".join(labels)


def capture_options_label(options: dict) -> str:
    """Friendly metadata/index label for canonical or legacy capture options."""
    rows = normalize_schedules(options.get("schedules"),
                               unit=options.get("unit", "seconds"),
                               value=options.get("value", 30),
                               offset=options.get("offset", 0),
                               end_offset=options.get("end_offset", 0))
    return schedules_label(rows)


def _grid_points(grids, period: Fraction) -> list[Fraction]:
    points = set()
    # Removing identical grids matters when several rows describe the same set.
    for step, offset in set(grids):
        count = int(period / step)
        if count > MAX_OPTIMIZATION_POINTS or len(points) + count > 2 * MAX_OPTIMIZATION_POINTS:
            raise ValueError("These intervals create too many repeating positions to optimize exactly. Use fewer schedules or simpler decimal intervals.")
        base = offset % step
        points.update(base + index * step for index in range(count))
        if len(points) > MAX_OPTIMIZATION_POINTS:
            raise ValueError("These intervals create too many repeating positions to optimize exactly. Use fewer schedules or simpler decimal intervals.")
    return sorted(points)


def _best_positions(points: list[Fraction], period: Fraction, frames: bool):
    gaps = [(start, (points[(index + 1) % len(points)] - start) % period or period)
            for index, start in enumerate(points)]
    maximum_gap = max(gap for _, gap in gaps)
    distance = Fraction(int(maximum_gap // 2)) if frames else maximum_gap / 2
    candidates = set()
    for start, gap in gaps:
        if frames:
            if gap >= 2 * distance:
                # The max-gap rule can leave two equally good whole frames.
                # A zero-distance grid is already completely covered.
                if distance == 0:
                    candidates.add(start % period)
                else:
                    lo, hi = int(start + distance), int(start + gap - distance)
                    candidates.update(Fraction(c) % period for c in range(lo, hi + 1))
        elif gap == maximum_gap:
            candidates.add((start + gap / 2) % period)
    return distance, sorted(candidates)


def _densest_period(positions: list[Fraction], period: Fraction, base: Fraction):
    if len(positions) > MAX_OPTIMAL_MIDPOINTS:
        differences = {(positions[(i + 1) % len(positions)] - p) % period or period
                       for i, p in enumerate(positions)}
        if len(differences) == 1:
            step = next(iter(differences))
            return (base // step + 1) * step, positions[0]
        raise ValueError("This repeating pattern is too complex to recommend its densest interval exactly. Keep your interval and optimize its start offset instead.")
    good = set(positions)
    best = None
    for start in positions:
        # An orbit of q equally spaced optimum points permits any multiple of
        # period/q. Every such orbit necessarily contains start + period/q.
        orders = {1}
        for target in positions:
            difference = (target - start) % period
            if difference:
                order = period / difference
                if order.denominator == 1 and order <= len(positions):
                    orders.add(int(order))
        for order in orders:
            step = period / order
            candidate = (base // step + 1) * step
            if best is not None and candidate > best[0]:
                continue
            if all((start + index * step) % period in good for index in range(order)):
                proposal = (candidate, start)
                if best is None or proposal < best:
                    best = proposal
    return best


def _finite_decimal(value: Fraction) -> bool:
    denominator = value.denominator
    for divisor in (2, 5):
        while denominator % divisor == 0:
            denominator //= divisor
    return denominator == 1


def optimize_schedule(prior_rows, new_row, mode="keep_interval", fps=None) -> dict:
    """Recommend an exact grid, considering every earlier row.

    keep_interval maximizes the nearest earlier-timestamp separation for the
    requested interval. best_spacing maximizes that separation first, then
    finds the densest repeating interval strictly greater than the first row's
    interval. This is timestamp spacing; it cannot promise visual differences.
    """
    if mode not in {"keep_interval", "best_spacing"}:
        raise ValueError("Choose keep interval or best spacing.")
    prior = normalize_schedules(prior_rows, require_capture=False)
    new = normalize_schedules([new_row], require_capture=False)[0]
    rows = normalize_schedules(prior + [new], require_capture=False)
    frames = rows[0]["unit"] == "frames"
    interval, _, _ = _grid(new)
    grids = [(_grid(row)[0], _grid(row)[1]) for row in prior]
    if mode == "keep_interval":
        constraint_grids = [(rational_gcd(interval, step), offset) for step, offset in grids]
        period = constraint_grids[0][0]
        for step, _ in constraint_grids[1:]:
            period = rational_lcm(period, step)
        points = _grid_points(constraint_grids, period)
        separation, positions = _best_positions(points, period, frames)
        offset = positions[0]
    else:
        period = grids[0][0]
        for step, _ in grids[1:]:
            period = rational_lcm(period, step)
        points = _grid_points(grids, period)
        separation, positions = _best_positions(points, period, frames)
        interval, offset = _densest_period(positions, period, grids[0][0])
    output = dict(new)
    scale = _scale(output)
    changed_units = False
    if output["unit"] == "minutes" and (not _finite_decimal(interval / scale) or not _finite_decimal(offset / scale)):
        # Keep recommendations exact instead of rounding 1/60 minute to a
        # decimal and accidentally turning a perfect 1-second offset into drift.
        output["unit"] = "seconds"
        output["end_offset"] = _number(_grid(new)[2])
        scale = Fraction(1)
        changed_units = True
    output["value"] = _number(interval / scale)
    output["offset"] = _number(offset / scale)
    unit_name = "frames" if frames else "seconds"
    message = (f"{schedules_label([output])}. Each new timestamp stays at least "
               f"{_quantity(separation, unit_name)} from the earlier repeating schedules.")
    if mode == "best_spacing":
        message += " This is the smallest interval above the first schedule's interval that achieves the widest spacing."
    if separation == 0:
        message += " These grids leave no guaranteed non-overlapping positions at this interval."
    if changed_units:
        message += " Shown in seconds to keep the offset exact."
    assumptions = ["Spacing is calculated for repeating timestamp grids; start offsets, end trims and video duration affect the finite capture count.",
                   "Time separation does not guarantee different-looking images. Several requested times can resolve to the same source frame."]
    result = {"schedule": output, "min_separation_seconds": float(separation) if not frames else None,
              "min_separation_frames": int(separation) if frames else None,
              "message": message, "assumptions": assumptions, "mode": mode,
              "exact": True}
    if frames and fps:
        rate = _fraction(fps, "Frame rate")
        if rate > 0:
            result["min_separation_seconds"] = float(separation / rate)
            result["assumptions"].append("Frame-to-second preview uses the average frame rate; capture uses source frame numbers.")
    return result
