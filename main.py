import json
import os
import shutil
from datetime import datetime
from typing import List, Optional
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="Treesback Trip App")

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "TTFFFF")
BOOKINGS_FILE = "bookings.json"
CARS_FILE = "cars.json"
SETTINGS_FILE = "settings.json"
UPLOAD_DIR = "uploads"

os.makedirs(UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")


class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception:
                self.disconnect(connection)


manager = ConnectionManager()


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


DEFAULT_SETTINGS = {
    "default_rate_per_km": 13.0,
    "per_day_amount": 0.0,
    "driver_allowance": 400.0,
    "min_one_way_km": 100.0,
}

DEFAULT_CARS = []


def get_rate_for_car(car_name: str, cars: list, settings: dict) -> float:
    for c in cars:
        if c["name"].lower() == car_name.lower():
            if "rate_per_km" in c:
                return float(c["rate_per_km"])
    return float(settings.get("default_rate_per_km", 13.0))


class TripBooking(BaseModel):
    customer_name: str
    phone: str
    address: str
    pickup: str
    visit_stops: Optional[List[str]] = []
    drop: str
    trip_date: str
    trip_days: int = 1
    trip_type: str
    car_type: str
    distance_km: float
    shared_lat: Optional[float] = None
    shared_lng: Optional[float] = None


class AdminLogin(BaseModel):
    password: str


class SettingsUpdate(BaseModel):
    password: str
    default_rate_per_km: float
    per_day_amount: float
    driver_allowance: float
    min_one_way_km: float = 100.0


class StatusUpdate(BaseModel):
    password: str
    status: str


class DeleteCar(BaseModel):
    password: str
    car_name: str


@app.get("/")
def home():
    return FileResponse("index.html")


@app.get("/api/settings")
def get_settings():
    return load_json(SETTINGS_FILE, DEFAULT_SETTINGS)


@app.post("/api/admin/settings")
async def update_settings(data: SettingsUpdate):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")

    settings = {
        "default_rate_per_km": round(max(float(data.default_rate_per_km), 1.0), 2),
        "per_day_amount": round(max(float(data.per_day_amount), 0.0), 2),
        "driver_allowance": round(max(float(