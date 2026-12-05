"""synastry.day_stable_cross_aspects: contacts valid for every time of day.

All birth data below is invented for testing; it does not describe real people.
"""
import copy
import json
from datetime import datetime, timedelta

import pytest

from app.core import ephemeris, synastry, timeutil
from app.core.aspects import _orb, separation
from app.core.packet import build_packet
from app.core.stability import _Sampler

PRIMARY = {
    "date": "1988-05-14", "time": "12:00:00", "time_accuracy": "unknown",
    "place_label": "Belgrade, Serbia",
}
# Mars(primary) trine Venus(partner), nominal orb ~1 deg
PARTNER_SLOW = {
    "date": "1991-05-03", "time": "12:00:00", "time_accuracy": "unknown",
    "place_label": "New York",
}
# Neptune(primary) trine Moon(partner): in orb at noon, not all day
PARTNER_MOON = {
    "date": "1991-02-01", "time": "12:00:00", "time_accuracy": "unknown",
    "place_label": "New York",
}


def _packet(primary, partner):
    return build_packet({"birth": primary, "synastry": {"enabled": True, "partner": partner}})


def _rows(packet):
    return packet["synastry"]["day_stable_cross_aspects"]["aspects"]


def _find(rows, a, b, kind):
    return next((r for r in rows if (r["primary"], r["partner"], r["type"]) == (a, b, kind)), None)


def _with_accuracy(person, accuracy):
    out = copy.deepcopy(person)
    out["time_accuracy"] = accuracy
    return out


# --- block shape -----------------------------------------------------------

def test_block_shape_and_sorting():
    block = _packet(PRIMARY, PARTNER_SLOW)["synastry"]["day_stable_cross_aspects"]
    assert set(block) == {"method", "safety_margin_deg", "sample_step_minutes",
                          "windows", "aspects", "note"}
    assert block["safety_margin_deg"] == 0.05
    assert 0 < block["sample_step_minutes"] <= 30
    for role, person in (("primary", PRIMARY), ("partner", PARTNER_SLOW)):
        w = block["windows"][role]
        assert set(w) == {"local_date", "timezone", "start_utc", "end_utc"}
        assert w["local_date"] == person["date"]
    keys = {"primary", "partner", "type", "exact_deg", "max_orb", "nominal_orb",
            "worst_orb", "best_orb", "score", "strength"}
    rows = block["aspects"]
    assert rows
    for r in rows:
        assert set(r) == keys
        assert r["best_orb"] <= r["nominal_orb"] + 1e-3 <= r["worst_orb"] + 2e-3
        assert r["worst_orb"] <= r["max_orb"] - 0.05 + 1e-3
        assert r["type"] in {"conjunction", "sextile", "square", "trine", "opposition"}
    scores = [r["score"] for r in rows]
    assert scores == sorted(scores, reverse=True)


# --- required behaviour ----------------------------------------------------

@pytest.mark.parametrize("accuracy", ["unknown", "exact"])
def test_slow_contact_survives_for_unknown_and_exact(accuracy):
    p = _packet(_with_accuracy(PRIMARY, accuracy), _with_accuracy(PARTNER_SLOW, accuracy))
    row = _find(_rows(p), "Mars", "Venus", "trine")
    assert row is not None
    assert row["nominal_orb"] == pytest.approx(1.0, abs=0.25)
    assert row["worst_orb"] <= row["max_orb"] - 0.05


def test_list_is_independent_of_declared_time_accuracy():
    unknown = _rows(_packet(PRIMARY, PARTNER_SLOW))
    exact = _rows(_packet(_with_accuracy(PRIMARY, "exact"), _with_accuracy(PARTNER_SLOW, "exact")))
    strip = lambda rows: [{k: v for k, v in r.items() if k != "nominal_orb"} for r in rows]
    assert strip(unknown) == strip(exact)


def test_moon_contact_in_orb_for_part_of_day_is_excluded():
    p = _packet(PRIMARY, PARTNER_MOON)
    nominal = [c for c in p["synastry"]["cross_aspects"]
               if (c["primary"], c["partner"], c["type"]) == ("Neptune", "Moon", "trine")]
    assert nominal, "fixture must have the contact at the nominal instant"
    assert _find(_rows(p), "Neptune", "Moon", "trine") is None

    # Independent check: with the primary's (near-stationary) Neptune held at
    # its nominal longitude, the partner's Moon alone leaves the orb during
    # the partner's local day.
    neptune = next(b for b in p["natal"]["planets"] if b["name"] == "Neptune")["lon"]
    max_orb = _orb("Neptune", "Moon", "trine")
    w = timeutil.local_day_window_utc(PARTNER_MOON["date"], "America/New_York")
    jd0 = timeutil.datetime_to_jd_ut(w["start_utc"])
    hours = int((w["end_utc"] - w["start_utc"]).total_seconds() // 3600)
    orbs = []
    for h in range(hours + 1):
        moon = ephemeris.compute_bodies(jd0 + h / 24.0, "tropical", "true", [])["Moon"]["lon"]
        orbs.append(abs(separation(neptune, moon) - 120))
    assert min(orbs) <= max_orb
    assert max(orbs) > max_orb


def test_moon_is_not_excluded_by_name():
    """A synthetic Moon arc that is narrow enough must pass."""
    rows = synastry.stable_contacts_from_arcs(
        {"Moon": (100.0, 106.0)}, {"Saturn": (103.0, 103.2)},
        {"Moon": 103.0}, {"Saturn": 103.1},
    )
    assert _find(rows, "Moon", "Saturn", "conjunction") is not None


def test_worst_orb_just_above_threshold_is_excluded():
    max_orb = _orb("Venus", "Mars", "conjunction")  # 7.0
    threshold = max_orb - synastry.DAY_STABLE_SAFETY_DEG
    nominal = {"Venus": 10.0}, {"Mars": 10.0}

    # B fixed at 10; A spans [10, 10 + threshold + eps] -> worst just above
    just_above = synastry.stable_contacts_from_arcs(
        {"Venus": (10.0, 10.0 + threshold + 1e-4)}, {"Mars": (10.0, 10.0)}, *nominal)
    assert _find(just_above, "Venus", "Mars", "conjunction") is None

    at_threshold = synastry.stable_contacts_from_arcs(
        {"Venus": (10.0, 10.0 + threshold - 1e-4)}, {"Mars": (10.0, 10.0)}, *nominal)
    row = _find(at_threshold, "Venus", "Mars", "conjunction")
    assert row is not None
    assert row["worst_orb"] == pytest.approx(threshold, abs=1e-3)

    # Inside the raw orb but inside the safety band -> still excluded
    in_band = synastry.stable_contacts_from_arcs(
        {"Venus": (10.0, 10.0 + max_orb - 0.01)}, {"Mars": (10.0, 10.0)}, *nominal)
    assert _find(in_band, "Venus", "Mars", "conjunction") is None


def test_empty_list_is_valid_and_carries_note():
    rows = synastry.stable_contacts_from_arcs(
        {"Sun": (0.0, 40.0)}, {"Moon": (200.0, 215.0)}, {"Sun": 20.0}, {"Moon": 207.0})
    assert rows == []

    p = _packet(PRIMARY, PARTNER_SLOW)
    block = synastry.day_stable_cross_aspects(
        primary_date=PRIMARY["date"], primary_tz="Europe/Belgrade",
        primary_bodies={b["name"]: b for b in p["natal"]["planets"]},
        partner_date=PARTNER_SLOW["date"], partner_tz="America/New_York",
        partner_bodies={b["name"]: b for b in p["synastry"]["partner"]["planets"]},
        zodiac="tropical", node_type="true", include_points=["chiron", "lilith"],
        ayanamsha_name=None, safety_deg=50.0,
    )
    assert block["aspects"] == []
    assert block["note"] == synastry.DAY_STABLE_EMPTY_NOTE
    assert "approximate birth time" in block["note"]


def test_no_asc_mc_or_house_points_in_any_row():
    for partner in (PARTNER_SLOW, PARTNER_MOON):
        p = _packet(_with_accuracy(PRIMARY, "exact"), _with_accuracy(partner, "exact"))
        # nominal cross_aspects do contain angles for exact times...
        assert any(c["primary"] in ("ASC", "MC") or c["partner"] in ("ASC", "MC")
                   for c in p["synastry"]["cross_aspects"])
        # ...the day-stable field never does
        names = {r["primary"] for r in _rows(p)} | {r["partner"] for r in _rows(p)}
        assert not names & {"ASC", "MC", "DSC", "IC"}
        assert not any(n.startswith("H") and n[1:].isdigit() for n in names)


# --- windows / DST ---------------------------------------------------------

def _hours(window):
    return ((window["end_utc"] - window["start_utc"]) + timedelta(seconds=1)).total_seconds() / 3600


@pytest.mark.parametrize("day, hours, start", [
    ("2024-03-31", 23, "2024-03-30T23:00:00+00:00"),   # spring forward
    ("2024-10-27", 25, "2024-10-26T22:00:00+00:00"),   # fall back
    ("2024-07-15", 24, "2024-07-14T22:00:00+00:00"),
])
def test_belgrade_dst_day_window_length(day, hours, start):
    w = timeutil.local_day_window_utc(day, "Europe/Belgrade")
    assert _hours(w) == hours
    assert w["start_utc"].isoformat() == start


def test_nonexistent_midnight_starts_at_transition():
    # Sao Paulo DST began at 00:00 local on 2018-11-04 (00:00 -> 01:00).
    w = timeutil.local_day_window_utc("2018-11-04", "America/Sao_Paulo")
    assert w["start_utc"].isoformat() == "2018-11-04T03:00:00+00:00"
    assert _hours(w) == 23


def test_dst_window_is_reported_in_packet():
    primary = dict(PRIMARY, date="1990-03-25")  # last Sunday of March 1990
    p = _packet(primary, PARTNER_SLOW)
    w = p["synastry"]["day_stable_cross_aspects"]["windows"]["primary"]
    start = datetime.fromisoformat(w["start_utc"])
    end = datetime.fromisoformat(w["end_utc"])
    assert w["timezone"] == "Europe/Belgrade"
    assert (end - start + timedelta(seconds=1)) == timedelta(hours=23)


# --- conservativeness of the sampled arcs ---------------------------------

def test_padded_arcs_contain_one_minute_sampled_arcs():
    w = timeutil.local_day_window_utc(PARTNER_MOON["date"], "America/New_York")
    jd0 = timeutil.datetime_to_jd_ut(w["start_utc"])
    dur = (w["end_utc"] - w["start_utc"]).total_seconds() / 60.0
    mk = lambda: _Sampler(jd_ut=jd0, lat=0.0, lon=0.0, house_system="placidus",
                          zodiac="tropical", node_type="true",
                          include_points=["chiron", "lilith"], ayanamsha_name=None)
    coarse = synastry._body_arcs(mk(), dur, synastry.DAY_STABLE_STEP_MINUTES)
    fine = synastry._body_arcs(mk(), dur, 1.0)
    for name, (lo, hi) in fine.items():
        clo, chi = coarse[name]
        # same unwrapping origin (first sample), so the reals are comparable
        assert clo <= lo + 1e-9 and hi - 1e-9 <= chi, name


def test_orb_bounds_handles_wrap_and_interior_extrema():
    # differences crossing 0 (mod 360): conjunction worst is at an end, best 0
    best, worst = synastry._orb_bounds(-2.0, 3.0, 0)
    assert best == 0.0 and worst == pytest.approx(3.0)
    # interval spanning 360 behaves like spanning 0
    best, worst = synastry._orb_bounds(358.0, 363.0, 0)
    assert best == 0.0 and worst == pytest.approx(3.0)
    # opposition across 180: interior maximum of separation
    best, worst = synastry._orb_bounds(178.0, 182.0, 180)
    assert best == 0.0 and worst == pytest.approx(2.0)
    # square with interval containing separation peak at 180 -> worst 90
    best, worst = synastry._orb_bounds(170.0, 190.0, 90)
    assert worst == pytest.approx(90.0) and best == pytest.approx(80.0)


# --- validation contract ---------------------------------------------------

def test_existing_flags_unchanged_for_unknown_partner_time():
    primary = _with_accuracy(PRIMARY, "exact")
    p = _packet(primary, PARTNER_SLOW)
    v = p["validation"]
    assert v["synastry_validated"] is False
    assert v["validated_for_interpretation"] is False
    assert "partner birth time unknown: synastry interpretation remains unresolved" in v["reasons"]
    assert v["synastry_day_stable_complete"] is True


def test_day_stable_flag_true_for_both_unknown_and_both_exact():
    assert _packet(PRIMARY, PARTNER_SLOW)["validation"]["synastry_day_stable_complete"] is True
    p = _packet(_with_accuracy(PRIMARY, "exact"), _with_accuracy(PARTNER_SLOW, "exact"))
    assert p["validation"]["synastry_day_stable_complete"] is True
    assert p["validation"]["validated_for_interpretation"] is True


def test_no_synastry_means_no_new_field_or_flag():
    p = build_packet({"birth": PRIMARY})
    assert p["synastry"] is None
    assert "synastry_day_stable_complete" not in p["validation"]
    assert "day_stable" not in json.dumps(p)
    assert set(p["validation"]) == {
        "validated_for_interpretation", "natal_validated", "transits_validated",
        "forecast_validated", "solar_return_validated", "synastry_validated", "reasons",
        "birth_time_qualified_output", "time_dependent_natal_fields_resolved",
    }


def test_no_synastry_packet_is_byte_identical_apart_from_timestamp():
    """Two builds of a no-synastry request serialize identically, and neither
    contains anything from this feature (generated_at is a wall-clock stamp)."""
    a = build_packet({"birth": PRIMARY})
    b = build_packet({"birth": PRIMARY})
    for p in (a, b):
        p["meta"].pop("generated_at")
    assert json.dumps(a, sort_keys=False) == json.dumps(b, sort_keys=False)
