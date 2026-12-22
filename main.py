import os
import json
import time
from analysis import run_gemini_vision_pipeline
import sqlite3
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, BackgroundTasks
import pytz
from apscheduler.schedulers.background import BackgroundScheduler
import io
import threading
from PIL import Image
from pydantic import BaseModel
from datetime import datetime, time as dtime, timedelta
import html as html_escape
from fastapi.responses import HTMLResponse, FileResponse
from starlette.background import BackgroundTask
import csv
import re
import tempfile
import zipfile

load_dotenv()

app = FastAPI(title="Dietary Study Bot")

ACCESS_TOKEN = os.getenv("META_ACCESS_TOKEN")
PHONE_NUMBER_ID = os.getenv("META_PHONE_NUMBER_ID")
VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN")
from fastapi.staticfiles import StaticFiles

HARDCODED_NUDGES = {
    "breakfast_nudge_1": "Good Morning!☀️ Whenever you get a breather, drop a quick photo of your breakfast. Waiting! ",
    "breakfast_nudge_2": "Starving has never lead to better work 😒 Go grab something to eat and show us proof!",
    "lunch_nudge_1": "What's for lunch today?",
    "lunch_nudge_2": "I know being behind on work is bad. But know what's worse? Acidity.",
    "dinner_nudge_1": "What's for dinner?",
    "dinner_nudge_2": "If it's taking this long, it has to be something yummy. How dare you hide!?",
}


class UpdateMealTypeRequest(BaseModel):
    meal_log_id: int
    meal_type: str


@app.post("/admin/update-meal-type")
def update_meal_type(req: UpdateMealTypeRequest):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "UPDATE test_meal_logs SET meal_type = ? WHERE id = ?",
        (req.meal_type, req.meal_log_id),
    )
    conn.commit()
    conn.close()
    return {"status": "success", "meal_type": req.meal_type}


@app.get("/admin/delete-participant")
def delete_participant(phone: str):
    """Usage in browser:

    https://leodietbot-production.up.railway.app/admin/delete-participant?phone=919567798884
    """
    clean_phone = phone.strip().replace("+", "")

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()

    # 1. Delete associated nutrition records (if any)
    try:
        c.execute("DELETE FROM meal_nutrition WHERE phone_number = ?", (clean_phone,))
        nutrition_deleted = c.rowcount
    except sqlite3.OperationalError:
        nutrition_deleted = 0

    # 2. Delete logged meals
    c.execute("DELETE FROM test_meal_logs WHERE phone_number = ?", (clean_phone,))
    meals_deleted = c.rowcount

    # 3. Delete from users table
    try:
        c.execute("DELETE FROM users WHERE phone_number = ?", (clean_phone,))
        users_deleted = c.rowcount
    except sqlite3.OperationalError:
        users_deleted = 0

    conn.commit()
    conn.close()

    return {
        "status": "success",
        "deleted_phone": clean_phone,
        "deleted_records": {
            "meals": meals_deleted,
            "users": users_deleted,
            "meal_nutrition": nutrition_deleted,
        },
    }


@app.get("/admin/dashboard", response_class=HTMLResponse)
def view_dashboard(
    request: Request,
    phone_filter: str = "ALL",
    day_filter: str = "ALL",
    meal_filter: str = "ALL",
):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()

    now = datetime.now()
    today_date = now.date()
    cutoff_24h = now - timedelta(hours=24)

    # -------------------------------------------------------------
    # 1. Fetch participants, day 1 anchor, and last interaction
    # -------------------------------------------------------------
    # c.execute(
    #     """
    #     SELECT
    #         u.phone_number,
    #         u.start_timestamp,
    #         'active' AS status,
    #         MIN(m.timestamp) AS first_interaction,
    #         MAX(m.timestamp) AS last_interaction
    #     FROM test_meal_logs m
    #     GROUP BY m.phone_number
    #     ORDER BY last_interaction DESC
    # """
    # )
    # users = c.fetchall()

    c.execute(
        """
        SELECT 
            m.phone_number,
            MIN(m.timestamp) AS first_interaction,
            MAX(m.timestamp) AS last_interaction,
            COALESCE(u.status, 'active') AS user_status,
            COUNT(DISTINCT substr(m.timestamp, 1, 10)) AS days_logged
        FROM test_meal_logs m
        LEFT JOIN users u ON m.phone_number = u.phone_number
        GROUP BY m.phone_number
        ORDER BY last_interaction DESC
    """
    )
    participant_records = c.fetchall()

    # Build user starts map for calculating day in meal logs
    user_starts = {}
    for row in participant_records:
        u_phone = row[0]
        first_int = row[1]
        if first_int:
            try:
                clean_first = str(first_int).replace("T", " ")[:10]
                user_starts[u_phone] = datetime.strptime(clean_first, "%Y-%m-%d").date()
            except Exception:
                user_starts[u_phone] = today_date
        else:
            user_starts[u_phone] = today_date
    # -------------------------------------------------------------
    # 2. Fetch distinct phone numbers for the filter dropdown
    # -------------------------------------------------------------
    # c.execute("SELECT DISTINCT phone_number FROM test_meal_logs ORDER BY phone_number")
    all_phones = [row[0] for row in c.fetchall()]

    # -------------------------------------------------------------
    # 3. Fetch all meal logs
    # -------------------------------------------------------------
    c.execute(
        "SELECT id, phone_number, timestamp, caption, image_path, meal_type FROM"
        " test_meal_logs ORDER BY timestamp DESC"
    )
    raw_meals = c.fetchall()

    logged_dates = {}
    for _, m_phone, m_ts, *_ in raw_meals:
        logged_dates.setdefault(m_phone, set()).add(str(m_ts).replace("T", " ")[:10])
    logged_day_index = {
        m_phone: {d: i + 1 for i, d in enumerate(sorted(dates))}
        for m_phone, dates in logged_dates.items()
    }

    # -------------------------------------------------------------
    # Helper to parse dates safely
    # -------------------------------------------------------------
    def parse_dt(val):
        if not val:
            return None
        if isinstance(val, (int, float)):
            return datetime.fromtimestamp(val)
        if isinstance(val, str):
            for fmt in (
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S",
            ):
                try:
                    return datetime.strptime(val[:19], fmt)
                except ValueError:
                    pass
        return None

    # -------------------------------------------------------------
    # Build Table 1 Rows (Participants)
    # -------------------------------------------------------------
    participant_rows = []
    for phone, first_int, last_int, user_status, days_logged in participant_records:
        print(f"[Dashboard Row] Rendering {phone}...")
        first_dt = None
        last_dt = None
        try:
            first_dt = datetime.fromisoformat(str(first_int))
        except Exception:
            pass
        try:
            last_dt = datetime.fromisoformat(str(last_int))
        except Exception:
            pass

        reg_str = first_dt.strftime("%Y-%m-%d %H:%M:%S") if first_dt else "N/A"
        last_str = last_dt.strftime("%Y-%m-%d %H:%M:%S") if last_dt else "Never logged"

        # 1. Determine inactivity strictly within the active study window
        is_silent_24h = bool(last_dt and last_dt < cutoff_24h)

        # 2. Study day = number of different days with a logged meal (no log, no progress)
        study_day = days_logged or 0

        # 3. RULE: Completion takes absolute precedence
        if study_day >= STUDY_LENGTH_DAYS:
            status_label = "completed"
            badge_style = "background:#f1f5f9; color:#475569; border:1px solid #cbd5e1;"
            day_badge = (
                "<span style='color:#16a34a; font-weight:700;'>Completed (Day"
                " 15)</span>"
            )
        elif is_silent_24h:
            status_label = "inactive"
            badge_style = "background:#fee2e2; color:#ef4444; border:1px solid #fca5a5;"
            day_badge = (
                f"<span style='color:#ef4444; font-weight:700;'>Paused at Day"
                f" {study_day}</span>"
            )
        elif first_dt:
            status_label = "active"
            badge_style = "background:#dcfce7; color:#16a34a; border:1px solid #86efac;"
            day_badge = (
                f"<span style='color:#2563eb; font-weight:700;'>Day {study_day}</span>"
            )
        else:
            status_label = "not started"
            badge_style = "background:#f8fafc; color:#94a3b8; border:1px solid #e2e8f0;"
            day_badge = "<span style='color:#94a3b8;'>Not started</span>"
        participant_rows.append(
            f"""
            <tr style="border-bottom: 1px solid #e2e8f0;">
                <td style="padding:12px; font-family:monospace;">{phone}</td>
                <td style="padding:12px; color:#475569;">{reg_str}</td>
                <td style="padding:12px;">{day_badge}</td>
                <td style="padding:12px;">
                    <span style="padding:4px 10px; border-radius:12px; font-size:12px; font-weight:600; {badge_style}">
                        {status_label}
                    </span>
                </td>
                <td style="padding:12px; font-weight:500; color:{'#16a34a' if last_dt else '#94a3b8'};">{last_str}</td>
            </tr>
        """
        )

    # -------------------------------------------------------------
    # Build Table 2 Rows (Meals)
    # -------------------------------------------------------------
    meal_rows = []
    meal_options = ["Breakfast", "Lunch", "Snacks", "Dinner"]

    for row in raw_meals:
        m_id, phone, ts_str, caption, img_path, saved_type = row

        # Calculate Study Day
        try:
            raw_calc_day = logged_day_index[phone][str(ts_str).replace("T", " ")[:10]]
            calc_day = max(1, min(STUDY_LENGTH_DAYS, raw_calc_day))
            day_label = f"Day {calc_day}"
        except Exception:
            calc_day = 1
            day_label = "Day 1"

        current_meal_type = saved_type or get_default_meal_type(ts_str)

        # Filter logic
        if phone_filter != "ALL" and phone != phone_filter:
            continue
        if day_filter != "ALL" and str(calc_day) != str(day_filter).replace("Day ", ""):
            continue
        if meal_filter != "ALL" and current_meal_type.lower() != meal_filter.lower():
            continue

        # Build Meal Type Dropdown
        dropdown_opts = "".join(
            [
                f"<option value='{opt}' {'selected' if opt.lower() == current_meal_type.lower() else ''}>{opt}</option>"
                for opt in meal_options
            ]
        )
        meal_type_select = f"""
            <select class="type-select" onchange="saveMealType({m_id}, this)">
                {dropdown_opts}
            </select>
        """

        # Image Cell
        if img_path and img_path != "text_only" and os.path.exists(img_path):
            img_name = os.path.basename(img_path)
            img_html = f"<a href='/view-images/{img_name}' target='_blank'><img src='/view-images/{img_name}' style='width:60px; height:60px; object-fit:cover; border-radius:6px; border:1px solid #cbd5e1;'></a>"
        else:
            img_html = "<span style='color:#94a3b8;'>Text Only</span>"

        # JSON Analysis Cell
        json_path = (
            f"{os.path.splitext(img_path)[0]}_analysis.json"
            if (img_path and img_path != "text_only")
            else ""
        )
        if json_path and os.path.exists(json_path):
            try:
                with open(json_path, "r", encoding="utf-8") as jf:
                    parsed_data = json.load(jf)
                pretty_json = html_escape.escape(json.dumps(parsed_data, indent=2))
                json_cell = f"""
                    <details>
                        <summary style="cursor:pointer; color:#2563eb; font-weight:600; font-size:13px;">▶ View JSON</summary>
                        <pre class="json-box">{pretty_json}</pre>
                    </details>
                """
            except Exception as err:
                json_cell = f"<span style='color:#ef4444;'>Error: {html_escape.escape(str(err))}</span>"
        else:
            json_cell = (
                "<span style='color:#d97706; font-style:italic;'>Analysis"
                " pending</span>"
            )

        meal_rows.append(
            f"""
            <tr style="border-bottom: 1px solid #e2e8f0;">
                <td style="padding:12px; font-family:monospace;">{phone}</td>
                <td style="padding:12px;"><span style="background:#e0f2fe; color:#0369a1; padding:3px 8px; border-radius:12px; font-weight:700; font-size:12px;">{day_label}</span></td>
                <td style="padding:12px;">{meal_type_select}</td>
                <td style="padding:12px; color:#64748b; font-size:13px;">{ts_str}</td>
                <td style="padding:12px;">{html_escape.escape(caption or '')}</td>
                <td style="padding:12px;">{img_html}</td>
                <td style="padding:12px;">{json_cell}</td>
            </tr>
        """
        )

    # Filter dropdown options
    phone_select_html = "".join(
        [
            f"<option value='{p}' {'selected' if phone_filter == p else ''}>{p}</option>"
            for p in all_phones
        ]
    )
    day_select_html = "".join(
        [
            f"<option value='{i}' {'selected' if day_filter == str(i) else ''}>Day {i}</option>"
            for i in range(1, 16)
        ]
    )
    meal_select_html = "".join(
        [
            f"<option value='{m}' {'selected' if meal_filter == m else ''}>{m}</option>"
            for m in meal_options
        ]
    )

    print(f"[DEBUG CHECK] Total rows in participant_rows list: {len(participant_rows)}")
    stats_html = render_stats_section(compute_study_stats(c))
    # -------------------------------------------------------------
    # Complete Page HTML
    # -------------------------------------------------------------
    page_html = f"""<!DOCTYPE html>
    <html>
    <head>
        <title>Dietary Study Dashboard</title>
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; padding: 24px; background: #f8fafc; color: #1e293b; }}
            h2 {{ margin-top: 32px; color: #0f172a; }}
            table {{ width: 100%; border-collapse: collapse; background: white; border-radius: 8px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.1); margin-bottom: 24px; }}
            th, td {{ padding: 12px 16px; text-align: left; border-bottom: 1px solid #e2e8f0; font-size: 14px; vertical-align: middle; }}
            th {{ background: #0f172a; color: white; }}
            .filters {{ display: flex; gap: 14px; margin-bottom: 20px; align-items: center; background: white; padding: 14px 18px; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,0.06); }}
            .filters label {{ font-size: 13px; font-weight: 600; color: #475569; }}
            .filters select {{ padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 4px; font-size: 13px; background: white; }}
            .filters button {{ background: #0f172a; color: white; border: none; padding: 7px 14px; border-radius: 4px; font-size: 13px; cursor: pointer; }}
            .filters a {{ color: #64748b; font-size: 13px; text-decoration: none; margin-left: 6px; }}
            .type-select {{ padding: 4px 8px; border: 1px solid #cbd5e1; border-radius: 4px; font-size: 13px; background: white; cursor: pointer; }}
            pre.json-box {{ background: #f1f5f9; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px; font-size: 11px; white-space: pre-wrap; word-break: break-word; max-height: 250px; overflow-y: auto; margin-top: 8px; }}
            .stat-hero {{ background: #0f172a; color: white; border-radius: 8px; padding: 20px 24px; margin-bottom: 16px; }}
            .stat-hero .stat-label, .stat-hero .stat-note {{ color: #cbd5e1; }}
            .stat-hero-value {{ font-size: 44px; font-weight: 700; margin: 4px 0; }}
            .stat-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; }}
            .stat-tile {{ background: white; border-radius: 8px; padding: 16px 20px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }}
            .stat-label {{ font-size: 13px; font-weight: 600; color: #475569; }}
            .stat-value {{ font-size: 32px; font-weight: 700; color: #0f172a; margin: 4px 0; }}
            .stat-note {{ font-size: 12px; color: #64748b; }}
            .stat-footnote {{ font-size: 12px; color: #64748b; margin-top: 12px; }}
            .search-box {{ width: 100%; max-width: 400px; padding: 10px 14px; margin-bottom: 20px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 14px; outline: none; }}
        </style>
        <script>
            function filterByPhone() {{
                var input = document.getElementById("phoneSearch");
                var filter = input.value.toUpperCase();
                var table = document.getElementById("participantsTable");
                var tr = table.getElementsByTagName("tr");
                for (var i = 1; i < tr.length; i++) {{
                    var td = tr[i].getElementsByTagName("td")[0];
                    if (td) {{
                        var txtValue = td.textContent || td.innerText;
                        tr[i].style.display = txtValue.toUpperCase().indexOf(filter) > -1 ? "" : "none";
                    }}
                }}
            }}

            async function saveMealType(mealId, selectElement) {{
                selectElement.style.borderColor = "#2563eb";
                try {{
                    const res = await fetch('/admin/update-meal-type', {{
                        method: 'POST',
                        headers: {{ 'Content-Type': 'application/json' }},
                        body: JSON.stringify({{ meal_log_id: mealId, meal_type: selectElement.value }})
                    }});
                    if (res.ok) {{
                        selectElement.style.borderColor = "#22c55e";
                        setTimeout(() => selectElement.style.borderColor = "#cbd5e1", 1500);
                    }} else {{
                        alert('Could not update meal type.');
                        selectElement.style.borderColor = "#ef4444";
                    }}
                }} catch (e) {{
                    alert('Network error updating meal type: ' + e);
                    selectElement.style.borderColor = "#ef4444";
                }}
            }}
        </script>
    </head>
    <body>
        <h2>Study Overview</h2>
        {stats_html}

        <h2>Registered Participants</h2>
        <input type="text" id="phoneSearch" class="search-box" placeholder="Search by phone number..." onkeyup="filterByPhone()" />
        <table id="participantsTable">
            <thead>
                <tr>
                    <th>Phone Number</th>
                    <th>Registered At</th>
                    <th>Study Day</th>
                    <th>Status</th>
                    <th>Last Interaction</th>
                </tr>
            </thead>
            <tbody>
                {''.join(participant_rows)}
            </tbody>
        </table>

        <h2>Logged Meals & Drinks</h2>
        <form method="get" action="/admin/dashboard" class="filters">
            <label>Phone:
                <select name="phone_filter">
                    <option value="ALL">All Participants</option>
                    {phone_select_html}
                </select>
            </label>

            <label>Day:
                <select name="day_filter">
                    <option value="ALL">All Days</option>
                    {day_select_html}
                </select>
            </label>

            <label>Meal Type:
                <select name="meal_filter">
                    <option value="ALL">All Types</option>
                    {meal_select_html}
                </select>
            </label>

            <button type="submit">Apply Filter</button>
            <a href="/admin/dashboard">Reset</a>
        </form>
        
        <table id="mealsTable">
            <thead>
                <tr>
                    <th>Phone Number</th>
                    <th>Day</th>
                    <th>Meal Type</th>
                    <th>Timestamp</th>
                    <th>Note / Caption</th>
                    <th>Photo</th>
                    <th>Analysis</th>
                </tr>
            </thead>
            <tbody>
                {''.join(meal_rows)}
            </tbody>
        </table>
    </body>
    </html>"""
    conn.close()

    return HTMLResponse(page_html)


def init_storage():
    target_dir = "/app/data"
    if os.path.exists(target_dir):
        # Try candidate database names in case one already exists with bad permissions or as a directory
        for db_name in ["study.db", "test_study.db"]:
            db_path = os.path.join(target_dir, db_name)
            if os.path.isdir(db_path):
                db_path = os.path.join(db_path, "study.db")
            try:
                conn = sqlite3.connect(db_path)
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS _test_check (id INTEGER PRIMARY KEY)"
                )
                conn.close()
                images_dir = os.path.join(target_dir, "images")
                os.makedirs(images_dir, exist_ok=True)
                print(
                    f"[Storage] Persistent volume active. Connected to SQLite: {db_path}"
                )
                return target_dir, images_dir, db_path
            except Exception as e:
                print(f"[Storage] Cannot use {db_path}: {e}")

    os.makedirs("images", exist_ok=True)
    print("[Storage] Using local fallback: test_study.db")
    return ".", "images", "test_study.db"


DATA_DIR, IMAGE_DIR, DB_FILE = init_storage()
app.mount("/view-images", StaticFiles(directory=IMAGE_DIR), name="images")


def _slug(text: str, max_len: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-")[:max_len] or "photo"


@app.get("/admin/export-photos")
def export_photos(phone: str = None):
    """Downloads a ZIP of all meal photos, organised by participant and study day.

    <phone>/Day_NN_<date>/<time>_<meal type>_<caption>.jpg, where Day N is the Nth
    day the participant logged a meal. meals.csv lists every log (text-only too) with the
    AI nutrition estimates. Folder dates/times are server time (UTC), the same as the
    dashboard; meals.csv also has IST. ?phone=91... exports one person.
    """
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    query = (
        "SELECT m.id, m.phone_number, m.timestamp, m.caption, m.image_path, m.meal_type,"
        " n.identified_items, n.meal_type, n.food_source_type, n.staple_format,"
        " n.protein_grams, n.carbs_grams, n.fat_grams, n.fiber_grams,"
        " n.protein_source_type, n.is_caffeine_or_sugar_crutch, n.primary_fuel_source,"
        " n.crash_risk_level"
        " FROM test_meal_logs m"
        " LEFT JOIN meal_nutrition n ON n.id = ("
        "   SELECT MAX(id) FROM meal_nutrition WHERE meal_log_id = m.id)"
    )
    params = ()
    if phone:
        query += " WHERE m.phone_number = ?"
        params = (phone,)
    c.execute(query + " ORDER BY m.phone_number, m.timestamp", params)
    logs = c.fetchall()
    conn.close()

    # Day N = Nth distinct date with a logged meal, per participant
    dates_by_phone = {}
    for _, p, ts, *_ in logs:
        dates_by_phone.setdefault(p, set()).add(str(ts).replace("T", " ")[:10])
    day_index = {
        p: {d: i + 1 for i, d in enumerate(sorted(dates))}
        for p, dates in dates_by_phone.items()
    }

    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    tmp.close()
    index_rows = []
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as zf:
        for log_id, p, ts, caption, img_path, meal_type, *ai in logs:
            ts_clean = str(ts).replace("T", " ")[:19]
            try:
                ts_ist = (
                    datetime.strptime(ts_clean, "%Y-%m-%d %H:%M:%S") + timedelta(hours=5, minutes=30)
                ).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                ts_ist = ""
            date = ts_clean[:10]
            day = day_index[p][date]
            zip_path = "(text only)" if (not img_path or img_path == "text_only") else "(photo file missing)"
            if img_path and img_path != "text_only" and os.path.exists(img_path):
                name = f"{ts_clean[11:19].replace(':', '')}_{meal_type or 'meal'}_{_slug(caption)}_{log_id}.jpg"
                zip_path = f"{p}/Day_{day:02d}_{date}/{name}"
                zf.write(img_path, zip_path)
            index_rows.append(
                [p, day, date, ts_clean, ts_ist, meal_type or "", caption or "", zip_path]
                + ["" if v is None else v for v in ai]
            )

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "phone", "study_day", "date", "timestamp_utc", "timestamp_ist", "meal_type",
                "caption", "photo_in_zip",
                # AI (vision model) estimates, blank for text-only logs
                "ai_items", "ai_meal_type", "ai_food_source", "ai_staple_format",
                "ai_protein_g", "ai_carbs_g", "ai_fat_g", "ai_fiber_g", "ai_protein_source",
                "ai_caffeine_or_sugar_crutch", "ai_primary_fuel", "ai_crash_risk",
            ]
        )
        writer.writerows(index_rows)
        zf.writestr("meals.csv", buf.getvalue())

    filename = f"leodietbot_photos_{phone or 'all'}_{datetime.now():%Y%m%d}.zip"
    return FileResponse(
        tmp.name,
        media_type="application/zip",
        filename=filename,
        background=BackgroundTask(os.remove, tmp.name),
    )


# 1. Initialize SQLite Database
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    # Participants table: anchors their individual 15-day clock
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            phone_number TEXT PRIMARY KEY,
            first_name TEXT,
            start_timestamp INTEGER,
            status TEXT DEFAULT 'active'
        )
    """
    )

    try:
        c.execute("ALTER TABLE users ADD COLUMN dropoff_sent INTEGER DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists, safe to ignore

    # c.execute("UPDATE users SET dropoff_sent = 0 WHERE phone_number = ?", (sender,))

    c.execute(
        """
        CREATE TABLE IF NOT EXISTS test_meal_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone_number TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            caption TEXT,
            image_path TEXT
        )
    """
    )

    try:
        c.execute("ALTER TABLE test_meal_logs ADD COLUMN meal_type TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists, safe to ignore

    c.execute(
        """CREATE TABLE IF NOT EXISTS meal_nutrition (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meal_log_id INTEGER,
    phone_number TEXT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    identified_items TEXT,              -- JSON string list of items
    meal_type TEXT,
    food_source_type TEXT,
    staple_format TEXT,
    protein_grams REAL,
    carbs_grams REAL,
    fat_grams REAL,
    fiber_grams REAL,
    protein_source_present BOOLEAN,
    protein_source_type TEXT,
    is_caffeine_or_sugar_crutch BOOLEAN,
    primary_fuel_source TEXT,
    crash_risk_level TEXT,
    raw_json TEXT,
    FOREIGN KEY (meal_log_id) REFERENCES test_meal_logs(id),
    FOREIGN KEY (phone_number) REFERENCES users(phone_number)
    )
    """
    )

    try:
        c.execute("ALTER TABLE users ADD COLUMN completed_notified INTEGER DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Epoch seconds of the participant's most recent inbound WhatsApp message (any type)
    try:
        c.execute("ALTER TABLE users ADD COLUMN last_inbound_at INTEGER")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Delivery tracking for the day_15 thank-you: Meta's message id and its latest status
    # ...and the same for the latest dropoff_1 nudge
    for column in (
        "completion_wamid TEXT",
        "completion_status TEXT",
        "dropoff_wamid TEXT",
        "dropoff_status TEXT",
    ):
        try:
            c.execute(f"ALTER TABLE users ADD COLUMN {column}")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    conn.commit()
    conn.close()


init_db()


# 2. Worker to download media, save to disk, record in DB, and reply
def process_incoming_meal(media_id: str, sender: str, caption: str):
    conn = None
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
    try:
        # A. Fetch binary download URL from Meta
        media_info_url = f"https://graph.facebook.com/v20.0/{media_id}"
        meta_res = requests.get(media_info_url, headers=headers).json()
        download_url = meta_res.get("url")

        if not download_url:
            print(f"[Error] Could not retrieve media URL for ID: {media_id}")
            print(f"Meta Response: {meta_res}")
            return

        # B. Download raw binary image
        img_response = requests.get(download_url, headers=headers)
        if img_response.status_code != 200:
            print(f"[Error] Failed to download image bytes: {img_response.status_code}")
            return

        # Save to images directory
        filename = os.path.join(
            IMAGE_DIR, f"{sender}_{int(datetime.now().timestamp())}.jpg"
        )

        image = Image.open(io.BytesIO(img_response.content))
        image = image.convert("RGB")
        image.thumbnail((1024, 1024))  # keeps aspect ratio, shrinks max edge
        image.save(filename, "JPEG", optimize=True, quality=75)

        # 2. Connect and execute
        conn = sqlite3.connect(DB_FILE)
        c = conn.cursor()
        c.execute(
            "INSERT INTO test_meal_logs (phone_number, timestamp, caption, image_path) VALUES (?, ?, ?, ?)",
            (sender, datetime.now(), caption, filename),
        )
        conn.commit()
        meal_log_id = c.lastrowid

        # D. Send WhatsApp confirmation reply
        ack_endpoint = f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"

        headers = {
            "Authorization": f"Bearer {ACCESS_TOKEN}",
            "Content-Type": "application/json",
        }

        payload = {
            "messaging_product": "whatsapp",
            "to": sender,
            "type": "text",
            "text": {"body": "Logged! 📸 Meal recorded."},
        }
        requests.post(ack_endpoint, headers=headers, json=payload)

        # --- GEMINI PROCESSING TEST ---
        print(f"[Test] Sending {filename} to Gemini...")
        try:
            # Run the analysis
            gemini_output = run_gemini_vision_pipeline(filename, caption)

            # 1. Print directly to Railway Logs so you can see it live
            print(
                f"--- GEMINI ANALYSIS SUCCESS ---\n{json.dumps(gemini_output, indent=2)}"
            )

            # 2. Save to a local JSON file in your persistent volume
            base_name, _ = os.path.splitext(filename)
            output_filepath = f"{base_name}_analysis.json"
            with open(output_filepath, "w", encoding="utf-8") as json_file:
                json.dump(gemini_output, json_file, indent=2, ensure_ascii=False)

            if conn and meal_log_id:
                save_meal_nutrition(c, meal_log_id, sender, gemini_output)
                conn.commit()

        except Exception as e:
            print(f"--- GEMINI PROCESSING FAILED ---\n{e}")

        # C. Insert into SQLite
        # conn = sqlite3.connect(DB_FILE)
        # c = conn.cursor()
        # c.execute(
        #     "INSERT INTO test_meal_logs (phone_number, timestamp, caption, image_path) VALUES (?, ?, ?, ?)",
        #     (sender, datetime.now(), caption, filename),
        # )
        # conn.commit()
        # conn.close()
        # print(f"[Success] Saved meal from {sender} -> {filename}")

    except Exception as e:
        print(f"[Exception] Failed processing message from {sender}: {e}")

    finally:
        if conn:
            conn.close()


def save_meal_nutrition(c, meal_log_id, sender, output: dict):
    c.execute(
        """
        INSERT INTO meal_nutrition (
            meal_log_id, phone_number, identified_items, meal_type,
            food_source_type, staple_format, protein_grams, carbs_grams,
            fat_grams, fiber_grams, protein_source_present, protein_source_type,
            is_caffeine_or_sugar_crutch, primary_fuel_source, crash_risk_level, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """,
        (
            meal_log_id,
            sender,
            json.dumps(output.get("identified_items", [])),
            output.get("meal_type"),
            output.get("food_source_type"),
            output.get("staple_format"),
            output.get("estimated_protein_grams", 0.0),
            output.get("estimated_carbs_grams", 0.0),
            output.get("estimated_fat_grams", 0.0),
            output.get("estimated_fiber_grams", 0.0),
            output.get("protein_source_present", False),
            output.get("protein_source_type"),
            output.get("is_caffeine_or_sugar_crutch", False),
            output.get("primary_fuel_source"),
            output.get("crash_risk_level"),
            json.dumps(output),
        ),
    )


# --- BACKFILL: re-run the vision analysis on photos that never got one ---

BACKFILL_GAP_SECONDS = float(os.getenv("BACKFILL_GAP_SECONDS", "3"))
backfill_state = {"running": False, "total": 0, "done": 0, "failed": []}


def find_unanalysed_photos(c, phone: str = None):
    """Photo logs with no meal_nutrition row. Returns (analysable, missing_file)."""
    query = """
        SELECT m.id, m.phone_number, m.image_path, m.caption
        FROM test_meal_logs m
        WHERE m.image_path IS NOT NULL AND m.image_path != 'text_only'
          AND NOT EXISTS (SELECT 1 FROM meal_nutrition n WHERE n.meal_log_id = m.id)
    """
    params = ()
    if phone:
        query += " AND m.phone_number = ?"
        params = (phone,)
    c.execute(query + " ORDER BY m.timestamp", params)
    analysable, missing = [], []
    for row in c.fetchall():
        (analysable if os.path.exists(row[2]) else missing).append(row)
    return analysable, missing


def run_backfill(rows):
    backfill_state.update(running=True, total=len(rows), done=0, failed=[])
    try:
        for log_id, phone, img_path, caption in rows:
            try:
                output = run_gemini_vision_pipeline(img_path, caption or "")
                with open(f"{os.path.splitext(img_path)[0]}_analysis.json", "w", encoding="utf-8") as jf:
                    json.dump(output, jf, indent=2, ensure_ascii=False)
                conn = sqlite3.connect(DB_FILE)
                save_meal_nutrition(conn.cursor(), log_id, phone, output)
                conn.commit()
                conn.close()
                backfill_state["done"] += 1
                print(f"[Backfill] Analysed log {log_id} ({backfill_state['done']}/{len(rows)})")
            except Exception as e:
                backfill_state["failed"].append({"meal_log_id": log_id, "error": str(e)[:200]})
                print(f"[Backfill] Failed log {log_id}: {e}")
            time.sleep(BACKFILL_GAP_SECONDS)
    finally:
        backfill_state["running"] = False
        print(f"[Backfill] Finished: {backfill_state['done']} analysed, {len(backfill_state['failed'])} failed.")


@app.get("/admin/backfill-analysis")
def backfill_analysis(apply: bool = False, phone: str = None):
    """Preview (default) or apply=true: analyse photos that have no nutrition data yet.

    Runs in the background, one photo every few seconds. Re-open this URL (without apply)
    to see progress; photos that fail stay unanalysed and can be retried with apply=true.
    """
    conn = sqlite3.connect(DB_FILE)
    analysable, missing = find_unanalysed_photos(conn.cursor(), phone)
    conn.close()
    status = {
        "unanalysed_photos": len(analysable),
        "photo_file_missing": len(missing),
        "backfill": dict(backfill_state),
    }
    if apply:
        if backfill_state["running"]:
            status["started"] = False
            status["detail"] = "A backfill is already running"
        elif analysable:
            threading.Thread(target=run_backfill, args=(analysable,), daemon=True).start()
            status["started"] = True
            status["detail"] = f"Analysing {len(analysable)} photo(s), ~{BACKFILL_GAP_SECONDS:.0f}s apart"
    return status


def get_default_meal_type(timestamp_str: str) -> str:
    """Categorises meal by time:

    07:00 - 11:30 -> Breakfast
    11:30 - 15:00 -> Lunch
    15:00 - 19:00 -> Snacks
    19:00 - 07:00 -> Dinner
    """
    try:
        if isinstance(timestamp_val, str):
            dt = datetime.fromisoformat(timestamp_val)
        elif isinstance(timestamp_val, (int, float)):
            dt = datetime.fromtimestamp(timestamp_val)
        else:
            dt = timestamp_val
    except Exception:
        dt = datetime.now()

    t = dt.time()
    if dtime(7, 0) <= t < dtime(11, 30):
        return "Breakfast"
    elif dtime(11, 30) <= t < dtime(15, 0):
        return "Lunch"
    elif dtime(15, 0) <= t < dtime(19, 0):
        return "Snacks"
    else:
        return "Dinner"


COMPLETION_TEMPLATE_NAME = "day_15"
DROPOFF_TEMPLATE_NAME = "dropoff_1"
TEMPLATE_LANGUAGE = os.getenv("TEMPLATE_LANGUAGE", "en")  # "en_US" if the templates were created as English (US)

# A study day only counts if a meal was logged that day: 15 logged days = completed
STUDY_LENGTH_DAYS = 15
DROPOFF_SILENCE = timedelta(hours=24)

# Safety switch: until TEMPLATES_LIVE=1 is set, the scheduled/triggered day_15 and dropoff_1
# jobs only log who WOULD receive a template. Nothing is sent and nothing is marked in the DB.
TEMPLATES_LIVE = os.getenv("TEMPLATES_LIVE", "0") == "1"

# Seconds between thank-you sends, to stay under Meta's rate limit
COMPLETION_SEND_GAP_SECONDS = float(os.getenv("COMPLETION_SEND_GAP_SECONDS", "15"))


def record_inbound_activity(sender: str, msg_timestamp: int):
    """Stamps the participant's last post and re-arms the drop-off for their next silence."""
    try:
        conn = sqlite3.connect(DB_FILE)
        conn.execute(
            """
            UPDATE users
            SET last_inbound_at = MAX(COALESCE(last_inbound_at, 0), ?), dropoff_sent = 0
            WHERE phone_number = ?
        """,
            (msg_timestamp, sender),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Activity Error] Could not record activity for {sender}: {e}")


def _parse_db_ts(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value).replace("T", " ")[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def get_participant_activity(c):
    """One row per participant with a logged meal: study day and time of last post."""
    c.execute(
        """
        SELECT
            m.phone_number,
            MIN(m.timestamp) AS first_log,
            MAX(m.timestamp) AS last_log,
            u.status,
            u.last_inbound_at,
            u.dropoff_sent,
            u.completed_notified,
            COUNT(DISTINCT substr(m.timestamp, 1, 10)) AS days_logged,
            u.completion_status,
            u.dropoff_status
        FROM test_meal_logs m
        LEFT JOIN users u ON m.phone_number = u.phone_number
        GROUP BY m.phone_number
    """
    )
    now = datetime.now()
    participants = []
    for (
        phone,
        first_log,
        last_log,
        status,
        last_inbound_at,
        dropoff_sent,
        completed_notified,
        days_logged,
        completion_status,
        dropoff_status,
    ) in c.fetchall():
        first_dt = _parse_db_ts(first_log)
        if not first_dt:
            continue

        # Last post = latest of the last logged meal and the last inbound message of any kind
        last_post = _parse_db_ts(last_log)
        if last_inbound_at:
            inbound_dt = datetime.fromtimestamp(last_inbound_at)
            if not last_post or inbound_dt > last_post:
                last_post = inbound_dt

        participants.append(
            {
                "phone": phone,
                "status": status,
                "first_log": first_dt,
                "last_post": last_post,
                "hours_silent": round((now - last_post).total_seconds() / 3600, 1),
                "dropoff_sent": bool(dropoff_sent),
                "completed_notified": bool(completed_notified),
                "days_logged": days_logged,
                "completion_status": completion_status,
                "dropoff_status": dropoff_status,
            }
        )
    return participants


# Dashboard headline numbers. A participant counts as dropped off once they have been
# silent for DROPPED_OFF_AFTER without finishing (or were marked dropped_out by an admin fix).
# Silence shorter than that is "in progress", so people who skip a day are not counted as lost.
DROPPED_OFF_AFTER = timedelta(hours=72)


def compute_study_stats(c):
    """Registered / completed / in progress / dropped off, plus photo counts, for the dashboard."""
    now = datetime.now()

    c.execute(
        """
        SELECT phone_number, status, start_timestamp, last_inbound_at FROM users
    """
    )
    people = {
        phone: {
            "status": status,
            "start": datetime.fromtimestamp(start_ts) if start_ts else None,
            "last_inbound": datetime.fromtimestamp(last_in) if last_in else None,
            "days_logged": 0,
            "last_log": None,
        }
        for phone, status, start_ts, last_in in c.fetchall()
    }

    # Anyone who logged a meal counts as registered, even without a users row
    c.execute(
        """
        SELECT phone_number, MAX(timestamp), COUNT(DISTINCT substr(timestamp, 1, 10))
        FROM test_meal_logs GROUP BY phone_number
    """
    )
    for phone, last_log, days_logged in c.fetchall():
        p = people.setdefault(
            phone, {"status": None, "start": None, "last_inbound": None}
        )
        p["days_logged"] = days_logged or 0
        p["last_log"] = _parse_db_ts(last_log)

    completed = in_progress = dropped_off = 0
    for p in people.values():
        if p["days_logged"] >= STUDY_LENGTH_DAYS:
            completed += 1
            continue
        seen = [d for d in (p["last_log"], p["last_inbound"], p["start"]) if d]
        last_seen = max(seen) if seen else None
        if p["status"] == "dropped_out" or (
            last_seen is None or now - last_seen >= DROPPED_OFF_AFTER
        ):
            dropped_off += 1
        else:
            in_progress += 1

    c.execute(
        """
        SELECT
            SUM(CASE WHEN image_path IS NOT NULL AND image_path != 'text_only' THEN 1 ELSE 0 END),
            SUM(CASE WHEN image_path = 'text_only' THEN 1 ELSE 0 END)
        FROM test_meal_logs
    """
    )
    photos, text_notes = c.fetchone()

    registered = len(people)
    return {
        "registered": registered,
        "completed": completed,
        "in_progress": in_progress,
        "dropped_off": dropped_off,
        "photos_logged": photos or 0,
        "text_notes_logged": text_notes or 0,
        "completion_rate": round(100 * completed / registered, 1) if registered else 0.0,
        "dropped_off_after_hours": int(DROPPED_OFF_AFTER.total_seconds() // 3600),
    }


def render_stats_section(stats):
    """The summary strip at the top of /admin/dashboard."""
    hours = stats["dropped_off_after_hours"]
    tiles = [
        ("Registered participants", stats["registered"], "Signed up or logged at least one meal"),
        ("Completed", stats["completed"], f"Logged meals on {STUDY_LENGTH_DAYS} different days"),
        ("Dropped off", stats["dropped_off"], f"Not finished and silent for {hours}h or more"),
        ("Meal photos logged", stats["photos_logged"], f"Plus {stats['text_notes_logged']} text-only notes"),
    ]
    tiles_html = "".join(
        f"""
            <div class="stat-tile">
                <div class="stat-label">{label}</div>
                <div class="stat-value">{value:,}</div>
                <div class="stat-note">{note}</div>
            </div>"""
        for label, value, note in tiles
    )
    return f"""
        <div class="stat-hero">
            <div class="stat-label">Completion rate</div>
            <div class="stat-hero-value">{stats['completion_rate']}%</div>
            <div class="stat-note">{stats['completed']} of {stats['registered']} registered participants completed.
                {stats['in_progress']} still in progress.</div>
        </div>
        <div class="stat-grid">{tiles_html}
        </div>
        <p class="stat-footnote">Registered = completed + in progress + dropped off. A participant counts as dropped off
            once they have gone {hours} hours without posting before reaching {STUDY_LENGTH_DAYS} logged days. If they post again,
            they move back to in progress (unless they were marked dropped_out).</p>
    """



def send_template(phone_number: str, template_name: str) -> bool:
    return send_template_get_id(phone_number, template_name) is not None


def send_template_get_id(phone_number: str, template_name: str):
    """Sends an approved Meta template (works outside the 24-hour service window).

    Returns Meta's message id (wamid) if accepted, else None. Accepted is not delivered:
    delivery failures arrive later as a 'statuses' webhook (see handle_message_statuses).
    """
    endpoint = f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": phone_number,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": TEMPLATE_LANGUAGE},
        },
    }

    try:
        res = requests.post(endpoint, headers=headers, json=payload, timeout=10)
        if res.status_code == 200:
            print(f"[Template] Accepted {template_name} for {phone_number}")
            messages = res.json().get("messages") or [{}]
            return messages[0].get("id") or "unknown"
        print(
            f"[Template Error] Meta rejected {template_name} for {phone_number}: {res.status_code} - {res.text}"
        )
        return None
    except Exception as e:
        print(f"[Template Exception] {template_name} to {phone_number}: {e}")
        return None


def completion_skip_reason(p):
    """Why a participant would NOT get day_15 right now (None = they would get it)."""
    if p["completed_notified"]:
        return "thank-you already sent"
    if p["days_logged"] < STUDY_LENGTH_DAYS:
        return f"logged on {p['days_logged']} of {STUDY_LENGTH_DAYS} days"
    return None


def find_completion_candidates(c):
    """Logged a meal on 15 different days and hasn't been sent the thank-you yet."""
    return [p for p in get_participant_activity(c) if completion_skip_reason(p) is None]


def check_and_send_study_completions(dry_run: bool = None):
    """Sends the day_15 thank-you template to participants who completed the study."""
    if dry_run is None:
        dry_run = not TEMPLATES_LIVE

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    candidates = find_completion_candidates(c)

    sent = []
    for p in candidates:
        phone = p["phone"]
        if dry_run:
            print(f"[Graduation DRY RUN] Would send {COMPLETION_TEMPLATE_NAME} to {phone}")
            continue
        wamid = send_template_get_id(phone, COMPLETION_TEMPLATE_NAME)
        if wamid:
            # Marked as sent now; reverted by handle_message_statuses if delivery fails
            c.execute(
                """
                INSERT INTO users (phone_number, completed_notified, status, completion_wamid, completion_status)
                VALUES (?, 1, 'completed', ?, 'sent')
                ON CONFLICT(phone_number) DO UPDATE SET completed_notified = 1, status = 'completed',
                    completion_wamid = excluded.completion_wamid, completion_status = 'sent'
            """,
                (phone, wamid),
            )
            conn.commit()
            sent.append(phone)
            # Spread sends out to stay clear of Meta's rate limit (Error 130429)
            time.sleep(COMPLETION_SEND_GAP_SECONDS)

    conn.close()
    print(
        f"[Graduation] {'DRY RUN, ' if dry_run else ''}{len(candidates)} eligible, {len(sent)} sent."
    )
    return {"dry_run": dry_run, "eligible": candidates, "sent": sent}


def find_status_corrections(c):
    """Participants marked 'completed' (by the old day-15 job) without 15 logged days.

    They are moved back to 'active' so they get meal reminders and nudges again.
    completed_notified is left untouched: it records that a thank-you was actually sent.
    """
    return [
        {**p, "new_status": "active"}
        for p in get_participant_activity(c)
        if p["status"] == "completed" and p["days_logged"] < STUDY_LENGTH_DAYS
    ]


def apply_status_corrections():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    corrections = find_status_corrections(c)
    for p in corrections:
        c.execute(
            "UPDATE users SET status = ? WHERE phone_number = ?",
            (p["new_status"], p["phone"]),
        )
    conn.commit()
    conn.close()
    print(f"[Status Fix] Moved {len(corrections)} participant(s) back to active.")
    return corrections


@app.get("/admin/fix-statuses")
def fix_statuses(apply: bool = False):
    """Preview (default) or apply=true: move wrongly 'completed' participants back to active."""
    if apply:
        changed = apply_status_corrections()
        return {"applied": True, "count": len(changed), "changed": changed}
    conn = sqlite3.connect(DB_FILE)
    corrections = find_status_corrections(conn.cursor())
    conn.close()
    return {"applied": False, "count": len(corrections), "would_change": corrections}


@app.get("/admin/reset-completions")
def reset_completions(apply: bool = False):
    """Clears every completed_notified flag so day_15 can be (re)sent.

    The old day-15 job recorded thank-yous that participants never received. Preview by
    default; apply=true clears the flags. Run /admin/trigger-completions afterwards: it
    only sends to participants with 15 logged days.
    """
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT phone_number FROM users WHERE completed_notified = 1")
    phones = [row[0] for row in c.fetchall()]
    if apply:
        c.execute("UPDATE users SET completed_notified = 0 WHERE completed_notified = 1")
        conn.commit()
        print(f"[Completion Reset] Cleared thank-you flag for {len(phones)} participant(s).")
    conn.close()
    return {"applied": apply, "count": len(phones), "phones": phones}


def handle_message_statuses(statuses):
    """Tracks delivery of the day_15 thank-you and dropoff_1; a failed delivery re-arms it."""
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    for st in statuses:
        wamid, status = st.get("id"), st.get("status")
        if status == "failed":
            # Log every failed delivery with Meta's reason, whatever the message was
            print(f"[Delivery Failed] {st.get('recipient_id')}: {st.get('errors')}")
        c.execute("SELECT phone_number FROM users WHERE dropoff_wamid = ?", (wamid,))
        row = c.fetchone()
        if row:
            if status == "failed":
                err = (st.get("errors") or [{}])[0]
                label = f"failed: {err.get('code')} {err.get('title', '')}".strip()
                # Re-arm so the next drop-off run tries again
                c.execute(
                    "UPDATE users SET dropoff_sent = 0, dropoff_status = ? WHERE phone_number = ?",
                    (label, row[0]),
                )
                print(f"[Drop-Off] Delivery to {row[0]} {label}")
            elif status in ("delivered", "read"):
                c.execute(
                    "UPDATE users SET dropoff_status = ? WHERE phone_number = ?",
                    (status, row[0]),
                )
                print(f"[Drop-Off] {status} by {row[0]}")
            continue
        c.execute("SELECT phone_number FROM users WHERE completion_wamid = ?", (wamid,))
        row = c.fetchone()
        if not row:
            continue  # Not a thank-you message
        if status == "failed":
            err = (st.get("errors") or [{}])[0]
            label = f"failed: {err.get('code')} {err.get('title', '')}".strip()
            c.execute(
                "UPDATE users SET completed_notified = 0, completion_status = ? WHERE phone_number = ?",
                (label, row[0]),
            )
            print(f"[Graduation] Delivery to {row[0]} {label}. Will retry on the next run.")
        elif status in ("delivered", "read"):
            c.execute(
                "UPDATE users SET completion_status = ? WHERE phone_number = ?",
                (status, row[0]),
            )
            print(f"[Graduation] Thank-you {status} for {row[0]}")
    conn.commit()
    conn.close()


# Optional: Keep the manual endpoint as a backup trigger if you ever want to force it
@app.get("/admin/trigger-completions")
def manual_trigger_completions():
    result = check_and_send_study_completions()
    return {
        "status": "success",
        "dry_run": result["dry_run"],
        "eligible": len(result["eligible"]),
        "completions_sent": len(result["sent"]),
    }


@app.get("/admin/preview-completions")
def preview_completions(show_all: bool = False):
    """Lists who would get the day_15 thank-you right now. Never sends.

    ?show_all=true also lists every other participant with the reason they are skipped.
    """
    conn = sqlite3.connect(DB_FILE)
    participants = get_participant_activity(conn.cursor())
    conn.close()
    candidates = [p for p in participants if completion_skip_reason(p) is None]
    result = {"templates_live": TEMPLATES_LIVE, "count": len(candidates), "would_send_to": candidates}
    if show_all:
        result["skipped"] = [
            {**p, "skip_reason": completion_skip_reason(p)}
            for p in participants
            if completion_skip_reason(p) is not None
        ]
    return result


@app.get("/admin/test-template")
def test_template(kind: str, phone: str):
    """Sends day_15 (kind=completion) or dropoff_1 (kind=dropoff) to ONE number. No DB changes."""
    template = {"completion": COMPLETION_TEMPLATE_NAME, "dropoff": DROPOFF_TEMPLATE_NAME}.get(kind)
    if not template:
        return {"status": "error", "detail": "kind must be 'completion' or 'dropoff'"}
    ok = send_template(phone, template)
    return {"status": "success" if ok else "failed", "template": template, "to": phone}


# 4. Meta Webhook Handshake Verification (GET)
@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    if (
        params.get("hub.mode") == "subscribe"
        and params.get("hub.verify_token") == VERIFY_TOKEN
    ):
        print("[Handshake] Webhook verified successfully with Meta!")
        return Response(content=params.get("hub.challenge"), media_type="text/plain")
    return Response(content="Token mismatch", status_code=403)


# 5. Inbound Webhook Listener (POST)
@app.post("/webhook")
async def handle_incoming(request: Request, bg_tasks: BackgroundTasks):
    data = await request.json()

    # Force the terminal to print exactly what Meta is sending
    print("\n--- INCOMING PAYLOAD ---")
    print(data)

    try:
        entry = data.get("entry", [])[0]
        change = entry.get("changes", [])[0]["value"]

        if "statuses" in change:
            handle_message_statuses(change["statuses"])

        if "messages" in change:
            msg = change["messages"][0]
            sender = msg["from"]

            # Any post counts as activity: restarts the drop-off clock and re-arms the drop-off
            record_inbound_activity(sender, int(msg["timestamp"]))

            # --- ADD THIS EXPIRATION CHECK ---
            msg_timestamp = int(msg["timestamp"])
            current_time = int(time.time())

            # If the message is older than 120 seconds, ignore it
            if current_time - msg_timestamp > 120:
                print(f"Ignored backlogged message from {sender}")
                return {"status": "success"}

            # Scenario A: Participant sent an image
            if msg["type"] == "image":
                media_id = msg["image"]["id"]
                caption = msg["image"].get("caption", "").strip()

                if caption:
                    bg_tasks.add_task(process_incoming_meal, media_id, sender, caption)

                else:
                    # No caption -> reject the log and ask for one
                    ack_endpoint = (
                        f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"
                    )
                    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
                    payload = {
                        "messaging_product": "whatsapp",
                        "to": sender,
                        "type": "text",
                        "text": {
                            "body": "Oops! We need a quick description to log this meal. 📸 Please send the photo again and type what it is in the caption!"
                        },
                    }
                    requests.post(ack_endpoint, headers=headers, json=payload)
                    print(f"[Rejected] Image from {sender} had no caption.")

            # Scenario B: Participant replied with text
            elif msg["type"] == "text":
                text_body = msg["text"]["body"]
                sender = msg["from"]
                current_ts = int(datetime.now().timestamp())

                conn = sqlite3.connect(DB_FILE)
                c = conn.cursor()

                # --- THE ZERO-COST ONBOARDING TRIGGER ---
                if "ready to start" in text_body.lower() or text_body.lower() == "hi":
                    # 1. Register them in the database
                    c.execute(
                        """
                        INSERT INTO users (phone_number, start_timestamp, status)
                        VALUES (?, ?, 'active')
                        ON CONFLICT(phone_number) DO NOTHING
                    """,
                        (sender, current_ts),
                    )
                    c.execute(
                        "SELECT status FROM users WHERE phone_number = ?", (sender,)
                    )
                    row = c.fetchone()
                    current_status = row[0] if row else None

                    # NEVER move a completed or dropped-out participant back to active
                    if current_status not in ("completed", "dropped_out"):
                        c.execute(
                            "UPDATE users SET status = 'active', dropoff_sent = 0,"
                            " last_inbound_at = ? WHERE phone_number = ?",
                            (current_ts, sender),
                        )
                    conn.commit()

                    # 2. Send the Free Welcome Message
                    welcome_body = (
                        "Helloooo! Yayy, you are officially in! \n\n"
                        "You know what to do. For the next 15 days, whenever you eat or drink *anything*, just snap a quick photo and send it right here. "
                        "Let’s get starteddd!"
                    )

                    ack_endpoint = (
                        f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"
                    )
                    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
                    payload = {
                        "messaging_product": "whatsapp",
                        "to": sender,
                        "type": "text",
                        "text": {"body": welcome_body},
                    }
                    requests.post(ack_endpoint, headers=headers, json=payload)
                    print(
                        f"[Onboarded] User {sender} successfully registered and welcomed!"
                    )

                # --- STANDARD TEXT MEAL LOGGING ---
                else:
                    c.execute(
                        "INSERT INTO test_meal_logs (phone_number, timestamp, caption, image_path) VALUES (?, ?, ?, ?)",
                        (sender, datetime.now(), text_body, "text_only"),
                    )
                    conn.commit()

                    ack_endpoint = (
                        f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"
                    )
                    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
                    payload = {
                        "messaging_product": "whatsapp",
                        "to": sender,
                        "type": "text",
                        "text": {"body": "Logged! 📝 Meal note recorded."},
                    }
                    requests.post(ack_endpoint, headers=headers, json=payload)

                conn.close()

    except Exception as err:
        print(f"\n[Parsing Error] The script failed here: {err}")

    return {"status": "success"}

    # def push_template_message(phone_number, template_name):
    endpoint = f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": phone_number,
        "type": "template",
        "template": {"name": template_name, "language": {"code": "en"}},
    }
    try:
        res = requests.post(endpoint, headers=headers, json=payload)
        if res.status_code == 200:
            print(f"[API Success] Meta accepted {template_name} for {phone_number}")
        else:
            print(f"[API Error] Meta rejected {phone_number}: {res.text}")

    except Exception as e:
        print(f"[API Error] Failed to send {template_name} to {phone_number}: {e}")


def push_text_nudge(phone_number, nudge_key):
    raw_text = HARDCODED_NUDGES.get(nudge_key, "Just checking in on your meals!")

    endpoint = f"https://graph.facebook.com/v20.0/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
    payload = {
        "messaging_product": "whatsapp",
        "to": phone_number,
        "type": "text",
        "text": {"body": raw_text},
    }

    res = requests.post(endpoint, headers=headers, json=payload)
    if res.status_code == 200:
        print(f"[Success] Sent raw text nudge ({nudge_key}) to {phone_number}")
    else:
        print(f"[API Error] Meta rejected nudge to {phone_number}: {res.text}")


def run_fixed_reminders(nudge_key):
    """Fires at exact times regardless of user activity."""
    print(f"[Scheduler] Executing fixed blast: {nudge_key}")
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT phone_number FROM users WHERE status = 'active'")
    users = c.fetchall()
    conn.close()

    print(f"[Scheduler] Found {len(users)} active user(s) in DB ({DB_FILE}).")
    if not users:
        print(f"[Scheduler] No active users to send {nudge_key} to.")
        return

    for (phone_number,) in users:
        push_text_nudge(phone_number, nudge_key)
        print(f" -> Sent fixed reminder to {phone_number}")


def run_conditional_nudges(hours_of_silence, nudge_key):
    """Checks DB and only fires if the user has been silent for X hours."""
    print(f"[Scheduler] Checking for users silent for {hours_of_silence} hours...")
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        """
        SELECT u.phone_number, u.start_timestamp, MAX(m.timestamp) as last_meal_time
        FROM users u
        LEFT JOIN test_meal_logs m ON u.phone_number = m.phone_number
        WHERE u.status = 'active'
        GROUP BY u.phone_number
    """
    )
    users_data = c.fetchall()
    conn.close()

    print(f"[Scheduler] Found {len(users_data)} active user(s) to check.")

    now = datetime.now()
    silence_threshold = timedelta(hours=hours_of_silence)

    for phone_number, start_ts, last_meal_time_str in users_data:
        if last_meal_time_str:
            try:
                last_activity = datetime.fromisoformat(last_meal_time_str)
            except ValueError:
                last_activity = datetime.strptime(
                    last_meal_time_str.split(".")[0], "%Y-%m-%d %H:%M:%S"
                )
        else:
            last_activity = datetime.fromtimestamp(start_ts)

        if timedelta(hours=2) <= (now - last_activity) < timedelta(hours=23):
            push_text_nudge(phone_number, nudge_key)
            print(f" -> Sent missed-meal nudge to {phone_number}")


# --- STARTUP EVENT ---


@app.on_event("startup")
def start_scheduler():
    # Force the scheduler to operate on IST regardless of Railway's server location
    ist_tz = pytz.timezone("Asia/Kolkata")
    scheduler = BackgroundScheduler(timezone=ist_tz)

    # 1. The Fixed Reminders (9:00 AM, 1:00 PM, 8:00 PM)
    scheduler.add_job(
        run_fixed_reminders,
        "cron",
        hour=9,
        minute=0,
        misfire_grace_time=3600,
        args=["breakfast_nudge_1"],
    )
    scheduler.add_job(
        run_fixed_reminders,
        "cron",
        hour=12,
        minute=45,
        misfire_grace_time=3600,
        args=["lunch_nudge_1"],
    )
    scheduler.add_job(
        run_fixed_reminders,
        "cron",
        hour=20,
        minute=0,
        misfire_grace_time=3600,
        args=["dinner_nudge_1"],
    )

    # 2. The Conditional Nudges (11:00 AM, 3:00 PM, 10:00 PM)
    # Triggers exactly 2 hours later, passing '2' as the hours_of_silence argument
    scheduler.add_job(
        run_conditional_nudges,
        "cron",
        hour=11,
        minute=0,
        misfire_grace_time=3600,
        args=[2, "breakfast_nudge_2"],
    )
    scheduler.add_job(
        run_conditional_nudges,
        "cron",
        hour=14,
        minute=30,
        misfire_grace_time=3600,
        args=[2, "lunch_nudge_2"],
    )
    scheduler.add_job(
        run_conditional_nudges,
        "cron",
        hour=22,
        minute=0,
        misfire_grace_time=3600,
        args=[2, "dinner_nudge_2"],
    )
    scheduler.add_job(
        check_and_send_study_completions,
        "cron",
        hour="10-20",  # Hourly 10:30 AM-8:30 PM IST, so failed deliveries are retried
        minute=30,
        misfire_grace_time=1800,
        id="auto_completion_checker",
    )
    # DROP-OFFS PAUSED: focusing on the completion flow. Uncomment to re-enable.
    # Hourly between 9 AM and 9 PM IST, so a drop-off goes out within an hour of the
    # participant crossing 24h of silence (never in the middle of the night)
    # scheduler.add_job(
    #     check_and_send_dropoffs,
    #     "cron",
    #     hour="9-21",
    #     minute=15,
    #     id="dropoff_nudge_checker",
    #     misfire_grace_time=1800,
    # )

    scheduler.start()
    print("[System] Background scheduler initialized on IST time.")


def dropoff_skip_reason(p):
    """Why a participant would NOT get dropoff_1 right now (None = they would get it)."""
    if p["days_logged"] >= STUDY_LENGTH_DAYS:
        return "completed the study"
    # status 'completed' with fewer than 15 logged days was set by the old calendar-based
    # day-15 job, so those participants still count as mid-study here
    if p["status"] == "dropped_out":
        return "dropped out"
    if p["dropoff_sent"]:
        return "drop-off already sent for this silence (re-arms when they post again)"
    if p["hours_silent"] < DROPOFF_SILENCE.total_seconds() / 3600:
        return "posted within the last 24 hours"
    return None


def find_dropoff_candidates(c):
    """Silent for more than 24h since their last post, mid-study, and not yet nudged for this silence."""
    return [p for p in get_participant_activity(c) if dropoff_skip_reason(p) is None]


def check_and_send_dropoffs(dry_run: bool = None):
    """Sends dropoff_1 once per silence: re-armed whenever the participant posts again."""
    if dry_run is None:
        dry_run = not TEMPLATES_LIVE

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    candidates = find_dropoff_candidates(c)

    sent = []
    for p in candidates:
        phone = p["phone"]
        if dry_run:
            print(f"[Drop-Off DRY RUN] Would send {DROPOFF_TEMPLATE_NAME} to {phone}")
            continue
        wamid = send_template_get_id(phone, DROPOFF_TEMPLATE_NAME)
        if wamid:
            # Marked as sent now; reverted by handle_message_statuses if delivery fails
            c.execute(
                """
                INSERT INTO users (phone_number, dropoff_sent, dropoff_wamid, dropoff_status)
                VALUES (?, 1, ?, 'sent')
                ON CONFLICT(phone_number) DO UPDATE SET dropoff_sent = 1,
                    dropoff_wamid = excluded.dropoff_wamid, dropoff_status = 'sent'
            """,
                (phone, wamid),
            )
            conn.commit()
            sent.append(phone)
            time.sleep(1.5)

    conn.close()
    print(
        f"[Drop-Off Check] {'DRY RUN, ' if dry_run else ''}{len(candidates)} eligible, {len(sent)} sent."
    )
    return {"dry_run": dry_run, "eligible": candidates, "sent": sent}


@app.get("/admin/trigger-dropoffs")
def trigger_dropoffs_now():
    # Manual trigger only: the hourly drop-off job in start_scheduler stays paused.
    result = check_and_send_dropoffs()
    return {
        "status": "success",
        "dry_run": result["dry_run"],
        "eligible": len(result["eligible"]),
        "dropoffs_sent": len(result["sent"]),
    }


@app.get("/admin/export-db")
def export_db():
    """Downloads a consistent copy of the whole SQLite database (every table) as a backup."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    src = sqlite3.connect(DB_FILE)
    dst = sqlite3.connect(tmp.name)
    src.backup(dst)
    dst.close()
    src.close()
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    return FileResponse(
        tmp.name,
        filename=f"leodietbot_backup_{stamp}.db",
        media_type="application/octet-stream",
        background=BackgroundTask(os.remove, tmp.name),
    )


@app.get("/admin/reset-dropoffs")
def reset_dropoffs(apply: bool = False):
    """Re-arms dropoff_1 for everyone whose last drop-off was not confirmed delivered or read.

    Use this after drop-offs that Meta accepted but never delivered (sends made before
    delivery tracking existed have no dropoff_status). Preview by default; apply=true
    clears the flags. Then run /admin/trigger-dropoffs again.
    """
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        """
        SELECT phone_number, dropoff_status FROM users
        WHERE dropoff_sent = 1 AND COALESCE(dropoff_status, '') NOT IN ('delivered', 'read')
    """
    )
    rows = [{"phone": p, "dropoff_status": st} for p, st in c.fetchall()]
    if apply:
        c.executemany(
            "UPDATE users SET dropoff_sent = 0 WHERE phone_number = ?",
            [(r["phone"],) for r in rows],
        )
        conn.commit()
    conn.close()
    return {"applied": apply, "count": len(rows), "participants": rows}


@app.get("/admin/preview-dropoffs")
def preview_dropoffs(show_all: bool = False):
    """Lists who would get the dropoff_1 template right now. Never sends.

    ?show_all=true also lists every other participant with the reason they are skipped.
    """
    conn = sqlite3.connect(DB_FILE)
    participants = get_participant_activity(conn.cursor())
    conn.close()
    candidates = [p for p in participants if dropoff_skip_reason(p) is None]
    result = {"templates_live": TEMPLATES_LIVE, "count": len(candidates), "would_send_to": candidates}
    if show_all:
        result["skipped"] = [
            {**p, "skip_reason": dropoff_skip_reason(p)}
            for p in participants
            if dropoff_skip_reason(p) is not None
        ]
    return result
