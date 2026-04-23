import os

from dotenv import load_dotenv

load_dotenv()

OCTOPRINT_URL = os.getenv("OCTOPRINT_URL", "http://127.0.0.1").rstrip("/")
OCTOPRINT_API_KEY = os.getenv("OCTOPRINT_API_KEY")
OCTOPRINT_USER = os.getenv("OCTOPRINT_USER", "admin")
OCTOPRINT_PASS = os.getenv("OCTOPRINT_PASS", "admin")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

PRINTER_ID = os.getenv("PRINTER_ID", "82ce65ab-2523-46a7-b44b-220b1fd69481")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))
MODEL_PATH = os.getenv("MODEL_PATH", "./model.joblib")
ALERT_THRESHOLD = float(os.getenv("ALERT_THRESHOLD", "0.80"))
STATE_FILE = os.getenv("STATE_FILE", "./runtime_state.json")

DEFAULT_EXTRUSION_RATE = float(os.getenv("DEFAULT_EXTRUSION_RATE", "100.0"))
DEFAULT_PRINT_SPEED = float(os.getenv("DEFAULT_PRINT_SPEED", "100.0"))
