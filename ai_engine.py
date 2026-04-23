import logging
import os

import joblib
import pandas as pd

from config import ALERT_THRESHOLD, MODEL_PATH, DEFAULT_EXTRUSION_RATE, DEFAULT_PRINT_SPEED
from utils import safe_get

logger = logging.getLogger(__name__)


class InferenceEngine:
    MODEL_FEATURES = [
        "nozzle_temp",
        "bed_temp",
        "extrusion_rate",
        "print_speed",
        "print_time",
    ]

    def __init__(self, model_path: str = MODEL_PATH):
        self.model = None
        if os.path.exists(model_path):
            self.model = joblib.load(model_path)
            logger.info("Modèle chargé : %s", model_path)
        else:
            logger.warning("Aucun modèle trouvé à %s. Score IA désactivé.", model_path)

    def predict(self, features: dict) -> tuple[float, str]:
        if self.model is None:
            return 0.0, "model_unavailable"

        X = pd.DataFrame(
            [[features[col] for col in self.MODEL_FEATURES]],
            columns=self.MODEL_FEATURES,
        )

        if hasattr(self.model, "predict_proba"):
            risk_score = float(self.model.predict_proba(X)[0][1])
        else:
            risk_score = float(self.model.predict(X)[0])

        label = "anomaly_risk" if risk_score >= ALERT_THRESHOLD else "normal"
        return risk_score, label


def build_ai_features(printer: dict, job: dict) -> dict:
    nozzle_temp = float(safe_get(printer, ["temperature", "tool0", "actual"], 0.0) or 0.0)
    bed_temp = float(safe_get(printer, ["temperature", "bed", "actual"], 0.0) or 0.0)
    print_time = float(safe_get(job, ["progress", "printTime"], 0.0) or 0.0)

    extrusion_rate = float(
        safe_get(job, ["extrusion_rate"], DEFAULT_EXTRUSION_RATE) or DEFAULT_EXTRUSION_RATE
    )
    print_speed = float(
        safe_get(job, ["print_speed"], DEFAULT_PRINT_SPEED) or DEFAULT_PRINT_SPEED
    )

    return {
        "nozzle_temp": nozzle_temp,
        "bed_temp": bed_temp,
        "extrusion_rate": extrusion_rate,
        "print_speed": print_speed,
        "print_time": print_time,
    }
