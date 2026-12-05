"""Orchestrator: request dict -> validated chart packet dict.

Pipeline: resolve location -> local->UTC->JD -> natal bodies/houses/aspects ->
derived analysis -> (optional transit snapshot) -> (optional progressions) ->
(optional forecast scan) -> (optional solar return) -> (optional synastry) ->
validation -> meta.
"""
import hashlib
import json
from datetime import datetime, timezone, date

from . import config
from . import (geo, timeutil, ephemeris, aspects, analysis, transits, validate,
               progressions, forecast, solar_return, synastry, chinese_astrology, bazi,
               ayanamsha, calculation_metadata, stability, qualified_output)
from .settings import (CALC_VERSION, SETTINGS_VERSION, ORB_BY_BODY,
                       ASPECT_FACTOR, ASPECTS)


class InputError(ValueError):
    pass


def _resolve_location(birth: dict):
    if birth.get("latitude") is not None and birth.get("longitude") is not None and birth.get("timezone"):
        return float(birth["latitude"]), float(birth["longitude"]), birth["timezone"], birth.get("place_label")
    hit = geo.resolve(birth.get("city") or birth.get("place_label"))
    if hit:
        lat, lon, tz = hit
        return lat, lon, tz, (birth.get("place_label") or birth.get("city"))
    raise InputError(
        "Could not resolve location. Provide latitude+longitude+timezone, "
        "or a city present in the geo table (e.g. 'Belgrade, Serbia')."
    )


def _input_hash(req: dict) -> str:
    blob = json.dumps(req, sort_keys=True, default=str).encode()
    return "sha256:" + hashlib.sha256(blob).hexdigest()[:32]


def _validate_birth_precision(value: dict, *, label: str = "birth") -> tuple[str, float | None]:
    """Enforce the same precision contract for API and direct build_packet callers."""
    accuracy = value.get("time_accuracy", "unknown")
    uncertainty = value.get("time_uncertainty_minutes")
    if accuracy not in {"exact", "approx", "unknown"}:
        raise InputError(f"{label}.time_accuracy must be exact, approx, or unknown")
    if uncertainty is not None:
        try:
            uncertainty = float(uncertainty)
        except (TypeError, ValueError) as e:
            raise InputError(f"{label}.time_uncertainty_minutes must be numeric") from e
        if not 0.0 <= uncertainty <= 180.0:
            raise InputError(f"{label}.time_uncertainty_minutes must be between 0 and 180")

    if accuracy == "exact" and uncertainty not in (None, 0.0):
        raise InputError(f"{label}: exact birth time requires uncertainty 0 or omitted")
    if accuracy == "approx" and (uncertainty is None or uncertainty <= 0.0):
        raise InputError(f"{label}: approximate birth time requires uncertainty > 0 minutes")
    if accuracy == "unknown" and uncertainty is not None:
        raise InputError(f"{label}: unknown birth-time precision must not include a numeric uncertainty")
    return accuracy, uncertainty


def _full_chart(jd, lat, lon, house_system, zodiac, node_type, include_points,
                ayanamsha_name=None):
    """Natal-shaped chart (bodies/houses/angles/own aspects/balances/phase) at
    an arbitrary moment+location. Used for both the primary natal block and
    the synastry partner -- same computation, same shape, just called twice."""
    # One chart is one Swiss state scope. Individual helpers also pin the mode
    # themselves, so direct calls are safe; the outer scope keeps bodies and
    # houses atomic as a chart-level operation.
    with ephemeris.sidereal_scope(zodiac, ayanamsha_name):
        bodies = ephemeris.compute_bodies(
            jd, zodiac, node_type, include_points, ayanamsha_name)
        houses, angles, cusp_lons = ephemeris.compute_houses(
            jd, lat, lon, house_system, zodiac, ayanamsha_name)
    analysis.assign_houses(bodies, cusp_lons)

    asc_point = {"name": "ASC", "lon": angles["asc"]["lon"], "speed": None}
    mc_point = {"name": "MC", "lon": angles["mc"]["lon"], "speed": None}
    aspect_targets = {**bodies, "ASC": asc_point, "MC": mc_point}
    own_aspects = aspects.detect(aspect_targets, include_minors=False)

    el, mo = analysis.balances(bodies)
    phase_name, phase_angle = analysis.lunar_phase(bodies["Sun"]["lon"], bodies["Moon"]["lon"])

    complete = (
        all(p in bodies for p in ["Sun", "Moon", "Mercury", "Venus", "Mars",
                                   "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto"])
        and len(houses) == 12 and "asc" in angles and "mc" in angles
    )

    chart = {
        "chart_ruler": analysis.chart_ruler(angles["asc"]["lon"]),
        "planets": list(bodies.values()),
        "angles": angles,
        "houses": houses,
        "aspects": own_aspects,
        "element_balance": el,
        "modality_balance": mo,
        "lunar_phase": {"name": phase_name, "sun_moon_angle": phase_angle},
        "retrogrades": analysis.retrogrades(bodies),
    }
    return bodies, houses, angles, cusp_lons, chart, complete


def build_packet(req: dict) -> dict:
    birth = req["birth"]
    settings = req.get("settings") or {}
    zodiac = settings.get("zodiac", "tropical")
    house_system = settings.get("house_system", "placidus")
    node_type = settings.get("node_type", "true")
    include_points = settings.get("include_points", ["chiron", "lilith"])
    ayanamsha_name = settings.get("ayanamsha") or ayanamsha.DEFAULT_AYANAMSHA
    # Resolve up front so direct build_packet callers receive the same failure
    # semantics as the API schema. Tropical packets retain the selected/default
    # name only as request context; calculation metadata reports ayanamsha=null.
    ayanamsha.resolve(ayanamsha_name)
    time_accuracy, time_uncertainty_minutes = _validate_birth_precision(birth)
    birth_time_provenance = birth.get("birth_time_provenance", "user_supplied")

    lat, lon, tz, label = _resolve_location(birth)
    try:
        local_iso, utc_iso, offset, dst, jd, birth_time_resolution = timeutil.to_utc_and_jd(
            birth["date"], birth["time"], tz, return_resolution=True)
    except timeutil.NonexistentLocalTimeError as e:
        raise InputError(str(e)) from e

    # --- natal ---
    bodies, houses, angles, cusp_lons, natal, natal_complete = _full_chart(
        jd, lat, lon, house_system, zodiac, node_type, include_points, ayanamsha_name)

    birth_time_stability = stability.compute_birth_time_stability(
        jd_ut=jd, lat=lat, lon=lon, house_system=house_system, zodiac=zodiac,
        node_type=node_type, include_points=include_points, ayanamsha_name=ayanamsha_name,
        time_accuracy=time_accuracy, time_uncertainty_minutes=time_uncertainty_minutes,
        birth_time_provenance=birth_time_provenance,
        civil_time_status=birth_time_resolution["status"],
    )

    # natal points reused by transit/progressions/forecast/solar_return/synastry
    natal_points = {**{k: {"name": k, "lon": v["lon"]} for k, v in bodies.items()},
                    "ASC": {"name": "ASC", "lon": angles["asc"]["lon"]},
                    "MC": {"name": "MC", "lon": angles["mc"]["lon"]}}

    # --- optional transit snapshot ---
    transit_block = None
    t_jd = None
    transit_time_resolution = None
    transit_requested = bool(req.get("transit"))
    transit_complete = False
    if transit_requested:
        t = req["transit"]
        try:
            _, t_utc, _, _, t_jd, transit_time_resolution = timeutil.to_utc_and_jd(
                t["date"], t.get("time", "12:00:00"), t.get("timezone", "UTC"),
                return_resolution=True)
        except timeutil.NonexistentLocalTimeError as e:
            raise InputError(str(e)) from e
        tb = transits.transit_bodies(t_jd, zodiac, ayanamsha_name=ayanamsha_name)
        t2n = transits.transit_to_natal(tb, natal_points)
        from .transits import ORB_POLICY
        transit_complete = len(tb) > 0
        transit_block = {
            "moment_utc": t_utc,
            "orb_policy": ORB_POLICY,
            "planets": list(tb.values()),
            "aspects_to_natal": t2n,
        }

    # --- optional progressions (secondary + solar arc) ---
    prog_block = None
    sec_jd = house_jd = None
    prog_requested = bool(req.get("progressions"))
    prog_complete = False
    if prog_requested:
        p = req["progressions"]
        target_date = p["date"]  # the calendar date to progress TO, e.g. "2026-07-15"
        angle_method = p.get("angle_method", "fast")

        try:
            sec_jd, house_jd, sec_method, sec_bodies, sec_angles, sec_houses = progressions.secondary_positions(
                jd, target_date, birth["date"], zodiac, lat, lon, house_system,
                angle_method=angle_method, birth_time=birth["time"], tz=tz,
                ayanamsha_name=ayanamsha_name)
        except timeutil.NonexistentLocalTimeError as e:
            raise InputError(str(e)) from e
        sec_directed = {**{k: {"name": k, "lon": v["lon"]} for k, v in sec_bodies.items()},
                        "ASC": {"name": "ASC", "lon": sec_angles["asc"]["lon"]},
                        "MC": {"name": "MC", "lon": sec_angles["mc"]["lon"]}}
        sec_aspects = progressions.directed_to_natal(sec_directed, natal_points, "secondary")

        # solar arc: the arc the progressed Sun has moved since birth
        arc = (sec_bodies["Sun"]["lon"] - bodies["Sun"]["lon"]) % 360
        sa_bodies, sa_angles = progressions.solar_arc_positions(bodies, angles, arc)
        sa_directed = {**{k: {"name": k, "lon": v["lon"]} for k, v in sa_bodies.items()},
                      "ASC": {"name": "ASC", "lon": sa_angles["asc"]["lon"]},
                      "MC": {"name": "MC", "lon": sa_angles["mc"]["lon"]}}
        sa_aspects = progressions.directed_to_natal(sa_directed, natal_points, "solar_arc")

        prog_complete = bool(sec_bodies) and bool(sa_bodies)
        prog_block = {
            "target_date": target_date,
            "angle_method": angle_method,
            "secondary": {
                "method": sec_method,
                "progressed_julian_day_ut": round(sec_jd, 7),
                "house_julian_day_ut": round(house_jd, 7),
                "planets": list(sec_bodies.values()),
                "angles": sec_angles,
                "houses": sec_houses,
                "aspects_to_natal": sec_aspects,
            },
            "solar_arc": {
                "method": "every natal point shifted by the secondary-progressed Sun's arc; "
                          "directed positions only, no houses of their own",
                "arc_degrees": round(arc, 6),
                "directed_planets": list(sa_bodies.values()),
                "directed_angles": sa_angles,
                "aspects_to_natal": sa_aspects,
            },
        }

    # --- optional forecast scan (Phase 3: exact transit-to-natal hits,
    # outer-planet stations, and eclipses, over a date range) ---
    forecast_block = None
    f_jd0 = f_jd1 = None
    forecast_requested = bool((req.get("forecast") or {}).get("enabled"))
    forecast_complete = False
    if forecast_requested:
        f = req["forecast"]
        start = date.fromisoformat(f.get("start_date") or datetime.now(timezone.utc).date().isoformat())
        end = (date.fromisoformat(f["end_date"]) if f.get("end_date")
               else timeutil.add_months(start, f.get("months", 12)))
        f_jd0 = timeutil.date_to_jd_ut0(start)
        f_jd1 = timeutil.date_to_jd_ut0(end)

        f_movers = transits.resolve_forecast_movers(f)
        forecast_block = forecast.scan(
            natal_points, f_jd0, f_jd1, zodiac, movers=f_movers,
            ayanamsha_name=ayanamsha_name)
        forecast_complete = bool(forecast_block)

    # --- optional solar return (Phase 4: full chart for the year's Sun-return
    # moment, natal location by default, relocatable on request) ---
    sr_block = None
    sr_jd = None
    sr_requested = bool(req.get("solar_return"))
    sr_complete = False
    sr_relocated = False
    sr_lat = sr_lon = None
    if sr_requested:
        sr = req["solar_return"]
        sr_lat, sr_lon, sr_tz = lat, lon, tz
        if sr.get("latitude") is not None and sr.get("longitude") is not None:
            sr_lat, sr_lon = float(sr["latitude"]), float(sr["longitude"])
            sr_tz = sr.get("timezone") or tz
            sr_relocated = True
        elif sr.get("city"):
            hit = geo.resolve(sr["city"])
            if not hit:
                raise InputError(
                    f"solar_return.city '{sr['city']}' not found in the geo table; "
                    "provide solar_return.latitude + solar_return.longitude instead.")
            sr_lat, sr_lon, sr_tz = hit
            sr_relocated = True
        sr_house_system = sr.get("house_system") or house_system

        sr_flag = ephemeris.base_flag(zodiac)
        sr_jd = solar_return.find_return_jd(
            bodies["Sun"]["lon"], sr["year"], sr_flag, zodiac, ayanamsha_name)

        sr_bodies, sr_houses, sr_angles, sr_cusp_lons, sr_chart, _ = _full_chart(
            sr_jd, sr_lat, sr_lon, sr_house_system, zodiac, node_type, include_points,
            ayanamsha_name)

        sr_points = {**{k: {"name": k, "lon": v["lon"]} for k, v in sr_bodies.items()},
                    "ASC": {"name": "ASC", "lon": sr_angles["asc"]["lon"]},
                    "MC": {"name": "MC", "lon": sr_angles["mc"]["lon"]}}
        sr_to_natal = solar_return.aspects_to_natal(sr_points, natal_points)

        sr_complete = True
        sr_block = {
            "year": sr["year"],
            "moment_utc": timeutil.jd_to_utc_iso(sr_jd),
            "julian_day_ut": round(sr_jd, 7),
            "location": {"latitude": sr_lat, "longitude": sr_lon, "timezone": sr_tz,
                        "relocated": sr_relocated},
            "house_system": sr_house_system,
            **sr_chart,
            "aspects_to_natal": sr_to_natal,
            "orb_used": solar_return.SR_ORB,
        }

    # --- optional synastry (Phase 4: second chart compared against primary,
    # plus optional composite/midpoint chart) ---
    synastry_block = None
    synastry_requested = bool((req.get("synastry") or {}).get("enabled"))
    synastry_complete = False
    p_time_accuracy = None
    partner_time_resolution = None
    partner_birth_time_stability = None
    day_stable_complete = False
    if synastry_requested:
        syn = req["synastry"]
        partner = syn["partner"]
        p_time_accuracy, p_time_uncertainty_minutes = _validate_birth_precision(
            partner, label="synastry.partner")
        p_birth_time_provenance = partner.get("birth_time_provenance", "user_supplied")

        p_lat, p_lon, p_tz, p_label = _resolve_location(partner)
        try:
            p_local_iso, p_utc_iso, p_offset, p_dst, p_jd, partner_time_resolution = timeutil.to_utc_and_jd(
                partner["date"], partner["time"], p_tz, return_resolution=True)
        except timeutil.NonexistentLocalTimeError as e:
            raise InputError(str(e)) from e

        p_bodies, p_houses, p_angles, p_cusp_lons, partner_natal, p_natal_complete = _full_chart(
            p_jd, p_lat, p_lon, house_system, zodiac, node_type, include_points,
            ayanamsha_name)
        partner_birth_time_stability = stability.compute_birth_time_stability(
            jd_ut=p_jd, lat=p_lat, lon=p_lon, house_system=house_system, zodiac=zodiac,
            node_type=node_type, include_points=include_points, ayanamsha_name=ayanamsha_name,
            time_accuracy=p_time_accuracy, time_uncertainty_minutes=p_time_uncertainty_minutes,
            birth_time_provenance=p_birth_time_provenance,
            civil_time_status=partner_time_resolution["status"],
        )
        p_declared_uncertainty = (
            0.0 if p_time_accuracy == "exact" and p_time_uncertainty_minutes is None
            else (None if p_time_accuracy == "unknown" else p_time_uncertainty_minutes)
        )
        partner_natal["birth"] = {
            "local": p_local_iso, "utc": p_utc_iso, "utc_offset": p_offset, "dst_active": p_dst,
            "julian_day_ut": round(p_jd, 7),
            "latitude": p_lat, "longitude": p_lon, "timezone": p_tz, "place_label": p_label,
            "time_accuracy": p_time_accuracy,
            "time_uncertainty_minutes": p_time_uncertainty_minutes,
            "birth_time_provenance": p_birth_time_provenance,
            "birth_time_precision": {
                "accuracy": p_time_accuracy,
                "uncertainty_minutes": p_declared_uncertainty,
            },
            "civil_time_status": partner_time_resolution["status"],
        }

        partner_points = {**{k: {"name": k, "lon": v["lon"]} for k, v in p_bodies.items()},
                          "ASC": {"name": "ASC", "lon": p_angles["asc"]["lon"]},
                          "MC": {"name": "MC", "lon": p_angles["mc"]["lon"]}}

        cross = synastry.cross_aspects(natal_points, partner_points)

        overlay = None
        if syn.get("house_overlay", True):
            overlay = {
                "primary_planets_in_partner_houses": synastry.house_overlay(natal_points, p_cusp_lons),
                "partner_planets_in_primary_houses": synastry.house_overlay(partner_points, cusp_lons),
            }

        composite_block = None
        if syn.get("include_composite", True):
            comp_bodies = synastry.composite_bodies(bodies, p_bodies)
            comp_angles = synastry.composite_angles(angles, p_angles)
            comp_houses = synastry.composite_houses(
                cusp_lons,
                p_cusp_lons,
                house_system=house_system,
                composite_asc_lon=comp_angles["asc"]["lon"],
            )

            comp_asc_point = {"name": "ASC", "lon": comp_angles["asc"]["lon"], "speed": None}
            comp_mc_point = {"name": "MC", "lon": comp_angles["mc"]["lon"], "speed": None}
            comp_targets = {**comp_bodies, "ASC": comp_asc_point, "MC": comp_mc_point}
            comp_aspects = aspects.detect(comp_targets, include_minors=False)

            composite_method = (
                "midpoint (near arc); planets and angles midpointed; Whole Sign houses "
                "rebuilt from the composite Ascendant sign -- not Davison, no synthetic time/place"
                if house_system == "whole_sign"
                else "midpoint (near arc); planets, angles, and house cusps each "
                     "independently midpointed -- not Davison, no synthetic time/place"
            )
            composite_block = {
                "method": composite_method,
                "planets": list(comp_bodies.values()),
                "angles": comp_angles,
                "houses": comp_houses,
                "aspects": comp_aspects,
            }

        # Additive, birth-time-independent contacts: whole local birth day of
        # both people, regardless of time_accuracy. Never feeds the existing
        # validation gates; it has its own synastry_day_stable_complete flag.
        day_stable = synastry.day_stable_cross_aspects(
            primary_date=birth["date"], primary_tz=tz, primary_bodies=bodies,
            partner_date=partner["date"], partner_tz=p_tz, partner_bodies=p_bodies,
            zodiac=zodiac, node_type=node_type, include_points=include_points,
            ayanamsha_name=ayanamsha_name,
        )
        day_stable_complete = bool(natal_complete and p_natal_complete
                                   and day_stable["windows"]["primary"]["start_utc"]
                                   and day_stable["windows"]["partner"]["start_utc"])

        synastry_complete = True
        synastry_block = {
            "partner": partner_natal,
            "partner_birth_time_stability": partner_birth_time_stability,
            "cross_aspects": cross,
            "house_overlay": overlay,
            "composite": composite_block,
            "day_stable_cross_aspects": day_stable,
        }

    # --- optional Chinese astrology (year pillar, basic v1) ---
    chinese_block = None
    chinese_requested = bool(req.get("include_chinese_astrology"))
    if chinese_requested:
        try:
            chinese_block = chinese_astrology.calculate_chinese_astrology(birth["date"])
        except Exception as e:  # noqa: BLE001 — must not break natal packet
            chinese_block = {
                "system": "chinese_zodiac_basic",
                "calendar_method": "gregorian_year_approximation",
                "warnings": [chinese_astrology.YEAR_BOUNDARY_WARNING],
                "error": str(e),
            }

    # --- optional BaZi Four Pillars (new module; legacy chinese_astrology stays unchanged) ---
    bazi_block = None
    bazi_requested = bool((req.get("bazi") or {}).get("enabled"))
    bazi_complete = False
    if bazi_requested:
        bz = req["bazi"]
        bazi_cfg = bazi.BaziConfig(
            hour_pillar_time_basis=bz.get("hour_pillar_time_basis", "local_mean_solar_time"),
            late_zi_advances_day=bool(bz.get("late_zi_advances_day", False)),
            gender=bz.get("gender", "unspecified"),
        )
        # pyswisseph is process-global and not thread-safe. Reuse the existing
        # Astraeus Swiss lock so BaZi solar-term/EoT calls cannot race western calculations.
        with ephemeris._LOCK:
            ephemeris.init()
            bazi_block = bazi.compute_bazi(
                birth["date"], birth["time"], tz, lon, config=bazi_cfg
            )
        bazi_complete = bool(bazi_block and len(bazi_block.get("four_pillars", [])) == 4)

    vflags = validate.build(natal_complete, time_accuracy,
                            transit_requested, transit_complete,
                            forecast_requested, forecast_complete,
                            sr_requested, sr_complete,
                            synastry_requested, synastry_complete)
    nominal_status = birth_time_stability.get("nominal_field_status", {})
    assessed = bool(nominal_status.get("declared_uncertainty_assessed"))
    unstable_for_declared = nominal_status.get("unstable_fields")
    vflags["birth_time_qualified_output"] = True
    vflags["time_dependent_natal_fields_resolved"] = (
        None if not assessed else not bool(unstable_for_declared)
    )
    if birth_time_resolution["status"] == "ambiguous":
        vflags["natal_validated"] = False
        vflags["validated_for_interpretation"] = False
        reason = "birth local time is ambiguous: the UTC birth instant is unresolved"
        if reason not in vflags["reasons"]:
            vflags["reasons"].append(reason)
    if synastry_requested and partner_birth_time_stability is not None:
        p_status = partner_birth_time_stability.get("nominal_field_status", {})
        p_assessed = bool(p_status.get("declared_uncertainty_assessed"))
        p_unstable = p_status.get("unstable_fields")
        vflags["partner_time_dependent_fields_resolved"] = (
            None if not p_assessed else not bool(p_unstable)
        )
        if p_time_accuracy == "unknown" or (partner_time_resolution and partner_time_resolution["status"] == "ambiguous"):
            vflags["synastry_validated"] = False
            vflags["validated_for_interpretation"] = False
            reason = (
                "partner birth local time is ambiguous: synastry birth instant remains unresolved"
                if partner_time_resolution and partner_time_resolution["status"] == "ambiguous"
                else "partner birth time unknown: synastry interpretation remains unresolved"
            )
            if reason not in vflags["reasons"]:
                vflags["reasons"].append(reason)
    if synastry_requested:
        # Narrow, separate gate for synastry.day_stable_cross_aspects only.
        # Deliberately independent of time_accuracy and of
        # validated_for_interpretation / synastry_validated.
        vflags["synastry_day_stable_complete"] = day_stable_complete
    if chinese_requested:
        ca_valid, ca_reasons = validate.check_chinese_astrology(chinese_block)
        vflags["chinese_astrology_validated"] = ca_valid
        if ca_reasons:
            vflags["reasons"].extend(ca_reasons)
    if bazi_requested:
        vflags["bazi_validated"] = bazi_complete
    if prog_requested:
        vflags["progressions_validated"] = prog_complete
        if not prog_complete:
            vflags["reasons"].append("progressions requested but failed to compute")
            vflags["validated_for_interpretation"] = False

    warnings = []
    if birth_time_resolution["status"] == "ambiguous":
        offsets = " / ".join(c["offset_str"] for c in birth_time_resolution["candidates"])
        warnings.append(
            f"Birth local time is ambiguous in {tz}: {birth['date']} {birth['time']} occurs twice "
            f"with UTC offsets {offsets}. The packet uses the first occurrence only as a nominal "
            "calculation; the birth instant remains unresolved."
        )
    if transit_time_resolution and transit_time_resolution["status"] == "ambiguous":
        t = req["transit"]
        t_tz = t.get("timezone", "UTC")
        offsets = " / ".join(c["offset_str"] for c in transit_time_resolution["candidates"])
        warnings.append(
            f"Transit local time is ambiguous in {t_tz}: {t['date']} {t.get('time', '12:00:00')} "
            f"occurs twice with UTC offsets {offsets}. The packet currently uses the first occurrence."
        )
    if partner_time_resolution and partner_time_resolution["status"] == "ambiguous":
        offsets = " / ".join(c["offset_str"] for c in partner_time_resolution["candidates"])
        warnings.append(
            f"Partner birth local time is ambiguous in {p_tz}: {partner['date']} {partner['time']} "
            f"occurs twice with UTC offsets {offsets}. The partner chart uses the first occurrence "
            "only as a nominal calculation."
        )
    if bazi_requested and bazi_complete and bazi_block.get("hour_pillar_sensitivity", {}).get("school_dependent"):
        warnings.append(
            "BaZi hour pillar is convention-sensitive for this birth; selected time basis and alternatives "
            "are reported in bazi.hour_pillar_sensitivity."
        )
    if config.EPHE_MODE == "moshier":
        warnings.append("Moshier model in use: reduced precision and Chiron unavailable. "
                        "Run scripts/fetch_ephe.py for full Swiss-Ephemeris accuracy.")
    if time_accuracy == "approx":
        if time_uncertainty_minutes is None:
            # Preserve the legacy warning verbatim for old clients that send
            # time_accuracy=approx without the new numeric companion.
            warnings.append("Birth time marked approximate: ASC, MC, houses and Moon degree may shift.")
        else:
            warnings.append(
                f"Birth time marked approximate (±{time_uncertainty_minutes:g} min): use "
                "birth_time_stability for ASC/MC, chart-ruler, angle-aspect, house-cusp "
                "and natal house-placement sensitivity."
            )
    unstable_nominal = birth_time_stability.get("nominal_field_status", {}).get("unstable_fields")
    if unstable_nominal:
        paths = [item["path"] for item in unstable_nominal]
        preview = ", ".join(paths[:5])
        suffix = f" (+{len(paths) - 5} more)" if len(paths) > 5 else ""
        warnings.append(
            f"Declared birth-time uncertainty makes {len(paths)} natal field(s) non-unique: "
            f"{preview}{suffix}. Stage-3 qualified output sets unresolved scalar values to null "
            "and exposes nominal/candidate/range metadata instead."
        )
    if time_accuracy == "unknown":
        warnings.append(
            "Birth-time precision is unknown. Time-dependent natal fields are emitted as "
            "qualified/unresolved values, but planetary longitude stability is not yet sampled; "
            "validated_for_interpretation therefore remains false until a bounded precision is declared."
        )

    prog_angle_method = (req.get("progressions") or {}).get("angle_method", "fast")
    if prog_requested and prog_angle_method == "fast":
        warnings.append("Progressed angles (MC/ASC) use the conventional fast method "
                        "(progressed JD through natal coordinates), not 'real' progressed GMT. "
                        "Most progressed-planet aspects are unaffected; only progressed-angle "
                        "house/aspect precision differs slightly between conventions.")
    if forecast_requested:
        f_movers = transits.resolve_forecast_movers(req.get("forecast") or {})
        if set(f_movers) == set(transits.FORECAST_MOVERS):
            warnings.append("Forecast scans outer-planet movers only (Jupiter-Pluto); "
                            "Moon, Sun, Mercury, Venus, Mars are excluded by design "
                            "(see transits.FORECAST_MOVERS).")
        elif req.get("forecast", {}).get("include_inner"):
            warnings.append("Forecast includes Sun and Mars in addition to Jupiter-Pluto; "
                            "Moon, Mercury, and Venus remain excluded (too many hits).")
        elif req.get("forecast", {}).get("movers"):
            warnings.append(f"Forecast uses custom mover list: {', '.join(f_movers)}.")
    if sr_requested and sr_relocated:
        warnings.append(f"Solar return cast for relocated coordinates "
                        f"({sr_lat:.4f}, {sr_lon:.4f}), not the natal location.")
    if synastry_requested and p_time_accuracy in ("approx", "unknown"):
        warnings.append(
            f"Partner birth time marked {p_time_accuracy}: partner angle/house fields are qualified. "
            "House overlay and midpoint composite are suppressed unless both birth-time geometries are resolved."
        )

    # --- additive calculation/audit metadata ---
    extra_epochs = {}
    if t_jd is not None:
        extra_epochs["transit"] = t_jd
    if sec_jd is not None:
        extra_epochs["progressed_planets"] = sec_jd
    if house_jd is not None:
        extra_epochs["progressed_houses"] = house_jd
    if sr_jd is not None:
        extra_epochs["solar_return"] = sr_jd
    if f_jd0 is not None:
        extra_epochs["forecast_start"] = f_jd0
    if f_jd1 is not None:
        extra_epochs["forecast_end"] = f_jd1

    natal_orb_policy = {
        "aspects": ASPECTS,
        "orb_by_body": ORB_BY_BODY,
        "aspect_factor": ASPECT_FACTOR,
    }
    calculation_block = calculation_metadata.build_calculation_block(
        calc_version=CALC_VERSION,
        settings_version=SETTINGS_VERSION,
        ephemeris_mode=config.EPHE_MODE,
        tzdata_version=timeutil.tzdata_version(),
        jd_ut=jd,
        zodiac=zodiac,
        ayanamsha=ayanamsha_name,
        house_system=house_system,
        node_type=node_type,
        include_points=include_points,
        latitude=lat, longitude=lon, timezone=tz,
        aspect_orb_policy=natal_orb_policy,
        transit_orb_policy=transits.ORB_POLICY,
        extra_epochs=extra_epochs or None,
    )

    natal_output = qualified_output.qualify_natal(natal, birth_time_stability)
    transit_output = qualified_output.protect_transit_block(transit_block, birth_time_stability)
    progressions_output = qualified_output.protect_progressions_block(prog_block, birth_time_stability)
    forecast_output = qualified_output.protect_forecast_block(forecast_block, birth_time_stability)
    solar_return_output = qualified_output.protect_solar_return_block(sr_block, birth_time_stability)
    synastry_output = synastry_block
    if synastry_output is not None and partner_birth_time_stability is not None:
        synastry_output = dict(synastry_output)
        synastry_output["partner"] = qualified_output.qualify_natal(
            partner_natal, partner_birth_time_stability)
        synastry_output = qualified_output.protect_synastry_block(
            synastry_output, birth_time_stability, partner_birth_time_stability)

    return {
        "meta": {
            "calc_version": CALC_VERSION,
            "settings_version": SETTINGS_VERSION,
            "ephemeris": config.EPHE_MODE,
            "tzdata_version": timeutil.tzdata_version(),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "input_hash": _input_hash(req),
            "output_contract_version": "qualified_birth_time_v1",
        },
        "validation": vflags,
        "calculation": calculation_block,
        "birth": {
            "local": local_iso, "utc": utc_iso, "utc_offset": offset, "dst_active": dst,
            "julian_day_ut": round(jd, 7),
            "latitude": lat, "longitude": lon, "timezone": tz, "place_label": label,
            "time_accuracy": time_accuracy,
            "time_uncertainty_minutes": time_uncertainty_minutes,
            "birth_time_provenance": birth_time_provenance,
            "birth_time_precision": {
                "accuracy": time_accuracy,
                "uncertainty_minutes": birth_time_stability["birth_time_precision"]["declared_uncertainty_minutes"],
            },
            "civil_time_status": birth_time_resolution["status"],
        },
        "settings": {
            "zodiac": zodiac, "ayanamsha": ayanamsha_name, "house_system": house_system,
            "node_type": node_type, "include_points": list(include_points),
        },
        "birth_time_stability": birth_time_stability,
        "natal": natal_output,
        "transits": transit_output,
        "progressions": progressions_output,
        "forecast": forecast_output,
        "solar_return": solar_return_output,
        "synastry": synastry_output,
        "chinese_astrology": chinese_block,
        **({"bazi": bazi_block} if bazi_requested else {}),
        "warnings": warnings,
    }
