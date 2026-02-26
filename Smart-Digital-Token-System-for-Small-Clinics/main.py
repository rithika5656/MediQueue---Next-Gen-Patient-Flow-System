import os
import io
import base64
import sqlite3
import csv
from datetime import datetime, date
from typing import List, Optional
from contextlib import contextmanager

import qrcode
from fastapi import FastAPI, Request, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from dotenv import load_dotenv
from fast2sms_client import send_sms

load_dotenv()

# --- Database Setup ---
DB_NAME = "clinic.db"

def init_db():
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()

    # Patients table with priority, age, notes
    c.execute('''
        CREATE TABLE IF NOT EXISTS patients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT,
            age INTEGER DEFAULT 0,
            priority TEXT DEFAULT 'normal',
            token_number INTEGER,
            status TEXT DEFAULT 'waiting',
            notes TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            completed_at TIMESTAMP
        )
    ''')

    # Settings table (key/value store)
    c.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')

    # Default avg consultation time = 5 minutes
    c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('avg_consult_minutes', '5')")

    # Migrate existing DB: add new columns if they don't exist
    existing_cols = [row[1] for row in c.execute("PRAGMA table_info(patients)").fetchall()]
    if 'age' not in existing_cols:
        c.execute("ALTER TABLE patients ADD COLUMN age INTEGER DEFAULT 0")
    if 'priority' not in existing_cols:
        c.execute("ALTER TABLE patients ADD COLUMN priority TEXT DEFAULT 'normal'")
    if 'notes' not in existing_cols:
        c.execute("ALTER TABLE patients ADD COLUMN notes TEXT DEFAULT ''")
    if 'completed_at' not in existing_cols:
        c.execute("ALTER TABLE patients ADD COLUMN completed_at TIMESTAMP")

    conn.commit()
    conn.close()

# Initialize DB on startup
init_db()

def get_db_conn():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

def get_avg_consult_minutes(conn) -> int:
    row = conn.execute("SELECT value FROM settings WHERE key='avg_consult_minutes'").fetchone()
    return int(row['value']) if row else 5

def get_next_token(conn) -> int:
    """Get next token number for today (resets daily)."""
    today = date.today().isoformat()
    row = conn.execute(
        "SELECT MAX(token_number) as max_token FROM patients WHERE DATE(created_at) = ?", (today,)
    ).fetchone()
    return (row['max_token'] + 1) if row['max_token'] else 1

# Priority order: emergency=0 (highest), senior=1, normal=2
PRIORITY_ORDER = {'emergency': 0, 'senior': 1, 'normal': 2}

# --- FastAPI App ---
app = FastAPI(title="MediQueue - Intelligent Patient Flow System")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# --- Schemas ---
class PatientCreate(BaseModel):
    name: str
    phone: str
    age: int = 0
    priority: str = 'normal'

class UpdateNotes(BaseModel):
    patient_id: int
    notes: str

class UpdateSetting(BaseModel):
    key: str
    value: str

# --- Pages ---
@app.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})

@app.get("/display", response_class=HTMLResponse)
async def display_page(request: Request):
    return templates.TemplateResponse("display.html", {"request": request})

@app.get("/statistics", response_class=HTMLResponse)
async def statistics_page(request: Request):
    return templates.TemplateResponse("statistics.html", {"request": request})

@app.get("/patient/{patient_id}", response_class=HTMLResponse)
async def patient_login_page(request: Request, patient_id: int, conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    patient = cursor.fetchone()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    return templates.TemplateResponse("patient_login.html", {"request": request, "patient_id": patient_id})

@app.get("/patient/{patient_id}/status", response_class=HTMLResponse)
async def patient_status_page(request: Request, patient_id: int, token: str = None, conn: sqlite3.Connection = Depends(get_db_conn)):
    if not token or token != f"verified_{patient_id}":
        return templates.TemplateResponse("patient_login.html", {"request": request, "patient_id": patient_id, "error": "Please login first"})
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    patient = cursor.fetchone()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    return templates.TemplateResponse("patient.html", {"request": request, "patient": patient})

@app.post("/api/verify-patient")
async def verify_patient(patient_id: int = Form(...), token_number: int = Form(...), last_4_digits: str = Form(...), conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    patient = cursor.fetchone()
    if not patient:
        return JSONResponse(status_code=404, content={"message": "Patient not found"})
    if patient['token_number'] == token_number and patient['phone'][-4:] == last_4_digits:
        return {"success": True, "access_token": f"verified_{patient_id}"}
    return JSONResponse(status_code=401, content={"message": "Invalid credentials"})

# --- API Endpoints ---
@app.post("/api/register")
async def register_patient(data: PatientCreate, request: Request, conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()

    # Validate priority
    priority = data.priority if data.priority in ['normal', 'senior', 'emergency'] else 'normal'

    # Auto-set senior for age >= 60
    if data.age >= 60 and priority == 'normal':
        priority = 'senior'

    next_token = get_next_token(conn)
    avg_mins = get_avg_consult_minutes(conn)

    # Count people ahead in priority-aware order
    # People ahead = all waiting patients with higher or equal priority registered before
    cursor.execute("""
        SELECT COUNT(*) as cnt FROM patients
        WHERE status = 'waiting'
        AND DATE(created_at) = DATE('now')
    """)
    people_ahead = cursor.fetchone()['cnt']

    # Add currently-being-seen patient waiting time
    cursor.execute("SELECT COUNT(*) as cnt FROM patients WHERE status = 'calling'")
    currently_calling = cursor.fetchone()['cnt']

    est_wait = (people_ahead + currently_calling) * avg_mins

    cursor.execute(
        "INSERT INTO patients (name, phone, age, priority, token_number, status, created_at) VALUES (?, ?, ?, ?, ?, 'waiting', ?)",
        (data.name, data.phone, data.age, priority, next_token, datetime.utcnow())
    )
    conn.commit()
    new_id = cursor.lastrowid

    # Generate QR Code
    base_url = str(request.base_url).rstrip('/')
    qr_url = f"{base_url}/patient/{new_id}"

    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(qr_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")

    img_buffer = io.BytesIO()
    img.save(img_buffer, format='PNG')
    img_str = base64.b64encode(img_buffer.getvalue()).decode()

    # Optional SMS
    sms_message = f"MediQueue: Hello {data.name}, Token #{next_token} (Priority: {priority.upper()}). Est. wait: ~{est_wait} min. Track: {qr_url}"
    sms_success, sms_status = send_sms(data.phone, sms_message)

    return {
        "id": new_id,
        "token": next_token,
        "priority": priority,
        "est_wait_minutes": est_wait,
        "qr_code": img_str,
        "qr_url": qr_url,
        "sms_success": sms_success,
        "sms_status": sms_status
    }

@app.get("/api/queue")
async def get_queue(conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()
    avg_mins = get_avg_consult_minutes(conn)

    # Priority-sorted waiting queue: emergency first, then senior, then normal; within same priority by token number
    cursor.execute("""
        SELECT * FROM patients
        WHERE status = 'waiting'
        ORDER BY
            CASE priority WHEN 'emergency' THEN 0 WHEN 'senior' THEN 1 ELSE 2 END,
            token_number
    """)
    waiting = cursor.fetchall()

    cursor.execute("SELECT * FROM patients WHERE status = 'calling' LIMIT 1")
    calling = cursor.fetchone()

    cursor.execute("SELECT COUNT(*) as count FROM patients WHERE status = 'completed' AND DATE(created_at) = DATE('now')")
    completed_today = cursor.fetchone()['count']

    # Build waiting list with ETA
    waiting_list = []
    for i, p in enumerate(waiting):
        est_wait = (i + 1) * avg_mins  # +1 because current patient occupies doctor
        waiting_list.append({
            "id": p['id'],
            "name": p['name'],
            "token": p['token_number'],
            "priority": p['priority'],
            "age": p['age'],
            "est_wait_minutes": est_wait
        })

    return {
        "waiting": waiting_list,
        "current": {
            "name": calling['name'],
            "token": calling['token_number'],
            "priority": calling['priority'],
            "id": calling['id']
        } if calling else None,
        "count": len(waiting),
        "completed_count": completed_today,
        "avg_consult_minutes": avg_mins
    }

@app.post("/api/next")
async def call_next(conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()

    # Complete current calling patient
    cursor.execute("UPDATE patients SET status='completed', completed_at=? WHERE status='calling'", (datetime.utcnow(),))

    # Call next in priority order
    cursor.execute("""
        SELECT * FROM patients
        WHERE status = 'waiting'
        ORDER BY
            CASE priority WHEN 'emergency' THEN 0 WHEN 'senior' THEN 1 ELSE 2 END,
            token_number
        LIMIT 1
    """)
    next_patient = cursor.fetchone()

    if next_patient:
        cursor.execute("UPDATE patients SET status='calling' WHERE id=?", (next_patient['id'],))
        conn.commit()
        return {
            "success": True,
            "patient": {
                "name": next_patient['name'],
                "token": next_patient['token_number'],
                "priority": next_patient['priority']
            }
        }

    conn.commit()
    return {"success": True, "message": "Queue empty"}

@app.post("/api/call-emergency")
async def call_emergency(patient_id: int = Form(...), conn: sqlite3.Connection = Depends(get_db_conn)):
    """Immediately promote a patient to emergency and call them next."""
    cursor = conn.cursor()

    # Check patient exists and is waiting
    cursor.execute("SELECT * FROM patients WHERE id=? AND status='waiting'", (patient_id,))
    patient = cursor.fetchone()
    if not patient:
        return JSONResponse(status_code=404, content={"message": "Patient not found or not waiting"})

    # Mark current calling as completed
    cursor.execute("UPDATE patients SET status='completed', completed_at=? WHERE status='calling'", (datetime.utcnow(),))

    # Promote this patient to emergency and calling
    cursor.execute("UPDATE patients SET priority='emergency', status='calling' WHERE id=?", (patient_id,))
    conn.commit()
    return {"success": True, "message": f"Patient {patient['name']} called as EMERGENCY"}

@app.post("/api/update-notes")
async def update_notes(data: UpdateNotes, conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()
    cursor.execute("UPDATE patients SET notes=? WHERE id=?", (data.notes, data.patient_id))
    conn.commit()
    return {"success": True}

@app.get("/api/patient-status/{patient_id}")
async def get_patient_status(patient_id: int, conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()
    avg_mins = get_avg_consult_minutes(conn)

    cursor.execute("SELECT * FROM patients WHERE id=?", (patient_id,))
    patient = cursor.fetchone()
    if not patient:
        return JSONResponse(status_code=404, content={"message": "Not found"})

    # Priority-aware count of people ahead
    cursor.execute("""
        SELECT COUNT(*) as count FROM patients
        WHERE status = 'waiting'
        AND (
            CASE priority WHEN 'emergency' THEN 0 WHEN 'senior' THEN 1 ELSE 2 END
            < CASE ? WHEN 'emergency' THEN 0 WHEN 'senior' THEN 1 ELSE 2 END
            OR (
                CASE priority WHEN 'emergency' THEN 0 WHEN 'senior' THEN 1 ELSE 2 END
                = CASE ? WHEN 'emergency' THEN 0 WHEN 'senior' THEN 1 ELSE 2 END
                AND token_number < ?
            )
        )
    """, (patient['priority'], patient['priority'], patient['token_number']))
    ahead = cursor.fetchone()['count']

    cursor.execute("SELECT * FROM patients WHERE status='calling' LIMIT 1")
    current_calling = cursor.fetchone()

    est_wait = (ahead + (1 if current_calling else 0)) * avg_mins

    return {
        "status": patient['status'],
        "token": patient['token_number'],
        "priority": patient['priority'],
        "name": patient['name'],
        "people_ahead": ahead,
        "est_wait_minutes": est_wait,
        "current_token": current_calling['token_number'] if current_calling else None
    }

@app.get("/api/statistics")
async def get_statistics(period: str = "today", conn: sqlite3.Connection = Depends(get_db_conn)):
    cursor = conn.cursor()
    avg_mins = get_avg_consult_minutes(conn)

    date_filter = "DATE(created_at) = DATE('now')"
    if period == "week":
        date_filter = "DATE(created_at) >= DATE('now', '-7 days')"
    elif period == "month":
        date_filter = "DATE(created_at) >= DATE('now', '-30 days')"
    elif period == "all":
        date_filter = "1=1"

    cursor.execute(f"SELECT COUNT(*) as count FROM patients WHERE {date_filter}")
    total = cursor.fetchone()['count']

    cursor.execute(f"SELECT COUNT(*) as count FROM patients WHERE status='completed' AND {date_filter}")
    completed = cursor.fetchone()['count']

    cursor.execute("SELECT COUNT(*) as count FROM patients WHERE status='waiting'")
    waiting_now = cursor.fetchone()['count']

    # Priority breakdown
    cursor.execute(f"""
        SELECT priority, COUNT(*) as count FROM patients
        WHERE {date_filter}
        GROUP BY priority
    """)
    priority_rows = cursor.fetchall()
    priority_breakdown = {row['priority']: row['count'] for row in priority_rows}

    # Hourly flow
    cursor.execute(f"""
        SELECT strftime('%H:00', created_at) as hour, COUNT(*) as count
        FROM patients WHERE {date_filter}
        GROUP BY hour ORDER BY hour
    """)
    hourly_flow = [{"hour": row['hour'], "count": row['count']} for row in cursor.fetchall()]

    # Peak hours top 3
    peak_hours = sorted(hourly_flow, key=lambda x: x['count'], reverse=True)[:3]
    peak_hours = [{"time": h['hour'], "count": h['count']} for h in peak_hours]

    # Avg wait time calculation
    avg_wait = waiting_now * avg_mins

    return {
        "total": total,
        "completed": completed,
        "waiting": waiting_now,
        "avgWaitTime": avg_wait,
        "avgConsultMinutes": avg_mins,
        "hourlyFlow": hourly_flow,
        "peakHours": peak_hours,
        "priorityBreakdown": priority_breakdown
    }

@app.get("/api/settings")
async def get_settings(conn: sqlite3.Connection = Depends(get_db_conn)):
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {row['key']: row['value'] for row in rows}

@app.post("/api/settings")
async def update_setting(data: UpdateSetting, conn: sqlite3.Connection = Depends(get_db_conn)):
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (data.key, data.value))
    conn.commit()
    return {"success": True}

@app.get("/api/export-csv")
async def export_csv(period: str = "today", conn: sqlite3.Connection = Depends(get_db_conn)):
    """Export patients as CSV download."""
    date_filter = "DATE(created_at) = DATE('now')"
    if period == "week":
        date_filter = "DATE(created_at) >= DATE('now', '-7 days')"
    elif period == "all":
        date_filter = "1=1"

    rows = conn.execute(f"""
        SELECT token_number, name, phone, age, priority, status, created_at, completed_at, notes
        FROM patients WHERE {date_filter}
        ORDER BY token_number
    """).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Token", "Name", "Phone", "Age", "Priority", "Status", "Registered At", "Completed At", "Notes"])
    for row in rows:
        writer.writerow(list(row))

    output.seek(0)
    filename = f"mediqueue_{date.today().isoformat()}.csv"
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode()),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
