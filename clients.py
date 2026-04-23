from typing import Optional

import asyncio
import json
import logging
import random
import string

import requests
import websockets


class OctoPrintClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Key": api_key})

    def get_printer(self) -> Optional[dict]:
        response = self.session.get(f"{self.base_url}/api/printer", timeout=10)
        if response.status_code == 409:
            return None
        response.raise_for_status()
        return response.json()

    def get_job(self) -> Optional[dict]:
        response = self.session.get(f"{self.base_url}/api/job", timeout=10)
        if response.status_code == 409:
            return None
        response.raise_for_status()
        return response.json()

    def jog_printhead(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        z: Optional[int] = None,
        absolute: bool = False,
    ) -> None:
        payload: dict[str, object] = {"absolute": absolute, "command": "jog"}
        if x is not None:
            payload["x"] = x
        if y is not None:
            payload["y"] = y
        if z is not None:
            payload["z"] = z

        if len(payload) == 2:
            return

        response = self.session.post(f"{self.base_url}/api/printer/printhead", json=payload, timeout=10)
        response.raise_for_status()

    def set_fan_speed(self, speed: int) -> None:
        payload = {
            "commands": [f"M106 S{int(speed)}"],
            "parameters": {},
        }
        response = self.session.post(f"{self.base_url}/api/printer/command", json=payload, timeout=10)
        response.raise_for_status()

    def send_command(self, commands: list[str]) -> None:
        payload = {"commands": commands, "parameters": {}}
        response = self.session.post(f"{self.base_url}/api/printer/command", json=payload, timeout=10)
        response.raise_for_status()

    def upload_file(self, file_content: bytes, filename: str) -> dict:
        files = {"file": (filename, file_content, "application/octet-stream")}
        response = self.session.post(f"{self.base_url}/api/files/local", files=files, timeout=120)
        response.raise_for_status()
        return response.json()


class OctoPrintPositionTracker:
    """Tracks printer head position by sending M114 every 5 s and listening
    for PositionUpdate events on the OctoPrint SockJS WebSocket."""

    _M114_INTERVAL = 5  # seconds

    def __init__(self, base_url: str, api_key: str, printing_state: dict | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.position: dict = {"x": None, "y": None, "z": None, "e": None}
        self._printing_state = printing_state if printing_state is not None else {}
        self._session_key: str | None = None
        self._logger = logging.getLogger("position-tracker")

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def login(self, user: str, password: str) -> str:
        """Authenticate against OctoPrint and store the session key."""
        response = requests.post(
            f"{self.base_url}/api/login",
            json={"user": user, "pass": password, "remember": False},
            headers={"X-Api-Key": self.api_key},
            timeout=10,
        )
        response.raise_for_status()
        self._session_key = response.json()["session"]
        return self._session_key

    def _send_m114(self) -> None:
        payload = {"commands": ["M114"], "parameters": {}}
        response = requests.post(
            f"{self.base_url}/api/printer/command",
            json=payload,
            headers={"X-Api-Key": self.api_key},
            timeout=10,
        )
        response.raise_for_status()

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    def _handle_message(self, msg: dict) -> None:
        event = msg.get("event") or {}
        if event.get("type") == "PositionUpdate":
            payload = event.get("payload") or {}
            self.position["x"] = payload.get("x")
            self.position["y"] = payload.get("y")
            self.position["z"] = payload.get("z")
            self.position["e"] = payload.get("e")
            self._logger.debug(
                "PositionUpdate | x=%s | y=%s | z=%s | e=%s",
                self.position["x"],
                self.position["y"],
                self.position["z"],
                self.position["e"],
            )

    # ------------------------------------------------------------------
    # Async loops
    # ------------------------------------------------------------------

    async def _m114_loop(self) -> None:
        while True:
            if self._printing_state.get("is_printing", False):
                self._logger.debug("Impression en cours, M114 ignoré")
            else:
                try:
                    await asyncio.get_event_loop().run_in_executor(None, self._send_m114)
                except Exception as error:
                    self._logger.warning("Échec envoi M114 : %s", error)
            await asyncio.sleep(self._M114_INTERVAL)

    async def run(self, user: str, password: str) -> None:
        """Main loop: (re)connect to the WebSocket and track position."""
        while True:
            try:
                await asyncio.get_event_loop().run_in_executor(None, self.login, user, password)
                self._logger.info("OctoPrint login OK, session obtenue")

                ws_base = self.base_url.replace("http://", "ws://").replace("https://", "wss://")
                # SockJS requires a /{server_id}/{session_id}/websocket path
                server_id = str(random.randint(0, 999)).zfill(3)
                session_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
                ws_url = f"{ws_base}/sockjs/{server_id}/{session_id}/websocket"

                async with websockets.connect(ws_url) as ws:
                    self._logger.info("WebSocket connecté : %s", ws_url)

                    # SockJS open frame
                    frame = await ws.recv()
                    if frame != "o":
                        self._logger.warning("SockJS open frame inattendu : %s", frame)

                    # Authenticate
                    auth_payload = json.dumps({"auth": f"{user}:{self._session_key}"})
                    await ws.send(json.dumps([auth_payload]))

                    m114_task = asyncio.create_task(self._m114_loop())
                    try:
                        async for frame in ws:
                            if not frame or frame == "h":
                                continue
                            if frame.startswith("a"):
                                try:
                                    messages = json.loads(frame[1:])
                                    for msg_json in messages:
                                        self._handle_message(msg_json)
                                except (json.JSONDecodeError, TypeError):
                                    pass
                            elif frame.startswith("c"):
                                self._logger.warning("SockJS close reçu : %s", frame)
                                break
                    finally:
                        m114_task.cancel()

            except Exception as error:
                self._logger.exception("Erreur WebSocket position tracker : %s", error)
                await asyncio.sleep(10)


class SupabaseClient:
    def __init__(self, url: str, key: str):
        self.base_url = f"{url}/rest/v1"
        self.session = requests.Session()
        self.session.headers.update({
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        })

    def insert(self, table: str, row: dict) -> list[dict]:
        response = self.session.post(f"{self.base_url}/{table}", json=row, timeout=15)
        response.raise_for_status()
        return response.json() if response.text.strip() else []

    def select(self, table: str, params: dict[str, str]) -> list[dict]:
        response = self.session.get(f"{self.base_url}/{table}", params=params, timeout=15)
        response.raise_for_status()
        return response.json() if response.text.strip() else []

    def patch(self, table: str, filters: str, row: dict) -> list[dict]:
        response = self.session.patch(
            f"{self.base_url}/{table}?{filters}",
            json=row,
            headers={"Prefer": "return=representation"},
            timeout=15,
        )
        response.raise_for_status()
        return response.json() if response.text.strip() else []
