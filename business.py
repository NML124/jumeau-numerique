from typing import Optional

from clients import SupabaseClient
from config import PRINTER_ID
from utils import safe_get, utc_now_iso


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


def insert_telemetry(supabase: SupabaseClient, printer: dict, position: Optional[dict] = None) -> None:
    pos = position or {}
    row = {
        "printer_id": PRINTER_ID,
        "hotend_temp": float(safe_get(printer, ["temperature", "tool0", "actual"], 0.0) or 0.0),
        "hotend_target": float(safe_get(printer, ["temperature", "tool0", "target"], 0.0) or 0.0),
        "bed_temp": float(safe_get(printer, ["temperature", "bed", "actual"], 0.0) or 0.0),
        "bed_target": float(safe_get(printer, ["temperature", "bed", "target"], 0.0) or 0.0),
        "fan_speed": None,
        "x_pos": float(pos["x"]) if pos.get("x") is not None else None,
        "y_pos": float(pos["y"]) if pos.get("y") is not None else None,
        "z_pos": float(pos["z"]) if pos.get("z") is not None else None,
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
    final: bool = False,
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
