import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

import joblib
import pandas as pd
import requests
from dotenv import load_dotenv

load_dotenv()

# =========================
# CONFIG
# =========================
OCTOPRINT_URL = os.getenv("OCTOPRINT_URL", "http://127.0.0.1").rstrip("/")
OCTOPRINT_API_KEY = os.getenv("OCTOPRINT_API_KEY")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

PRINTER_ID = os.getenv("PRINTER_ID", "82ce65ab-2523-46a7-b44b-220b1fd69481")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))
MODEL_PATH = os.getenv("MODEL_PATH", "./model.joblib")
ALERT_THRESHOLD = float(os.getenv("ALERT_THRESHOLD", "0.80"))
STATE_FILE = os.getenv("STATE_FILE", "./runtime_state.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("prusa-monitor")

# =========================
# HELPERS
# =========================
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def safe_get(d, path, default=None):
    cur = d
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur

def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.warning("Impossible de lire STATE_FILE, nouvel état créé.")
    return {}

def save_state(state: dict) -> None:
    directory = os.path.dirname(STATE_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

# =========================
# OCTOPRINT CLIENT
# =========================
class OctoPrintClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Key": api_key})

    def get_printer(self) -> Optional[dict]:
        r = self.session.get(f"{self.base_url}/api/printer", timeout=10)

        # OctoPrint renvoie souvent 409 si imprimante non connectée / éteinte
        if r.status_code == 409:
            return None

        r.raise_for_status()
        return r.json()

    def get_job(self) -> Optional[dict]:
        r = self.session.get(f"{self.base_url}/api/job", timeout=10)

        if r.status_code == 409:
            return None

        r.raise_for_status()
        return r.json()

# =========================
# SUPABASE REST CLIENT
# =========================
class SupabaseClient:
    def __init__(self, url: str, key: str):
        self.base_url = f"{url}/rest/v1"
        self.session = requests.Session()
        self.session.headers.update({
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation"
        })

    def insert(self, table: str, row: dict) -> list:
        r = self.session.post(f"{self.base_url}/{table}", json=row, timeout=15)
        r.raise_for_status()
        return r.json() if r.text.strip() else []

    def patch(self, table: str, filters: str, row: dict) -> list:
        r = self.session.patch(
            f"{self.base_url}/{table}?{filters}",
            json=row,
            headers={"Prefer": "return=representation"},
            timeout=15
        )
        r.raise_for_status()
        return r.json() if r.text.strip() else []

# =========================
# IA
# =========================
class InferenceEngine:
    def __init__(self, model_path: str):
        self.model = None
        if os.path.exists(model_path):
            self.model = joblib.load(model_path)
            logger.info("Modèle chargé : %s", model_path)
        else:
            logger.warning("Aucun modèle trouvé à %s. Score IA désactivé.", model_path)

    def predict(self, features: dict) -> tuple[float, str]:
        if self.model is None:
            return 0.0, "model_unavailable"

        X = pd.DataFrame([features])

        if hasattr(self.model, "predict_proba"):
            risk_score = float(self.model.predict_proba(X)[0][1])
        else:
            risk_score = float(self.model.predict(X)[0])

        label = "anomaly_risk" if risk_score >= ALERT_THRESHOLD else "normal"
        return risk_score, label

# =========================
# FEATURE ENGINEERING
# =========================
def build_features(printer: dict, job: dict, prev: Optional[dict]) -> dict:
    hotend_temp = float(safe_get(printer, ["temperature", "tool0", "actual"], 0.0) or 0.0)
    hotend_target = float(safe_get(printer, ["temperature", "tool0", "target"], 0.0) or 0.0)
    bed_temp = float(safe_get(printer, ["temperature", "bed", "actual"], 0.0) or 0.0)
    bed_target = float(safe_get(printer, ["temperature", "bed", "target"], 0.0) or 0.0)

    progress = float(safe_get(job, ["progress", "completion"], 0.0) or 0.0)
    print_time = float(safe_get(job, ["progress", "printTime"], 0.0) or 0.0)
    time_left = float(safe_get(job, ["progress", "printTimeLeft"], 0.0) or 0.0)

    flags = safe_get(printer, ["state", "flags"], {}) or {}
    printing = int(bool(flags.get("printing", False)))
    paused = int(bool(flags.get("paused", False)))
    operational = int(bool(flags.get("operational", False)))
    error_flag = int(bool(flags.get("error", False)))

    prev_hotend = hotend_temp if not prev else float(prev.get("hotend_temp", hotend_temp))
    prev_bed = bed_temp if not prev else float(prev.get("bed_temp", bed_temp))
    prev_progress = progress if not prev else float(prev.get("progress", progress))

    return {
        "hotend_temp": hotend_temp,
        "hotend_target": hotend_target,
        "bed_temp": bed_temp,
        "bed_target": bed_target,
        "hotend_delta": hotend_target - hotend_temp,
        "bed_delta": bed_target - bed_temp,
        "progress": progress,
        "print_time": print_time,
        "time_left": time_left,
        "printing": printing,
        "paused": paused,
        "operational": operational,
        "error_flag": error_flag,
        "d_hotend_temp": hotend_temp - prev_hotend,
        "d_bed_temp": bed_temp - prev_bed,
        "d_progress": progress - prev_progress,
    }

# =========================
# BUSINESS LOGIC
# =========================
def derive_job_status(printer: dict, job: dict) -> str:
    flags = safe_get(printer, ["state", "flags"], {}) or {}
    text_state = (safe_get(printer, ["state", "text"], "") or "").lower()

    if flags.get("printing"):
        return "printing"
    if flags.get("paused"):
        return "paused"
    if flags.get("error") or "error" in text_state:
        return "failed"
    if "cancel" in text_state:
        return "cancelled"

    completion = safe_get(job, ["progress", "completion"], None)
    if completion is not None and float(completion) >= 100.0:
        return "completed"

    return "idle"

def sync_printer_status_from_data(supabase: SupabaseClient, printer: dict) -> None:
    text_state = (safe_get(printer, ["state", "text"], "unknown") or "unknown").lower()
    flags = safe_get(printer, ["state", "flags"], {}) or {}

    if flags.get("printing"):
        status = "printing"
    elif flags.get("error") or "error" in text_state:
        status = "error"
    elif flags.get("operational") or flags.get("ready") or "operational" in text_state or "ready" in text_state:
        status = "idle"
    else:
        status = "offline"

    supabase.patch("printers", f"id=eq.{PRINTER_ID}", {"status": status})

def mark_printer_offline(supabase: SupabaseClient) -> None:
    supabase.patch("printers", f"id=eq.{PRINTER_ID}", {"status": "offline"})

def insert_telemetry(supabase: SupabaseClient, printer: dict) -> None:
    row = {
        "printer_id": PRINTER_ID,
        "hotend_temp": float(safe_get(printer, ["temperature", "tool0", "actual"], 0.0) or 0.0),
        "hotend_target": float(safe_get(printer, ["temperature", "tool0", "target"], 0.0) or 0.0),
        "bed_temp": float(safe_get(printer, ["temperature", "bed", "actual"], 0.0) or 0.0),
        "bed_target": float(safe_get(printer, ["temperature", "bed", "target"], 0.0) or 0.0),
        "fan_speed": None,
        "x_pos": None,
        "y_pos": None,
        "z_pos": None,
        "timestamp": utc_now_iso(),
    }
    supabase.insert("telemetry", row)

def insert_ai_prediction(supabase: SupabaseClient, risk_score: float, label: str) -> None:
    row = {
        "printer_id": PRINTER_ID,
        "risk_score": float(risk_score),
        "prediction_label": label,
        "detected_at": utc_now_iso(),
    }
    supabase.insert("ai_predictions", row)

def create_print_job(supabase: SupabaseClient, job: dict) -> str:
    row = {
        "printer_id": PRINTER_ID,
        "file_name": safe_get(job, ["job", "file", "name"], None),
        "start_time": utc_now_iso(),
        "end_time": None,
        "filament_used": None,
        "status": "printing",
        "error_reason": None,
        "print_progress": float(safe_get(job, ["progress", "completion"], 0.0) or 0.0),
        "estimated_time_remaining": int(safe_get(job, ["progress", "printTimeLeft"], 0) or 0),
    }
    created = supabase.insert("print_jobs", row)
    if not created:
        raise RuntimeError("Création print_jobs échouée.")
    return created[0]["id"]

def update_print_job(
    supabase: SupabaseClient,
    job_id: str,
    printer: dict,
    job: dict,
    final: bool = False
) -> None:
    status = derive_job_status(printer, job)

    row = {
        "file_name": safe_get(job, ["job", "file", "name"], None),
        "print_progress": float(safe_get(job, ["progress", "completion"], 0.0) or 0.0),
        "estimated_time_remaining": int(safe_get(job, ["progress", "printTimeLeft"], 0) or 0),
        "status": status,
    }

    filament = safe_get(job, ["job", "filament", "tool0", "length"], None)
    if filament is not None:
        row["filament_used"] = float(filament)

    if status == "failed":
        row["error_reason"] = safe_get(printer, ["state", "text"], "unknown_error")

    if final:
        row["end_time"] = utc_now_iso()

    supabase.patch("print_jobs", f"id=eq.{job_id}", row)

# =========================
# MAIN LOOP
# =========================
def main():
    if not OCTOPRINT_API_KEY:
        raise ValueError("OCTOPRINT_API_KEY manquant")
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise ValueError("SUPABASE_URL et SUPABASE_KEY sont requis")

    octo = OctoPrintClient(OCTOPRINT_URL, OCTOPRINT_API_KEY)
    sb = SupabaseClient(SUPABASE_URL, SUPABASE_KEY)
    ai = InferenceEngine(MODEL_PATH)

    state = load_state()
    active_job_id = state.get("active_job_id")
    prev_features = state.get("prev_features")
    was_printing = bool(state.get("was_printing", False))

    logger.info("Monitoring démarré pour printer_id=%s", PRINTER_ID)

    while True:
        loop_start = time.time()

        try:
            printer = octo.get_printer()
            job = octo.get_job()

            # Si OctoPrint renvoie 409 -> imprimante OFFLINE
            if printer is None or job is None:
                logger.warning("OctoPrint non disponible (409). Printer = OFFLINE")

                try:
                    mark_printer_offline(sb)
                except Exception as e:
                    logger.warning("Impossible de mettre printers.status à offline: %s", e)

                was_printing = False
                active_job_id = None
                state = {
                    "active_job_id": active_job_id,
                    "was_printing": was_printing,
                    "prev_features": prev_features,
                }
                save_state(state)

                elapsed = time.time() - loop_start
                time.sleep(max(1, POLL_INTERVAL - elapsed))
                continue

            # Statut machine
            sync_printer_status_from_data(sb, printer)

            # Télémétrie
            insert_telemetry(sb, printer)

            '''    # IA
            features = build_features(printer, job, prev_features)
            risk_score, prediction_label = ai.predict(features)
            insert_ai_prediction(sb, risk_score, prediction_label)
            '''
            flags = safe_get(printer, ["state", "flags"], {}) or {}
            is_printing = bool(flags.get("printing", False))
            job_status = derive_job_status(printer, job)

            # Nouveau job
            if is_printing and not was_printing:
                active_job_id = create_print_job(sb, job)
                logger.info("Nouveau print_job créé: %s", active_job_id)

            # Job en cours
            if active_job_id:
                final = False
                if was_printing and not is_printing:
                    final = True
                elif job_status in ("failed", "cancelled", "completed"):
                    final = True

                update_print_job(sb, active_job_id, printer, job, final=final)

                if final:
                    logger.info("print_job terminé: %s | status=%s", active_job_id, job_status)
                    active_job_id = None

            prev_features = {
                "hotend_temp": features["hotend_temp"],
                "bed_temp": features["bed_temp"],
                "progress": features["progress"],
            }
            was_printing = is_printing

            state = {
                "active_job_id": active_job_id,
                "was_printing": was_printing,
                "prev_features": prev_features,
            }
            save_state(state)

            logger.info(
                "OK | hotend=%.1f | bed=%.1f | progress=%.2f | score=%.3f | label=%s",
                features["hotend_temp"],
                features["bed_temp"],
                features["progress"],
                risk_score,
                prediction_label,
            )

        except requests.exceptions.RequestException as e:
            logger.warning("Erreur réseau / OctoPrint / Supabase : %s", e)

            try:
                mark_printer_offline(sb)
            except Exception as patch_error:
                logger.warning("Impossible de mettre printers.status à offline: %s", patch_error)

        except Exception as e:
            logger.exception("Erreur dans la boucle: %s", e)

        elapsed = time.time() - loop_start
        time.sleep(max(1, POLL_INTERVAL - elapsed))

if __name__ == "__main__":
    main()