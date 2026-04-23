import json
import logging
import os
from typing import Any

from config import STATE_FILE

logger = logging.getLogger(__name__)


def load_state() -> dict[str, Any]:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.warning("Impossible de lire STATE_FILE, nouvel état créé.")
    return {}


def save_state(state: dict[str, Any]) -> None:
    directory = os.path.dirname(STATE_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
