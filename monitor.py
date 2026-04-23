import asyncio
import logging
import time

import requests
from supabase import acreate_client

from ai_engine import InferenceEngine, build_ai_features
from business import (
    create_print_job,
    derive_job_status,
    insert_ai_prediction,
    insert_telemetry,
    mark_printer_offline,
    sync_printer_status_from_data,
    update_print_job,
)
from clients import OctoPrintClient, OctoPrintPositionTracker, SupabaseClient
from config import OCTOPRINT_API_KEY, OCTOPRINT_PASS, OCTOPRINT_URL, OCTOPRINT_USER, POLL_INTERVAL, PRINTER_ID, SUPABASE_KEY, SUPABASE_URL
from state import load_state, save_state
from utils import safe_get

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("prusa-monitor")


def _normalize_command_value(value: object) -> int | None:
    if value is None or value == "":
        return None

    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _extract_command_state(command_row: dict) -> dict[str, int | None]:
    return {
        "x": _normalize_command_value(safe_get(command_row, ["x"], None)),
        "y": _normalize_command_value(safe_get(command_row, ["y"], None)),
        "z": _normalize_command_value(safe_get(command_row, ["z"], None)),
        "fan_speed": _normalize_command_value(safe_get(command_row, ["fan_speed"], None)),
    }


async def _handle_realtime_command(payload: dict, octo: OctoPrintClient, sb: SupabaseClient, printing_state: dict[str, bool]) -> None:
    record = safe_get(payload, ["data", "record"]) or {}
    if not isinstance(record, dict):
        return

    print_file_url = record.get("print_file_url")
    if print_file_url:
        record_id = record.get("id")
        try:
            logger.info("Téléchargement du fichier gcode : %s", print_file_url)
            dl_response = requests.get(print_file_url, timeout=120)
            dl_response.raise_for_status()
            filename = print_file_url.rstrip("/").split("/")[-1] or "upload.gcode"
            logger.info("Upload vers OctoPrint : %s", filename)
            result = octo.upload_file(dl_response.content, filename)
            logger.info(
                "Fichier uploadé vers OctoPrint : %s",
                safe_get(result, ["files", "local", "path"], "?"),
            )
            if record_id:
                sb.patch("command", f"id=eq.{record_id}", {"print_file_url": None})
                logger.info("print_file_url vidé pour la commande id=%s", record_id)
        except Exception as error:
            logger.exception("Erreur lors du téléchargement/upload du fichier gcode : %s", error)

    if printing_state.get("is_printing", False):
        logger.info("Impression en cours, commande Supabase ignorée")
        return

    current_command = _extract_command_state(record)
    jog_args = {
        axis: current_command[axis]
        for axis in ("x", "y", "z")
        if current_command[axis] is not None
    }

    if jog_args:
        octo.jog_printhead(**jog_args)

    if current_command["fan_speed"] is not None:
        octo.set_fan_speed(current_command["fan_speed"])

    if jog_args or current_command["fan_speed"] is not None:
        logger.info(
            "Commande OctoPrint appliquée depuis Supabase realtime | x=%s | y=%s | z=%s | fan_speed=%s",
            current_command["x"],
            current_command["y"],
            current_command["z"],
            current_command["fan_speed"],
        )
    else:
        logger.info("Commande Supabase reçue sans axe ni fan_speed applicables : %s", record)


async def _start_realtime_command_listener(
    supabase_url: str,
    supabase_key: str,
    octo: OctoPrintClient,
    sb: SupabaseClient,
    printing_state: dict[str, bool],
) -> None:
    while True:
        try:
            supabase = await acreate_client(supabase_url, supabase_key)
            channel = supabase.channel("command_listener")

            def on_subscribe(status, error):
                logger.info("Supabase realtime channel status: %s", status)
                if error:
                    logger.warning("Erreur subscription Supabase realtime: %s", error)

            def on_command_change(payload):
                asyncio.create_task(_handle_realtime_command(payload, octo, sb, printing_state))

            await channel.on_postgres_changes(
                "*",
                on_command_change,
                table="command",
                schema="public",
                filter=f"printer_id=eq.{PRINTER_ID}",
            ).subscribe(on_subscribe)

            logger.info("Listener Supabase realtime des commandes démarré")
            await asyncio.Event().wait()

        except Exception as error:
            logger.exception("Impossible d'initialiser le listener realtime Supabase: %s", error)
            await asyncio.sleep(10)


async def main() -> None:
    if not OCTOPRINT_API_KEY:
        raise ValueError("OCTOPRINT_API_KEY manquant")
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise ValueError("SUPABASE_URL et SUPABASE_KEY sont requis")

    octo = OctoPrintClient(OCTOPRINT_URL, OCTOPRINT_API_KEY)
    sb = SupabaseClient(SUPABASE_URL, SUPABASE_KEY)
    ai = InferenceEngine()

    state = load_state()
    active_job_id = state.get("active_job_id")
    was_printing = bool(state.get("was_printing", False))
    printing_state: dict[str, bool] = {"is_printing": False}

    position_tracker = OctoPrintPositionTracker(OCTOPRINT_URL, OCTOPRINT_API_KEY, printing_state)

    asyncio.create_task(
        _start_realtime_command_listener(SUPABASE_URL, SUPABASE_KEY, octo, sb, printing_state)
    )
    asyncio.create_task(position_tracker.run(OCTOPRINT_USER, OCTOPRINT_PASS))

    logger.info("Monitoring démarré")

    while True:
        loop_start = time.time()

        try:
            printer = octo.get_printer()
            job = octo.get_job()

            if printer is None or job is None:
                logger.warning("OctoPrint non disponible (409). Printer = OFFLINE")
                try:
                    mark_printer_offline(sb)
                except Exception as error:
                    logger.warning("Impossible de mettre printers.status à offline: %s", error)

                was_printing = False
                active_job_id = None
                state["active_job_id"] = active_job_id
                state["was_printing"] = was_printing
                save_state(state)

                elapsed = time.time() - loop_start
                await asyncio.sleep(max(1, POLL_INTERVAL - elapsed))
                continue

            flags = safe_get(printer, ["state", "flags"], {}) or {}
            is_printing = bool(flags.get("printing", False))
            printing_state["is_printing"] = is_printing

            sync_printer_status_from_data(sb, printer)
            insert_telemetry(sb, printer, position_tracker.position)

            ai_features = build_ai_features(printer, job)
            risk_score, prediction_label = ai.predict(ai_features)
            insert_ai_prediction(sb, risk_score, prediction_label)

            job_status = derive_job_status(printer, job)

            if is_printing and not was_printing:
                active_job_id = create_print_job(sb, job)
                logger.info("Nouveau print_job créé: %s", active_job_id)

            if active_job_id:
                final = was_printing and not is_printing
                if job_status in ("failed", "cancelled", "completed"):
                    final = True

                update_print_job(sb, active_job_id, printer, job, final=final)
                if final:
                    logger.info("print_job terminé: %s | status=%s", active_job_id, job_status)
                    active_job_id = None

            was_printing = is_printing
            state["active_job_id"] = active_job_id
            state["was_printing"] = was_printing
            save_state(state)

            logger.info(
                "OK | nozzle_temp=%.1f | bed_temp=%.1f | print_time=%.1f | risk=%.3f | label=%s",
                ai_features["nozzle_temp"],
                ai_features["bed_temp"],
                ai_features["print_time"],
                risk_score,
                prediction_label,
            )

        except requests.exceptions.RequestException as error:
            logger.warning("Erreur réseau / OctoPrint / Supabase : %s", error)
            try:
                mark_printer_offline(sb)
            except Exception as patch_error:
                logger.warning("Impossible de mettre printers.status à offline: %s", patch_error)

        except Exception as error:
            logger.exception("Erreur dans la boucle: %s", error)

        elapsed = time.time() - loop_start
        await asyncio.sleep(max(1, POLL_INTERVAL - elapsed))


if __name__ == "__main__":
    asyncio.run(main())
