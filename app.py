import json, os, uuid
from datetime import datetime, timezone, timedelta
from flask import Flask, request, redirect, url_for, render_template, abort
import psycopg2, psycopg2.extras
from zoneinfo import ZoneInfo

app = Flask(__name__)

@app.after_request
def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp
TZ = os.environ.get("TZ", "America/Los_Angeles")
KM_MI = 1.60934
M_FT = 3.28084
BAR_PSI = 14.5038
# Wh per rated mile used for drive energy / Wh-mi display. Set RATED_WH_MI to
# your car's rated consumption (e.g. ~245 for a Model Y Long Range).
# Efficiency % itself is constant-free.
DRIVE_WH = float(os.environ.get("RATED_WH_MI", "245"))
# $/kWh used to price drive/charge energy (your home electricity rate).
HOME_RATE = float(os.environ.get("ELECTRICITY_RATE", "0.12"))
# Public URL of your TeslaMate web UI (used for a "Geofences editor" link).
TESLAMATE_URL = os.environ.get("TESLAMATE_URL", "http://localhost:4000").rstrip("/")
MPGE_KWH = 33.705  # kWh per gallon-equivalent (EPA)
DATA_DIR = os.environ.get("DATA_DIR", "/data")
TIRES_FILE = os.path.join(DATA_DIR, "tires.json")

def db():
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "teslamate-database-1"),
        dbname=os.environ.get("DB_NAME", "teslamate"),
        user=os.environ.get("DB_USER", "teslamate_ui"),
        password=os.environ["UI_DB_PASSWORD"],
        cursor_factory=psycopg2.extras.RealDictCursor)

def q(sql, args=(), one=False):
    with db() as c, c.cursor() as cur:
        cur.execute(sql, args)
        rows = cur.fetchall()
    return rows[0] if one and rows else (rows if not one else None)

def loc_name(geofence, addr_name, road, city, display):
    if geofence: return geofence
    parts = [p for p in [addr_name or road, city] if p]
    if parts: return ", ".join(parts)
    if display: return ", ".join(display.split(", ")[:2])
    return "Unknown location"

DRIVE_COLS = """SELECT
  d.id, (d.start_date AT TIME ZONE 'UTC' AT TIME ZONE '{tz}') AS start_local,
  (d.end_date AT TIME ZONE 'UTC' AT TIME ZONE '{tz}') AS end_local,
  d.distance/%(km)s AS miles, d.duration_min, d.outside_temp_avg, d.inside_temp_avg,
  d.speed_max/%(km)s AS mph_max,
  d.distance / nullif(d.start_rated_range_km - d.end_rated_range_km, 0) * 100 AS eff_pct,
  (d.start_rated_range_km - d.end_rated_range_km)/%(km)s AS rated_mi,
  (d.start_rated_range_km - d.end_rated_range_km) * %(wh)s / nullif(d.distance,0) AS wh_mi,
  (d.start_rated_range_km - d.end_rated_range_km) / %(km)s * %(wh)s / 1000.0 AS kwh,
  d.start_km/%(km)s AS odo_start, d.end_km/%(km)s AS odo_end,
  d.start_rated_range_km AS r_start, d.end_rated_range_km AS r_end,
  d.start_rated_range_km / %(fullr)s * 100 AS socf_start,
  d.end_rated_range_km / %(fullr)s * 100 AS socf_end,
  (d.ascent - d.descent) * %(ft)s AS elev_ft,
  CASE WHEN d.duration_min > 0 THEN (d.distance/%(km)s) / (d.duration_min/60.0) END AS mph_avg,
  sp.battery_level AS soc_start, ep.battery_level AS soc_end,
  sg.name AS s_geo, sa.name AS s_aname, sa.road AS s_road, sa.city AS s_city, sa.display_name AS s_disp,
  eg.name AS e_geo, ea.name AS e_aname, ea.road AS e_road, ea.city AS e_city, ea.display_name AS e_disp
""".replace("{tz}", TZ)

DRIVE_FROM = """
  FROM drives d
  LEFT JOIN positions sp ON sp.id = d.start_position_id
  LEFT JOIN positions ep ON ep.id = d.end_position_id
  LEFT JOIN geofences sg ON sg.id = d.start_geofence_id
  LEFT JOIN geofences eg ON eg.id = d.end_geofence_id
  LEFT JOIN addresses sa ON sa.id = d.start_address_id
  LEFT JOIN addresses ea ON ea.id = d.end_address_id
"""
def dparams():
    return {"km": KM_MI, "wh": DRIVE_WH, "ft": M_FT, "fullr": full_range_km()}
DPARAMS = dparams

def drive_row(r):
    r = dict(r)
    r["from"] = loc_name(r.pop("s_geo"), r.pop("s_aname"), r.pop("s_road"), r.pop("s_city"), r.pop("s_disp"))
    r["to"] = loc_name(r.pop("e_geo"), r.pop("e_aname"), r.pop("e_road"), r.pop("e_city"), r.pop("e_disp"))
    r["soc_used"] = None
    r["socf_used"] = None
    if r.get("soc_start") is not None and r.get("soc_end") is not None:
        r["soc_used"] = r["soc_start"] - r["soc_end"]
    if r.get("socf_start") is not None and r.get("socf_end") is not None:
        r["socf_used"] = float(r["socf_start"]) - float(r["socf_end"])
    r["cost_est"] = None
    r["mpge"] = None
    if r.get("kwh"):
        r["cost_est"] = float(r["kwh"]) * HOME_RATE
        if float(r["kwh"]) > 0 and r.get("miles"):
            r["mpge"] = float(r["miles"]) / float(r["kwh"]) * MPGE_KWH
    return r

def enrich_drives(rows):
    """Add avg fan speed and avg tire pressure (psi) per drive from positions."""
    ids = [r["id"] for r in rows]
    if not ids: return rows
    agg = q("""SELECT drive_id, avg(fan_status) fan,
                      avg((tpms_pressure_fl+tpms_pressure_fr+tpms_pressure_rl+tpms_pressure_rr)/4.0) * %(psi)s tpms
               FROM positions WHERE drive_id = ANY(%(ids)s) GROUP BY drive_id""",
            {"psi": BAR_PSI, "ids": ids})
    m = {a["drive_id"]: a for a in agg}
    for r in rows:
        a = m.get(r["id"], {})
        r["fan_avg"] = a.get("fan"); r["tpms_avg"] = a.get("tpms")
    return rows

CHARGE_SQL = """
  SELECT cp.id, (cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE '{tz}') AS start_local,
    (cp.end_date AT TIME ZONE 'UTC' AT TIME ZONE '{tz}') AS end_local,
    cp.duration_min, cp.charge_energy_added AS kwh_added, cp.charge_energy_used AS kwh_used,
    CASE WHEN cp.charge_energy_used > 0 THEN cp.charge_energy_added / cp.charge_energy_used * 100 END AS eff_pct,
    (cp.end_rated_range_km - cp.start_rated_range_km)/%(km)s AS rated_mi_added,
    cp.start_rated_range_km AS r_start, cp.end_rated_range_km AS r_end,
    cp.start_battery_level AS soc_start, cp.end_battery_level AS soc_end, cp.cost, cp.outside_temp_avg,
    p.odometer/%(km)s AS odo_mi,
    g.name AS geo, a.name AS aname, a.road, a.city, a.display_name AS disp,
    EXISTS(SELECT 1 FROM charges c WHERE c.charging_process_id=cp.id AND c.fast_charger_present) AS is_dc,
    (SELECT c.fast_charger_type FROM charges c WHERE c.charging_process_id=cp.id AND c.fast_charger_present LIMIT 1) AS fc_type,
    (SELECT c.fast_charger_brand FROM charges c WHERE c.charging_process_id=cp.id AND c.fast_charger_present LIMIT 1) AS fc_brand,
    (SELECT max(c.charger_power) FROM charges c WHERE c.charging_process_id=cp.id) AS kw_max,
    (SELECT avg(c.charger_voltage) FROM charges c WHERE c.charging_process_id=cp.id AND c.charger_voltage > 100) AS v_avg,
    (SELECT max(c.charger_voltage) FROM charges c WHERE c.charging_process_id=cp.id) AS v_max,
    (SELECT avg(c.charger_actual_current) FROM charges c WHERE c.charging_process_id=cp.id AND c.charger_actual_current > 0) AS a_avg,
    (SELECT max(c.charger_actual_current) FROM charges c WHERE c.charging_process_id=cp.id) AS a_max
  FROM charging_processes cp
  LEFT JOIN positions p ON p.id = cp.position_id
  LEFT JOIN geofences g ON g.id = cp.geofence_id
  LEFT JOIN addresses a ON a.id = cp.address_id
""".replace("{tz}", TZ)
CPARAMS = {"km": KM_MI}

def charge_row(r):
    r = dict(r)
    # 27 imported sessions carry a bogus "used" smaller than "added" (import artifact);
    # an efficiency over 100% is impossible, so hide both figures for those rows.
    if r.get("eff_pct") is not None and float(r["eff_pct"]) > 100.5:
        r["eff_pct"] = None
        r["kwh_used"] = None
    r["where"] = loc_name(r.pop("geo"), r.pop("aname"), r.pop("road"), r.pop("city"), r.pop("disp"))
    if r["is_dc"]:
        r["kind"] = "Supercharger" if (r.get("fc_brand") == "Tesla" or r.get("fc_type") == "Supercharger") else "DC Fast"
    else:
        r["kind"] = "AC"
    if not r.get("kw_max") and r.get("v_max") and r.get("a_max"):
        r["kw_max"] = float(r["v_max"]) * float(r["a_max"]) / 1000.0  # imported sessions: estimate from V x A
    return r

_full_range_cache = {}
def full_range_km():
    """Estimated rated range at 100% SoC (km). Anchored on charging processes:
    their end rated range / end SoC is on TeslaFi's scale in every month
    (drives/positions start samples from the import are offset ~5%)."""
    import time as _t
    if "v" not in _full_range_cache or _t.time() - _full_range_cache.get("t", 0) > 86400:
        r = q("""SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY end_rated_range_km / ((end_battery_level + 0.5)/100.0)) AS fr
                 FROM charging_processes
                 WHERE end_battery_level >= 70 AND end_rated_range_km > 0
                   AND start_date > now() - interval '120 days'""", one=True)
        _full_range_cache["v"] = float(r["fr"]) if r and r["fr"] else 444.0
        _full_range_cache["t"] = _t.time()
    return _full_range_cache["v"]

def svg_series(series, width=1040, height=190, xdomain=None):
    """series: list of (label, color, [(x_epoch, y), ...], unit_fmt). Static chart WITH axes
    (gridlines, y tick labels, x time labels) — used on the print view."""
    series = [(l, c, [(float(x), float(y) if y is not None else None) for x, y in pts], f)
              for l, c, pts, f in series]
    allx = [p[0] for s in series for p in s[2]]
    ally = [p[1] for s in series for p in s[2] if p[1] is not None]
    if not allx or not ally: return ""
    x0, x1 = (float(xdomain[0]), float(xdomain[1])) if xdomain else (min(allx), max(allx))
    y0, y1 = min(ally), max(ally)
    if x1 == x0: x1 = x0 + 1
    pad = (y1 - y0) * 0.08 or 1
    y0, y1 = y0 - pad, y1 + pad
    L, R, T, B = 46, 10, 8, 20
    iw, ih = width - L - R, height - T - B
    fmt0 = series[0][3]
    span_days = (x1 - x0) / 86400.0
    def xlab(v):
        dt = datetime.fromtimestamp(v, ZoneInfo("UTC")).astimezone(ZoneInfo(TZ))
        return dt.strftime("%b %d") if span_days > 2 else dt.strftime("%I:%M %p")
    out = [f'<svg viewBox="0 0 {width} {height}" style="width:100%;height:auto;background:var(--surface2);border:1px solid var(--border);border-radius:10px">']
    for i in range(5):
        v = y0 + (y1 - y0) * i / 4
        py = T + ih - (v - y0) / (y1 - y0) * ih
        out.append(f'<line x1="{L}" y1="{py:.0f}" x2="{width-R}" y2="{py:.0f}" stroke="var(--border)" stroke-width="1"/>')
        out.append(f'<text x="{L-5}" y="{py+3:.0f}" font-size="10" fill="var(--muted)" text-anchor="end">{fmt0(v)}</text>')
    for i in range(5):
        v = x0 + (x1 - x0) * i / 4
        px = L + (v - x0) / (x1 - x0) * iw
        out.append(f'<text x="{px:.0f}" y="{height-5}" font-size="10" fill="var(--muted)" text-anchor="middle">{xlab(v)}</text>')
    for label, color, pts, _f in series:
        coords = []
        for x, y in pts:
            if y is None: continue
            px = L + (x - x0) / (x1 - x0) * iw
            py = T + ih - (y - y0) / (y1 - y0) * ih
            coords.append(f"{px:.1f},{py:.1f}")
        if coords:
            out.append(f'<polyline fill="none" stroke="{color}" stroke-width="1.6" points="{" ".join(coords)}"/>')
    out.append("</svg>")
    legend = " · ".join(f'<span style="color:{c}">■</span> {l} ({f(min([p[1] for p in pts if p[1] is not None]))}–{f(max([p[1] for p in pts if p[1] is not None]))})'
                         for l, c, pts, f in series if any(p[1] is not None for p in pts))
    return f'<div class="muted" style="margin:4px 0">{legend}</div>' + "".join(out)

@app.route("/")
def home():
    car = q("SELECT id, vin FROM cars ORDER BY id LIMIT 1", one=True)
    latest = q("""SELECT battery_level, odometer/%(km)s AS odo_mi,
                    (date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s) AS t,
                    tpms_pressure_fl, tpms_pressure_fr, tpms_pressure_rl, tpms_pressure_rr
                  FROM positions WHERE car_id=%(car)s ORDER BY date DESC LIMIT 1""",
               {"km": KM_MI, "tz": TZ, "car": car["id"]}, one=True)
    if latest:
        for corner in ("fl", "fr", "rl", "rr"):
            v = latest.get("tpms_pressure_" + corner)
            latest["tpms_" + corner] = float(v) * BAR_PSI if v is not None else None
    state = q("SELECT state, (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s) AS t FROM states WHERE car_id=%(car)s ORDER BY id DESC LIMIT 1",
              {"tz": TZ, "car": car["id"]}, one=True)
    fw = q("SELECT version FROM updates WHERE car_id=%(car)s ORDER BY start_date DESC LIMIT 1", {"car": car["id"]}, one=True)
    mtd = q("""SELECT count(*) drives, coalesce(sum(distance)/%(km)s,0) miles,
                 coalesce(sum((start_rated_range_km-end_rated_range_km))/%(km)s*%(wh)s/1000.0,0) kwh
               FROM drives WHERE car_id=%(car)s AND start_date >= (date_trunc('month', now() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s) AT TIME ZONE 'UTC'""",
            {"km": KM_MI, "wh": DRIVE_WH, "car": car["id"], "tz": TZ}, one=True)
    mtdc = q("""SELECT count(*) n, coalesce(sum(charge_energy_added),0) kwh, coalesce(sum(cost),0) cost
                FROM charging_processes WHERE car_id=%(car)s AND start_date >= (date_trunc('month', now() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s) AT TIME ZONE 'UTC'""",
             {"car": car["id"], "tz": TZ}, one=True)
    drives = enrich_drives([drive_row(r) for r in q(DRIVE_COLS + DRIVE_FROM + " WHERE d.car_id=%(car)s ORDER BY d.start_date DESC LIMIT 8",
                                      {**DPARAMS(), "car": car["id"]})])
    charges = [charge_row(r) for r in q(CHARGE_SQL + " WHERE cp.car_id=%(car)s ORDER BY cp.start_date DESC LIMIT 8",
                                        {**CPARAMS, "car": car["id"]})]
    # --- TeslaFi "Drive summary" style blocks: at a glance / top destinations / top routes / longest ---
    g = q("""SELECT count(*) n, coalesce(sum(distance)/%(km)s,0) miles, coalesce(sum(duration_min),0) mins,
                    coalesce(sum((start_rated_range_km-end_rated_range_km))/%(km)s*%(wh)s/1000.0,0) kwh,
                    coalesce(sum(distance)/nullif(sum(start_rated_range_km-end_rated_range_km),0)*100,0) eff,
                    coalesce(sum((start_rated_range_km-end_rated_range_km))*%(wh)s/nullif(sum(distance),0),0) wh_mi,
                    (min(start_date) AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date since
             FROM drives WHERE car_id=%(car)s""",
          {"km": KM_MI, "wh": DRIVE_WH, "tz": TZ, "car": car["id"]}, one=True)
    glance = {"n": g["n"], "miles": float(g["miles"]), "mins": int(g["mins"]), "kwh": float(g["kwh"]),
              "eff": float(g["eff"]), "wh_mi": float(g["wh_mi"]), "since": g["since"],
              "cost": float(g["kwh"]) * HOME_RATE}
    dest_rows = q("""SELECT eg.name e_geo, ea.name e_aname, ea.road e_road, ea.city e_city, ea.display_name e_disp,
                            count(*) n, (max(d.start_date) AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date last
                     FROM drives d
                     LEFT JOIN geofences eg ON eg.id = d.end_geofence_id
                     LEFT JOIN addresses ea ON ea.id = d.end_address_id
                     WHERE d.car_id=%(car)s GROUP BY 1,2,3,4,5 ORDER BY n DESC LIMIT 10""",
                  {"tz": TZ, "car": car["id"]})
    top_dest = [{"name": loc_name(r["e_geo"], r["e_aname"], r["e_road"], r["e_city"], r["e_disp"]),
                 "n": r["n"], "last": r["last"]} for r in dest_rows]
    if top_dest:
        mx = top_dest[0]["n"]
        for r in top_dest: r["bar"] = round(r["n"] / mx * 100)
    route_rows = q("""SELECT sg.name s_geo, sa.name s_aname, sa.road s_road, sa.city s_city, sa.display_name s_disp,
                             eg.name e_geo, ea.name e_aname, ea.road e_road, ea.city e_city, ea.display_name e_disp,
                             count(*) n, (max(d.start_date) AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date last
                      FROM drives d
                      LEFT JOIN geofences sg ON sg.id = d.start_geofence_id
                      LEFT JOIN addresses sa ON sa.id = d.start_address_id
                      LEFT JOIN geofences eg ON eg.id = d.end_geofence_id
                      LEFT JOIN addresses ea ON ea.id = d.end_address_id
                      WHERE d.car_id=%(car)s GROUP BY 1,2,3,4,5,6,7,8,9,10 ORDER BY n DESC LIMIT 10""",
                   {"tz": TZ, "car": car["id"]})
    top_routes = [{"frm": loc_name(r["s_geo"], r["s_aname"], r["s_road"], r["s_city"], r["s_disp"]),
                   "to": loc_name(r["e_geo"], r["e_aname"], r["e_road"], r["e_city"], r["e_disp"]),
                   "n": r["n"], "last": r["last"]} for r in route_rows]
    longest = enrich_drives([drive_row(r) for r in q(DRIVE_COLS + DRIVE_FROM + " WHERE d.car_id=%(car)s ORDER BY d.distance DESC NULLS LAST LIMIT 10",
                                                     {**DPARAMS(), "car": car["id"]})])
    return render_template("home.html", car=car, latest=latest, state=state, fw=fw,
                           mtd=mtd, mtdc=mtdc, drives=drives, charges=charges,
                           glance=glance, top_dest=top_dest, top_routes=top_routes, longest=longest)

@app.route("/drives")
def drives():
    months = q("""SELECT DISTINCT to_char(start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') m
                  FROM drives ORDER BY 1 DESC""", {"tz": TZ})
    month = request.args.get("month") or (months[0]["m"] if months else None)
    page = max(int(request.args.get("page", 1)), 1)
    rows = q(DRIVE_COLS + DRIVE_FROM + """ WHERE to_char(d.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') = %(month)s
               AND NOT (d.id = ANY(%(hidden)s))
               ORDER BY d.start_date DESC LIMIT 100 OFFSET %(off)s""",
             {**DPARAMS(), "tz": TZ, "month": month, "off": (page - 1) * 100, "hidden": load_hidden()})
    total = q("""SELECT count(*) n, coalesce(sum(distance)/%(km)s,0) miles,
                        coalesce(sum(distance)/nullif(sum(start_rated_range_km-end_rated_range_km),0)*100,0) eff
                 FROM drives
                 WHERE to_char(start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') = %(month)s""",
              {"km": KM_MI, "tz": TZ, "month": month}, one=True)
    return render_template("drives.html", drives=enrich_drives([drive_row(r) for r in rows]), months=months,
                           month=month, page=page, total=total)

@app.route("/drive/<int:did>")
def drive_detail(did):
    r = q(DRIVE_COLS + DRIVE_FROM + " WHERE d.id=%(id)s", {**DPARAMS(), "id": did}, one=True)
    if not r: abort(404)
    d = enrich_drives([drive_row(r)])[0]
    raw = q("SELECT start_date FROM drives WHERE id=%(id)s", {"id": did}, one=True)
    prev_d = q("SELECT id FROM drives WHERE start_date < %(s)s ORDER BY start_date DESC LIMIT 1", {"s": raw["start_date"]}, one=True)
    next_d = q("SELECT id FROM drives WHERE start_date > %(s)s ORDER BY start_date LIMIT 1", {"s": raw["start_date"]}, one=True)
    d["tf_num"] = tf_number("drive", did, raw["start_date"])
    d["out_f"] = float(d["outside_temp_avg"]) * 9 / 5 + 32 if d.get("outside_temp_avg") is not None else None
    d["in_f"] = float(d["inside_temp_avg"]) * 9 / 5 + 32 if d.get("inside_temp_avg") is not None else None
    pts = q("""SELECT latitude AS lat, longitude AS lng, extract(epoch from date) AS t,
                      speed/%(km)s AS mph, battery_level AS soc, elevation*%(ft)s AS elev_ft,
                      rated_battery_range_km AS rkm, rated_battery_range_km/%(km)s AS rated_mi,
                      odometer/%(km)s AS odo_mi, inside_temp, outside_temp,
                      (tpms_pressure_fl + tpms_pressure_fr + tpms_pressure_rl + tpms_pressure_rr)/4*14.5038 AS tpms_psi
               FROM positions WHERE drive_id=%(id)s ORDER BY date""", {"km": KM_MI, "ft": M_FT, "id": did})
    pts = [dict(p) for p in pts]
    full_km = full_range_km()
    for p in pts:
        p["socf"] = round(float(p["rkm"]) / full_km * 100, 2) if p.get("rkm") else p["soc"]
        p["out_f"] = float(p["outside_temp"]) * 9 / 5 + 32 if p.get("outside_temp") is not None else None
        p["in_f"] = float(p["inside_temp"]) * 9 / 5 + 32 if p.get("inside_temp") is not None else None
        for k in ("lat", "lng", "t", "mph", "elev_ft", "rated_mi", "odo_mi", "tpms_psi"):
            if p.get(k) is not None: p[k] = float(p[k])
    d["wx"] = weather_for(pts[0]["lat"], pts[0]["lng"], d["start_local"]) if pts else None
    gains = q("SELECT ascent*%(ft)s gain, descent*%(ft)s loss FROM drives WHERE id=%(id)s", {"ft": M_FT, "id": did}, one=True)
    d["gain_ft"], d["loss_ft"] = gains["gain"], gains["loss"]
    step = max(1, len(pts) // 120)
    samples = pts[::step]
    return render_template("drive.html", d=d, pts=pts, samples=samples,
                           prev_id=prev_d["id"] if prev_d else None, next_id=next_d["id"] if next_d else None,
                           hidden_ids=load_hidden())

@app.route("/charges")
def charges():
    months = q("""SELECT DISTINCT to_char(start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') m
                  FROM charging_processes ORDER BY 1 DESC""", {"tz": TZ})
    month = request.args.get("month") or (months[0]["m"] if months else None)
    page = max(int(request.args.get("page", 1)), 1)
    rows = q(CHARGE_SQL + """ WHERE to_char(cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') = %(month)s
               ORDER BY cp.start_date DESC LIMIT 100 OFFSET %(off)s""",
             {**CPARAMS, "tz": TZ, "month": month, "off": (page - 1) * 100})
    total = q("""SELECT count(*) n, coalesce(sum(charge_energy_added),0) kwh, coalesce(sum(cost),0) cost,
                        count(*) FILTER (WHERE EXISTS(SELECT 1 FROM charges c WHERE c.charging_process_id=charging_processes.id AND c.fast_charger_present)) dc_n
                 FROM charging_processes
                 WHERE to_char(start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') = %(month)s""",
              {"tz": TZ, "month": month}, one=True)
    return render_template("charges.html", charges=[charge_row(r) for r in rows], months=months,
                           month=month, page=page, total=total)

@app.route("/charge/<int:cid>")
def charge_detail(cid):
    r = q(CHARGE_SQL + " WHERE cp.id=%(id)s", {**CPARAMS, "id": cid}, one=True)
    if not r: abort(404)
    c = charge_row(r)
    samples = q("""SELECT extract(epoch from date) AS t, battery_level AS soc, charger_voltage AS v,
                          charger_actual_current AS a, charger_power AS kw
                   FROM charges WHERE charging_process_id=%(id)s ORDER BY date""", {"id": cid})
    samples = [dict(s) for s in samples]
    for s in samples:
        if not s["kw"] and s["v"] and s["a"]:
            s["kw"] = s["v"] * s["a"] / 1000.0
    for s in samples:
        for k in ("t", "soc", "v", "a", "kw"):
            if s.get(k) is not None: s[k] = float(s[k])
    return render_template("charge.html", c=c, samples=samples)

def svg_area(pts, width=1040, height=44, color="#3f7fbf"):
    """Filled area chart from [(x, y), ...]; x normalized internally."""
    pts = [(float(x), float(y)) for x, y in pts if y is not None]
    if len(pts) < 2: return ""
    xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x0, x1 = min(xs), max(xs); y0, y1 = min(ys), max(ys)
    if x1 == x0: x1 = x0 + 1
    if y1 == y0: y1 = y0 + 1
    coords = []
    for x, y in pts:
        px = 2 + (x - x0) / (x1 - x0) * (width - 4)
        py = height - 3 - (y - y0) / (y1 - y0) * (height - 6)
        coords.append((px, py))
    line = " ".join(f"{px:.1f},{py:.1f}" for px, py in coords)
    area = f"2,{height-1} " + line + f" {width-2:.0f},{height-1}"
    return (f'<svg viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
            f'style="width:100%;height:{height}px;display:block">'
            f'<polygon fill="{color}" opacity="0.55" points="{area}"/>'
            f'<polyline fill="none" stroke="{color}" stroke-width="1.2" points="{line}"/></svg>')

def route_thumb(pts, width=168, height=118):
    pts = [(float(p["lat"]), float(p["lng"])) for p in pts]
    if len(pts) < 2: return ""
    lats = [p[0] for p in pts]; lngs = [p[1] for p in pts]
    la0, la1 = min(lats), max(lats); lo0, lo1 = min(lngs), max(lngs)
    if la1 == la0: la1 = la0 + 0.001
    if lo1 == lo0: lo1 = lo0 + 0.001
    coords = []
    for la, lo in pts:
        px = 6 + (lo - lo0) / (lo1 - lo0) * (width - 12)
        py = height - 6 - (la - la0) / (la1 - la0) * (height - 12)
        coords.append(f"{px:.1f},{py:.1f}")
    return (f'<svg viewBox="0 0 {width} {height}" style="width:{width}px;height:{height}px;background:var(--thumb-bg);border-radius:6px">'
            f'<polyline fill="none" stroke="#6db3f2" stroke-width="2" points="{" ".join(coords)}"/>'
            f'<circle cx="{coords[0].split(",")[0]}" cy="{coords[0].split(",")[1]}" r="3.5" fill="#7ee2a0"/>'
            f'<circle cx="{coords[-1].split(",")[0]}" cy="{coords[-1].split(",")[1]}" r="3.5" fill="#e28ea0"/></svg>')


# --- Weather (Open-Meteo, free, no key) + TeslaFi-style drive/charge numbers ---
WX_FILE = os.path.join(DATA_DIR, "weather.json")
_wx_cache = None
WMO = {0: ("☀️", "Clear"), 1: ("🌤️", "Mostly clear"), 2: ("⛅", "Partly cloudy"), 3: ("☁️", "Overcast"),
       45: ("🌫️", "Fog"), 48: ("🌫️", "Fog"), 51: ("🌦️", "Drizzle"), 53: ("🌦️", "Drizzle"), 55: ("🌦️", "Drizzle"),
       56: ("🌧️", "Freezing drizzle"), 57: ("🌧️", "Freezing drizzle"), 61: ("🌧️", "Rain"), 63: ("🌧️", "Rain"),
       65: ("🌧️", "Heavy rain"), 66: ("🌧️", "Freezing rain"), 67: ("🌧️", "Freezing rain"),
       71: ("🌨️", "Snow"), 73: ("🌨️", "Snow"), 75: ("❄️", "Heavy snow"), 77: ("🌨️", "Snow grains"),
       80: ("🌦️", "Showers"), 81: ("🌦️", "Showers"), 82: ("🌧️", "Violent showers"),
       85: ("🌨️", "Snow showers"), 86: ("🌨️", "Snow showers"), 95: ("⛈️", "Thunderstorm"),
       96: ("⛈️", "Thunderstorm, hail"), 99: ("⛈️", "Thunderstorm, hail")}

def _atomic_json(path, obj):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(obj, f)
    os.replace(tmp, path)

def _wx_load():
    global _wx_cache
    if _wx_cache is None:
        try:
            with open(WX_FILE) as f: _wx_cache = json.load(f)
        except Exception: _wx_cache = {}
    return _wx_cache

def weather_for(lat, lng, when):
    """Weather at a place/time from Open-Meteo (archive, forecast fallback). Cached per day+place."""
    if lat is None or lng is None or when is None: return None
    import urllib.request as _u
    key = f"v2|{round(float(lat),2)},{round(float(lng),2)},{when.date()}"
    cache = _wx_load()
    if key not in cache:
        day = when.strftime("%Y-%m-%d")
        data = None
        for base in ("https://archive-api.open-meteo.com/v1/archive", "https://api.open-meteo.com/v1/forecast"):
            try:
                url = (f"{base}?latitude={float(lat):.4f}&longitude={float(lng):.4f}&start_date={day}&end_date={day}"
                       "&hourly=temperature_2m,weather_code,wind_speed_10m&wind_speed_unit=mph&timezone=America%2FLos_Angeles")
                with _u.urlopen(url, timeout=5) as resp:
                    j = json.loads(resp.read().decode())
                temps = j.get("hourly", {}).get("temperature_2m") or []
                if any(t is not None for t in temps):
                    data = j["hourly"]; break
            except Exception:
                continue
        cache[key] = data
        if data is not None:
            try: _atomic_json(WX_FILE, cache)
            except Exception: pass
    hourly = cache.get(key)
    if not hourly: return None
    h = min(when.hour, 23)
    try:
        code = hourly["weather_code"][h]
        icon, cond = WMO.get(code, ("🌡️", "—"))
        return {"icon": icon, "cond": cond,
                "temp_f": hourly["temperature_2m"][h] * 9 / 5 + 32,
                "wind_mph": hourly["wind_speed_10m"][h]}
    except Exception:
        return None

_tf_offset = {}
def tf_number(kind, row_id, start_date):
    """Display number for a drive/charge. By default this is TeslaMate's own
    sequential rank. If you migrated from TeslaFi and want TeslaFi's numbering
    to continue seamlessly, set TF_DRIVE_ANCHOR_ID / TF_DRIVE_ANCHOR_NUM and
    TF_CHARGE_ANCHOR_ID / TF_CHARGE_ANCHOR_NUM to one known matching pair each
    (a TeslaMate id and the TeslaFi number for the same drive/charge); numbers
    are then rank-based off that anchor and may drift a few over long spans
    where the two systems split/merge drives differently."""
    pref = "TF_DRIVE" if kind == "drive" else "TF_CHARGE"
    try:
        anchor_id = int(os.environ.get(pref + "_ANCHOR_ID", "0"))
        anchor_num = int(os.environ.get(pref + "_ANCHOR_NUM", "0"))
    except ValueError:
        anchor_id = anchor_num = 0
    if not anchor_id:
        table = "drives" if kind == "drive" else "charging_processes"
        r = q(f"""SELECT count(*) n FROM {table}
                  WHERE start_date < %(s)s OR (start_date = %(s)s AND id <= %(i)s)""",
              {"s": start_date, "i": row_id}, one=True)
        return int(r["n"]) if r else row_id
    table, anchor_id, anchor_num = (("drives", anchor_id, anchor_num) if kind == "drive"
                                    else ("charging_processes", anchor_id, anchor_num))
    if kind not in _tf_offset:
        r = q(f"""SELECT count(*) n FROM {table} WHERE start_date < (SELECT start_date FROM {table} WHERE id=%(a)s)
                  OR (start_date = (SELECT start_date FROM {table} WHERE id=%(a)s) AND id <= %(a)s)""",
              {"a": anchor_id}, one=True)
        _tf_offset[kind] = anchor_num - int(r["n"]) if r else 0
    r = q(f"""SELECT count(*) n FROM {table}
              WHERE start_date < %(s)s OR (start_date = %(s)s AND id <= %(i)s)""",
          {"s": start_date, "i": row_id}, one=True)
    return int(r["n"]) + _tf_offset[kind] if r else row_id

@app.route("/day")
def day():
    from datetime import date as date_cls, timedelta
    latest_drive = q("SELECT max((start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date) d FROM drives", {"tz": TZ}, one=True)
    try:
        d = date_cls.fromisoformat(request.args.get("date") or str(latest_drive["d"]))
    except Exception:
        d = date_cls.today()
    prev_d, next_d = d - timedelta(days=1), d + timedelta(days=1)
    args = {**DPARAMS(), "tz": TZ, "d": str(d)}
    _hidden = load_hidden()
    drives = enrich_drives([drive_row(r) for r in q(
        DRIVE_COLS + DRIVE_FROM + """ WHERE (d.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date = %(d)s
            ORDER BY d.start_date""", args)])
    drives = [dv for dv in drives if dv["id"] not in _hidden]
    charges = [charge_row(r) for r in q(
        CHARGE_SQL + """ WHERE (cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date = %(d)s
            ORDER BY cp.start_date""", {**CPARAMS, "tz": TZ, "d": str(d)})]
    # per-drive route thumbs + elevation strips
    for drv in drives:
        pts = q("""SELECT latitude AS lat, longitude AS lng, elevation*%(ft)s AS elev_ft
                   FROM positions WHERE drive_id=%(id)s ORDER BY date""", {"ft": M_FT, "id": drv["id"]})
        pts = [dict(p) for p in pts]
        drv["thumb"] = route_thumb(pts)
        drv["elev_strip"] = svg_area([(i, p["elev_ft"]) for i, p in enumerate(pts) if p["elev_ft"] is not None])
        drv["gain_ft"] = None
        drv["out_f"] = float(drv["outside_temp_avg"]) * 9 / 5 + 32 if drv.get("outside_temp_avg") is not None else None
        drv["in_f"] = float(drv["inside_temp_avg"]) * 9 / 5 + 32 if drv.get("inside_temp_avg") is not None else None
        drv["wx"] = weather_for(pts[0]["lat"], pts[0]["lng"], drv["start_local"]) if pts else None
        sd = q("SELECT start_date FROM drives WHERE id=%(id)s", {"id": drv["id"]}, one=True)
        drv["tf_num"] = tf_number("drive", drv["id"], sd["start_date"]) if sd else drv["id"]
    for chg in charges:
        sd = q("SELECT start_date FROM charging_processes WHERE id=%(id)s", {"id": chg["id"]}, one=True)
        chg["tf_num"] = tf_number("charge", chg["id"], sd["start_date"]) if sd else chg["id"]
    # charges that started before midnight but run into this day (the overnight
    # charge): they join the timeline so the early hours aren't counted as
    # parked, but their cards/totals stay on the day they started.
    extra_charges = [charge_row(r) for r in q(
        CHARGE_SQL + """ WHERE (cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date < %(d)s
            AND coalesce((cp.end_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date,
                         (now() AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date) >= %(d)s::date
            AND (cp.end_date IS NOT NULL OR (now() AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date = %(d)s::date)
            ORDER BY cp.start_date""", {**CPARAMS, "tz": TZ, "d": str(d)})]
    for chg in extra_charges:
        sd = q("SELECT start_date FROM charging_processes WHERE id=%(id)s", {"id": chg["id"]}, one=True)
        chg["tf_num"] = tf_number("charge", chg["id"], sd["start_date"]) if sd else chg["id"]
        chg["extra"] = True
    gains = q("""SELECT id, ascent*%(ft)s gain, descent*%(ft)s loss FROM drives WHERE id = ANY(%(ids)s)""",
              {"ft": M_FT, "ids": [d2["id"] for d2 in drives]}) if drives else []
    gm = {g["id"]: g for g in gains}
    for drv in drives:
        g = gm.get(drv["id"], {})
        drv["gain_ft"], drv["loss_ft"] = g.get("gain"), g.get("loss")
    # day battery chart: x-axis fixed to the local day, 12:00 AM -> 12:00 AM
    from zoneinfo import ZoneInfo
    import datetime as _dt
    la = ZoneInfo(TZ)
    day_open_dt = _dt.datetime(d.year, d.month, d.day, 0, 0, tzinfo=la)
    day_close_dt = day_open_dt + _dt.timedelta(days=1)
    x0, x1 = day_open_dt.timestamp(), day_close_dt.timestamp()
    if d == _dt.datetime.now(la).date():
        # Today, TeslaFi-style: the axis starts at 12 AM and its right edge is
        # the current time, growing as the day goes on (1h minimum span).
        x1 = max(_dt.datetime.now(la).timestamp(), x0 + 3600)
    day_pts = q("""SELECT extract(epoch from date) AS t, battery_level AS soc, rated_battery_range_km AS rkm
                   FROM positions
                   WHERE (date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date = %(d)s ORDER BY date""",
                {"tz": TZ, "d": str(d)})
    soc_chart = ""
    chart_pts = []
    if day_pts:
        full_km = full_range_km()
        for p in day_pts:
            if p["rkm"]: v = float(p["rkm"]) / full_km * 100
            elif p["soc"] is not None: v = float(p["soc"])
            else: continue
            chart_pts.append([float(p["t"]), round(v, 2)])
        chart_pts = [[x0, chart_pts[0][1]]] + chart_pts + [[x1, chart_pts[-1][1]]]  # hold level to the day edges
        pts = [(t, v) for t, v in chart_pts]
        soc_chart = svg_series([("Battery %", "#7ee2a0", pts, lambda v: f"{v:.0f}%")], height=150, xdomain=(x0, x1))
    # 7-day strip ending on the selected day
    week = q("""SELECT (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date AS day,
                       coalesce(sum(distance)/%(km)s,0) miles,
                       coalesce(sum((start_rated_range_km-end_rated_range_km))/%(km)s*%(wh)s/1000.0,0) kwh
                FROM drives
                WHERE (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date BETWEEN %(d)s::date - 6 AND %(d)s::date
                GROUP BY 1""", {"tz": TZ, "km": KM_MI, "wh": DRIVE_WH, "d": str(d)})
    wm = {str(w["day"]): w for w in week}
    week_strip = []
    for i in range(6, -1, -1):
        dd = d - timedelta(days=i)
        w = wm.get(str(dd), {})
        week_strip.append({"date": dd, "miles": float(w.get("miles") or 0), "kwh": float(w.get("kwh") or 0),
                           "sel": dd == d})
    # timeline: events + parked gaps (>= 15 min), with rated-range loss per gap
    def rated_at(local_naive):
        """Rated range (km) at a local wall-clock time, from the nearest position at/before it (else after)."""
        if local_naive is None: return None
        utc_naive = local_naive.replace(tzinfo=la).astimezone(_dt.timezone.utc).replace(tzinfo=None)
        r = q("""SELECT rated_battery_range_km AS v FROM positions WHERE date <= %(t)s AND rated_battery_range_km IS NOT NULL
                 ORDER BY date DESC LIMIT 1""", {"t": utc_naive}, one=True)
        if not r:
            r = q("""SELECT rated_battery_range_km AS v FROM positions WHERE date > %(t)s AND rated_battery_range_km IS NOT NULL
                     ORDER BY date LIMIT 1""", {"t": utc_naive}, one=True)
        return float(r["v"]) if r and r["v"] is not None else None
    _now = _dt.datetime.now(ZoneInfo(TZ)).replace(tzinfo=None)
    _dclose = _dt.datetime(d.year, d.month, d.day) + _dt.timedelta(days=1)
    events = []
    for drv in drives: events.append({"kind": "drive", "start": drv["start_local"], "end": drv["end_local"] or min(_now, _dclose), "obj": drv})
    for chg in charges: events.append({"kind": "charge", "start": chg["start_local"], "end": chg["end_local"] or min(_now, _dclose), "obj": chg})
    for chg in extra_charges: events.append({"kind": "charge", "start": max(chg["start_local"], _dt.datetime(d.year, d.month, d.day, 0, 0)),
                                             "end": chg["end_local"] or min(_now, _dclose), "obj": chg})
    events.sort(key=lambda e: e["start"])
    timeline = []
    day_open = _dt.datetime(d.year, d.month, d.day, 0, 0)
    day_close = day_open + _dt.timedelta(days=1)
    cursor = day_open
    prev_r_end = None
    for ev in events:
        if ev["start"] and cursor and (ev["start"] - cursor).total_seconds() >= 900:
            loss = None
            r_start_next = ev["obj"].get("r_start")
            base = prev_r_end if prev_r_end is not None else rated_at(cursor)
            if base is not None and r_start_next is not None:
                dv = (float(base) - float(r_start_next)) / KM_MI
                if dv > 0.005: loss = dv
            timeline.append({"kind": "parked", "start": cursor, "end": ev["start"],
                             "mins": int((ev["start"] - cursor).total_seconds() // 60), "loss_mi": loss})
        timeline.append(ev)
        if ev["end"] and (cursor is None or ev["end"] > cursor): cursor = ev["end"]
        if ev["obj"].get("r_end") is not None: prev_r_end = float(ev["obj"]["r_end"])
    eff_close = min(day_close, _now)
    if cursor and (eff_close - cursor).total_seconds() >= 900:
        loss = None
        r_end_day = rated_at(eff_close)
        if prev_r_end is not None and r_end_day is not None:
            dv = (float(prev_r_end) - r_end_day) / KM_MI
            if dv > 0.005: loss = dv
        timeline.append({"kind": "parked", "start": cursor, "end": eff_close,
                         "mins": int((eff_close - cursor).total_seconds() // 60), "loss_mi": loss})
    tot = {
        "drives_n": len(drives), "charges_n": len(charges),
        "miles": sum(float(d2["miles"] or 0) for d2 in drives),
        "rated": sum(float(d2["rated_mi"] or 0) for d2 in drives),
        "kwh": sum(float(d2["kwh"] or 0) for d2 in drives),
        "mins": sum(d2["duration_min"] or 0 for d2 in drives),
        "soc_used": sum(d2["soc_used"] or 0 for d2 in drives),
        "socf_used": sum(float(d2.get("socf_used") or 0) for d2 in drives),
        "chg_kwh": sum(float(c["kwh_added"] or 0) for c in charges),
        "chg_cost": sum(float(c["cost"] or 0) for c in charges),
        "parked_mins": sum(t["mins"] for t in timeline if t["kind"] == "parked"),
    }
    tot["eff"] = (tot["miles"] / tot["rated"] * 100) if tot["rated"] else None
    tot["wh_mi"] = (tot["kwh"] * 1000 / tot["miles"]) if tot["miles"] else None
    tot["cost_drives"] = sum(float(d2.get("cost_est") or 0) for d2 in drives)
    tot["chg_mins"] = sum(c["duration_min"] or 0 for c in charges)
    tot["chg_rated"] = sum(float(c["rated_mi_added"] or 0) for c in charges)
    tot["loss_mi"] = sum(t["loss_mi"] or 0 for t in timeline if t["kind"] == "parked")
    tot["loss_kwh"] = tot["loss_mi"] * DRIVE_WH / 1000.0
    tot["phantom_mph"] = (tot["loss_mi"] / (tot["parked_mins"] / 60.0)) if tot["parked_mins"] else None
    full_mi_now = full_range_km() / KM_MI
    tot["batt_used_pct"] = tot["socf_used"] + (tot["loss_mi"] / full_mi_now * 100 if full_mi_now else 0)
    # 24h donut: parked / driving / charging shares of the day
    import math as _math
    parts = [("Parked", tot["parked_mins"], "#7a8699"), ("Driving", tot["mins"], "#d9534f"), ("Charging", tot["chg_mins"], "#57b06a")]
    circ = 2 * _math.pi * 34
    off, segs_svg, legend = 0.0, [], []
    for label, mins, color in parts:
        frac = (mins or 0) / 1440.0
        if frac > 0:
            segs_svg.append(f'<circle cx="42" cy="42" r="34" fill="none" stroke="{color}" stroke-width="11" '
                            f'stroke-dasharray="{frac * circ:.1f} {circ:.1f}" stroke-dashoffset="{-off * circ:.1f}" '
                            f'transform="rotate(-90 42 42)"/>')
            off += frac
        legend.append((label, mins or 0, color, frac * 100))
    tot["donut"] = (f'<svg viewBox="0 0 84 84" style="width:110px;height:110px">{"".join(segs_svg)}'
                    f'<text x="42" y="40" text-anchor="middle" font-size="12.5" font-weight="700" fill="var(--text)">24h</text>'
                    f'<text x="42" y="55" text-anchor="middle" font-size="9.5" fill="var(--muted)">of day</text></svg>')
    tot["donut_legend"] = legend
    # full-day map polylines
    map_pts = {}
    for drv in drives:
        pp = q("SELECT latitude AS lat, longitude AS lng FROM positions WHERE drive_id=%(id)s ORDER BY date", {"id": drv["id"]})
        map_pts[drv["id"]] = [dict(p) for p in pp]
    def _ep(dt): return dt.replace(tzinfo=la).timestamp() if dt else None
    chart_segments = []
    for ev in timeline:
        if ev["kind"] == "parked":
            r0, r1 = rated_at(ev["start"]), rated_at(ev["end"])
            det = f'{r0/full_range_km()*100:.1f}% → {r1/full_range_km()*100:.1f}%' if r0 and r1 else ""
            if ev.get("loss_mi"): det += f' · −{ev["loss_mi"]:.2f} mi'
            chart_segments.append({"s": _ep(ev["start"]), "e": _ep(ev["end"]), "kind": "parked",
                                   "title": "Parked", "detail": f'{ev["mins"]//60}h {ev["mins"]%60}m' + (f' · {det}' if det else "")})
        elif ev["kind"] == "drive":
            o = ev["obj"]
            etr = o["end_local"].strftime("%I:%M %p") if o["end_local"] else "in progress"
            send = f'{float(o["socf_end"]):.1f}%' if o["socf_end"] is not None else "…"
            bits = [f'{float(o["socf_start"] or 0):.1f}% → {send}']
            if o["duration_min"] is not None: bits += [f'{o["duration_min"]} min', f'{float(o["miles"] or 0):.2f} mi']
            else: bits.append("in progress")
            chart_segments.append({"s": _ep(ev["start"]), "e": _ep(ev["end"]), "kind": "drive", "id": o["id"],
                                   "title": f'Drive {o["tf_num"]}',
                                   "detail": f'{o["start_local"].strftime("%I:%M %p")} – {etr}<br>' + " · ".join(bits),
                                   "menu": f'Drive {o["tf_num"]} · {o["start_local"].strftime("%I:%M %p")} · {float(o["miles"] or 0):.2f} mi'})
        else:
            o = ev["obj"]
            etr = o["end_local"].strftime("%I:%M %p") if o["end_local"] else "in progress"
            bits = [f'{o["soc_start"]}% → {o["soc_end"] if o["soc_end"] is not None else "…"}%']
            if o["duration_min"] is not None: bits.append(f'{o["duration_min"]} min')
            else: bits.append("in progress")
            chart_segments.append({"s": _ep(ev["start"]), "e": _ep(ev["end"]), "kind": "charge", "id": o["id"],
                                   "href": f'/charge/{o["id"]}' if o.get("extra") else None,
                                   "title": f'Charge {o["tf_num"]}',
                                   "detail": f'{o["start_local"].strftime("%I:%M %p")} – {etr}<br>' + " · ".join(bits),
                                   "menu": f'Charge {o["tf_num"]} · {o["start_local"].strftime("%I:%M %p")} · +{float(o["kwh_added"] or 0):.2f} kWh'})
    chart_segments.sort(key=lambda s: s["s"] if s["s"] is not None else 0)
    return render_template("day.html", d=d, prev_d=prev_d, next_d=next_d, drives=drives,
                           charges=charges, timeline=timeline, tot=tot, soc_chart=soc_chart, map_pts=map_pts,
                           week_strip=week_strip, full_mi=full_range_km() / KM_MI,
                           chart_pts=chart_pts, chart_segments=chart_segments, chart_x0=x0, chart_x1=x1)

@app.route("/software")
def software():
    ups = q("""SELECT version, (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s) AS installed
               FROM updates ORDER BY start_date DESC""", {"tz": TZ})
    return render_template("software.html", ups=ups)

def load_tires():
    try:
        with open(TIRES_FILE) as f: return json.load(f)
    except Exception: return []

def save_tires(t):
    _atomic_json(TIRES_FILE, t)

def tire_stats(t):
    end = t.get("removed") or "2999-12-31"
    args = {"km": KM_MI, "wh": DRIVE_WH, "tz": TZ, "from": t["installed"], "to": end}
    s = q("""SELECT count(*) n, coalesce(sum(distance)/%(km)s,0) miles,
               coalesce(sum((start_rated_range_km-end_rated_range_km))*%(wh)s/nullif(sum(distance),0),0) wh_mi,
               coalesce(sum(distance)/nullif(sum(start_rated_range_km-end_rated_range_km),0)*100,0) eff
             FROM drives WHERE (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date >= %(from)s
               AND (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date <= %(to)s
               AND distance > 0 AND start_rated_range_km > end_rated_range_km""", args, one=True)
    buckets = q("""SELECT CASE WHEN outside_temp_avg*9/5+32 < 32 THEN '<32°F'
                             WHEN outside_temp_avg*9/5+32 < 50 THEN '32–50°F'
                             WHEN outside_temp_avg*9/5+32 < 68 THEN '50–68°F'
                             WHEN outside_temp_avg*9/5+32 < 86 THEN '68–86°F'
                             ELSE '>86°F' END bucket,
                    count(*) n, coalesce(sum(distance)/%(km)s,0) miles,
                    coalesce(sum((start_rated_range_km-end_rated_range_km))*%(wh)s/nullif(sum(distance),0),0) wh_mi,
                    coalesce(sum(distance)/nullif(sum(start_rated_range_km-end_rated_range_km),0)*100,0) eff
                 FROM drives WHERE (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date >= %(from)s
                   AND (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date <= %(to)s
                   AND distance > 0 AND start_rated_range_km > end_rated_range_km AND outside_temp_avg IS NOT NULL
                 GROUP BY 1""", args)
    order = ['<32°F', '32–50°F', '50–68°F', '68–86°F', '>86°F']
    bm = {b["bucket"]: b for b in buckets}
    return s, [bm[o] for o in order if o in bm]

@app.route("/tires", methods=["GET", "POST"])
def tires():
    tires = load_tires()
    if request.method == "POST":
        if request.form.get("action") == "add" and request.form.get("name") and request.form.get("installed"):
            tires.append({"id": uuid.uuid4().hex[:8], "name": request.form["name"].strip(),
                          "installed": request.form["installed"],
                          "removed": request.form.get("removed") or None,
                          "note": request.form.get("note", "").strip()})
            save_tires(tires)
        elif request.form.get("action") == "delete":
            tires = [t for t in tires if t["id"] != request.form.get("id")]
            save_tires(tires)
        elif request.form.get("action") == "tread" and request.form.get("date"):
            for t in tires:
                if t["id"] == request.form.get("id"):
                    vals = {}
                    for k in ("fl", "fr", "rl", "rr"):
                        v = _argf(request.form, k)
                        if v is not None: vals[k] = v
                    if vals:
                        t.setdefault("tread", []).append({"date": request.form["date"], **vals})
                        t["tread"].sort(key=lambda r: r["date"])
                    break
            save_tires(tires)
        elif request.form.get("action") == "tread_delete":
            for t in tires:
                if t["id"] == request.form.get("id"):
                    i = request.form.get("idx", type=int)
                    if i is not None and 0 <= i < len(t.get("tread", [])):
                        t["tread"].pop(i)
                    break
            save_tires(tires)
        return redirect(url_for("tires"))
    enriched = []
    for t in tires:
        s, buckets = tire_stats(t)
        enriched.append({**t, "stats": s, "buckets": buckets})
    a = request.args.get("a"); b = request.args.get("b")
    by_id = {t["id"]: t for t in enriched}
    cmp_pair = None
    if a in by_id and b in by_id and a != b:
        cmp_pair = (by_id[a], by_id[b])
    elif len(enriched) >= 2:
        cmp_pair = (enriched[-2], enriched[-1])
    return render_template("tires.html", tires=enriched, cmp=cmp_pair)

@app.template_filter("dt")
def f_dt(v): return v.strftime("%a %b %d, %I:%M %p") if v else "—"
@app.template_filter("tm")
def f_tm(v): return v.strftime("%I:%M %p") if v else "—"
@app.template_filter("dtonly")
def f_d(v): return v.strftime("%b %d, %Y") if v else "—"
@app.template_filter("num")
def f_num(v, nd=0):
    try:
        return f"{float(v):,.{nd}f}" if v is not None else "—"
    except (TypeError, ValueError):
        return "—"
@app.template_filter("pct")
def f_pct(v, nd=1):
    try:
        return f"{float(v):,.{nd}f}%" if v is not None else "—"
    except (TypeError, ValueError):
        return "—"
@app.template_filter("money")
def f_money(v):
    try:
        return f"${float(v):,.2f}" if v is not None else "—"
    except (TypeError, ValueError):
        return "—"
@app.template_filter("tempf")
def f_tempf(v):
    try:
        return f"{float(v)*9/5+32:.0f}°F" if v is not None else "—"
    except (TypeError, ValueError):
        return "—"
@app.template_filter("epts")
def f_epts(v):
    if v is None: return "—"
    try:
        return datetime.fromtimestamp(int(v), ZoneInfo("UTC")).astimezone(ZoneInfo(TZ)).strftime("%I:%M %p")
    except (TypeError, ValueError, OverflowError, OSError):
        return "—"
@app.template_filter("sgn")
def f_sgn(v, nd=1):
    try:
        return (f"+{float(v):,.{nd}f}" if float(v) >= 0 else f"{float(v):,.{nd}f}") if v is not None else "—"
    except (TypeError, ValueError):
        return "—"
@app.template_filter("batt_icon")
def f_batt_icon(v):
    """TeslaFi-style battery glyph whose green fill is proportional to the %."""
    from markupsafe import Markup
    try: pct = max(0.0, min(100.0, float(v))) if v is not None else 0.0
    except (TypeError, ValueError): pct = 0.0
    w = 18.0 * pct / 100.0
    return Markup(f'<svg width="25" height="13" viewBox="0 0 26 13" style="vertical-align:-2px" aria-hidden="true">'
                  f'<rect x="0.7" y="0.7" width="21" height="11.6" rx="2.6" fill="none" stroke="#9aa7b4" stroke-width="1.3"/>'
                  f'<rect x="23" y="4" width="2.6" height="5" rx="1" fill="#9aa7b4"/>'
                  f'<rect x="2.2" y="2.2" width="{w:.1f}" height="8.6" rx="1.2" fill="#57b06a"/></svg>')

# ---------------------------------------------------------------------------
# TeslaFi menu features: Drives + Charges sections
# ---------------------------------------------------------------------------
import csv as _csv, io as _io
from flask import Response

HIDDEN_FILE = os.path.join(DATA_DIR, "hidden.json")

def load_hidden():
    try:
        with open(HIDDEN_FILE) as f: return [int(x) for x in json.load(f)]
    except Exception: return []

def save_hidden(ids):
    _atomic_json(HIDDEN_FILE, sorted(set(ids)))

_status_cache = {"t": 0, "v": None}

@app.context_processor
def inject_status():
    import time as _time
    if _time.time() - _status_cache["t"] > 30:
        try:
            p = q("""SELECT battery_level soc, rated_battery_range_km rkm, odometer odo,
                            (SELECT inside_temp FROM positions WHERE inside_temp IS NOT NULL ORDER BY date DESC LIMIT 1) it,
                            (SELECT outside_temp FROM positions WHERE outside_temp IS NOT NULL ORDER BY date DESC LIMIT 1) ot
                     FROM positions ORDER BY date DESC LIMIT 1""", one=True)
            s = q("SELECT state, start_date FROM states ORDER BY start_date DESC LIMIT 1", one=True)
            car = q("SELECT name FROM cars LIMIT 1", one=True)
            tp = q("""SELECT tpms_pressure_fl fl, tpms_pressure_fr fr, tpms_pressure_rl rl, tpms_pressure_rr rr
                      FROM positions WHERE tpms_pressure_fl IS NOT NULL ORDER BY date DESC LIMIT 1""", one=True)
            ver = q("SELECT version FROM updates ORDER BY start_date DESC LIMIT 1", one=True)
            chg = None
            if s and s["state"] == "charging":
                cp = q("""SELECT cp.charge_energy_added kwh, cp.start_date, cp.start_rated_range_km rkm0,
                                 (SELECT rated_battery_range_km FROM charges WHERE charging_process_id=cp.id ORDER BY date DESC LIMIT 1) rkm_now,
                                 (SELECT charger_voltage FROM charges WHERE charging_process_id=cp.id ORDER BY date DESC LIMIT 1) v,
                                 (SELECT charger_actual_current FROM charges WHERE charging_process_id=cp.id ORDER BY date DESC LIMIT 1) a,
                                 (SELECT charger_power FROM charges WHERE charging_process_id=cp.id ORDER BY date DESC LIMIT 1) kw
                          FROM charging_processes cp WHERE cp.end_date IS NULL ORDER BY cp.start_date DESC LIMIT 1""", one=True)
                if cp:
                    hrs = (datetime.now(timezone.utc).replace(tzinfo=None) - cp["start_date"]).total_seconds() / 3600.0
                    mph = None
                    if hrs >= 0.05 and cp["rkm_now"] and cp["rkm0"] and float(cp["rkm_now"]) > float(cp["rkm0"]):
                        mph = (float(cp["rkm_now"]) - float(cp["rkm0"])) / KM_MI / hrs
                    chg = {"kwh": float(cp["kwh"]) if cp["kwh"] is not None else None,
                           "v": float(cp["v"]) if cp["v"] else None, "a": float(cp["a"]) if cp["a"] else None,
                           "kw": float(cp["kw"]) if cp["kw"] else None, "mph": mph}
            dur = ""
            if s and s["start_date"]:
                secs = max(0, int((datetime.now(timezone.utc).replace(tzinfo=None) - s["start_date"]).total_seconds()))
                dur = f'{secs//3600}h {secs%3600//60:02d}m' if secs >= 3600 else f'{secs//60}m'
            label = {"asleep": "Sleeping", "online": "Idle", "offline": "Offline",
                     "driving": "Driving", "charging": "Charging", "suspended": "Suspended"}.get(s["state"], s["state"]) if s else ""
            _status_cache["v"] = {
                "soc": p["soc"] if p else None,
                "range_mi": (float(p["rkm"]) / KM_MI) if p and p["rkm"] else None,
                "full_mi": full_range_km() / KM_MI,
                "odo_mi": (float(p["odo"]) / KM_MI) if p and p["odo"] else None,
                "in_f": (float(p["it"]) * 9 / 5 + 32) if p and p["it"] is not None else None,
                "out_f": (float(p["ot"]) * 9 / 5 + 32) if p and p["ot"] is not None else None,
                "state": label, "state_dur": dur, "car_name": (car["name"] if car else None) or "Model Y",
                "version": ver["version"] if ver else None,
                "tpms": {k: (float(tp[k]) * BAR_PSI if tp[k] is not None else None) for k in ("fl", "fr", "rl", "rr")} if tp else None,
                "chg": chg,
            }
            _status_cache["t"] = _time.time()
        except Exception:
            pass  # keep the last good status; the stale timestamp retries next request
    return {"status": _status_cache["v"], "APP_TZ": TZ, "RATE": f"{HOME_RATE:.2f}"}

def fmt_dt(v): return v.strftime("%b %d, %Y %I:%M %p") if v else "—"
def fmt_d(v): return v.strftime("%b %d, %Y") if v else "—"
def n2(v): return f"{float(v):,.2f}" if v is not None else "—"
def n1(v): return f"{float(v):,.1f}" if v is not None else "—"
def n0(v): return f"{float(v):,.0f}" if v is not None else "—"

def month_rows(kind):
    if kind == "drives":
        sql = """SELECT to_char(d.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') mon,
                   count(*) n, sum(d.distance)/%(km)s miles,
                   sum(d.distance)/nullif(sum(d.start_rated_range_km-d.end_rated_range_km),0)*100 eff,
                   sum(d.start_rated_range_km-d.end_rated_range_km)/%(km)s*%(wh)s/1000.0 kwh,
                   sum(d.start_rated_range_km-d.end_rated_range_km)*%(wh)s/nullif(sum(d.distance),0) wh_mi,
                   sum(d.duration_min) mins
                 FROM drives d GROUP BY 1 ORDER BY 1 DESC"""
        rows = q(sql, {"tz": TZ, "km": KM_MI, "wh": DRIVE_WH})
        return [[r["mon"], n0(r["n"]), n2(r["miles"]), f'{float(r["eff"]):.1f}%' if r["eff"] else "—",
                 n2(r["kwh"]), n0(r["wh_mi"]), n0(r["mins"])] for r in rows]
    sql = """SELECT to_char(cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s, 'YYYY-MM') mon,
               count(*) n, sum(cp.charge_energy_added) kwh, sum(cp.cost) cost,
               sum((cp.end_rated_range_km-cp.start_rated_range_km)/%(km)s) rated_mi,
               avg(cp.duration_min) avg_min
             FROM charging_processes cp GROUP BY 1 ORDER BY 1 DESC"""
    rows = q(sql, {"tz": TZ, "km": KM_MI})
    return [[r["mon"], n0(r["n"]), n2(r["kwh"]), f'${float(r["cost"]):,.2f}' if r["cost"] else "—",
             n2(r["rated_mi"]), n0(r["avg_min"])] for r in rows]

@app.template_filter("durm")
def _durm(mins):
    return _dur(mins)


@app.route("/drives/summary")
def drives_summary():
    t = q("""SELECT count(*) n, coalesce(sum(distance)/%(km)s,0) miles,
                    coalesce(sum(start_rated_range_km-end_rated_range_km)/%(km)s*%(wh)s/1000.0,0) kwh,
                    coalesce(sum(duration_min),0) mins,
                    coalesce(sum(distance)/nullif(sum(start_rated_range_km-end_rated_range_km),0)*100,0) eff
             FROM drives""", {"km": KM_MI, "wh": DRIVE_WH}, one=True)
    tiles = [(n0(t["n"]), "Drives"), (f'{n2(t["miles"])} mi', "Total miles"),
             (f'{float(t["eff"]):.1f}%', "Lifetime efficiency"), (f'{n2(t["kwh"])} kWh', "Energy used"),
             (f'{n0(t["mins"])} min', "Time driven")]
    sections = [("By month", ["Month", "Drives", "Miles", "Efficiency", "kWh", "Wh/mi", "Minutes"], month_rows("drives"))]
    return render_template("table.html", title="Drive summary", tiles=tiles, sections=sections)

@app.route("/charges/summary")
def charges_summary():
    t = q("""SELECT count(*) n, coalesce(sum(charge_energy_added),0) kwh, coalesce(sum(cost),0) cost,
                    coalesce(sum((end_rated_range_km-start_rated_range_km)/%(km)s),0) rated_mi
             FROM charging_processes""", {"km": KM_MI}, one=True)
    tiles = [(n0(t["n"]), "Charges"), (f'{n2(t["kwh"])} kWh', "Energy added"),
             (f'${float(t["cost"]):,.2f}', "Total cost (known)"), (f'{n2(t["rated_mi"])} mi', "Rated miles added")]
    loc = q("""SELECT coalesce(g.name, a.city, 'Unknown') place, count(*) n, sum(cp.charge_energy_added) kwh,
                      sum(cp.cost) cost FROM charging_processes cp
                 LEFT JOIN geofences g ON g.id = cp.geofence_id
                 LEFT JOIN addresses a ON a.id = cp.address_id
                 GROUP BY 1 ORDER BY 3 DESC""")
    loc_rows = [[r["place"], n0(r["n"]), n2(r["kwh"]), f'${float(r["cost"]):,.2f}' if r["cost"] else "—"] for r in loc]
    sections = [("By location", ["Location", "Charges", "kWh added", "Cost"], loc_rows),
                ("By month", ["Month", "Charges", "kWh added", "Cost", "Rated mi added", "Avg minutes"], month_rows("charges"))]
    return render_template("table.html", title="Charge summary", tiles=tiles, sections=sections)

def _drive_card(label, icon, row, value, sub=None):
    if not row: return None
    r = drive_row(row)
    return {"icon": icon, "label": label, "value": value,
            "sub": sub or f'{fmt_d(r["start_local"])} · {r["from"]} → {r["to"]}',
            "link": f'/drive/{r["id"]}', "link_text": "Show drive"}

def _dur(mins):
    mins = int(mins or 0)
    return f"{mins//60}h {mins%60:02d}m" if mins >= 60 else f"{mins} min"

@app.route("/drives/records")
def drives_records():
    base = DRIVE_COLS + DRIVE_FROM
    def one(order, extra=""):
        return q(base + f" WHERE d.distance > 0 {extra} ORDER BY {order} NULLS LAST LIMIT 1", DPARAMS(), one=True)
    cards = []
    r = one("d.distance DESC"); cards.append(_drive_card("Longest drive", "🛣️", r, f'{n2(drive_row(r)["miles"])} mi' if r else "—"))
    r = one("d.duration_min DESC"); cards.append(_drive_card("Longest time driving", "⏱️", r, _dur(r["duration_min"]) if r else "—"))
    r = one("(sp.battery_level - ep.battery_level) DESC")
    cards.append(_drive_card("Most battery used in a drive", "🔋", r, f'{n0(r["soc_start"] - r["soc_end"])}%' if r and r["soc_start"] is not None and r["soc_end"] is not None else "—"))
    r = one("d.end_rated_range_km ASC"); cards.append(_drive_card("Lowest range after a drive", "🪫", r, f'{n2(float(drive_row(r)["r_end"])/KM_MI)} mi' if r else "—"))
    r = one("d.speed_max DESC"); cards.append(_drive_card("Highest speed", "💨", r, f'{n1(drive_row(r)["mph_max"])} mph' if r else "—"))
    r = q(base + " WHERE d.distance > 8 * %(km)s AND d.start_rated_range_km > d.end_rated_range_km ORDER BY eff_pct DESC NULLS LAST LIMIT 1", DPARAMS(), one=True)
    if r: rr = drive_row(r); cards.append({"icon": "🏆", "label": "Best efficiency (8+ mi)", "value": f'{float(rr["eff_pct"]):.1f}%',
                                            "sub": f'{fmt_d(rr["start_local"])} · {rr["from"]} → {rr["to"]}', "link": f'/drive/{rr["id"]}', "link_text": "Show drive"})
    r = one("d.ascent DESC")
    if r:
        asc = q("SELECT ascent FROM drives WHERE id=%(id)s", {"id": r["id"]}, one=True)
        cards.append(_drive_card("Biggest climb", "⛰️", r, f'{n0(asc["ascent"]*M_FT)} ft' if asc and asc["ascent"] is not None else "—"))
    r = one("d.outside_temp_avg ASC"); cards.append(_drive_card("Lowest temperature", "🥶", r, f'{float(r["outside_temp_avg"])*9/5+32:.0f}°F' if r and r["outside_temp_avg"] is not None else "—"))
    r = one("d.outside_temp_avg DESC"); cards.append(_drive_card("Highest temperature", "🥵", r, f'{float(r["outside_temp_avg"])*9/5+32:.0f}°F' if r and r["outside_temp_avg"] is not None else "—"))
    cards = [c for c in cards if c]
    top = q(DRIVE_COLS + DRIVE_FROM + " WHERE d.distance > 0 ORDER BY d.distance DESC NULLS LAST LIMIT 25", DPARAMS())
    longest = [[f'<a href="/drive/{r["id"]}">{n2(r["miles"])}</a>', r["from"], r["to"], fmt_d(r["start_local"])]
               for r in [drive_row(x) for x in top]]
    freq = q("""SELECT coalesce(sg.name, sa.display_name) f, coalesce(eg.name, ea.display_name) t, count(*) n
                FROM drives d
                LEFT JOIN geofences sg ON sg.id = d.start_geofence_id LEFT JOIN addresses sa ON sa.id = d.start_address_id
                LEFT JOIN geofences eg ON eg.id = d.end_geofence_id LEFT JOIN addresses ea ON ea.id = d.end_address_id
                GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 25""")
    frequent = [[n0(r["n"]), r["f"] or "—", r["t"] or "—"] for r in freq]
    sections = [("Longest drives", ["Miles", "From", "To", "Date"], longest),
                ("Most frequent routes", ["Count", "From", "To"], frequent)]
    return render_template("records.html", title="Drive lifetime records", cards=cards, sections=sections,
                           note="Records cover the current car only (Nov 2024 onward, as imported into TeslaMate). TeslaFi's all-time records include your previous Model Y back to 2022 — that history stays in the TeslaFi archive export on file. Battery-temperature records are not available: TeslaMate does not record battery temperature.")

@app.route("/charges/records")
def charges_records():
    def one(order, extra=""):
        return q(CHARGE_SQL + f" WHERE cp.charge_energy_added > 0 {extra} ORDER BY {order} NULLS LAST LIMIT 1", CPARAMS, one=True)
    def card(label, icon, row, value):
        if not row: return None
        row = charge_row(row)
        return {"icon": icon, "label": label, "value": value,
                "sub": f'{fmt_d(row["start_local"])} · {row["where"]}', "link": f'/charge/{row["id"]}', "link_text": "Show charge"}
    cards = []
    r = one("cp.charge_energy_added DESC"); cards.append(card("Most energy added", "⚡", r, f'{n2(charge_row(r)["kwh_added"])} kWh' if r else "—"))
    r = one("(cp.end_rated_range_km-cp.start_rated_range_km) DESC"); cards.append(card("Most rated miles added", "🛣️", r, f'{n2(charge_row(r)["rated_mi_added"])} mi' if r else "—"))
    r = one("cp.duration_min DESC"); cards.append(card("Longest charge", "⏱️", r, _dur(r["duration_min"]) if r else "—"))
    r = one("cp.cost DESC"); cards.append(card("Most expensive", "💲", r, f'${float(r["cost"]):,.2f}' if r and r["cost"] else "—"))
    r = one("cp.end_battery_level DESC"); cards.append(card("Highest charge level", "🔋", r, f'{n0(charge_row(r)["soc_end"])}%' if r else "—"))
    r = q(CHARGE_SQL + """ WHERE cp.id IN (SELECT charging_process_id FROM charges WHERE fast_charger_present)
             ORDER BY (SELECT max(c2.charger_power) FROM charges c2 WHERE c2.charging_process_id=cp.id) DESC NULLS LAST LIMIT 1""", CPARAMS, one=True)
    cards.append(card("Fastest DC session (peak)", "🚀", r, f'{n1(charge_row(r)["kw_max"])} kW' if r and charge_row(r).get("kw_max") else "—"))
    cards = [c for c in cards if c]
    top = q(CHARGE_SQL + " WHERE cp.charge_energy_added > 0 ORDER BY cp.charge_energy_added DESC LIMIT 25", CPARAMS)
    biggest = [[f'<a href="/charge/{r["id"]}">{n2(r["kwh_added"])}</a>', r["where"], fmt_d(r["start_local"])]
               for r in [charge_row(x) for x in top]]
    freq = q("""SELECT coalesce(g.name, a.city, 'Unknown') place, count(*) n FROM charging_processes cp
                 LEFT JOIN geofences g ON g.id=cp.geofence_id LEFT JOIN addresses a ON a.id=cp.address_id
                 GROUP BY 1 ORDER BY 2 DESC LIMIT 25""")
    frequent = [[n0(r["n"]), r["place"]] for r in freq]
    sections = [("Biggest charges (kWh added)", ["kWh", "Where", "Date"], biggest),
                ("Most frequent locations", ["Count", "Where"], frequent)]
    return render_template("records.html", title="Charge lifetime records", cards=cards, sections=sections, note=None)

def _argf(args, k):
    try: return float(args.get(k))
    except (TypeError, ValueError): return None

def drive_search_rows(args, limit=200):
    conds = ["d.distance > 0"]; p = {**DPARAMS(), "tz": TZ}
    if args.get("from"): conds.append("d.start_date >= ((%(from)s::timestamp AT TIME ZONE %(tz)s) AT TIME ZONE 'UTC')"); p["from"] = args["from"]
    if args.get("to"): conds.append("d.start_date < (((%(to)s::date + 1)::timestamp AT TIME ZONE %(tz)s) AT TIME ZONE 'UTC')"); p["to"] = args["to"]
    if _argf(args, "min_miles") is not None: conds.append("d.distance/%(km)s >= %(mm)s"); p["mm"] = _argf(args, "min_miles")
    if args.get("q"):
        conds.append("(sa.display_name ILIKE %(q)s OR ea.display_name ILIKE %(q)s OR sg.name ILIKE %(q)s OR eg.name ILIKE %(q)s)")
        p["q"] = f'%{args["q"]}%'
    sql = DRIVE_COLS + DRIVE_FROM + " WHERE " + " AND ".join(conds) + f" ORDER BY d.start_date DESC LIMIT {int(limit)}"
    return [drive_row(r) for r in q(sql, p)]

@app.route("/drives/search")
def drives_search():
    rows = drive_search_rows(request.args) if request.args else []
    return render_template("search_drives.html", rows=enrich_drives(rows), args=request.args,
                           searched=bool(request.args))

@app.route("/drives/search.csv")
def drives_search_csv():
    rows = enrich_drives(drive_search_rows(request.args, limit=5000))
    buf = _io.StringIO(); w = _csv.writer(buf)
    w.writerow(["Start", "End", "From", "To", "Miles", "Rated miles", "Efficiency %", "Wh/mi", "kWh",
                "Duration min", "Avg mph", "Max mph", "Outside F avg", "Odometer end"])
    for r in rows:
        w.writerow([r["start_local"], r["end_local"], r["from"], r["to"], r["miles"], r["rated_mi"],
                    r["eff_pct"], r["wh_mi"], r["kwh"], r["duration_min"], r["mph_avg"], r["mph_max"],
                    (float(r["outside_temp_avg"]) * 9 / 5 + 32) if r["outside_temp_avg"] is not None else "", r["odo_end"]])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=drives.csv"})

def charge_search_rows(args, limit=200):
    conds = ["cp.charge_energy_added > 0"]; p = {**CPARAMS, "tz": TZ}
    if args.get("from"): conds.append("cp.start_date >= ((%(from)s::timestamp AT TIME ZONE %(tz)s) AT TIME ZONE 'UTC')"); p["from"] = args["from"]
    if args.get("to"): conds.append("cp.start_date < (((%(to)s::date + 1)::timestamp AT TIME ZONE %(tz)s) AT TIME ZONE 'UTC')"); p["to"] = args["to"]
    if _argf(args, "min_kwh") is not None: conds.append("cp.charge_energy_added >= %(mk)s"); p["mk"] = _argf(args, "min_kwh")
    if args.get("q"):
        conds.append("(a.display_name ILIKE %(q)s OR g.name ILIKE %(q)s OR a.city ILIKE %(q)s)"); p["q"] = f'%{args["q"]}%'
    if args.get("kind") == "dc": conds.append("EXISTS(SELECT 1 FROM charges c WHERE c.charging_process_id=cp.id AND c.fast_charger_present)")
    if args.get("kind") == "ac": conds.append("NOT EXISTS(SELECT 1 FROM charges c WHERE c.charging_process_id=cp.id AND c.fast_charger_present)")
    sql = CHARGE_SQL + " WHERE " + " AND ".join(conds) + f" ORDER BY cp.start_date DESC LIMIT {int(limit)}"
    return [charge_row(r) for r in q(sql, p)]

@app.route("/charges/search")
def charges_search():
    rows = charge_search_rows(request.args) if request.args else []
    return render_template("search_charges.html", rows=rows, args=request.args, searched=bool(request.args))

@app.route("/charges/search.csv")
def charges_search_csv():
    rows = charge_search_rows(request.args, limit=5000)
    buf = _io.StringIO(); w = _csv.writer(buf)
    w.writerow(["Start", "End", "Where", "Kind", "Minutes", "SoC start", "SoC end", "kWh added", "kWh used",
                "Efficiency %", "Rated mi added", "Cost", "Peak kW", "Odometer"])
    for r in rows:
        w.writerow([r["start_local"], r["end_local"], r["where"], r["kind"], r["duration_min"], r["soc_start"],
                    r["soc_end"], r["kwh_added"], r["kwh_used"], r["eff_pct"], r["rated_mi_added"], r["cost"],
                    r["kw_max"], r["odo_mi"]])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=charges.csv"})

TEMP_BANDS = [("<32°F", None, 0), ("32–50°F", 0, 10), ("50–68°F", 10, 20), ("68–86°F", 20, 30), (">86°F", 30, None)]

def _eff_dataset(min_mi, d_from=None, d_to=None):
    rows = q("""SELECT distance/%(km)s miles, (start_rated_range_km-end_rated_range_km)/%(km)s rated_mi,
                       duration_min, outside_temp_avg,
                       (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d_local FROM drives
                WHERE distance > 0 AND end_date IS NOT NULL AND start_rated_range_km > end_rated_range_km
                  AND duration_min > 0 AND outside_temp_avg IS NOT NULL""", {"km": KM_MI, "tz": TZ})
    out = []
    for r in rows:
        miles = float(r["miles"])
        if miles < min_mi:
            continue
        if d_from and r["d_local"] < d_from: continue
        if d_to and r["d_local"] > d_to: continue
        out.append({"miles": miles, "rated": float(r["rated_mi"]),
                    "speed": miles / (float(r["duration_min"]) / 60.0),
                    "temp": float(r["outside_temp_avg"]) * 9 / 5 + 32})
    return out


def _band_stats(drives, keyfn):
    agg = {}
    for d in drives:
        b = agg.setdefault(keyfn(d), {"miles": 0.0, "rated": 0.0, "n": 0})
        b["miles"] += d["miles"]; b["rated"] += d["rated"]; b["n"] += 1
    return agg


def _heat_color(ratio):
    if ratio <= 0.80: return ("#2e9e4f", "#fff")
    if ratio <= 0.95: return ("#63b96f", "#fff")
    if ratio <= 1.05: return ("#d9edda", "var(--text)")
    if ratio <= 1.25: return ("#e8cf8f", "var(--text)")
    if ratio <= 1.50: return ("#dd9250", "#fff")
    if ratio <= 2.00: return ("#b8443c", "#fff")
    return ("#7d3c98", "#fff")


def _eff_minute_dataset(min_mi, d_from=None, d_to=None):
    """Per-segment dataset: each position-to-position segment of a drive counts
    at its own speed/temperature, with rated-range use netted per band (regen
    segments count negative, the way TeslaFi's minute-by-minute mode nets)."""
    rng = {"km": KM_MI, "tz": TZ}
    keep = q("""SELECT id FROM drives WHERE distance/%(km)s >= %(mm)s AND distance > 0 AND end_date IS NOT NULL""",
             {"km": KM_MI, "mm": min_mi})
    keep_ids = {r["id"] for r in keep}
    rows = q("""SELECT drive_id, (odometer - lag(odometer) OVER w)/%(km)s miles,
                       (lag(rated_battery_range_km) OVER w - rated_battery_range_km)/%(km)s rated_mi,
                       speed/%(km)s mph, outside_temp,
                       extract(epoch from date - lag(date) OVER w) secs,
                       (date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d_local
                FROM positions
                WHERE odometer IS NOT NULL AND rated_battery_range_km IS NOT NULL AND outside_temp IS NOT NULL
                WINDOW w AS (PARTITION BY drive_id ORDER BY date)""", rng)
    out = []
    for r in rows:
        if r["drive_id"] not in keep_ids or r["miles"] is None: continue
        if not (0 <= float(r["miles"]) <= 2) or r["secs"] is None or float(r["secs"]) > 300: continue
        if d_from and r["d_local"] < d_from: continue
        if d_to and r["d_local"] > d_to: continue
        out.append({"miles": float(r["miles"]), "rated": float(r["rated_mi"]),
                    "speed": float(r["mph"] or 0), "temp": float(r["outside_temp"]) * 9 / 5 + 32})
    return out


def _eff_payload(kind, min_mi, d_from=None, d_to=None, c_from=None, c_to=None, mode="drive"):
    import math
    drives = _eff_minute_dataset(min_mi, d_from, d_to) if mode == "minute" else _eff_dataset(min_mi, d_from, d_to)
    if kind == "speed":
        keyfn = lambda d: min(int(d["speed"] // 5) * 5, 85)
        label = lambda lo: f"{lo} to {lo + 5}" if lo < 85 else "85 +"
    else:
        keyfn = lambda d: math.floor(d["temp"] / 5) * 5
        label = lambda lo: f"{lo} to {lo + 5}"
    agg = _band_stats(drives, keyfn)
    bands = []
    if agg:
        for lo in range(min(agg), max(agg) + 1, 5):
            b = agg.get(lo)
            bands.append({"label": label(lo),
                          "miles": round(b["miles"], 1) if b else 0,
                          "eff": round(b["miles"] / b["rated"] * 100, 1) if b and b["rated"] and b["rated"] > 0 else None,
                          "wh_mi": round(b["rated"] * DRIVE_WH / b["miles"]) if b and b["miles"] else None,
                          "n": b["n"] if b else 0})
    # heatmap: rows = avg-speed bands (5 mph), cols = avg-temp bands (10 F)
    hagg = {}
    for d in drives:
        k = (min(int(d["speed"] // 5) * 5, 95), math.floor(d["temp"] / 10) * 10)
        c = hagg.setdefault(k, {"miles": 0.0, "rated": 0.0, "n": 0})
        c["miles"] += d["miles"]; c["rated"] += d["rated"]; c["n"] += 1
    cmp_bands = None
    if c_from or c_to:
        agg2 = _band_stats(_eff_minute_dataset(min_mi, c_from, c_to) if mode == "minute" else _eff_dataset(min_mi, c_from, c_to), keyfn)
        cmp_bands = []
        if agg:
            for lo in range(min(agg), max(agg) + 1, 5):
                bb = agg2.get(lo)
                cmp_bands.append(round(bb["miles"] / bb["rated"] * 100, 1) if bb and bb["rated"] and bb["rated"] > 0 else None)
    tot_mi = sum(d["miles"] for d in drives); tot_rated = sum(d["rated"] for d in drives)
    avg_wh = round(tot_rated * DRIVE_WH / tot_mi) if tot_mi else None
    heat = {"rows": [], "cols": [], "cells": {}}
    if hagg:
        heat["cols"] = list(range(min(k[1] for k in hagg), max(k[1] for k in hagg) + 1, 10))
        heat["rows"] = list(range(0, 100, 5))
        for (slo, tlo), c in hagg.items():
            if c["miles"] <= 0: continue
            wh = c["rated"] * DRIVE_WH / c["miles"]
            bg, fg = _heat_color(wh / avg_wh) if avg_wh else ("transparent", "var(--text)")
            heat["cells"][f"{slo},{tlo}"] = {"wh": round(wh), "miles": round(c["miles"]), "n": c["n"], "bg": bg, "fg": fg}
    return {"bands": bands, "heat": heat, "avg_wh": avg_wh, "total_mi": round(tot_mi), "total_n": len(drives),
            "cmp_bands": cmp_bands}


def _pdate(name):
    try: return datetime.strptime(request.args.get(name, ""), "%Y-%m-%d").date()
    except ValueError: return None


@app.route("/efficiency/temperature")
def eff_temperature():
    min_mi = request.args.get("min", 10, type=float)
    p = _eff_payload("temperature", min_mi, _pdate("from"), _pdate("to"), _pdate("cfrom"), _pdate("cto"),
                     mode="minute" if request.args.get("mode") == "minute" else "drive")
    return render_template("efficiency.html", title="Temperature efficiency", kind="temperature",
                           chart_title="Efficiency by temperature", min_mi=min_mi,
                           d_from=request.args.get("from", ""), d_to=request.args.get("to", ""),
                           c_from=request.args.get("cfrom", ""), c_to=request.args.get("cto", ""),
                           mode=request.args.get("mode", "drive"), **p)


@app.route("/efficiency/speed")
def eff_speed():
    min_mi = request.args.get("min", 10, type=float)
    p = _eff_payload("speed", min_mi, _pdate("from"), _pdate("to"), _pdate("cfrom"), _pdate("cto"),
                     mode="minute" if request.args.get("mode") == "minute" else "drive")
    return render_template("efficiency.html", title="Speed efficiency", kind="speed",
                           chart_title="Efficiency by speed", min_mi=min_mi,
                           d_from=request.args.get("from", ""), d_to=request.args.get("to", ""),
                           c_from=request.args.get("cfrom", ""), c_to=request.args.get("cto", ""),
                           mode=request.args.get("mode", "drive"), **p)

@app.route("/odometer")
def odometer():
    pts = q("""SELECT extract(epoch from (date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date) t,
                      max(odometer)/%(km)s mi FROM positions WHERE odometer IS NOT NULL
               GROUP BY 1 ORDER BY 1""", {"tz": TZ, "km": KM_MI})
    chart_data = {"xKind": "date", "fill": False, "series": [
        {"name": "Odometer", "color": "#6db3f2", "dec": 0, "unit": " mi",
         "pts": [[float(p["t"]), float(p["mi"])] for p in pts]}]} if pts else None
    cur = pts[-1]["mi"] if pts else None
    tiles = []
    if pts:
        tiles.append((f"{float(cur):,.0f} mi", "Current odometer"))
        first_mi = float(pts[0]["mi"]); t0 = datetime.fromtimestamp(float(pts[0]["t"]), timezone.utc)
        t1 = datetime.fromtimestamp(float(pts[-1]["t"]), timezone.utc)
        months = max((t1 - t0).days / 30.44, 0.1)
        tiles.append((f"{(float(cur)-first_mi)/months:,.0f} mi", "Average per month"))
        cut = float(pts[-1]["t"]) - 30 * 86400
        base = [p for p in pts if float(p["t"]) <= cut]
        if base: tiles.append((f"{float(cur)-float(base[-1]['mi']):,.0f} mi", "Last 30 days"))
        tiles.append((f"{float(cur)-first_mi:,.0f} mi", f"Logged since {t0.strftime('%b %d, %Y')}"))
    return render_template("chart.html", title="Odometer graph", chart_data=chart_data,
                           tiles=tiles,
                           note="Daily maximum odometer reading across the full logged history (both cars' data lives in TeslaFi's archive; this graph shows what TeslaMate holds: the current car from Nov 2024).")

@app.route("/tires/pressure")
def tire_pressure():
    pts = q("""SELECT extract(epoch from (date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date) t,
                      avg(tpms_pressure_fl)*14.5038 fl, avg(tpms_pressure_fr)*14.5038 fr,
                      avg(tpms_pressure_rl)*14.5038 rl, avg(tpms_pressure_rr)*14.5038 rr
               FROM positions WHERE tpms_pressure_fl IS NOT NULL GROUP BY 1 ORDER BY 1""", {"tz": TZ})
    series = []
    for key, label, color in [("fl", "Front left", "#6db3f2"), ("fr", "Front right", "#7ee2a0"),
                              ("rl", "Rear left", "#e2c07e"), ("rr", "Rear right", "#e28ea0")]:
        pp = [[float(p["t"]), float(p[key])] for p in pts if p[key] is not None]
        if pp: series.append({"name": label, "color": color, "dec": 1, "unit": " psi", "pts": pp})
    chart_data = {"xKind": "date", "fill": False, "series": series} if series else None
    note = ("Daily tire pressure per wheel. History to Nov 2024 was backfilled from TeslaFi's own tire-pressure "
            "chart export (their raw CSV export has no tire-pressure columns); from Dec 2, 2026 the readings are "
            "TeslaMate's own live logging. Values are stored at the car's native 0.1 bar steps, so a reading can "
            "differ from TeslaFi's psi display by up to ~0.7 psi.")
    return render_template("chart.html", title="Tire pressure graph", chart_data=chart_data, tiles=[], note=note)

@app.route("/battery")
def battery():
    rows = q("""SELECT date_trunc('month', start_date) m,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY end_rated_range_km/((end_battery_level + 0.5)/100.0)) full_km,
                       count(*) n
                FROM charging_processes
                WHERE end_battery_level >= 70 AND end_rated_range_km > 0
                GROUP BY 1 ORDER BY 1""")
    mpts = [[i, float(r["full_km"]) / KM_MI] for i, r in enumerate(rows)]
    mlabels = [r["m"].strftime("%b %Y") for r in rows]
    table = [[r["m"].strftime("%Y-%m"), f'{float(r["full_km"])/KM_MI:.1f} mi', n0(r["n"])] for r in rows]
    scatter = q("""SELECT cp.end_rated_range_km/((cp.end_battery_level + 0.5)/100.0)/%(km)s full_mi,
                          (SELECT p.odometer/%(km)s FROM positions p WHERE p.date <= cp.end_date AND p.odometer IS NOT NULL
                           ORDER BY p.date DESC LIMIT 1) odo_mi
                   FROM charging_processes cp
                   WHERE cp.end_battery_level >= 60 AND cp.end_rated_range_km > 0 AND cp.end_date IS NOT NULL
                   ORDER BY cp.end_date""", {"km": KM_MI})
    spts = [[float(r["odo_mi"]), float(r["full_mi"])] for r in scatter
            if r["odo_mi"] is not None and 150 < float(r["full_mi"]) < 400]
    lv = q("""SELECT width_bucket(end_battery_level, 60, 101, 4) b, count(*) n,
                     avg(end_rated_range_km/((end_battery_level + 0.5)/100.0))/%(km)s full_mi
              FROM charging_processes WHERE end_battery_level >= 60 AND end_rated_range_km > 0 GROUP BY 1 ORDER BY 1""",
           {"km": KM_MI})
    labels = {1: "60–70%", 2: "70–80%", 3: "80–90%", 4: "90–100%"}
    levels = [{"label": labels.get(r["b"], "?"), "n": r["n"], "full": float(r["full_mi"]) if r["full_mi"] else None}
              for r in lv if r["b"]]
    cur = full_range_km()
    tiles = []
    if spts:
        first = spts[0][1]; last = spts[-1][1]
        tiles = [(f"{cur/KM_MI:.1f} mi" if cur else "—", "Current estimate (recent charges)"),
                 (f"{first:.1f} mi", "First charge on record"),
                 (f"{(last-first)/first*100:+.1f}%", "First → latest charge"),
                 (f"{len(spts)}", "Charges at 60%+ end level")]
    return render_template("battery.html", tiles=tiles, spts=spts, mpts=mpts, mlabels=mlabels,
                           table=table, levels=levels)


@app.route("/trips")
def trips():
    rows = q(DRIVE_COLS + DRIVE_FROM + " ORDER BY d.start_date", DPARAMS())
    ds = [d for d in (drive_row(r) for r in rows) if d["end_local"] is not None]
    home = "Home"
    found, cur = [], None
    for d in ds:
        if cur is None:
            if d["from"] == home and d["to"] != home: cur = [d]
            elif d["from"] == home and d["to"] == home: pass
            elif d["from"] != home: cur = [d]  # trip already in progress (history start)
        else:
            cur.append(d)
            if d["to"] == home:
                found.append(cur); cur = None
    if cur: found.append(cur)
    out = []
    for t in found:
        miles = sum(float(x["miles"] or 0) for x in t)
        days = (t[-1]["end_local"].date() - t[0]["start_local"].date()).days + 1
        if miles < 30 or days < 1: continue
        away_nights = (t[-1]["end_local"].date() - t[0]["start_local"].date()).days
        if away_nights < 1: continue
        dests = []
        for x in t:
            if x["to"] != home and x["to"] not in dests: dests.append(x["to"])
        out.append([fmt_d(t[0]["start_local"]), fmt_d(t[-1]["end_local"]), ", ".join(dests[:3]) or "—",
                    n0(len(t)), f"{n2(miles)} mi"])
    out.reverse()
    return render_template("table.html", title="Road trips", tiles=[],
                           sections=[("Auto-detected road trips (left Home, returned Home, at least one night away, 30+ mi)",
                                      ["Start", "End", "Main stops", "Drives", "Distance"], out)],
                           note="TeslaFi lets you group drives into trips by hand; here trips are detected automatically from the Home geofence. Short same-day outings are not counted.")

@app.route("/locations")
def locations():
    geos = q("""SELECT g.name, g.radius,
                       (SELECT count(*) FROM drives d WHERE d.start_geofence_id = g.id OR d.end_geofence_id = g.id) drv,
                       (SELECT count(*) FROM charging_processes cp WHERE cp.geofence_id = g.id) chg
                FROM geofences g ORDER BY 3 DESC""")
    labeled = [[g["name"], f'{n0(g["radius"])} m', n0(g["drv"]), n0(g["chg"])] for g in geos]
    unl = q("""SELECT a.display_name place, count(*) n FROM (
                 SELECT start_address_id aid FROM drives UNION ALL SELECT end_address_id FROM drives) x
               JOIN addresses a ON a.id = x.aid
               WHERE NOT EXISTS (SELECT 1 FROM geofences g WHERE g.id IN
                 (SELECT start_geofence_id FROM drives WHERE start_address_id = x.aid))
               GROUP BY 1 ORDER BY 2 DESC LIMIT 25""")
    unlabeled = [[r["place"], n0(r["n"])] for r in unl]
    return render_template("table.html", title="Locations", tiles=[],
                           sections=[("Labeled locations (geofences)", ["Name", "Radius", "Drive endpoints", "Charges"], labeled),
                                     ("Top unlabeled locations", ["Place", "Drive endpoints"], unlabeled)],
                           note=f'To label a location or adjust a geofence, use TeslaMate itself: <a href="{TESLAMATE_URL}/geofences" target="_blank">Geofences editor</a>. New labels apply to future drives automatically (that is TeslaFi\'s "Auto tag drives").')

@app.route("/lifetime-map")
def lifetime_map():
    d_from = request.args.get("from") or "2024-11-01"
    _default_to = (datetime.now(ZoneInfo(TZ)).date() + timedelta(days=1)).isoformat()
    _raw_to = request.args.get("to")
    if _raw_to:
        try: d_to = (datetime.strptime(_raw_to, "%Y-%m-%d").date() + timedelta(days=1)).isoformat()
        except ValueError: d_to = _default_to
    else:
        d_to = _default_to
    rng = {"f": d_from, "t": d_to, "km": KM_MI, "wh": DRIVE_WH, "tz": TZ}
    pts = q("""SELECT p.drive_id, p.latitude lat, p.longitude lng FROM positions p
               JOIN drives d ON d.id = p.drive_id
               WHERE p.latitude IS NOT NULL AND mod(p.id, 2) = 0
                 AND d.start_date >= %(f)s AND d.start_date < %(t)s
               ORDER BY p.drive_id, p.date""", rng)
    per = {}
    for p in pts: per.setdefault(p["drive_id"], []).append([round(float(p["lat"]), 5), round(float(p["lng"]), 5)])
    lines = [v for v in per.values() if len(v) > 1]
    stops = q("""SELECT pos.latitude lat, pos.longitude lng, cp.charge_energy_added kwh,
                        (cp.start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s) AS t,
                        g.name gname, a.display_name disp,
                        EXISTS(SELECT 1 FROM charges c WHERE c.charging_process_id = cp.id AND c.fast_charger_present) is_dc
                 FROM charging_processes cp
                 JOIN positions pos ON pos.id = cp.position_id
                 LEFT JOIN geofences g ON g.id = cp.geofence_id
                 LEFT JOIN addresses a ON a.id = cp.address_id
                 WHERE cp.start_date >= %(f)s AND cp.start_date < %(t)s""", rng)
    stop_list = [{"lat": float(s["lat"]), "lng": float(s["lng"]), "kwh": float(s["kwh"] or 0),
                  "when": s["t"].strftime("%b %d, %Y"), "dc": bool(s["is_dc"]),
                  "where": s["gname"] or (s["disp"] or "Charging stop")} for s in stops]
    dest_rows = q("""SELECT ep.latitude lat, ep.longitude lng, count(*) n,
                            eg.name e_geo, ea.name e_aname, ea.road e_road, ea.city e_city, ea.display_name e_disp
                     FROM drives d
                     JOIN positions ep ON ep.id = d.end_position_id
                     LEFT JOIN geofences eg ON eg.id = d.end_geofence_id
                     LEFT JOIN addresses ea ON ea.id = d.end_address_id
                     WHERE d.start_date >= %(f)s AND d.start_date < %(t)s AND ep.latitude IS NOT NULL
                     GROUP BY 1,2,4,5,6,7,8 ORDER BY n DESC LIMIT 400""", rng)
    dests = [{"lat": float(r["lat"]), "lng": float(r["lng"]), "n": r["n"],
              "name": loc_name(r["e_geo"], r["e_aname"], r["e_road"], r["e_city"], r["e_disp"])} for r in dest_rows]
    st = q("""SELECT count(*) n, coalesce(sum(distance)/%(km)s,0) miles,
                     coalesce(sum((start_rated_range_km-end_rated_range_km))/%(km)s,0) rated_mi,
                     coalesce(sum((start_rated_range_km-end_rated_range_km))/%(km)s*%(wh)s/1000.0,0) kwh,
                     coalesce(sum((start_rated_range_km-end_rated_range_km))*%(wh)s/nullif(sum(distance),0),0) wh_mi,
                     coalesce(sum(distance)/nullif(sum(start_rated_range_km-end_rated_range_km),0)*100,0) eff,
                     coalesce(sum(duration_min),0) mins,
                     coalesce(sum(distance)/%(km)s/nullif(sum(duration_min)/60.0,0),0) avg_mph,
                     avg(outside_temp_avg) temp_c
              FROM drives WHERE start_date >= %(f)s AND start_date < %(t)s""", rng, one=True)
    chg = q("""SELECT coalesce(sum(charge_energy_added),0) kwh FROM charging_processes
               WHERE start_date >= %(f)s AND start_date < %(t)s""", rng, one=True)
    stats = {"n": st["n"], "miles": float(st["miles"]), "rated_mi": float(st["rated_mi"]),
             "kwh": float(st["kwh"]), "wh_mi": float(st["wh_mi"]), "eff": float(st["eff"]),
             "mins": int(st["mins"]), "avg_mph": float(st["avg_mph"]),
             "temp_f": float(st["temp_c"]) * 9 / 5 + 32 if st["temp_c"] is not None else None,
             "cost": float(st["kwh"]) * HOME_RATE, "charged_kwh": float(chg["kwh"])}
    # odometer milestones (full history, unfiltered): every 5,000 mi first crossed
    hist = q("""SELECT id, end_km/%(km)s end_mi, (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d
                FROM drives ORDER BY start_date""", rng)
    milestones, target = [], 5000.0
    for h in hist:
        if h["end_mi"] is None: continue
        em = float(h["end_mi"])
        while em >= target:
            milestones.append({"mi": int(target), "date": h["d"], "drive_id": h["id"]})
            target += 5000.0
    return render_template("lifetime_map.html", lines=lines, stops=stop_list, dests=dests,
                           stats=stats, milestones=milestones,
                           d_from=d_from if d_from != "2024-11-01" else "", d_to=_raw_to or "")

@app.route("/drive/<int:did>/print")
def drive_print(did):
    r = q(DRIVE_COLS + DRIVE_FROM + " WHERE d.id=%(id)s", {**DPARAMS(), "id": did}, one=True)
    if not r: return ("Not found", 404)
    d = enrich_drives([drive_row(r)])[0]
    pts = q("SELECT latitude lat, longitude lng, elevation FROM positions WHERE drive_id=%(id)s ORDER BY date", {"id": did})
    pts = [dict(p) for p in pts]
    d["thumb"] = route_thumb(pts, width=520, height=300)
    d["elev_strip"] = svg_area([(i, float(p["elevation"]) * M_FT) for i, p in enumerate(pts) if p["elevation"] is not None], height=70)
    gains = q("SELECT ascent*%(ft)s gain, descent*%(ft)s loss FROM drives WHERE id=%(id)s", {"ft": M_FT, "id": did}, one=True)
    d["gain_ft"], d["loss_ft"] = gains["gain"], gains["loss"]
    return render_template("drive_print.html", d=d)

@app.route("/drive/<int:did>/hide", methods=["POST"])
def drive_hide(did):
    ids = load_hidden()
    if did in ids: ids.remove(did)
    else: ids.append(did)
    save_hidden(ids)
    return redirect(request.referrer or url_for("drives"))

@app.route("/drives/hidden")
def drives_hidden():
    ids = load_hidden()
    rows = []
    if ids:
        rows = enrich_drives([drive_row(r) for r in q(
            DRIVE_COLS + DRIVE_FROM + " WHERE d.id = ANY(%(ids)s) ORDER BY d.start_date DESC",
            {**DPARAMS(), "ids": ids})])
    return render_template("search_drives.html", rows=rows, args={}, searched=True, hidden_page=True)

# ---------------- Calendar (Month / Year / Year in Review) ----------------
import calendar as _cal
from datetime import date as _date


def _local_bounds(d0, d1):
    """Local dates [d0, d1) -> naive UTC bounds for TeslaMate timestamps."""
    la = ZoneInfo(TZ)
    a = datetime(d0.year, d0.month, d0.day, tzinfo=la).astimezone(timezone.utc).replace(tzinfo=None)
    b = datetime(d1.year, d1.month, d1.day, tzinfo=la).astimezone(timezone.utc).replace(tzinfo=None)
    return a, b


def _months_with_data():
    rows = q("""SELECT DISTINCT (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d
                FROM drives ORDER BY 1""", {"tz": TZ})
    seen = []
    for r in rows:
        ym = (r["d"].year, r["d"].month)
        if ym not in seen: seen.append(ym)
    return seen


@app.route("/calendar")
def calendar_month():
    la_today = datetime.now(ZoneInfo(TZ)).date()
    ym = request.args.get("month", "")
    try:
        y, m = (int(x) for x in ym.split("-"))
        first = _date(y, m, 1)
    except Exception:
        first = _date(la_today.year, la_today.month, 1)
    nxt = _date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    prev = _date(first.year - (first.month == 1), (first.month + 10) % 12 + 1, 1)
    a, b = _local_bounds(first, nxt)
    rng = {"a": a, "b": b, "km": KM_MI, "tz": TZ}
    daggs = {}
    for r in q("""SELECT (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d, count(*) n,
                         coalesce(sum(distance)/%(km)s,0) miles
                  FROM drives WHERE start_date >= %(a)s AND start_date < %(b)s GROUP BY 1""", rng):
        daggs[r["d"]] = {"drives": r["n"], "miles": float(r["miles"]), "charges": 0, "kwh": 0.0}
    for r in q("""SELECT (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d, count(*) n,
                         coalesce(sum(charge_energy_added),0) kwh
                  FROM charging_processes WHERE start_date >= %(a)s AND start_date < %(b)s GROUP BY 1""", rng):
        daggs.setdefault(r["d"], {"drives": 0, "miles": 0.0, "charges": 0, "kwh": 0.0})
        daggs[r["d"]]["charges"] = r["n"]; daggs[r["d"]]["kwh"] = float(r["kwh"])
    soc = q("""SELECT (date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d, avg(battery_level) soc
               FROM positions WHERE date >= %(a)s AND date < %(b)s AND battery_level IS NOT NULL GROUP BY 1 ORDER BY 1""", rng)
    soc_pts = [[(datetime(r["d"].year, r["d"].month, r["d"].day, tzinfo=timezone.utc).timestamp()), float(r["soc"])] for r in soc]
    pts = q("""SELECT p.drive_id, p.latitude lat, p.longitude lng FROM positions p
               JOIN drives d ON d.id = p.drive_id
               WHERE p.latitude IS NOT NULL AND mod(p.id, 2) = 0
                 AND d.start_date >= %(a)s AND d.start_date < %(b)s ORDER BY p.drive_id, p.date""", rng)
    per = {}
    for p in pts: per.setdefault(p["drive_id"], []).append([round(float(p["lat"]), 5), round(float(p["lng"]), 5)])
    lines = [v for v in per.values() if len(v) > 1]
    weeks = []
    for wk in _cal.Calendar(firstweekday=6).monthdatescalendar(first.year, first.month):
        row = []
        for d in wk:
            agg = daggs.get(d)
            row.append({"d": d, "in_month": d.month == first.month, "today": d == la_today,
                        "miles": agg["miles"] if agg else 0.0, "drives": agg["drives"] if agg else 0,
                        "charges": agg["charges"] if agg else 0, "kwh": agg["kwh"] if agg else 0.0})
        weeks.append(row)
    tot = {"drives": sum(v["drives"] for v in daggs.values()), "miles": sum(v["miles"] for v in daggs.values()),
           "charges": sum(v["charges"] for v in daggs.values()), "kwh": sum(v["kwh"] for v in daggs.values())}
    dist_series = [{"label": str(d.day), "miles": round(daggs.get(d, {}).get("miles", 0.0), 1),
                    "eff": None, "wh_mi": None, "n": daggs.get(d, {}).get("drives", 0)}
                   for d in [first + timedelta(days=i) for i in range((nxt - first).days)]]
    months = _months_with_data()
    return render_template("calendar_month.html", first=first, prev=prev, nxt=nxt, weeks=weeks, tot=tot,
                           dist_bands=dist_series, soc_pts=soc_pts, lines=lines, months=months,
                           ym=f"{first.year:04d}-{first.month:02d}")


def _year_aggs(y):
    a, b = _local_bounds(_date(y, 1, 1), _date(y + 1, 1, 1))
    rng = {"a": a, "b": b, "km": KM_MI, "tz": TZ, "wh": DRIVE_WH}
    months = {}
    for r in q("""SELECT extract(month from (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)) mo,
                         count(*) n, coalesce(sum(distance)/%(km)s,0) miles,
                         coalesce(sum(start_rated_range_km-end_rated_range_km)/%(km)s,0) rated,
                         coalesce(sum(duration_min),0) mins, avg(outside_temp_avg) tc
                  FROM drives WHERE start_date >= %(a)s AND start_date < %(b)s GROUP BY 1""", rng):
        months[int(r["mo"])] = {"drives": r["n"], "miles": float(r["miles"]), "rated": float(r["rated"]),
                                "mins": int(r["mins"]), "tc": float(r["tc"]) if r["tc"] is not None else None,
                                "charges": 0, "kwh": 0.0, "cost": 0.0}
    for r in q("""SELECT extract(month from (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)) mo,
                         count(*) n, coalesce(sum(charge_energy_added),0) kwh, coalesce(sum(cost),0) cost
                  FROM charging_processes WHERE start_date >= %(a)s AND start_date < %(b)s GROUP BY 1""", rng):
        mm = months.setdefault(int(r["mo"]), {"drives": 0, "miles": 0.0, "rated": 0.0, "mins": 0, "tc": None,
                                               "charges": 0, "kwh": 0.0, "cost": 0.0})
        mm["charges"] = r["n"]; mm["kwh"] = float(r["kwh"]); mm["cost"] = float(r["cost"])
    return months, rng


@app.route("/calendar/year")
def calendar_year():
    la_today = datetime.now(ZoneInfo(TZ)).date()
    y = request.args.get("year", la_today.year, type=int) or la_today.year
    months, rng = _year_aggs(y)
    cards = []
    for mo in range(1, 13):
        mm = months.get(mo, {"drives": 0, "miles": 0.0, "charges": 0, "kwh": 0.0})
        cards.append({"mo": mo, "name": _cal.month_abbr[mo], "drives": mm["drives"], "miles": mm["miles"],
                      "charges": mm["charges"], "kwh": mm["kwh"]})
    max_mi = max((c["miles"] for c in cards), default=0) or 1
    for c in cards: c["bar"] = round(c["miles"] / max_mi * 100)
    bands = [{"label": _cal.month_abbr[mo], "miles": round(months.get(mo, {}).get("miles", 0.0), 1),
              "eff": None, "wh_mi": None, "n": months.get(mo, {}).get("drives", 0)} for mo in range(1, 13)]
    tm = sum(c["miles"] for c in cards); tr = sum(months.get(mo, {}).get("rated", 0.0) for mo in months)
    tmin = sum(months.get(mo, {}).get("mins", 0) for mo in months)
    temps = [months[mo]["tc"] for mo in months if months[mo].get("tc") is not None]
    driving = {"miles": tm, "kwh": tr * DRIVE_WH / 1000, "eff": (tm / tr * 100) if tr else None,
               "wh_mi": (tr * DRIVE_WH / tm) if tm else None, "mins": tmin,
               "temp_f": (sum(temps) / len(temps) * 9 / 5 + 32) if temps else None, "time": _dur(tmin),
               "cost": (tr * DRIVE_WH / 1000) * HOME_RATE if tr else 0.0}
    chg = q("""SELECT CASE WHEN EXISTS(SELECT 1 FROM charges c WHERE c.charging_process_id = cp.id AND c.fast_charger_present) THEN 'Supercharging'
                          WHEN g.name = 'Home' THEN 'Home' ELSE 'Travel' END kind,
                      coalesce(sum(cp.charge_energy_added),0) kwh, count(*) n
               FROM charging_processes cp LEFT JOIN geofences g ON g.id = cp.geofence_id
               WHERE cp.start_date >= %(a)s AND cp.start_date < %(b)s GROUP BY 1""", rng)
    donut = [{"kind": r["kind"], "kwh": float(r["kwh"]), "n": r["n"]} for r in chg]
    tot_kwh = sum(d["kwh"] for d in donut) or 1
    acc = 0.0
    for d in donut:
        d["frac"] = d["kwh"] / tot_kwh; d["off"] = acc; acc += d["frac"]
    pts = q("""SELECT p.drive_id, p.latitude lat, p.longitude lng FROM positions p
               JOIN drives d ON d.id = p.drive_id
               WHERE p.latitude IS NOT NULL AND mod(p.id, 10) = 0
                 AND d.start_date >= %(a)s AND d.start_date < %(b)s ORDER BY p.drive_id, p.date""", rng)
    per = {}
    for p in pts: per.setdefault(p["drive_id"], []).append([round(float(p["lat"]), 5), round(float(p["lng"]), 5)])
    lines = [v for v in per.values() if len(v) > 1]
    years = sorted({yy for yy, _ in _months_with_data()} | {y})
    return render_template("calendar_year.html", y=y, cards=cards, bands=bands, driving=driving,
                           donut=donut, tot_kwh=tot_kwh, lines=lines, years=years,
                           tot_charges=sum(c["charges"] for c in cards), tot_kwh_chg=sum(c["kwh"] for c in cards))


@app.route("/calendar/review")
def calendar_review():
    la_today = datetime.now(ZoneInfo(TZ)).date()
    y = request.args.get("year", la_today.year, type=int) or la_today.year
    a, b = _local_bounds(_date(y, 1, 1), _date(y + 1, 1, 1))
    rng = {"a": a, "b": b, "km": KM_MI, "tz": TZ}
    months, _ = _year_aggs(y)
    tm = sum(months.get(mo, {}).get("miles", 0.0) for mo in months)
    tn = sum(months.get(mo, {}).get("drives", 0) for mo in months)
    best_month = max(((months.get(mo, {}).get("miles", 0.0), _cal.month_name[mo]) for mo in range(1, 13)), default=(0, "—"))
    base = DRIVE_COLS + DRIVE_FROM + " WHERE d.start_date >= %(a)s AND d.start_date < %(b)s"
    p2 = {**DPARAMS(), "a": a, "b": b}
    def one(order):
        r = q(base + f" ORDER BY {order} NULLS LAST LIMIT 1", p2, one=True)
        return drive_row(r) if r else None
    longest = one("d.distance DESC")
    fastest = one("d.speed_max DESC")
    coldest = one("d.outside_temp_avg ASC")
    hottest = one("d.outside_temp_avg DESC")
    busiest = q("""SELECT (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d,
                          coalesce(sum(distance)/%(km)s,0) miles, count(*) n
                   FROM drives WHERE start_date >= %(a)s AND start_date < %(b)s GROUP BY 1 ORDER BY 2 DESC LIMIT 1""", rng, one=True)
    biggest = q(CHARGE_SQL + " WHERE cp.start_date >= %(a)s AND cp.start_date < %(b)s AND cp.charge_energy_added IS NOT NULL ORDER BY cp.charge_energy_added DESC LIMIT 1",
                {**CPARAMS, "a": a, "b": b}, one=True)
    biggest = charge_row(biggest) if biggest else None
    for _r in (coldest, hottest):
        if _r: _r["out_f"] = float(_r["outside_temp_avg"]) * 9 / 5 + 32 if _r.get("outside_temp_avg") is not None else None
    places = [{"place": loc_name(r["g"], r["an"], r["rd"], r["ct"], r["dp"]), "n": r["n"]} for r in q("""SELECT eg.name g, ea.name an, ea.road rd, ea.city ct, ea.display_name dp, count(*) n FROM drives d
                  LEFT JOIN geofences eg ON eg.id = d.end_geofence_id LEFT JOIN addresses ea ON ea.id = d.end_address_id
                  WHERE d.start_date >= %(a)s AND d.start_date < %(b)s GROUP BY 1,2,3,4,5 ORDER BY 6 DESC LIMIT 6""", rng)]
    ups = q("""SELECT version, (start_date AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s)::date d FROM updates
               WHERE start_date >= %(a)s AND start_date < %(b)s ORDER BY start_date""", rng)
    chg_tot = q("""SELECT count(*) n, coalesce(sum(charge_energy_added),0) kwh FROM charging_processes
                   WHERE start_date >= %(a)s AND start_date < %(b)s""", rng, one=True)
    bands = [{"label": _cal.month_abbr[mo], "miles": round(months.get(mo, {}).get("miles", 0.0), 1),
              "eff": None, "wh_mi": None, "n": months.get(mo, {}).get("drives", 0)} for mo in range(1, 13)]
    years = sorted({yy for yy, _ in _months_with_data()} | {y})
    return render_template("calendar_review.html", y=y, miles=tm, drives_n=tn, best_month=best_month,
                           longest=longest, fastest=fastest, coldest=coldest, hottest=hottest,
                           busiest=busiest, biggest=biggest, places=places, ups=ups,
                           chg_n=chg_tot["n"], chg_kwh=float(chg_tot["kwh"]), bands=bands, years=years)



# ---------------- Parked: idle & sleep sessions ----------------
import bisect as _bisect


def _parked_sessions(kind, d_from, d_to, min_hours):
    a, b = _local_bounds(d_from, d_to + timedelta(days=1))
    cap = min(b, datetime.now(timezone.utc).replace(tzinfo=None))
    rng = {"a": a, "b": b}
    states = q("""SELECT state, start_date, end_date FROM states
                  WHERE start_date < %(b)s AND (end_date IS NULL OR end_date > %(a)s) ORDER BY start_date""", rng)
    busy = []
    if kind == "idle":
        for r in q("SELECT start_date, end_date FROM drives WHERE start_date < %(b)s AND (end_date IS NULL OR end_date > %(a)s)", rng):
            busy.append((r["start_date"], r["end_date"] or cap))
        for r in q("SELECT start_date, end_date FROM charging_processes WHERE start_date < %(b)s AND (end_date IS NULL OR end_date > %(a)s)", rng):
            busy.append((r["start_date"], r["end_date"] or cap))
        busy.sort()
    raw = []
    if kind == "sleep":
        raw = [(s["start_date"], s["end_date"] or cap) for s in states if s["state"] == "asleep"]
    else:
        for s in states:
            if s["state"] != "online": continue
            segs = [(s["start_date"], s["end_date"] or cap)]
            for bs, be in busy:
                nxt = []
                for ss, se in segs:
                    if be <= ss or bs >= se: nxt.append((ss, se)); continue
                    if bs > ss: nxt.append((ss, bs))
                    if be < se: nxt.append((be, se))
                segs = nxt
            raw.extend(segs)
    ends = q("""SELECT d.end_date, coalesce(eg.name, ea.display_name) nm FROM drives d
                LEFT JOIN geofences eg ON eg.id = d.end_geofence_id
                LEFT JOIN addresses ea ON ea.id = d.end_address_id
                WHERE d.end_date IS NOT NULL ORDER BY d.end_date""")
    end_ts = [e["end_date"] for e in ends]
    pos = q("""SELECT date, rated_battery_range_km r FROM positions
               WHERE date >= %(a2)s AND date <= %(b)s AND rated_battery_range_km IS NOT NULL ORDER BY date""", {**rng, "a2": a - timedelta(days=2)})
    pos_ts = [p["date"] for p in pos]
    la = ZoneInfo(TZ)
    out = []
    for ss, se in sorted(raw):
        mins = (se - ss).total_seconds() / 60
        if mins < max(min_hours * 60, 10): continue
        i = _bisect.bisect_right(end_ts, ss) - 1
        loc = ends[i]["nm"] if i >= 0 else None
        j = _bisect.bisect_right(pos_ts, ss) - 1; k = _bisect.bisect_right(pos_ts, se) - 1
        loss = None
        if 0 <= j <= k < len(pos) and pos[k]["r"] is not None and pos[j]["r"] is not None:
            dv = (float(pos[j]["r"]) - float(pos[k]["r"])) / KM_MI
            if dv > 0.005: loss = dv
        out.append({"start": ss.replace(tzinfo=timezone.utc).astimezone(la).replace(tzinfo=None),
                    "end": se.replace(tzinfo=timezone.utc).astimezone(la).replace(tzinfo=None),
                    "mins": int(mins), "loc": loc, "loss_mi": loss})
    out.sort(key=lambda s: s["start"], reverse=True)
    return out


@app.route("/parked")
def parked():
    kind = request.args.get("kind", "sleep")
    if kind not in ("sleep", "idle"): kind = "sleep"
    today = datetime.now(ZoneInfo(TZ)).date()
    try: d_from = datetime.strptime(request.args.get("from", ""), "%Y-%m-%d").date()
    except ValueError: d_from = today - timedelta(days=30)
    try: d_to = datetime.strptime(request.args.get("to", ""), "%Y-%m-%d").date()
    except ValueError: d_to = today
    min_h = _argf(request.args, "min_h") or 0.0
    sessions = _parked_sessions(kind, d_from, d_to, min_h)
    tot_mins = sum(s["mins"] for s in sessions)
    return render_template("parked.html", kind=kind, sessions=sessions[:300], total_n=len(sessions),
                           tot_h=tot_mins / 60, d_from=d_from.isoformat(), d_to=d_to.isoformat(), min_h=min_h)


@app.route("/parked.csv")
def parked_csv():
    kind = request.args.get("kind", "sleep")
    if kind not in ("sleep", "idle"): kind = "sleep"
    today = datetime.now(ZoneInfo(TZ)).date()
    try: d_from = datetime.strptime(request.args.get("from", ""), "%Y-%m-%d").date()
    except ValueError: d_from = today - timedelta(days=30)
    try: d_to = datetime.strptime(request.args.get("to", ""), "%Y-%m-%d").date()
    except ValueError: d_to = today
    min_h = _argf(request.args, "min_h") or 0.0
    sessions = _parked_sessions(kind, d_from, d_to, min_h)
    buf = _io.StringIO(); w = _csv.writer(buf)
    w.writerow(["Start", "End", "Duration min", "Location", "Rated miles lost"])
    for s in sessions:
        w.writerow([s["start"], s["end"], s["mins"], s["loc"] or "", round(s["loss_mi"], 2) if s["loss_mi"] else ""])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=parked-{kind}.csv"})



if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
