"""Convert local civil time to UTC and Julian Day (UT).

Uses zoneinfo + pinned tzdata so historical DST is correct (e.g. Belgrade in
July 1984 = CEST, +02:00). Always pass an IANA id, never a raw offset.

A local wall-clock time can be ordinary, nonexistent (spring-forward gap), or
ambiguous (fall-back fold). The resolver below makes that state explicit. For
backward compatibility, ambiguous times use fold=0 as the nominal calculation
instant; callers can surface the ambiguity to users instead of pretending the
input uniquely identifies one instant.
"""
import calendar
from datetime import datetime, date
from zoneinfo import ZoneInfo
import importlib.metadata as _md

import swisseph as swe

UTC = ZoneInfo("UTC")


class NonexistentLocalTimeError(ValueError):
    """Raised when a local civil wall-clock time falls inside a DST gap."""


def _parse_time(t: str):
    parts = [int(x) for x in t.split(":")] + [0, 0]
    return parts[0], parts[1], parts[2]


def _civil_candidate(naive: datetime, zone: ZoneInfo, fold: int) -> dict:
    local = naive.replace(tzinfo=zone, fold=fold)
    utc = local.astimezone(UTC)
    roundtrip = utc.astimezone(zone)
    offset = local.utcoffset()
    dst = local.dst()
    return {
        "fold": fold,
        "valid": roundtrip.replace(tzinfo=None) == naive,
        "local": local,
        "utc": utc,
        "offset": offset,
        "offset_str": _fmt_offset(offset),
        "dst_active": bool(dst) and dst.total_seconds() != 0,
    }


def resolve_local_civil_datetime(date: str, time: str, tz: str) -> dict:
    """Resolve a local civil datetime against an IANA timezone.

    Returns a dict with ``status`` in ``ok``, ``gap`` or ``ambiguous``.
    ``candidates`` contains the valid instants. Ordinary times collapse to one
    candidate even though ``fold=0`` and ``fold=1`` are equivalent there.

    For ambiguous times ``selected`` is the fold=0 candidate. This preserves
    Astraeus v1's nominal calculation while allowing the packet layer to mark
    the birth/transit time as unresolved instead of silently implying certainty.
    """
    y, m, d = (int(x) for x in date.split("-"))
    hh, mm, ss = _parse_time(time)
    naive = datetime(y, m, d, hh, mm, ss)
    zone = ZoneInfo(tz)

    c0 = _civil_candidate(naive, zone, 0)
    c1 = _civil_candidate(naive, zone, 1)
    valid = [candidate for candidate in (c0, c1) if candidate["valid"]]

    if not valid:
        return {
            "status": "gap",
            "timezone": tz,
            "naive": naive,
            "candidates": [],
            "selected": None,
        }

    if len(valid) == 2 and valid[0]["offset"] != valid[1]["offset"]:
        return {
            "status": "ambiguous",
            "timezone": tz,
            "naive": naive,
            "candidates": valid,
            "selected": valid[0],
        }

    # Ordinary wall time: fold=0 and fold=1 represent the same instant/offset.
    return {
        "status": "ok",
        "timezone": tz,
        "naive": naive,
        "candidates": [valid[0]],
        "selected": valid[0],
    }


def to_utc_and_jd(date: str, time: str, tz: str, *, return_resolution: bool = False):
    """date 'YYYY-MM-DD', time 'HH:MM[:SS]', tz IANA id.

    Returns ``(local_iso, utc_iso, offset_str, dst_active, julian_day_ut)``.
    With ``return_resolution=True`` the civil-time resolution dict is appended
    as a sixth value.

    Nonexistent local times are rejected. Ambiguous local times retain the
    historical fold=0 calculation as a *nominal* instant so the packet can
    surface the ambiguity without silently changing prior behavior.
    """
    resolution = resolve_local_civil_datetime(date, time, tz)
    if resolution["status"] == "gap":
        raise NonexistentLocalTimeError(
            f"Local time {date} {time} does not exist in {tz} because of a DST clock change."
        )

    selected = resolution["selected"]
    local = selected["local"]
    utc = selected["utc"]
    offset_str = selected["offset_str"]
    dst_active = selected["dst_active"]

    jd = swe.julday(
        utc.year,
        utc.month,
        utc.day,
        utc.hour + utc.minute / 60 + utc.second / 3600,
        swe.GREG_CAL,
    )
    base = (local.isoformat(), utc.isoformat(), offset_str, dst_active, jd)
    return (*base, resolution) if return_resolution else base


def _fmt_offset(off):
    total = int(off.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def tzdata_version():
    try:
        return _md.version("tzdata")
    except Exception:
        return "system"


def _local_day_start_utc(day: date, tz: str) -> datetime:
    """First UTC instant whose local civil date in ``tz`` is ``day``.

    Ordinary midnight -> that instant. Ambiguous midnight (fall-back fold at
    00:00) -> the earlier occurrence. Nonexistent midnight (spring-forward gap
    starting at 00:00) -> the transition instant itself, found by a 1-second
    bisection between the two fold interpretations, so the day starts at the
    first wall-clock time that actually exists.
    """
    zone = ZoneInfo(tz)
    res = resolve_local_civil_datetime(day.isoformat(), "00:00:00", tz)
    if res["status"] == "ok":
        return res["selected"]["utc"]
    if res["status"] == "ambiguous":
        return min(c["utc"] for c in res["candidates"])

    naive = datetime(day.year, day.month, day.day)
    a = naive.replace(tzinfo=zone, fold=0).astimezone(UTC)
    b = naive.replace(tzinfo=zone, fold=1).astimezone(UTC)
    lo, hi = int(min(a, b).timestamp()), int(max(a, b).timestamp())
    # invariant: local date at lo is the previous day, at hi it is `day`
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if datetime.fromtimestamp(mid, UTC).astimezone(zone).date() == day:
            hi = mid
        else:
            lo = mid
    return datetime.fromtimestamp(hi, UTC)


def local_day_window_utc(day: str, tz: str) -> dict:
    """Whole local civil day ``day`` (YYYY-MM-DD) in IANA ``tz`` as a UTC window.

    ``start_utc`` is local 00:00:00 (or the first existing instant after a
    midnight DST gap); ``end_utc`` is one second before the next local day
    begins, i.e. local 23:59:59 (the later occurrence if 23:59:59 repeats).
    DST days therefore span 23 or 25 hours instead of 24.
    """
    from datetime import timedelta

    d = date.fromisoformat(day)
    start = _local_day_start_utc(d, tz)
    end = _local_day_start_utc(d + timedelta(days=1), tz) - timedelta(seconds=1)
    return {"local_date": d.isoformat(), "timezone": tz, "start_utc": start, "end_utc": end}


def datetime_to_jd_ut(dt: datetime) -> float:
    u = dt.astimezone(UTC)
    return swe.julday(u.year, u.month, u.day,
                      u.hour + u.minute / 60 + u.second / 3600, swe.GREG_CAL)


def add_months(d: date, months: int) -> date:
    """Calendar-correct month addition for forecast period boundaries: clamps
    the day to the target month's length (Jan 31 + 1 month = Feb 28/29 on leap
    years), rolls the year over cleanly."""
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


def progressed_house_jd_real_gmt(birth_date: str, birth_time: str, tz: str, target_date: str) -> float:
    """Julian Day (UT) for secondary-progressed houses/angles using real progressed GMT.

    Progressed calendar date = birth date + day-for-a-year offset; local civil time =
    birth time at birth place, converted to UT with zoneinfo (DST-aware).
    """
    from datetime import timedelta

    b = date.fromisoformat(birth_date)
    t = date.fromisoformat(target_date)
    years_elapsed = (t - b).days / 365.2425
    prog_date = b + timedelta(days=years_elapsed)
    resolution = resolve_local_civil_datetime(prog_date.isoformat(), birth_time, tz)
    if resolution["status"] == "gap":
        raise NonexistentLocalTimeError(
            f"Progressed local time {prog_date.isoformat()} {birth_time} does not exist in {tz} "
            "because of a DST clock change."
        )
    utc = resolution["selected"]["utc"]
    return swe.julday(
        utc.year,
        utc.month,
        utc.day,
        utc.hour + utc.minute / 60 + utc.second / 3600,
        swe.GREG_CAL,
    )


def date_to_jd_ut0(d: date) -> float:
    """Julian Day at 00:00 UT for a calendar date. Used for forecast scan
    period boundaries, where sub-day precision doesn't matter since the
    underlying scan steps daily anyway."""
    return swe.julday(d.year, d.month, d.day, 0.0)


def jd_to_utc_iso(jd: float) -> str:
    """Julian Day -> UTC ISO string, second precision. Single source of truth
    for JD->calendar conversion (forecast.py and solar_return.py both use
    this instead of rolling their own)."""
    y, m, d, h = swe.revjul(jd)
    hh = int(h)
    mm_full = (h - hh) * 60
    mm = int(mm_full)
    ss = int(round((mm_full - mm) * 60))
    if ss == 60:
        mm, ss = mm + 1, 0
    if mm == 60:
        hh, mm = hh + 1, 0
    return f"{y:04d}-{m:02d}-{d:02d}T{hh:02d}:{mm:02d}:{ss:02d}Z"
