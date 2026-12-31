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

ADMIN_PASSWORD = "adminffff"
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
        "driver_allowance": round(max(float(data.driver_allowance), 0.0), 2),
        "min_one_way_km": round(max(float(data.min_one_way_km), 0.0), 2),
    }
    save_json(SETTINGS_FILE, settings)
    await manager.broadcast({"type": "settings_update", "settings": settings})
    return {"message": "Rate, Daily & Driver settings updated live!", "settings": settings}


@app.get("/api/cars")
def get_cars():
    return {"cars": load_json(CARS_FILE, DEFAULT_CARS)}


@app.post("/api/admin/cars/save")
async def admin_save_car(
    password: str = Form(...),
    car_name: str = Form(...),
    original_name: str = Form(""),
    seats: str = Form("4+1 Seats"),
    rate_per_km: float = Form(13.0),
    photo: Optional[UploadFile] = File(None),
):
    if password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")

    clean_name = car_name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Car name is required")

    rate_val = round(max(float(rate_per_km), 1.0), 2)
    rate_label = f"₹{int(rate_val) if rate_val.is_integer() else rate_val}/km"
    cars = load_json(CARS_FILE, DEFAULT_CARS)

    photo_url = None
    if photo and photo.filename:
        safe_name = clean_name.lower().replace(" ", "_")
        ext = os.path.splitext(photo.filename)[1] or ".jpg"
        filename = f"car_{safe_name}{ext}"
        file_path = os.path.join(UPLOAD_DIR, filename)
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(photo.file, buffer)
        photo_url = f"/uploads/{filename}?t={int(datetime.now().timestamp())}"

    target_name = original_name.strip() or clean_name
    found = False
    for c in cars:
        if c["name"].lower() == target_name.lower():
            c["name"] = clean_name
            c["seats"] = seats.strip() or c.get("seats", "4+1 Seats")
            c["rate_per_km"] = rate_val
            c["rate"] = rate_label
            if photo_url is not None:
                c["photo"] = photo_url
            found = True
            break

    if not found:
        cars.append({
            "name": clean_name,
            "seats": seats.strip() or "4+1 Seats",
            "rate_per_km": rate_val,
            "rate": rate_label,
            "photo": photo_url or "",
        })

    save_json(CARS_FILE, cars)
    await manager.broadcast({"type": "cars_update", "cars": cars})
    action = "updated" if found else "added"
    return {"message": f"'{clean_name}' ({rate_label}) {action}!", "cars": cars}


@app.post("/api/admin/cars/delete")
async def admin_delete_car(data: DeleteCar):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    cars = load_json(CARS_FILE, DEFAULT_CARS)
    new_cars = [c for c in cars if c["name"].lower() != data.car_name.strip().lower()]
    save_json(CARS_FILE, new_cars)
    await manager.broadcast({"type": "cars_update", "cars": new_cars})
    return {"message": f"'{data.car_name}' deleted.", "cars": new_cars}


@app.post("/api/book")
async def book_trip(data: TripBooking):
    settings = load_json(SETTINGS_FILE, DEFAULT_SETTINGS)
    cars = load_json(CARS_FILE, DEFAULT_CARS)
    rate_per_km = get_rate_for_car(data.car_type, cars, settings)

    days = max(int(data.trip_days or 1), 1)
    min_km = float(settings.get("min_one_way_km", 100.0))
    per_day_amount = float(settings.get("per_day_amount", 0.0))
    driver_per_day = float(settings.get("driver_allowance", 400.0))

    billed_km = data.distance_km * 2 if data.trip_type == "Round-Trip" else max(data.distance_km, min_km)
    km_cost = billed_km * rate_per_km
    daily_total = days * per_day_amount
    driver_total = days * driver_per_day
    total_fare = km_cost + daily_total + driver_total

    clean_stops = [s.strip() for s in (data.visit_stops or []) if s.strip()]
    maps_link = ""
    if data.shared_lat is not None and data.shared_lng is not None:
        maps_link = f"https://www.google.com/maps?q={data.shared_lat},{data.shared_lng}"

    bookings = load_json(BOOKINGS_FILE, [])
    next_id = max([b.get("id", 0) for b in bookings], default=0) + 1
    booking = {
        "id": next_id,
        "customer_name": data.customer_name.strip(),
        "phone": data.phone.strip(),
        "address": data.address.strip(),
        "pickup": data.pickup.strip(),
        "visit_stops": clean_stops,
        "drop": data.drop.strip(),
        "trip_date": data.trip_date,
        "trip_days": days,
        "trip_type": data.trip_type,
        "car_type": data.car_type,
        "distance_km": round(data.distance_km, 1),
        "billed_km": round(billed_km, 1),
        "rate_per_km": rate_per_km,
        "daily_total": round(daily_total, 2),
        "driver_total": round(driver_total, 2),
        "total_fare": round(total_fare, 2),
        "maps_link": maps_link,
        "status": "Pending",
        "booked_at": datetime.now().strftime("%Y-%m-%d %I:%M:%S %p"),
    }
    bookings.append(booking)
    save_json(BOOKINGS_FILE, bookings)

    # லைவ் அட்மின் பேனலுக்கு புதுப் புக்கிங் அறிவிப்பு
    await manager.broadcast({"type": "new_booking", "booking": booking})
    return {"message": "Your trip is booked!", "booking": booking}


@app.post("/api/admin/bookings")
def get_bookings(data: AdminLogin):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    return {"bookings": list(reversed(load_json(BOOKINGS_FILE, [])))}


@app.post("/api/admin/bookings/{booking_id}/status")
async def update_status(booking_id: int, data: StatusUpdate):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    bookings = load_json(BOOKINGS_FILE, [])
    for b in bookings:
        if b["id"] == booking_id:
            b["status"] = data.status
            save_json(BOOKINGS_FILE, bookings)
            await manager.broadcast({
                "type": "booking_status_update",
                "booking": b
            })
            return {"ok": True, "booking": b}
    raise HTTPException(status_code=404, detail="Booking not found")


# ADMIN ONLY: புக்கிங்கை லைவாக டெலீட் செய்யும் API
@app.post("/api/admin/bookings/{booking_id}/delete")
async def delete_booking(booking_id: int, data: AdminLogin):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    bookings = load_json(BOOKINGS_FILE, [])
    new_bookings = [b for b in bookings if b.get("id") != booking_id]
    if len(new_bookings) == len(bookings):
        raise HTTPException(status_code=404, detail="Booking not found")

    save_json(BOOKINGS_FILE, new_bookings)
    # எல்லா லைவ் ஸ்கிரீன்களிலும் (User & Admin) டெலீட் ஆனதை உடனே அறிவிக்கும்
    await manager.broadcast({
        "type": "booking_deleted",
        "booking_id": booking_id
    })
    return {"ok": True, "deleted_id": booking_id}


@app.websocket("/ws/live")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)