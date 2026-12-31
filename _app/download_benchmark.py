"""Connection-matched benchmark planning, verification and human-readable reports.

No network or GUI dependencies: the application supplies the actual downloaders.
A result always identifies BOTH its transport and its configured connection count.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from pathlib import Path

CONNECTION_COUNTS = (4, 8, 16)
METHOD_VSC = "vsc_aria2"
METHOD_OMM = "omm_style"
METHOD_LABELS = {METHOD_VSC: "VSC / aria2", METHOD_OMM: "OMM-style"}


def connection_count(value: object, default: int | None = None) -> int | None:
    """Validate, rather than silently relabel, a supported connection limit."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("Connection count must be a whole number from 1 to 16.")
    try:
        count = int(value)
        if float(value) != count or not 1 <= count <= 16:
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Connection count must be a whole number from 1 to 16.") from exc
    return count


def test_key(method: str, count: int) -> str:
    if method not in METHOD_LABELS:
        raise ValueError(f"Unknown benchmark method: {method}")
    return f"{method}:{connection_count(count)}"


def benchmark_plan(previous_runs: int = 0) -> list[dict]:
    """Six serial tests; reverse counts on repeats and alternate the paired order."""
    counts = CONNECTION_COUNTS if previous_runs % 2 == 0 else tuple(reversed(CONNECTION_COUNTS))
    rows = []
    for pair_index, count in enumerate(counts):
        methods = (METHOD_VSC, METHOD_OMM)
        if (pair_index + previous_runs) % 2:
            methods = tuple(reversed(methods))
        for method in methods:
            rows.append({
                "test_id": test_key(method, count), "method": method,
                "requested_connections": count, "connections": count,
                "status": "Queued", "success": False, "order": len(rows) + 1,
            })
    return rows


def format_identity(fmt: dict) -> tuple:
    return (
        str(fmt.get("format_id") or ""), int(fmt.get("height") or 0),
        float(fmt.get("fps") or 0), str(fmt.get("vcodec") or ""),
        str(fmt.get("acodec") or "none"), str(fmt.get("ext") or "").lower(),
    )


def locked_metadata(info: dict, fmt: dict) -> dict:
    """Supply yt-dlp one resolved format, without extracting the page a second time."""
    data = dict(info)
    data.update(fmt)
    data["formats"] = [dict(fmt)]
    data["_type"] = "video"
    for key in ("requested_downloads", "requested_formats", "entries", "filepath",
                "filename", "_filename", "__files_to_move", "__finaldir", "__postprocessors"):
        data.pop(key, None)
    return data


def sha256_file(path: Path, stop_event=None) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Benchmark stopped during verification.")
            chunk = handle.read(4 * 1024 * 1024)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)


def _positive_number(value: object) -> bool:
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (ValueError, TypeError, OverflowError):
        return False


def assess_benchmark(report: dict) -> dict:
    """Only learn from verified, matched transfers after all tests were attempted.

    A failed test is retained as a failure, never counted as a successful fallback.
    A stopped suite does not replace a previously learned preference. Any detected
    byte/hash/format mismatch disqualifies the suite, even if other pairs match.
    """
    rows = report.get("results") or []
    successful = [row for row in rows if row.get("success")]
    expected = int(report.get("expected_bytes") or 0)
    sizes = {int(row.get("bytes") or 0) for row in rows if "bytes" in row}
    hashes = {str(row.get("sha256")) for row in rows if row.get("sha256")}
    bytes_match = bool(len(successful) >= 2 and len(sizes) == 1 and min(sizes) > 0
                       and (expected <= 0 or sizes == {expected}))
    hashes_match = bool(len(successful) >= 2 and len(hashes) == 1
                        and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes))
    valid = [row for row in successful
             if row.get("verified") and _positive_number(row.get("avg_bps"))
             and _positive_number(row.get("elapsed_seconds"))
             and int(row.get("connections") or 0) == int(row.get("requested_connections") or 0)]
    invalid = [row for row in rows if row.get("validation_error")]
    same_count = []
    for count in CONNECTION_COUNTS:
        matched = {row["method"]: row for row in valid
                   if int(row.get("requested_connections") or 0) == count}
        if METHOD_VSC in matched and METHOD_OMM in matched:
            vsc, omm = matched[METHOD_VSC], matched[METHOD_OMM]
            fast = max((vsc, omm), key=lambda row: float(row["avg_bps"]))
            slow = min((vsc, omm), key=lambda row: float(row["avg_bps"]))
            pair_matches = (int(vsc["bytes"]) == int(omm["bytes"]) > 0
                            and vsc["sha256"] == omm["sha256"])
            same_count.append({
                "connections": count, "bytes_and_content_match": pair_matches,
                "winner": fast["method"] if pair_matches else None,
                "speed_ratio": float(fast["avg_bps"]) / float(slow["avg_bps"]) if pair_matches else None,
                "vsc_avg_bps": float(vsc["avg_bps"]), "omm_avg_bps": float(omm["avg_bps"]),
            })
    winner = None
    reason = ""
    planned_ids = {test_key(method, count) for method in METHOD_LABELS for count in CONNECTION_COUNTS}
    attempted = (len(rows) == 6 and {row.get("test_id") for row in rows} == planned_ids
                 and all(row.get("status") in {"Verified", "Failed", "Invalid"} for row in rows))
    if report.get("state") != "completed" or not attempted:
        reason = "The suite was not completed; the previous default is unchanged."
    elif invalid or not bytes_match or not hashes_match:
        reason = "The transfers were not all verified as the same complete bytes and content; the previous default is unchanged."
    elif len(valid) != len(successful):
        reason = "At least one successful transfer has invalid metrics or a different connection setting; the previous default is unchanged."
    elif not any(pair["bytes_and_content_match"] for pair in same_count):
        reason = "No verified same-count comparison between both methods completed; the previous default is unchanged."
    else:
        best = max(valid, key=lambda row: (float(row["avg_bps"]), -int(row["connections"])))
        winner = {"method": best["method"], "connections": int(best["connections"]),
                  "test_id": best["test_id"], "avg_bps": float(best["avg_bps"])}
        reason = "Fastest verified configuration in this run."
        if len(valid) < len(rows):
            reason += " Some tests failed; this is the fastest successful result, not a complete six-way comparison."
    return {"winner": winner, "bytes_match": bytes_match, "hashes_match": hashes_match,
            "verified_tests": len(valid), "successful_tests": len(successful),
            "planned_tests": len(rows), "comparisons": same_count, "reason": reason}


def rate_text(bps: float) -> str:
    """Explicit binary unit; stored JSON/CSV numbers always remain exact bytes/s."""
    return f"{max(0.0, float(bps)) / (1024 ** 2):.2f} MiB/s"


def row_values(row: dict) -> tuple[str, ...]:
    success = "bytes" in row
    status = str(row.get("status") or "Queued")
    return (
        METHOD_LABELS.get(row.get("method"), str(row.get("method") or "")),
        str(row.get("requested_connections") or ""), status,
        f"{int(row.get('bytes') or 0):,}" if success else "—",
        f"{float(row.get('elapsed_seconds') or 0):.2f} s" if success else "—",
        rate_text(float(row.get("avg_bps") or 0)) if success else "—",
        rate_text(float(row.get("peak_bps") or 0)) if success else "—",
    )


def _atomic_text(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def write_report(folder: Path, report: dict) -> None:
    """Checkpoint after every test, so completed rows survive a later failure/Stop."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    # Only the caller's public summary is supplied; do not store signed media URLs,
    # cookies, request headers, or the full yt-dlp metadata in a lasting report.
    _atomic_text(folder / "results.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    fields = ("order", "method", "requested_connections", "connections", "status", "success",
              "bytes", "elapsed_seconds", "avg_bps", "peak_bps", "sha256", "verified", "error")
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in report.get("results") or []:
        # Prevent spreadsheet formula execution in errors originating outside VSC.
        safe_row = dict(row)
        for key, value in safe_row.items():
            if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
                safe_row[key] = "'" + value
        writer.writerow(safe_row)
    _atomic_text(folder / "results.csv", stream.getvalue())
