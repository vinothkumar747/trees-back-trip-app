import base64
import json
import math
import os
import re
import ssl
import urllib.parse
import urllib.request
from datetime import datetime
from typing import List, Optional
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="Treesback Trip App")

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "TTFFFF")
MONGO_URI = os.environ.get("MONGO_URI", "").strip()

BOOKINGS_FILE = "bookings.json"
CARS_FILE = "cars.json"
SETTINGS_FILE = "settings.json"

# MongoDB Atlas இணைப்பு (Render-ல் MONGO_URI கொடுத்தால் நிரந்தரமாக சேமிக்கும்)
mongo_db = None
if MONGO_URI:
    try:
        from pymongo import MongoClient
        import certifi
        client = MongoClient(
            MONGO_URI,
            tlsCAFile=certifi.where(),
            serverSelectionTimeoutMS=5000,
        )
        client.admin.command("ping")
        mongo_db = client["treesback_trip_db"]
        print("Connected to MongoDB Atlas successfully!")
    except Exception as e:
        print(f"MongoDB connection failed (using local fallback): {e}")
        mongo_db = None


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


# ---------- Place Name to Road Distance Helpers ----------

def get_ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def fetch_json_url(url: str, timeout: int = 8):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "TreesbackTripApp/1.0"}
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lng / 2) ** 2
    )
    return 2 * r * math.asin(math.sqrt(a))


def geocode_place(place_text: str) -> Optional[dict]:
    clean = re.sub(r"^Stop\s*\d+\s*:\s*", "", (place_text or "").strip(), flags=re.IGNORECASE).strip()
    if not clean:
        return None

    # ஏற்கனவே lat, lng நம்பராக இருந்தால் அப்படியே எடுக்கும்
    coord_match = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", clean)
    if coord_match:
        return {
            "lat": float(coord_match.group(1)),
            "lng": float(coord_match.group(2)),
            "label": clean,
        }

    # ஊர் பெயரை (எ.கா. Salem, Erode) முதலில் இந்தியாவில் தேடும்
    encoded = urllib.parse.quote(clean)
    urls = [
        f"https://nominatim.openstreetmap.org/search?format=json&limit=1&countrycodes=in&q={encoded}",
        f"https://nominatim.openstreetmap.org/search?format=json&limit=1&q={encoded}",
    ]
    for url in urls:
        try:
            results = fetch_json_url(url, timeout=8)
            if results:
                first = results[0]
                return {
                    "lat": float(first["lat"]),
                    "lng": float(first["lon"]),
                    "label": first.get("display_name", clean).split(",")[0],
                }
        except Exception:
            continue
    return None


def get_road_route(points: list) -> tuple[float, list, str]:
    coords_param = ";".join(f"{p['lng']},{p['lat']}" for p in points)
    osrm_url = (
        f"https://router.project-osrm.org/route/v1/driving/{coords_param}"
        "?overview=simplified&geometries=geojson"
    )
    try:
        data = fetch_json_url(osrm_url, timeout=8)
        if data.get("code") == "Ok" and data.get("routes"):
            route = data["routes"][0]
            dist_km = float(route["distance"]) / 1000.0
            raw_coords = route.get("geometry", {}).get("coordinates", [])
            route_coords = [[c[1], c[0]] for c in raw_coords]
            if route_coords:
                return dist_km, route_coords, "road"
    except Exception:
        pass

    # OSRM கிடைக்கவில்லை என்றால் தோராயமான சாலை தூரம் (Haversine * 1.2)
    total = 0.0
    for i in range(len(points) - 1):
        total += haversine_km(
            points[i]["lat"], points[i]["lng"],
            points[i + 1]["lat"], points[i + 1]["lng"]
        )
    approx_road_km = total * 1.2
    straight_coords = [[p["lat"], p["lng"]] for p in points]
    return approx_road_km, straight_coords, "approx"


# ---------- Storage Helpers (MongoDB / JSON) ----------

def db_get_settings() -> dict:
    if mongo_db is not None:
        doc = mongo_db.settings.find_one({"_id": "app_settings"}, {"_id": 0})
        if doc:
            return {**DEFAULT_SETTINGS, **doc}
        return dict(DEFAULT_SETTINGS)
    return load_json(SETTINGS_FILE, dict(DEFAULT_SETTINGS))


def db_save_settings(settings: dict):
    if mongo_db is not None:
        mongo_db.settings.update_one(
            {"_id": "app_settings"},
            {"$set": settings},
            upsert=True,
        )
    else:
        save_json(SETTINGS_FILE, settings)


def db_get_cars() -> list:
    if mongo_db is not None:
        return list(mongo_db.cars.find({}, {"_id": 0}))
    return load_json(CARS_FILE, list(DEFAULT_CARS))


def db_save_car(target_name: str, car_data: dict) -> tuple[bool, list]:
    if mongo_db is not None:
        regex = {"name": {"$regex": f"^{re.escape(target_name)}$", "$options": "i"}}
        existing = mongo_db.cars.find_one(regex)
        if existing:
            updated = {
                "name": car_data["name"],
                "seats": car_data["seats"] or existing.get("seats", "4+1 Seats"),
                "rate_per_km": car_data["rate_per_km"],
                "rate": car_data["rate"],
                "photo": car_data["photo"] if car_data["photo"] is not None else existing.get("photo", ""),
            }
            mongo_db.cars.update_one({"_id": existing["_id"]}, {"$set": updated})
            return True, db_get_cars()
        else:
            new_doc = {
                "name": car_data["name"],
                "seats": car_data["seats"] or "4+1 Seats",
                "rate_per_km": car_data["rate_per_km"],
                "rate": car_data["rate"],
                "photo": car_data["photo"] or "",
            }
            mongo_db.cars.insert_one(dict(new_doc))
            return False, db_get_cars()

    cars = load_json(CARS_FILE, list(DEFAULT_CARS))
    found = False
    for c in cars:
        if c["name"].lower() == target_name.lower():
            c["name"] = car_data["name"]
            c["seats"] = car_data["seats"] or c.get("seats", "4+1 Seats")
            c["rate_per_km"] = car_data["rate_per_km"]
            c["rate"] = car_data["rate"]
            if car_data["photo"] is not None:
                c["photo"] = car_data["photo"]
            found = True
            break
    if not found:
        cars.append({
            "name": car_data["name"],
            "seats": car_data["seats"] or "4+1 Seats",
            "rate_per_km": car_data["rate_per_km"],
            "rate": car_data["rate"],
            "photo": car_data["photo"] or "",
        })
    save_json(CARS_FILE, cars)
    return found, cars


def db_delete_car(car_name: str) -> list:
    if mongo_db is not None:
        mongo_db.cars.delete_many(
            {"name": {"$regex": f"^{re.escape(car_name)}$", "$options": "i"}}
        )
        return db_get_cars()
    cars = load_json(CARS_FILE, list(DEFAULT_CARS))
    new_cars = [c for c in cars if c["name"].lower() != car_name.lower()]
    save_json(CARS_FILE, new_cars)
    return new_cars


def db_get_bookings() -> list:
    if mongo_db is not None:
        return list(mongo_db.bookings.find({}, {"_id": 0}).sort("id", -1))
    return list(reversed(load_json(BOOKINGS_FILE, [])))


def db_add_booking(booking_base: dict) -> dict:
    if mongo_db is not None:
        last = mongo_db.bookings.find_one(sort=[("id", -1)])
        next_id = (last["id"] + 1) if last and "id" in last else 1
        booking = {"id": next_id, **booking_base}
        mongo_db.bookings.insert_one(dict(booking))
        return booking
    bookings = load_json(BOOKINGS_FILE, [])
    next_id = max([b.get("id", 0) for b in bookings], default=0) + 1
    booking = {"id": next_id, **booking_base}
    bookings.append(booking)
    save_json(BOOKINGS_FILE, bookings)
    return booking


def db_update_booking_status(booking_id: int, status: str) -> Optional[dict]:
    if mongo_db is not None:
        res = mongo_db.bookings.update_one({"id": booking_id}, {"$set": {"status": status}})
        if res.matched_count == 0:
            return None
        return mongo_db.bookings.find_one({"id": booking_id}, {"_id": 0})
    bookings = load_json(BOOKINGS_FILE, [])
    for b in bookings:
        if b["id"] == booking_id:
            b["status"] = status
            save_json(BOOKINGS_FILE, bookings)
            return b
    return None


def db_delete_booking(booking_id: int) -> bool:
    if mongo_db is not None:
        res = mongo_db.bookings.delete_one({"id": booking_id})
        return res.deleted_count > 0
    bookings = load_json(BOOKINGS_FILE, [])
    new_bookings = [b for b in bookings if b.get("id") != booking_id]
    if len(new_bookings) == len(bookings):
        return False
    save_json(BOOKINGS_FILE, new_bookings)
    return True


def get_rate_for_car(car_name: str, cars: list, settings: dict) -> float:
    for c in cars:
        if c["name"].lower() == car_name.lower():
            if "rate_per_km" in c:
                return float(c["rate_per_km"])
    return float(settings.get("default_rate_per_km", 13.0))


# ---------- Request Models ----------

class RouteDistanceRequest(BaseModel):
    pickup: str
    drop: str
    visit_stops: Optional[List[str]] = []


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


# ---------- Routes ----------

@app.get("/")
def home():
    return FileResponse("index.html")


@app.post("/api/route-distance")
def calculate_route_distance(data: RouteDistanceRequest):
    pickup_geo = geocode_place(data.pickup)
    if not pickup_geo:
        raise HTTPException(status_code=400, detail=f"Pickup location '{data.pickup}' not found")

    drop_geo = geocode_place(data.drop)
    if not drop_geo:
        raise HTTPException(status_code=400, detail=f"Drop location '{data.drop}' not found")

    points = [pickup_geo]
    for stop in (data.visit_stops or []):
        stop_geo = geocode_place(stop)
        if stop_geo:
            points.append(stop_geo)
    points.append(drop_geo)

    dist_km, route_coords, source = get_road_route(points)
    return {
        "distance_km": round(max(dist_km, 1.0), 1),
        "points": points,
        "route_coords": route_coords,
        "source": source,
    }


@app.get("/api/settings")
def get_settings():
    data = db_get_settings()
    data["storage"] = "mongodb" if mongo_db is not None else "local_json"
    return data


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
    db_save_settings(settings)
    await manager.broadcast({"type": "settings_update", "settings": settings})
    return {"message": "Rate, Daily & Driver settings updated live!", "settings": settings}


@app.get("/api/cars")
def get_cars():
    return {
        "cars": db_get_cars(),
        "storage": "mongodb" if mongo_db is not None else "local_json",
    }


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

    photo_url = None
    if photo and photo.filename:
        raw_bytes = await photo.read()
        if raw_bytes:
            mime = photo.content_type or "image/jpeg"
            b64_str = base64.b64encode(raw_bytes).decode("utf-8")
            photo_url = f"data:{mime};base64,{b64_str}"

    target_name = original_name.strip() or clean_name
    found, cars = db_save_car(
        target_name,
        {
            "name": clean_name,
            "seats": seats.strip() or "4+1 Seats",
            "rate_per_km": rate_val,
            "rate": rate_label,
            "photo": photo_url,
        },
    )

    await manager.broadcast({"type": "cars_update", "cars": cars})
    action = "updated" if found else "added"
    return {"message": f"'{clean_name}' ({rate_label}) {action}!", "cars": cars}


@app.post("/api/admin/cars/delete")
async def admin_delete_car(data: DeleteCar):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    new_cars = db_delete_car(data.car_name.strip())
    await manager.broadcast({"type": "cars_update", "cars": new_cars})
    return {"message": f"'{data.car_name}' deleted.", "cars": new_cars}


@app.post("/api/book")
async def book_trip(data: TripBooking):
    settings = db_get_settings()
    cars = db_get_cars()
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

    booking = db_add_booking({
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
    })

    await manager.broadcast({"type": "new_booking", "booking": booking})
    return {"message": "Your trip is booked!", "booking": booking}


@app.post("/api/admin/bookings")
def get_bookings(data: AdminLogin):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    return {"bookings": db_get_bookings()}


@app.post("/api/admin/bookings/{booking_id}/status")
async def update_status(booking_id: int, data: StatusUpdate):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    updated = db_update_booking_status(booking_id, data.status)
    if not updated:
        raise HTTPException(status_code=404, detail="Booking not found")
    await manager.broadcast({"type": "booking_status_update", "booking": updated})
    return {"ok": True, "booking": updated}


@app.post("/api/admin/bookings/{booking_id}/delete")
async def delete_booking(booking_id: int, data: AdminLogin):
    if data.password.strip() != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Wrong admin password")
    deleted = db_delete_booking(booking_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Booking not found")
    await manager.broadcast({"type": "booking_deleted", "booking_id": booking_id})
    return {"ok": True, "deleted_id": booking_id}


@app.websocket("/ws/live")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket) 