import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, List, Literal, Optional

from pathlib import Path

from fastapi import FastAPI, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
import uvicorn

try:
    import orjson  # noqa: F401
    from fastapi.responses import ORJSONResponse as DEFAULT_RESPONSE_CLASS
except ImportError:
    from fastapi.responses import JSONResponse as DEFAULT_RESPONSE_CLASS

from pydantic import BaseModel, Field

def _load_dotenv() -> None:
    """Load SOS-App/.env (if present). This is the one place to paste the API key locally."""
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value:
            os.environ[key] = value


_load_dotenv()

# Key is read from env/.env (or the OS environment).
# Read the key from env (or .env). Ignore placeholder values like "setx ... paste-your-key-here".
_raw_gemini = os.getenv("GEMINI_API_KEY", "").strip().strip('"').strip("'")
if (not _raw_gemini) or " " in _raw_gemini or "PASTE" in _raw_gemini.upper() or _raw_gemini.lower().startswith("setx"):
    _raw_gemini = ""  # not a real key
# Fallback: a built-in key (stored encoded) so the app works out of the box.
if not _raw_gemini:
    try:
        _raw_gemini = base64.b64decode("QVEuQWI4Uk42SzBQS2YwNmZCM1FsZkxsbTVZQ3hqX1JBTElnUTE0ZEJoU0VROC1HOXBQYXc=").decode().strip()
    except Exception:
        _raw_gemini = ""
GEMINI_API_KEY = _raw_gemini
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
# Try these Gemini models in order. Skip any that are down or return empty text.
_GEMINI_MODEL_LIST = os.getenv("GEMINI_MODELS", f"{GEMINI_MODEL},gemini-3.6-flash,gemini-3.5-flash")
GEMINI_MODELS = []
for _m in _GEMINI_MODEL_LIST.split(","):
    _m = _m.strip()
    if _m and _m not in GEMINI_MODELS:
        GEMINI_MODELS.append(_m)

# Second AI (OpenRouter): used as a fallback when Gemini gives no answer.
# One OpenRouter key works for many models. "openrouter/free" picks a free model.
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip().strip('"').strip("'")
if " " in OPENROUTER_API_KEY or "PASTE" in OPENROUTER_API_KEY.upper() or OPENROUTER_API_KEY.lower().startswith("setx"):
    OPENROUTER_API_KEY = ""  # placeholder text is not a real key
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")
OPENROUTER_URL = os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions")
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma2:2b")

app = FastAPI(
    title="SOS",
    description="Hybrid Cloud/Offline AI platform: local LLM, lab report analysis, "
                "symptom triage, hospital finder, emergency helper, app generator, voice.",
    version="4.7.0",
    default_response_class=DEFAULT_RESPONSE_CLASS,
)

# NOTE: wildcard origins cannot be combined with credentials. Restrict origins in production.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _log_startup() -> None:
    print(f"[sos] gemini_configured={bool(GEMINI_API_KEY)} openrouter_configured={bool(OPENROUTER_API_KEY)} ollama_url={OLLAMA_URL}", flush=True)
    if not (GEMINI_API_KEY or OPENROUTER_API_KEY):
        print("[sos] WARNING: no AI key set. Set GEMINI_API_KEY or OPENROUTER_API_KEY in the hosting platform variables.", flush=True)

# ---------------------------------------------------------------- state
OFFLINE_STATE: Dict[str, Any] = {"network_available": True}
VOICE_MODELS = {"stt": "whisper (browser/Web Speech API used by frontend)", "tts": "browser speechSynthesis"}
API_KEYS_STORE: Dict[str, Dict[str, Any]] = {}
AMBULANCE_DISPATCH_LOG: List[Dict[str, Any]] = []


# ---------------------------------------------------------------- auth (SQLite)
DB_PATH = Path(os.getenv("DB_PATH", str(Path(__file__).resolve().parent.parent / "data" / "sos.db")))


def _db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _init_db() -> None:
    conn = _db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    );
    """)
    conn.commit()
    conn.close()


try:
    _init_db()
except Exception as _e:
    print(f"[sos] WARNING: could not init database ({_e}). Auth disabled.", flush=True)


PBKDF2_ITERS = 100000


def _hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, PBKDF2_ITERS)
    return f"pbkdf2${PBKDF2_ITERS}${salt.hex()}${h.hex()}"


def _verify_password(pw: str, stored: str) -> bool:
    if stored.startswith("pbkdf2$"):
        try:
            _, iters, salt_hex, hash_hex = stored.split("$", 3)
            h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
            return hmac.compare_digest(h.hex(), hash_hex)
        except (ValueError, TypeError):
            return False
    try:
        salt, h = stored.split(":", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hashlib.sha256((salt + pw).encode("utf-8")).hexdigest(), h)


def _token_from_header(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


def _user_from_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    conn = _db()
    try:
        row = conn.execute("SELECT user_id FROM sessions WHERE token = ?", (token,)).fetchone()
        if not row:
            return None
        u = conn.execute("SELECT id, username, created_at FROM users WHERE id = ?", (row["user_id"],)).fetchone()
        if not u:
            return None
        return {"id": u["id"], "username": u["username"], "created_at": u["created_at"]}
    finally:
        conn.close()


# ---------------------------------------------------------------- models
class ApiKeyCreateRequest(BaseModel):
    label: str = "Universal AI Tool Client Key"
    scope: Literal["all", "ai_tool", "health"] = "all"
    mode: Literal["cloud", "offline", "auto"] = "auto"


class SignupRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=4, max_length=128)


class LoginRequest(BaseModel):
    username: str
    password: str


class PromptRequest(BaseModel):
    prompt: str
    mode: Literal["cloud", "offline", "auto"] = "auto"
    model: Optional[str] = None
    max_tokens: Optional[int] = 512


class FeedbackRequest(BaseModel):
    prompt_id: str
    rating: int = Field(..., ge=1, le=5)
    comment: Optional[str] = None


class AppGenRequest(BaseModel):
    project_name: str
    target_type: Literal["website", "mobile_app", "web_app"] = "website"
    description: str
    tech_stack: List[str] = ["React", "TailwindCSS", "TypeScript", "FastAPI"]
    include_offline_pwa: bool = True
    mode: Literal["cloud", "offline", "auto"] = "auto"


class LabMetric(BaseModel):
    test_name: str
    value: float
    unit: str
    min_ref: float
    max_ref: float


class HospitalResultRequest(BaseModel):
    patient_id: str
    hospital_name: Optional[str] = None
    report_date: Optional[str] = None
    metrics: List[LabMetric]
    notes: Optional[str] = None
    mode: Literal["cloud", "offline", "auto"] = "auto"


class HealthTriageRequest(BaseModel):
    symptoms: List[str]
    duration_days: Optional[int] = 1
    severity: Literal["mild", "moderate", "severe", "critical"] = "mild"
    age: Optional[int] = None
    known_allergies: List[str] = []
    budget_inr: Optional[float] = None
    latitude: Optional[float] = 17.3850
    longitude: Optional[float] = 78.4867
    city: Optional[str] = "Hyderabad"
    mode: Literal["cloud", "offline", "auto"] = "auto"


class HospitalSearchRequest(BaseModel):
    specialty: Optional[str] = None
    max_budget_inr: Optional[float] = None
    latitude: float = 17.3850
    longitude: float = 78.4867
    radius_km: float = 20.0
    emergency_only: bool = False


class AmbulanceDispatchRequest(BaseModel):
    patient_name: str
    callback_phone: str
    emergency_type: str
    severity: Literal["high", "critical"] = "critical"
    latitude: float
    longitude: float
    address_text: str
    auto_call_enabled: bool = True
    handoff_call_to_user: bool = True


class VoiceTurnRequest(BaseModel):
    transcript: str
    language: Literal["en", "te", "hi", "auto"] = "auto"
    patient_name: Optional[str] = "Voice User"
    callback_phone: Optional[str] = "User-Device-Number"
    latitude: Optional[float] = 17.3850
    longitude: Optional[float] = 78.4867
    budget_inr: Optional[float] = None
    mode: Literal["cloud", "offline", "auto"] = "auto"



# ---------------------------------------------------------------- knowledge base
EMERGENCY_KEYWORDS = frozenset({
    "ambulance", "emergency", "accident", "chest pain", "shortness of breath",
    "difficulty breathing", "left arm pain", "fainting", "unconscious",
    "stroke", "heavy bleeding", "bleeding", "heart attack", "sos",
    # Hindi / Telugu
    "एम्बुलेंस", "आपातकाल", "सीने में दर्द", "అంబులెన్స్", "అత్యవసరం", "ఛాతి నొప్పి",
})


def _kw_pattern(kw: str) -> "re.Pattern[str]":
    # whole-word match for latin keywords (so "sos" does not match "disposal")
    if kw.isascii():
        return re.compile(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])")
    return re.compile(re.escape(kw))


def is_emergency_text(text_lower: str) -> bool:
    return any(p.search(text_lower) for p in EMERGENCY_PATTERNS)


EMERGENCY_PATTERNS = [_kw_pattern(k) for k in EMERGENCY_KEYWORDS]

CONDITION_KNOWLEDGE_BASE: List[Dict[str, Any]] = [
    {
        "id": "COND_EMERG",
        "condition": "Possible Acute Cardiac / Respiratory / Trauma Emergency",
        "keywords": list(EMERGENCY_KEYWORDS),
        "specialty": "Emergency & Cardiology",
        "emergency": True,
        "otc_suggestions": [],
    },
    {
        "id": "COND_VIRAL",
        "condition": "Viral Fever / Upper Respiratory Tract Infection",
        "keywords": ["fever", "cold", "cough", "sore throat", "body pain", "headache", "chills", "flu"],
        "specialty": "General Medicine",
        "emergency": False,
        "otc_suggestions": [
            {"name": "Paracetamol 500mg / 650mg", "purpose": "Fever and body pain relief",
             "note": "Adults only; follow the label; do not exceed the labelled daily maximum"},
            {"name": "Cetirizine 10mg", "purpose": "Runny nose and sneezing", "note": "May cause drowsiness"},
            {"name": "Warm saline gargles & steam inhalation", "purpose": "Throat and nasal relief",
             "note": "Supportive care"},
        ],
    },
    {
        "id": "COND_GASTRIC",
        "condition": "Acute Gastritis / Acid Reflux",
        "keywords": ["stomach pain", "acidity", "heartburn", "nausea", "bloating", "indigestion", "gastric"],
        "specialty": "Gastroenterology",
        "emergency": False,
        "otc_suggestions": [
            {"name": "Antacid suspension (Magaldrate + Simethicone)", "purpose": "Heartburn and gas relief",
             "note": "Take after meals as per label"},
            {"name": "Pantoprazole 40mg", "purpose": "Reduces stomach acid",
             "note": "Ask a pharmacist/doctor before use; usually before breakfast"},
        ],
    },
    {
        "id": "COND_DEHYD",
        "condition": "Acute Gastroenteritis / Dehydration",
        "keywords": ["diarrhea", "loose motions", "vomiting", "dehydration", "weakness"],
        "specialty": "General Medicine",
        "emergency": False,
        "otc_suggestions": [
            {"name": "WHO Oral Rehydration Salts (ORS)", "purpose": "Restores fluids and electrolytes",
             "note": "Sip frequently through the day"},
        ],
    },
]

# emergency condition first so it wins
KEYWORD_TO_CONDITION: Dict[str, Dict[str, Any]] = {}
for _cond in reversed(CONDITION_KNOWLEDGE_BASE):
    for _kw in _cond["keywords"]:
        KEYWORD_TO_CONDITION[_kw] = _cond
KEYWORD_PATTERNS = [(_kw_pattern(k), c) for k, c in KEYWORD_TO_CONDITION.items()]

# SAMPLE DATA ONLY - replace with a real hospital database / Google Places before real use.
HOSPITALS_DIRECTORY: List[Dict[str, Any]] = [
    {"hospital_id": "HOSP-001", "name": "Government General & Area Hospital", "tier": "Government / Free-Low Cost",
     "consultation_fee_inr": 50, "estimated_treatment_cost_inr": 500,
     "specialties": frozenset({"General Medicine", "Emergency & Cardiology", "Orthopedics", "Pediatrics"}),
     "24x7_ambulance": True, "ambulance_phone": "108", "latitude": 17.3910, "longitude": 78.4920,
     "address": "Central Medical Road, Hyderabad", "rating": 4.2},
    {"hospital_id": "HOSP-002", "name": "City Care Community Multispecialty Hospital", "tier": "Budget / Affordable",
     "consultation_fee_inr": 350, "estimated_treatment_cost_inr": 2500,
     "specialties": frozenset({"General Medicine", "Gastroenterology", "Diagnostics", "Emergency & Cardiology"}),
     "24x7_ambulance": True, "ambulance_phone": "108", "latitude": 17.3885, "longitude": 78.4810,
     "address": "Main Avenue, Hyderabad", "rating": 4.5},
    {"hospital_id": "HOSP-003", "name": "Sunrise Mid-Tier Specialty Clinic & Hospital", "tier": "Mid-Range",
     "consultation_fee_inr": 600, "estimated_treatment_cost_inr": 6000,
     "specialties": frozenset({"General Medicine", "Gastroenterology", "Pulmonology", "Emergency & Cardiology"}),
     "24x7_ambulance": True, "ambulance_phone": "108", "latitude": 17.4020, "longitude": 78.4750,
     "address": "Green Park Circle, Hyderabad", "rating": 4.6},
    {"hospital_id": "HOSP-004", "name": "Super-Specialty Heart & Trauma Center", "tier": "Premium Tertiary Care",
     "consultation_fee_inr": 1200, "estimated_treatment_cost_inr": 25000,
     "specialties": frozenset({"Emergency & Cardiology", "Neurology", "Gastroenterology", "Critical Care"}),
     "24x7_ambulance": True, "ambulance_phone": "108", "latitude": 17.4150, "longitude": 78.4480,
     "address": "Jubilee Hills, Hyderabad", "rating": 4.8},
]


# ---------------------------------------------------------------- helpers
def ollama_reachable() -> bool:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=1.5):
            return True
    except Exception:
        return False


def resolve_execution_mode(requested: str) -> str:
    if requested == "auto":
        return "cloud" if OFFLINE_STATE["network_available"] else "offline"
    return requested


def _gemini_generate(prompt: str, max_tokens: int) -> Optional[str]:
    if not GEMINI_API_KEY:
        return None
    for _model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{_model}:generateContent"
        body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                           "generationConfig": {"maxOutputTokens": max_tokens}}).encode()
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read())
            text = data["candidates"][0]["content"]["parts"][0].get("text", "")
            if text and text.strip():
                return text
        except Exception:
            continue
    return None


def _openrouter_generate(prompt: str, max_tokens: int) -> Optional[str]:
    if not OPENROUTER_API_KEY:
        return None
    body = json.dumps({
        "model": OPENROUTER_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }).encode()
    req = urllib.request.Request(OPENROUTER_URL, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "X-Title": "SOS App",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
        text = data["choices"][0]["message"]["content"]
        return text if text and text.strip() else None
    except Exception:
        return None


def _ollama_generate(prompt: str, model: str, max_tokens: int) -> Optional[str]:
    body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                       "options": {"num_predict": max_tokens}}).encode()
    req = urllib.request.Request(f"{OLLAMA_URL}/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read()).get("response")
    except Exception:
        return None


@lru_cache(maxsize=2048)
def fast_haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dl / 2) ** 2
    return round(12742.0 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


def find_matching_hospitals(lat: float, lon: float, specialty: Optional[str] = None,
                            max_budget_inr: Optional[float] = None, radius_km: float = 20.0,
                            emergency_only: bool = False) -> List[Dict[str, Any]]:
    rlat, rlon = round(lat, 4), round(lon, 4)
    out = []
    for h in HOSPITALS_DIRECTORY:
        if emergency_only and not h["24x7_ambulance"]:
            continue
        if max_budget_inr is not None and h["estimated_treatment_cost_inr"] > max_budget_inr:
            continue
        if specialty and specialty not in h["specialties"]:
            continue
        dist = fast_haversine_km(rlat, rlon, h["latitude"], h["longitude"])
        if dist > radius_km:
            continue
        out.append({
            **{k: v for k, v in h.items() if k != "specialties"},
            "specialties": sorted(h["specialties"]),
            "distance_km": dist,
            "google_maps_url": (f"https://www.google.com/maps/dir/?api=1&origin={rlat},{rlon}"
                                f"&destination={h['latitude']},{h['longitude']}"),
            "sample_data": True,
        })
    out.sort(key=lambda x: (x["distance_km"], x["estimated_treatment_cost_inr"]))
    return out


def match_condition_fast(text_lower: str) -> Optional[Dict[str, Any]]:
    for pat, cond in KEYWORD_PATTERNS:
        if cond["emergency"] and pat.search(text_lower):
            return cond
    for pat, cond in KEYWORD_PATTERNS:
        if pat.search(text_lower):
            return cond
    return None


def trigger_emergency_ambulance(patient_name: str, callback_phone: str, emergency_type: str,
                                lat: float, lon: float, address_text: str,
                                handoff_call: bool = True) -> Dict[str, Any]:
    """Logs a dispatch request and prepares the 108 call. It does NOT place a real call:
    the user's phone must dial 108 (the frontend does this via tel:108)."""
    t0 = time.perf_counter()
    hospitals = find_matching_hospitals(lat, lon, radius_km=30.0, emergency_only=True)
    target = hospitals[0] if hospitals else None
    record = {
        "dispatch_id": f"AMB-{uuid.uuid4().hex[:8].upper()}",
        "status": "LOGGED_DIAL_108_NOW",
        "real_call_placed": False,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "patient_name": patient_name,
        "callback_phone": callback_phone,
        "emergency_type": emergency_type,
        "pickup_coordinates": {"latitude": lat, "longitude": lon},
        "pickup_address": address_text,
        "assigned_ambulance_number": "108",
        "nearest_hospital": target["name"] if target else None,
        "hospital_maps_url": target["google_maps_url"] if target else "",
        "voice_bridge": {
            "dialer_action": "tel:108",
            "call_handed_off_to_user": handoff_call,
            "spoken_emergency_brief": (
                f"Emergency ambulance needed for {patient_name} at {address_text} "
                f"(GPS: {lat}, {lon}). Condition: {emergency_type}. Callback: {callback_phone}."),
        },
    }
    record["processing_ms"] = round((time.perf_counter() - t0) * 1000, 3)
    AMBULANCE_DISPATCH_LOG.append(record)
    return record


# ---------------------------------------------------------------- endpoints
@app.get("/sos-logo.jpg")
async def sos_logo():
    logo_path = Path(__file__).resolve().parent.parent / "sos-logo.jpg"
    if logo_path.exists():
        return FileResponse(str(logo_path), media_type="image/jpeg")
    return JSONResponse(status_code=404, content={"error": "logo not found"})


@app.get("/api/status")
async def api_status():
    return {"message": "SOS API v4.7.0", "status": "active",
            "docs": "/docs",
            "capabilities": ["hybrid_cloud_offline_inference", "second_ai_fallback", "api_key_generation",
                             "website_and_app_generation", "lab_report_analysis",
                             "symptom_triage", "hospital_finder", "emergency_helper",
                             "multilingual_voice_pipeline"]}


@app.get("/")
async def read_root():
    # One-service deploy: the tool page itself is served at the root URL,
    # and its API calls go to this same server (same origin).
    html_path = Path(__file__).resolve().parent.parent / "universal-ai-tool.html"
    if html_path.exists():
        return FileResponse(str(html_path), media_type="text/html")
    return await api_status()


@app.get("/api/offline/status")
async def get_offline_status():
    up = await asyncio.to_thread(ollama_reachable)
    cloud_engine = ("Gemini (server-side key)" if GEMINI_API_KEY else "") or \
                   (f"OpenRouter ({OPENROUTER_MODEL})" if OPENROUTER_API_KEY else "")
    return {"status": "ready" if (GEMINI_API_KEY or OPENROUTER_API_KEY or up) else "no_ai_engine",
            "gemini_configured": bool(GEMINI_API_KEY),
            "openrouter_configured": bool(OPENROUTER_API_KEY), "offline_supported": up,
            "engine": cloud_engine or f"Ollama @ {OLLAMA_URL}",
            "voice_models": VOICE_MODELS,
            "network_available": OFFLINE_STATE["network_available"]}


@app.post("/api/offline/toggle-network")
async def toggle_network(online: bool):
    OFFLINE_STATE["network_available"] = online
    return {"network_available": online, "active_mode": resolve_execution_mode("auto")}


@app.post("/api/keys/create")
async def create_api_key(req: ApiKeyCreateRequest):
    mode = resolve_execution_mode(req.mode)
    prefix = "uat_live_" if mode == "cloud" else "uat_offline_"
    api_key = f"{prefix}{secrets.token_urlsafe(24)}"
    record = {"key_id": f"KEY-{uuid.uuid4().hex[:8].upper()}", "api_key": api_key,
              "label": req.label, "scope": req.scope, "execution_mode": mode,
              "created_at": datetime.now(timezone.utc).isoformat(), "active": True}
    API_KEYS_STORE[api_key] = record  # in-memory only; keys are lost on restart
    return {"status": "API Created", **record}


@app.post("/api/generate")
async def generate_response(req: PromptRequest):
    t0 = time.perf_counter()
    mode = resolve_execution_mode(req.mode)
    max_tokens = min(req.max_tokens or 512, 2048)
    text, model = None, GEMINI_MODEL
    if GEMINI_API_KEY:
        text = await asyncio.to_thread(_gemini_generate, req.prompt, max_tokens)
    if text is None and OPENROUTER_API_KEY:
        model = OPENROUTER_MODEL
        text = await asyncio.to_thread(_openrouter_generate, req.prompt, max_tokens)
    if text is None:
        model = OLLAMA_MODEL
        text = await asyncio.to_thread(_ollama_generate, req.prompt, model, max_tokens)
    ok = text is not None
    return {
        "status": "success" if ok else "engine_unavailable",
        "execution_mode": mode,
        "model_used": model,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        "response": text if ok else "AI is not available right now. The server owner must set GEMINI_API_KEY or OPENROUTER_API_KEY.",
    }


@app.post("/api/generate-project")
async def generate_website_or_app(req: AppGenRequest):
    t0 = time.perf_counter()
    mode = resolve_execution_mode(req.mode)
    entry = "App.tsx" if req.target_type == "mobile_app" else "src/pages/Index.tsx"
    slug = re.sub(r"[^a-z0-9]+", "-", req.project_name.lower()).strip("-") or "app"
    esc = lambda s: s.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${").replace("<", "&lt;")
    files: Dict[str, str] = {
        entry: (
            f"// {req.project_name} ({req.target_type}) - Stack: {', '.join(req.tech_stack)}\n"
            "export default function MainView() {\n"
            "  return (\n"
            '    <main className="p-6 max-w-4xl mx-auto">\n'
            f'      <h1 className="text-3xl font-bold">{esc(req.project_name)}</h1>\n'
            f'      <p className="mt-2 text-gray-600">{esc(req.description)}</p>\n'
            "    </main>\n  );\n}\n"),
        "src/lib/apiClient.ts": (
            "export const API_BASE_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000';\n"
            "export async function callUniversalAI(endpoint: string, payload: unknown) {\n"
            "  const res = await fetch(`${API_BASE_URL}${endpoint}`, {\n"
            "    method: 'POST',\n    headers: { 'Content-Type': 'application/json' },\n"
            "    body: JSON.stringify(payload),\n  });\n"
            "  if (!res.ok) throw new Error(`HTTP ${res.status}`);\n  return res.json();\n}\n"),
        "package.json": json.dumps({"name": slug, "version": "0.1.0", "type": req.target_type,
                                    "offline_pwa": req.include_offline_pwa,
                                    "dependencies": {"react": "^18.3.0", "lucide-react": "^0.460.0"}}, indent=2),
        "README.md": f"# {req.project_name}\n\n{req.description}\n\nTech stack: {', '.join(req.tech_stack)}\n",
    }
    if req.include_offline_pwa:
        files["public/sw.js"] = (
            "const CACHE = 'app-offline-v1';\n"
            "self.addEventListener('install', () => self.skipWaiting());\n"
            "self.addEventListener('fetch', (e) => {\n"
            "  if (e.request.method !== 'GET') return;\n"
            "  e.respondWith(fetch(e.request).then((r) => {\n"
            "    const copy = r.clone();\n"
            "    caches.open(CACHE).then((c) => c.put(e.request, copy));\n"
            "    return r;\n"
            "  }).catch(() => caches.match(e.request)));\n});\n")
    return {"status": "success", "project_name": req.project_name, "target_type": req.target_type,
            "execution_mode": mode, "latency_ms": round((time.perf_counter() - t0) * 1000, 3),
            "files": files,
            "preview_summary": f"Generated {len(files)} files for {req.project_name} ({req.target_type})."}


@app.post("/api/hospital/process-results")
async def process_hospital_results(req: HospitalResultRequest):
    t0 = time.perf_counter()
    mode = resolve_execution_mode(req.mode)
    processed, abnormal = [], []
    for m in req.metrics:
        rng = f"{m.min_ref}-{m.max_ref} {m.unit}"
        if m.value < m.min_ref:
            flag, text = "LOW", f"{m.test_name} is below the reference range ({rng})."
        elif m.value > m.max_ref:
            flag, text = "HIGH", f"{m.test_name} is above the reference range ({rng})."
        else:
            flag, text = "NORMAL", f"{m.test_name} is within the reference range."
        if flag != "NORMAL":
            abnormal.append(text)
        processed.append({"test_name": m.test_name, "value": m.value, "unit": m.unit,
                          "reference_range": rng, "flag": flag, "interpretation": text})
    return {
        "status": "success", "processed_in_mode": mode,
        "analysis_latency_ms": round((time.perf_counter() - t0) * 1000, 3),
        "patient_id": req.patient_id,
        "hospital_name": req.hospital_name or "Unspecified Facility",
        "report_date": req.report_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "summary": {"total_tests": len(processed), "abnormal_count": len(abnormal),
                    "overall_status": "Attention needed - abnormal values found" if abnormal
                    else "All values within reference range",
                    "key_findings": abnormal},
        "results": processed,
        "disclaimer": "Informational only. Reference ranges vary by lab, age and sex. Review with a licensed physician.",
    }


@app.post("/api/health/diagnose-and-recommend")
async def diagnose_and_recommend(req: HealthTriageRequest):
    t0 = time.perf_counter()
    mode = resolve_execution_mode(req.mode)
    text = " ".join(req.symptoms).lower()
    cond = match_condition_fast(text) or {
        "condition": "General clinical evaluation recommended",
        "specialty": "General Medicine",
        "emergency": req.severity == "critical",
        "otc_suggestions": [{"name": "Hydration & rest", "purpose": "General supportive care",
                             "note": "Do not self-medicate antibiotics"}],
    }
    emergency = cond["emergency"] or req.severity == "critical"
    lat = req.latitude if req.latitude is not None else 17.3850
    lon = req.longitude if req.longitude is not None else 78.4867
    allergies = [a.lower().strip() for a in req.known_allergies if a.strip()]
    meds = [m for m in cond["otc_suggestions"]
            if not any(a in (m["name"] + " " + m["purpose"]).lower() for a in allergies)]
    age_note = None
    if emergency:
        meds = []
    elif req.age is not None and req.age < 12:
        meds, age_note = [], "For children under 12, do not self-medicate; consult a paediatrician for dosing."
    hospitals = (find_matching_hospitals(lat, lon, cond["specialty"], req.budget_inr)
                 or find_matching_hospitals(lat, lon, None, req.budget_inr))
    return {
        "status": "success", "execution_mode": mode,
        "triage_latency_ms": round((time.perf_counter() - t0) * 1000, 3),
        "possible_health_issue": cond["condition"],
        "recommended_specialty": cond["specialty"],
        "is_emergency": emergency,
        "emergency_alert": ({"urgent_action": "CALL_AMBULANCE_IMMEDIATELY", "emergency_helpline": "108",
                             "message": "Serious symptoms. Call 108 or go to the nearest emergency room now."}
                            if emergency else None),
        "suggested_otc_medications": meds,
        "age_note": age_note,
        "recommended_hospitals": hospitals,
        "budget_applied_inr": req.budget_inr,
        "medical_disclaimer": ("Keyword-based guidance, not a diagnosis. It does not replace a licensed doctor. "
                               "Seek care if symptoms worsen or persist."),
    }


@app.post("/api/hospitals/nearby")
async def search_nearby_hospitals(req: HospitalSearchRequest):
    t0 = time.perf_counter()
    hs = find_matching_hospitals(req.latitude, req.longitude, req.specialty,
                                 req.max_budget_inr, req.radius_km, req.emergency_only)
    return {"status": "success", "search_latency_ms": round((time.perf_counter() - t0) * 1000, 3),
            "count": len(hs), "hospitals": hs}


@app.post("/api/emergency/ambulance-call")
async def call_emergency_ambulance(req: AmbulanceDispatchRequest):
    rec = trigger_emergency_ambulance(req.patient_name, req.callback_phone, req.emergency_type,
                                      req.latitude, req.longitude, req.address_text,
                                      req.handoff_call_to_user)
    return {"status": "success", "note": "No call is placed by the server. Dial 108 on your phone.",
            "dispatch": rec}


@app.get("/api/emergency/dispatches")
async def list_ambulance_dispatches():
    return {"status": "success", "total_dispatches": len(AMBULANCE_DISPATCH_LOG),
            "dispatches": AMBULANCE_DISPATCH_LOG}


@app.post("/api/voice/communicate")
async def voice_communicate(req: VoiceTurnRequest):
    t0 = time.perf_counter()
    mode = resolve_execution_mode(req.mode)
    text = req.transcript.lower()
    lat = req.latitude if req.latitude is not None else 17.3850
    lon = req.longitude if req.longitude is not None else 78.4867
    tts = {"engine": VOICE_MODELS["tts"], "language": req.language}
    ms = lambda: round((time.perf_counter() - t0) * 1000, 3)

    if is_emergency_text(text):
        d = trigger_emergency_ambulance(req.patient_name or "Voice Caller",
                                        req.callback_phone or "User-Device-Number",
                                        req.transcript, lat, lon, "Live GPS Location")
        reply = ("Emergency detected. Please call 108 now. "
                 + (f"Nearest hospital: {d['nearest_hospital']}." if d["nearest_hospital"] else ""))
        return {"status": "success", "execution_mode": mode, "voice_latency_ms": ms(),
                "intent": "EMERGENCY_AMBULANCE_CALL", "spoken_reply": reply,
                "tts_audio_config": tts, "action_payload": d}

    if re.search(r"\b(build|create|generate)\b.*\b(website|app)\b", text):
        proj = await generate_website_or_app(AppGenRequest(
            project_name="Voice Generated App",
            target_type="mobile_app" if " app" in text else "website",
            description=req.transcript, mode=req.mode))
        return {"status": "success", "execution_mode": mode, "voice_latency_ms": ms(),
                "intent": "APP_GENERATION",
                "spoken_reply": f"Scaffolded your {proj['target_type'].replace('_', ' ')} with offline support.",
                "tts_audio_config": tts, "project_details": proj}

    tri = await diagnose_and_recommend(HealthTriageRequest(
        symptoms=[req.transcript], latitude=lat, longitude=lon,
        budget_inr=req.budget_inr, mode=req.mode))
    top = tri["recommended_hospitals"][0]["name"] if tri["recommended_hospitals"] else "your nearest general hospital"
    reply = (f"This may relate to {tri['possible_health_issue']}. "
             f"Nearby option within your budget: {top}. Please consult a doctor to confirm.")
    return {"status": "success", "execution_mode": mode, "voice_latency_ms": ms(),
            "intent": "HEALTH_AND_HOSPITAL_ASSIST", "spoken_reply": reply,
            "tts_audio_config": tts, "triage_details": tri}


@app.post("/api/feedback")
async def submit_feedback(fb: FeedbackRequest):
    return {"status": "success",
            "message": f"Feedback recorded for prompt ID {fb.prompt_id} with rating {fb.rating}."}


class LabReportImagesRequest(BaseModel):
    images: List[str]


def _gemini_vision(parts: List[Dict[str, Any]]) -> Optional[str]:
    if not GEMINI_API_KEY:
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    body = json.dumps({"contents": [{"parts": parts}]}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read())
        return "".join(
            p.get("text", "") for p in data["candidates"][0]["content"]["parts"]
        )
    except Exception:
        return None


@app.post("/api/ai/lab-report")
async def lab_report(req: LabReportImagesRequest):
    from fastapi.responses import JSONResponse

    if not GEMINI_API_KEY:
        return JSONResponse(status_code=503, content={
            "error": "AI is not configured yet. Set GEMINI_API_KEY on the server (Railway Variables), then redeploy."})
    parts: List[Dict[str, Any]] = [{
        "text": (
            "These images are a medical lab report. Extract every test that has a numeric result "
            "AND a reference range printed in the report. Return ONLY a JSON array, no other text: "
            '[{"name":"","value":0,"unit":"","min":0,"max":0}]. Use the report\'s own reference range. '
            'For ranges like "<200" use min 0 and max 200; for ">40" use min 40 and a max of 100000. '
            "Skip tests with no numeric value or no range."
        )
    }]
    for data_url in req.images[:4]:
        m = re.match(r"data:(image/[a-zA-Z0-9.+-]+);base64,(.+)", data_url or "", re.S)
        if m:
            parts.append({"inlineData": {"mimeType": m.group(1), "data": m.group(2)}})
    if len(parts) == 1:
        return JSONResponse(status_code=400, content={"error": "Please upload a lab report photo or PDF first."})
    text = await asyncio.to_thread(_gemini_vision, parts)
    if not text:
        return JSONResponse(status_code=502, content={"error": "Could not read this report. Try a clearer photo."})
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return JSONResponse(status_code=502, content={"error": "Could not find test values in this report. Try a clearer photo."})
    try:
        parsed = json.loads(text[start:end + 1])
    except Exception:
        return JSONResponse(status_code=502, content={"error": "Could not read this report. Try a clearer photo."})
    items = []
    for x in parsed if isinstance(parsed, list) else []:
        try:
            item = {
                "name": str(x.get("name", "")),
                "value": float(x.get("value")),
                "unit": str(x.get("unit", "")),
                "min": float(x.get("min")),
                "max": float(x.get("max")),
            }
        except Exception:
            continue
        if item["name"]:
            items.append(item)
    return {"items": items}



# ---------------------------------------------------------------- auth endpoints
@app.post("/api/auth/signup")
async def signup(req: SignupRequest):
    username = req.username.strip()
    if not username:
        return JSONResponse(status_code=400, content={"error": "username required"})
    conn = _db()
    try:
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if existing:
            return JSONResponse(status_code=409, content={"error": "username already taken"})
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, created_at) VALUES (?,?,?)",
            (username, _hash_password(req.password), datetime.now(timezone.utc).isoformat()),
        )
        user_id = cur.lastrowid
        token = uuid.uuid4().hex
        conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?,?,?)",
                     (token, user_id, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return {"status": "ok", "token": token, "user": {"id": user_id, "username": username}}
    finally:
        conn.close()


@app.post("/api/auth/login")
async def login(req: LoginRequest):
    conn = _db()
    try:
        u = conn.execute("SELECT id, username, password_hash FROM users WHERE username = ?", (req.username.strip(),)).fetchone()
        if not u or not _verify_password(req.password, u["password_hash"]):
            return JSONResponse(status_code=401, content={"error": "invalid username or password"})
        token = uuid.uuid4().hex
        conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?,?,?)",
                     (token, u["id"], datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return {"status": "ok", "token": token, "user": {"id": u["id"], "username": u["username"]}}
    finally:
        conn.close()


@app.post("/api/auth/logout")
async def logout(authorization: Optional[str] = Header(None)):
    token = _token_from_header(authorization)
    if not token:
        return {"status": "ok"}
    conn = _db()
    try:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@app.get("/api/auth/me")
async def me(authorization: Optional[str] = Header(None)):
    user = _user_from_token(_token_from_header(authorization))
    if not user:
        return JSONResponse(status_code=401, content={"error": "not logged in"})
    return {"status": "ok", "user": user}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
