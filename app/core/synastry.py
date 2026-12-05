"""Phase 4: synastry (two-chart comparison) and composite (midpoint chart).

cross_aspects reuses the exact same orb/weight/score formulas as
aspects.detect() (max(orb_a, orb_b) * aspect_factor, same strength/score
weighting) but applied across two different point-sets -- the full cross
product, not the within-one-chart combinations detect() does. A's Sun to B's
Moon and B's Sun to A's Moon are both real, distinct synastry contacts, so
nothing here is deduplicated the way intra-chart pairs are.

Synastry contacts pair positions from different natal epochs. Applying/
separating therefore has no single-time physical referent and is deliberately
reported as null regardless of whether point dictionaries happen to contain
speed fields.

Composite is the midpoint method (not Davison): matching planets and the two
angles are midpointed along the shorter arc. For quadrant/equal-style house
systems, matching house cusps are midpointed as before. For Whole Sign, houses
are rebuilt from the sign containing the composite Ascendant so the result is
still a valid Whole Sign chart. No synthetic time or place is invented.

day_stable_cross_aspects is an additive, time-of-day-independent subset of
cross contacts: see its docstring for the conservative-bound argument.
"""
import math

from .settings import ASPECTS, MINOR_ASPECTS
from .aspects import separation, _orb, _strength, _score
from .ephemeris import house_of, sign_of
from . import timeutil


def cross_aspects(primary_points: dict, partner_points: dict,
                  include_minors: bool = False) -> list[dict]:
    table = dict(ASPECTS)
    if include_minors:
        table.update(MINOR_ASPECTS)
    out = []
    for A in primary_points.values():
        for B in partner_points.values():
            s = separation(A["lon"], B["lon"])
            for aspect, angle in table.items():
                max_orb = _orb(A["name"], B["name"], aspect)
                d = abs(s - angle)
                if d <= max_orb:
                    out.append({
                        "primary": A["name"], "partner": B["name"], "type": aspect,
                        "exact_deg": angle, "orb": round(d, 3),
                        "strength": _strength(d, max_orb),
                        "score": _score(A["name"], B["name"], aspect, d, max_orb),
                        "applying": None,
                    })
    out.sort(key=lambda x: -x["score"])
    return out


def house_overlay(other_points: dict, cusp_lons: list[float]) -> dict:
    """Where each point in other_points falls among these house cusps."""
    return {name: house_of(p["lon"], cusp_lons) for name, p in other_points.items()}


def _circular_midpoint(lon_a: float, lon_b: float) -> float:
    """Midpoint along the SHORTER arc between two longitudes.

    The returned representation is canonical: 0 <= longitude < 360. Floating
    point rounding can otherwise turn a value infinitesimally below 360 into
    exactly 360.0 at the wrap boundary.
    """
    diff = (lon_b - lon_a) % 360.0
    if diff > 180.0:
        diff -= 360.0
    result = (lon_a + diff / 2.0) % 360.0
    if result >= 360.0:
        return 0.0
    return result


def composite_bodies(bodies_a: dict, bodies_b: dict) -> dict:
    out = {}
    for name in bodies_a:
        if name in bodies_b:
            lon = _circular_midpoint(bodies_a[name]["lon"], bodies_b[name]["lon"])
            out[name] = {"name": name, "lon": round(lon, 6), "sign": sign_of(lon),
                         "deg_in_sign": round(lon % 30, 4)}
    return out


def composite_angles(angles_a: dict, angles_b: dict) -> dict:
    asc = _circular_midpoint(angles_a["asc"]["lon"], angles_b["asc"]["lon"])
    mc = _circular_midpoint(angles_a["mc"]["lon"], angles_b["mc"]["lon"])
    return {
        "asc": {"lon": round(asc, 6), "sign": sign_of(asc), "deg_in_sign": round(asc % 30, 4)},
        "mc": {"lon": round(mc, 6), "sign": sign_of(mc), "deg_in_sign": round(mc % 30, 4)},
    }


def composite_houses(cusps_a: list[float], cusps_b: list[float], *,
                     house_system: str | None = None,
                     composite_asc_lon: float | None = None) -> list[dict]:
    """Build composite houses while preserving the requested house system.

    Non-Whole-Sign systems retain the existing midpoint-of-matching-cusps
    convention. Whole Sign is different by definition: H1 starts at 0 degrees
    of the sign containing the Ascendant, with the remaining houses advancing
    by whole signs. Midpointing two Whole Sign cusp arrays independently can
    produce 15-degree cusps and even put H1 outside the composite ASC sign, so
    Whole Sign requires the already-computed composite Ascendant.
    """
    if house_system == "whole_sign":
        if composite_asc_lon is None:
            raise ValueError("Whole Sign composite houses require composite_asc_lon")
        start = int((composite_asc_lon % 360.0) // 30.0) * 30.0
        return [
            {
                "num": i + 1,
                "cusp_lon": (start + 30.0 * i) % 360.0,
                "sign": sign_of((start + 30.0 * i) % 360.0),
            }
            for i in range(12)
        ]

    out = []
    for i in range(12):
        lon = _circular_midpoint(cusps_a[i], cusps_b[i])
        out.append({"num": i + 1, "cusp_lon": round(lon, 6), "sign": sign_of(lon)})
    return out


# ---------------------------------------------------------------------------
# Day-stable cross aspects (birth-time independent synastry contacts)
# ---------------------------------------------------------------------------

DAY_STABLE_SAFETY_DEG = 0.05
DAY_STABLE_STEP_MINUTES = 10
# Inflation applied to the largest sampled |speed| when padding an arc for
# motion between samples. Daily speeds change by far less than 25 % within one
# sampling step (the Moon's speed changes by < 0.01 deg/day per 10 minutes).
_SPEED_PAD_FACTOR = 1.25
# compute_bodies rounds longitudes to 6 decimals; absorb that rounding.
_ROUNDING_PAD_DEG = 1e-6
# Horizon/house-dependent points never qualify: their positions sweep the
# whole zodiac during a day. Bodies never carry these names today; the guard
# keeps the contract explicit if the point set grows.
_HORIZON_DEPENDENT = frozenset({"ASC", "MC", "DSC", "IC", "Vertex", "East Point"})

DAY_STABLE_METHOD = (
    "whole local birth day per person (00:00:00-23:59:59, IANA zone, DST-aware); "
    "body longitudes sampled every {step} min incl. both ends, unwrapped across 0/360, "
    "arc = [min, max] padded by 1.25 x max|speed| x step/2; aspect orb bounded exactly "
    "over the interval of longitude differences; contact kept only if worst_orb <= "
    "max_orb - safety_margin_deg"
)

DAY_STABLE_EMPTY_NOTE = (
    "No synastry contact holds for every time of day on both birth dates. "
    "An approximate birth time for one or both people could unlock more contacts."
)
DAY_STABLE_NONEMPTY_NOTE = (
    "Each listed contact stays within its orb (minus the safety margin) for every "
    "combination of times inside both local birth days; it does not depend on birth time."
)


def _signed_delta(value: float, reference: float) -> float:
    return ((value - reference + 180.0) % 360.0) - 180.0


def _sample_offsets(duration_minutes: float, step_minutes: float) -> list[float]:
    """0, step, 2*step, ... plus the exact window end (both ends included)."""
    offsets = []
    x = 0.0
    while x < duration_minutes - 1e-9:
        offsets.append(round(x, 6))
        x += step_minutes
    offsets.append(round(duration_minutes, 6))
    return offsets


def _body_arcs(sampler, duration_minutes: float, step_minutes: float) -> dict[str, tuple[float, float]]:
    """Conservative longitude arc per body over [0, duration_minutes].

    Returns name -> (lo, hi) on an unwrapped real line with hi - lo < 360.
    """
    offsets = _sample_offsets(duration_minutes, step_minutes)
    samples = [sampler.bodies(off) for off in offsets]
    names = [n for n in samples[0]
             if n not in _HORIZON_DEPENDENT and all(n in s for s in samples)]
    gaps = [b - a for a, b in zip(offsets, offsets[1:])]
    max_gap_days = (max(gaps) if gaps else 0.0) / 1440.0

    arcs: dict[str, tuple[float, float]] = {}
    for name in names:
        prev = samples[0][name]["lon"]
        unwrapped = [prev]
        vmax = abs(samples[0][name].get("speed") or 0.0)
        for s in samples[1:]:
            lon = s[name]["lon"]
            unwrapped.append(unwrapped[-1] + _signed_delta(lon, prev))
            prev = lon
            vmax = max(vmax, abs(s[name].get("speed") or 0.0))
        pad = _SPEED_PAD_FACTOR * vmax * max_gap_days / 2.0 + _ROUNDING_PAD_DEG
        arcs[name] = (min(unwrapped) - pad, max(unwrapped) + pad)
    return arcs


def _interval_contains(d0: float, d1: float, c: float) -> bool:
    """Does [d0, d1] contain c + 360k for some integer k?"""
    k = math.ceil((d0 - c) / 360.0)
    return c + 360.0 * k <= d1


def _orb_bounds(d0: float, d1: float, angle: float) -> tuple[float, float]:
    """Exact (best, worst) of |separation(D) - angle| for D in [d0, d1].

    separation(D) is the tent function distance(D, 360Z) in [0, 180]: linear
    with slope +-1 between its minima (D = 0 mod 360) and maxima (D = 180 mod
    360). Hence |separation - angle| is piecewise linear, its maxima on an
    interval are at the interval ends or at contained 0/180 (mod 360) points,
    and its minimum is 0 exactly when the interval contains +-angle (mod 360),
    else at an interval end.
    """
    def f(d: float) -> float:
        return abs(separation(d, 0.0) - angle)

    worst = max(f(d0), f(d1))
    if _interval_contains(d0, d1, 0.0):
        worst = max(worst, angle)
    if _interval_contains(d0, d1, 180.0):
        worst = max(worst, 180.0 - angle)
    if _interval_contains(d0, d1, angle) or _interval_contains(d0, d1, -angle):
        best = 0.0
    else:
        best = min(f(d0), f(d1))
    return best, worst


def stable_contacts_from_arcs(
    primary_arcs: dict[str, tuple[float, float]],
    partner_arcs: dict[str, tuple[float, float]],
    primary_nominal: dict[str, float],
    partner_nominal: dict[str, float],
    *,
    safety_deg: float = DAY_STABLE_SAFETY_DEG,
) -> list[dict]:
    """Pure part of the day-stable filter (no ephemeris), for testing.

    For arcs A = [a0, a1] and B = [b0, b1], the set of possible differences
    lonA(tA) - lonB(tB) is contained in [a0 - b1, a1 - b0] because tA and tB
    vary independently. _orb_bounds is exact on that interval, so worst_orb is
    an upper bound for every (tA, tB) combination.
    """
    out = []
    for a_name, (a0, a1) in primary_arcs.items():
        for b_name, (b0, b1) in partner_arcs.items():
            d0, d1 = a0 - b1, a1 - b0
            for aspect, angle in ASPECTS.items():
                max_orb = _orb(a_name, b_name, aspect)
                best, worst = _orb_bounds(d0, d1, angle)
                if worst > max_orb - safety_deg:
                    continue
                nominal = abs(separation(primary_nominal[a_name], partner_nominal[b_name]) - angle)
                out.append({
                    "primary": a_name, "partner": b_name, "type": aspect,
                    "exact_deg": angle,
                    "max_orb": round(max_orb, 3),
                    "nominal_orb": round(nominal, 3),
                    "worst_orb": round(worst, 3),
                    "best_orb": round(best, 3),
                    "score": _score(a_name, b_name, aspect, worst, max_orb),
                    "strength": _strength(worst, max_orb),
                })
    out.sort(key=lambda x: -x["score"])
    return out


def _window_out(window: dict) -> dict:
    return {
        "local_date": window["local_date"],
        "timezone": window["timezone"],
        "start_utc": window["start_utc"].isoformat(),
        "end_utc": window["end_utc"].isoformat(),
    }


def day_stable_cross_aspects(
    *,
    primary_date: str, primary_tz: str, primary_bodies: dict,
    partner_date: str, partner_tz: str, partner_bodies: dict,
    zodiac: str, node_type: str, include_points: list[str],
    ayanamsha_name: str | None,
    step_minutes: float = DAY_STABLE_STEP_MINUTES,
    safety_deg: float = DAY_STABLE_SAFETY_DEG,
) -> dict:
    """Cross contacts that hold for EVERY pair of instants inside both local
    birth days, independent of declared time_accuracy.

    Candidates: every natal body of both people (Sun..Pluto, Node and the
    optional Chiron/Lilith); horizon/house-dependent points are excluded by
    construction. The Moon is not excluded by name -- the bound decides.

    Why this is conservative:
    1. Window: the whole local civil day, resolved through the same zoneinfo/
       tzdata path as natal birth times (timeutil.local_day_window_utc), so
       23/25-hour DST days and nonexistent/ambiguous midnights are covered.
    2. Arc per body: longitudes sampled every ``step_minutes`` (<= 30, default
       10) including both window ends, unwrapped across 0/360 so a body
       crossing Aries 0 keeps a contiguous arc, then [min, max] padded by
       1.25 * max|sampled speed| * step/2. Any instant is within step/2 of a
       sample and |dlon/dt| <= max speed on that span, so the true arc --
       including any intra-day station or retrograde turn, whose overshoot
       beyond the samples is smaller still -- lies inside the padded arc.
       Padding only shrinks the result, never adds contacts.
    3. Orb: instead of checking only arc endpoint combinations (which would
       miss an interior 0/180 crossing of the separation tent function), the
       orb is bounded exactly over the full interval of possible longitude
       differences (see _orb_bounds), which covers every sample pair and
       everything between them.
    4. Acceptance: worst_orb <= max_orb - safety_deg (0.05 deg).

    Rows reuse cross_aspects' formulas (aspects._orb, settings.ASPECTS without
    minors, aspects._score/_strength). score and strength are computed from
    worst_orb, so they are the guaranteed floor for any birth time; the
    nominal_orb (at the declared/nominal birth instants) is reported alongside.
    """
    from .stability import _Sampler

    windows = {}
    arcs = {}
    for role, day, tz in (("primary", primary_date, primary_tz),
                          ("partner", partner_date, partner_tz)):
        window = timeutil.local_day_window_utc(day, tz)
        start_jd = timeutil.datetime_to_jd_ut(window["start_utc"])
        duration_minutes = (window["end_utc"] - window["start_utc"]).total_seconds() / 60.0
        sampler = _Sampler(
            jd_ut=start_jd, lat=0.0, lon=0.0, house_system="placidus",
            zodiac=zodiac, node_type=node_type, include_points=include_points,
            ayanamsha_name=ayanamsha_name,
        )
        windows[role] = window
        arcs[role] = _body_arcs(sampler, duration_minutes, step_minutes)

    primary_nominal = {k: v["lon"] for k, v in primary_bodies.items()}
    partner_nominal = {k: v["lon"] for k, v in partner_bodies.items()}
    primary_arcs = {k: v for k, v in arcs["primary"].items() if k in primary_nominal}
    partner_arcs = {k: v for k, v in arcs["partner"].items() if k in partner_nominal}

    rows = stable_contacts_from_arcs(
        primary_arcs, partner_arcs, primary_nominal, partner_nominal, safety_deg=safety_deg)
    return {
        "method": DAY_STABLE_METHOD.format(step=step_minutes),
        "safety_margin_deg": safety_deg,
        "sample_step_minutes": step_minutes,
        "windows": {
            "primary": _window_out(windows["primary"]),
            "partner": _window_out(windows["partner"]),
        },
        "aspects": rows,
        "note": DAY_STABLE_NONEMPTY_NOTE if rows else DAY_STABLE_EMPTY_NOTE,
    }
