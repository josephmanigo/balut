"""Camera-only automatic capture. Never commands motors, LEDs, or other outputs."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import ipaddress
import logging
import statistics
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from PIL import Image
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .security import require_box_operator
from .model_service import decode_jpeg, has_candling_pattern

MAX_IMAGE = 10 * 1024 * 1024
CAMERA_FRAMING_VERSION = 2
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def camera_origin(value: str) -> str:
    """Explicit LAN origins and the fixed school USB bridge; no DNS or arbitrary paths."""
    try:
        parsed = urlsplit(value.strip())
        address = ipaddress.IPv4Address(parsed.hostname or "")
        port = parsed.port
        school_usb = parsed.scheme == "http" and str(address) == "127.0.0.1" and port == 8767
        if (parsed.scheme not in {"http", "https"} or not (school_usb or any(address in net for net in PRIVATE_NETWORKS))
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment or port == 0):
            raise ValueError()
        return f"{parsed.scheme}://{address}" + (f":{port}" if port else "")
    except ValueError as exc:
        raise ValueError("Enter the camera's local IPv4 address, for example http://192.168.1.50.") from exc


def prepare_camera_frame(body: bytes):
    # Keep the light at the bottom and retain the entire sensor view.
    with decode_jpeg(body) as image:
        output = io.BytesIO()
        rotated = image.transpose(Image.Transpose.ROTATE_90)
        rotated.save(output, "JPEG", quality=95, subsampling=0)
        return output.getvalue()


def apply_brightness(body, percent):
    with decode_jpeg(body) as image:
        output = io.BytesIO()
        image.point(lambda value: value * percent / 100).save(output, "JPEG", quality=95, subsampling=0)
        return output.getvalue()


def frame_data(body: bytes):
    samples, preview, _ = inspect_frame(body)
    return samples, preview


def inspect_frame(body: bytes):
    if not body or len(body) > MAX_IMAGE:
        raise ValueError("Camera image exceeds 10 MB.")
    with decode_jpeg(body) as image:
        # Observe the center holder, excluding the enclosure edges.
        w, h = image.size
        center = image.crop((w // 8, h // 8, w * 7 // 8, h * 7 // 8))
        samples = list(center.convert("L").resize((48, 48)).get_flattened_data())
        blocked = screen_subject(center, samples, image)
        if max(w, h) <= 800 and len(body) <= 512 * 1024 and not image.info.get("exif"):
            preview = body
        else:
            image.thumbnail((800, 800))
            output = io.BytesIO()
            image.save(output, "JPEG", quality=90)
            preview = output.getvalue()
        return samples, base64.b64encode(preview).decode("ascii"), blocked


def screen_subject(center, samples, image):
    """Screen the centered sample before collection. These cues cannot establish species."""
    rgb = center.resize((48, 48))

    def band(top, bottom):
        return tuple(statistics.median(channel) for channel in
                     zip(*rgb.crop((20, top, 28, bottom)).get_flattened_data()))

    red, green, blue = band(16, 29)
    base_red, base_green, base_blue = band(37, 44)
    # The exposed lamp is below the shell. Look for transmitted color above the rim.
    warm_base = base_red - base_green >= 12 and base_red - base_blue >= 10
    warm_body = red - blue >= 38 and red - green >= 8
    neutral = max(red, green, blue) - min(red, green, blue) < max(22, red * .18)
    if (neutral and green >= 65) or not (warm_base or warm_body):
        return "object_detected"

    # Check for a grainy surface inside the outline, away from the holder and edges.
    w, h = center.size
    patch = center.crop((7 * w // 16, 5 * h // 16, 9 * w // 16, 10 * h // 16)).convert("L").resize((48, 120))
    pixels = list(patch.get_flattened_data())
    if sum(abs(a - b) > 12 for a, b in zip(pixels, pixels[48:])) > .18 * len(pixels):
        return "object_detected"

    # A developing egg may have a very dark upper half with a warm, brighter base.
    if warm_base and base_red >= red + 24 and green < 110:
        # A lit strip across the whole frame is not a centered shell.
        sides = [rgb.getpixel((x, 37)) for x in (10, 37)]
        if all(abs(g - base_green) < 12 and abs(r - base_red) < 12 for r, g, _ in sides):
            return "object_detected"
        # Keep checking even while a prior result is on screen. A fast swap
        # can cover the lamp continuously without an intervening empty frame.
        return None if has_candling_pattern(image) else "balut_unconfirmed"

    # For a uniformly lit sample, require a bounded outline narrowing towards the top.
    def width(y):
        row = list(rgb.crop((0, y, 48, y + 1)).get_flattened_data())
        return sum(r - g >= 10 and r - b >= 10 for r, g, b in row)

    middle = width(24)
    if not 8 <= middle <= 46 or width(9) >= middle - 2:
        return "object_detected"
    if green >= 95 and (red - green >= 35 or emeet_holder_presence(samples) in {"present", "obstructed"}):
        return "balut_unconfirmed"
    return None


def difference(left, right):
    # Remove uniform exposure shifts; localized shape changes still count.
    differences = [a - b for a, b in zip(left, right, strict=True)]
    shift = statistics.median(differences)
    return sum(abs(value - shift) > 25 for value in differences) / len(differences)


def empty_view_matches(samples, reference, *, strict=False):
    if difference(samples, reference) <= .025 and abs(statistics.median(samples) - statistics.median(reference)) <= 25:
        return True
    if strict:
        return False
    # The calibrated lower holder stays in view when background content or exposure changes.
    holder, empty_holder = samples[30 * 48:], reference[30 * 48:]
    if min(statistics.pstdev(holder), statistics.pstdev(empty_holder)) < 12:
        return False
    return statistics.correlation(holder, empty_holder) >= .85


def emeet_holder_presence(samples):
    # Coordinates are in frame_data's 48 x 48 center crop of the fixed, bottom-lit holder.
    def region(rows, columns):
        return [samples[y * 48 + x] for y in rows for x in columns]

    aperture = region(range(40, 48), range(18, 30))
    body = statistics.median(region(range(17, 34), range(21, 27)))
    flank_columns = (*range(8, 14), *range(34, 40))
    sides = statistics.median(region(range(35, 40), flank_columns))
    background = statistics.median(region(range(17, 29), flank_columns))
    # Compare the aperture with its surroundings, including when the lamp clips to white.
    light = max(100, body + 48, min(240, sides + 8))
    open_fraction = sum(value >= light for value in aperture) / len(aperture)
    if sides >= 85 and open_fraction >= .70 and abs(body - background) < 30:
        return "empty"
    neck = statistics.median(region(range(36, 40), range(21, 27)))
    rim = sorted(region(range(40, 48), range(12, 36)))[-7]
    glowing_shell = body >= background + 12 and neck >= sides + 15 and rim >= body + 32
    silhouette = neck + 20 <= sides and rim >= max(60, neck + 32)
    covered_lamp = open_fraction <= .50 and neck < 150 and rim >= max(body + 32, sides + 12)
    if glowing_shell or silhouette or covered_lamp:
        return "present"
    if body > background + 35 and sides >= 85:
        return "obstructed"
    return "unknown"


class AutomaticBox:
    def __init__(self, database, evidence, predict):
        self.database, self.evidence, self.predict = database, evidence, predict
        self.config = {}
        self.state, self.error = "not_connected", None
        self.preview = None
        self.result = None
        self.previous = None
        self.screen = None
        self.occupied_frames = self.empty_frames = 0
        self.connected = False
        self.lock = asyncio.Lock()
        self.task = None
        self.http = None

    async def start(self):
        self.config = self.database.box_config()
        if self.config.get("cameraUrl"):
            camera_origin(self.config["cameraUrl"])
            self.state = "connecting" if self.config.get("enabled") else "paused"
        if self.config.get("resultId"):
            self.result = self.database.get_prediction(self.config["resultId"])
        if self.config.get("reference"):
            self.config.pop("collection", None)
            self.config["awaitingEmpty"] = True
            self.save()
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(11), follow_redirects=False, trust_env=False)
        self.task = asyncio.create_task(self.run())

    async def close(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self.http:
            await self.http.aclose()

    def save(self):
        self.database.save_box_config(self.config)

    def status(self):
        return {"cameraUrl": self.config.get("cameraUrl", ""), "enabled": bool(self.config.get("enabled")),
                "brightness": self.config.get("brightness", 100),
                "connected": self.connected, "calibrated": bool(self.config.get("reference") or self.config.get("emeetHolder")),
                "state": self.state, "error": self.error, "preview": self.preview,
                "result": None if self.state in {"object_detected", "balut_unconfirmed"} else self.result,
                "capturedViews": 0, "targetViews": 1,
                "detection": "camera_scene_change", "controlsMotion": False}

    async def fetch(self, origin):
        # The USB bridge may retry one rejected frame, with five seconds per attempt.
        async with asyncio.timeout(12):
            return await self._download(origin)

    async def _download(self, origin):
        async with self.http.stream("GET", origin + "/capture", params={"_balut": uuid4().hex}, headers={"Accept": "image/jpeg", "Cache-Control": "no-cache"}) as response:
            if response.status_code != 200:
                raise ValueError("Camera /capture did not return an image. Check its firmware and address.")
            if response.headers.get("content-type", "").split(";")[0] != "image/jpeg":
                raise ValueError("Camera /capture must return image/jpeg.")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_IMAGE:
                    raise ValueError("Camera image exceeds 10 MB.")
        return bytes(body)

    async def read_frame(self, origin):
        body = await self.fetch(origin)
        if self.config.get("cameraKind") != "webcam":
            body = await run_in_threadpool(prepare_camera_frame, body)
        samples, preview, self.screen = await run_in_threadpool(inspect_frame, body)
        self.preview, self.connected = preview, True
        return body, samples

    async def connect(self, address):
        if self.config.get("pending"):
            raise ValueError("Finish the pending analysis before changing cameras.")
        origin = camera_origin(address)
        await self.read_frame(origin)
        self.config = {"cameraUrl": origin, "enabled": False, "latched": False,
                       "brightness": self.config.get("brightness", 100)}
        self.result, self.previous, self.error = None, None, None
        self.occupied_frames = self.empty_frames = 0
        self.state = "needs_reference"
        self.save()

    async def calibrate(self):
        if not self.config.get("cameraUrl"):
            raise ValueError("Connect the camera first.")
        if self.config.get("pending"):
            raise ValueError("Finish the pending analysis before resetting the empty view.")
        frames = []
        for _ in range(3):
            _, samples = await self.read_frame(self.config["cameraUrl"])
            frames.append(samples)
            await asyncio.sleep(.25)
        if not all(empty_view_matches(sample, frames[0]) for sample in frames[1:]):
            raise ValueError("The view is moving. Leave the box empty and try again.")
        self.config.update(reference=frames[-1], enabled=True, latched=False, framingVersion=CAMERA_FRAMING_VERSION)
        self.config.pop("collection", None)
        self.config.pop("awaitingEmpty", None)
        self.config.pop("resultId", None)
        self.result, self.previous, self.error = None, None, None
        self.occupied_frames = self.empty_frames = 0
        self.state = "waiting"
        self.save()

    def enable(self, enabled):
        if enabled and not (self.config.get("reference") or self.config.get("emeetHolder")):
            raise ValueError("Save the empty-box view first.")
        self.config["enabled"] = enabled
        if self.config.pop("collection", None):
            self.config["awaitingEmpty"] = True
        self.previous = None
        self.occupied_frames = self.empty_frames = 0
        self.state, self.error = ("connecting" if enabled else "paused"), None
        self.save()

    def require_new_reference(self):
        self.config.pop("collection", None)
        self.config.pop("emeetHolder", None)
        self.config.pop("eggPresence", None)
        self.config.pop("reference", None)
        self.config.pop("awaitingEmpty", None)
        self.config["enabled"] = False
        self.previous = None
        self.occupied_frames = self.empty_frames = 0
        self.save()

    async def finish_pending(self):
        pending = self.config["pending"]
        self.state = "analyzing"
        # The persisted image and event key recover one record after timeouts/restarts.
        hashes = pending.get("imageHashes", [pending["imageHash"]])
        if not all(self.evidence.contains(digest) for digest in hashes):
            raise ValueError("Pending capture evidence is unavailable.")
        bodies = [self.evidence.path_for(digest).read_bytes() for digest in hashes]
        result = await run_in_threadpool(self.predict, bodies if "imageHashes" in pending else bodies[0], pending["key"])
        if result is None:
            # The sample failed final verification. Wait for removal
            # without publishing a result or repeatedly recording the same scene.
            self.config.pop("pending", None)
            self.config.pop("resultId", None)
            self.config.update(latched=True, awaitingEmpty=True, eggPresence="unknown")
            self.state, self.result = "balut_unconfirmed", None
            self.save()
            return
        self.config.update(resultId=result["predictionId"], latched=True)
        self.config.pop("pending", None)
        self.result = result
        self.state = "recapture" if result["recaptureRequested"] else "remove_egg"
        self.save()

    async def capture_frame(self, body, *, stationary=False, key_prefix=None):
        bodies = body if isinstance(body, list) else [body]
        # Adjust the selected views together. Keep the raw holder reference stable.
        brightness = self.config.get("brightness", 100)
        if brightness != 100:
            bodies = [await run_in_threadpool(apply_brightness, view, brightness) for view in bodies]
        hashes = [hashlib.sha256(view).hexdigest() for view in bodies]
        for view, digest in zip(bodies, hashes, strict=True):
            await run_in_threadpool(self.evidence.store_jpeg, view, digest)
        prefix = ("box-webcam-views-" if self.config.get("cameraKind") == "webcam" else "box-views-") if isinstance(body, list) else "box-still-" if stationary else "box-"
        pending = {"key": (key_prefix or prefix) + uuid4().hex, "imageHash": hashes[0]}
        if isinstance(body, list):
            pending["imageHashes"] = hashes
        self.config.update(latched=True, pending=pending)
        self.save()
        await self.finish_pending()

    async def tick(self):
        if (self.config.get("reference") and self.config.get("framingVersion") != CAMERA_FRAMING_VERSION
                and not self.config.get("pending")):
            self.require_new_reference()
        if not self.config.get("enabled"):
            if self.config.get("cameraUrl"):
                await self.read_frame(self.config["cameraUrl"])
                self.state = "paused" if self.config.get("reference") or self.config.get("emeetHolder") else "needs_reference"
                self.error = None
            return
        self.error = None
        if self.config.get("pending"):
            await self.finish_pending()
            return
        # Discard an incomplete pre-upgrade multi-view scan; keep durable pending results recoverable.
        if self.config.pop("collection", None):
            self.config["awaitingEmpty"] = True
            self.save()
        body, samples = await self.read_frame(self.config["cameraUrl"])
        motion = difference(samples, self.previous) if self.previous else 1.0
        self.previous = samples
        blocked = self.screen
        if self.config.get("emeetHolder"):
            presence = emeet_holder_presence(samples)
            empty, occupied = presence == "empty", presence in {"present", "obstructed"}
            if presence == "obstructed" and not blocked:
                blocked = "object_detected"
            full_empty = False  # Require two exposed-lamp views before releasing the egg.
        else:
            reference = self.config["reference"]
            full_empty = empty_view_matches(samples, reference, strict=True)
            empty = full_empty or empty_view_matches(samples, reference)
            occupied = not empty and difference(samples, reference) >= .08
        if occupied and blocked:
            self.occupied_frames = self.empty_frames = 0
            self.config["eggPresence"] = "unknown"
            self.state = blocked
            if self.config.get("latched"):
                self.config["awaitingEmpty"] = True
            return
        self.empty_frames = self.empty_frames + 1 if empty else 0
        webcam = self.config.get("cameraKind") == "webcam"
        if webcam:
            self.config["eggPresence"] = "empty" if self.empty_frames >= 2 else "present" if occupied else "unknown"
            if self.empty_frames >= 2:
                self.result = None
                self.config.pop("resultId", None)
        if self.config.get("latched") or self.config.get("awaitingEmpty"):
            self.state = ("checking_empty" if self.config.get("awaitingEmpty") else
                          "recapture" if self.result and self.result["recaptureRequested"] else "remove_egg")
            if (full_empty and not webcam and not self.config.get("awaitingEmpty")) or self.empty_frames >= 2:
                self.config["latched"] = False
                self.config.pop("awaitingEmpty", None)
                self.occupied_frames = 0
                self.state = "waiting"
                self.save()
            elif webcam and not occupied:
                self.state = "checking_empty"
            elif occupied and self.config.get("latched") and self.config.get("awaitingEmpty") and self.result is None:
                self.state = "balut_unconfirmed"
            return
        self.occupied_frames = self.occupied_frames + 1 if occupied else 0
        if webcam and self.empty_frames == 1:
            self.state = "checking_empty"
            return
        self.state = "settling" if occupied else "waiting" if empty else "checking_empty"
        # A rotating holder may never stop; prefer a steady pair, otherwise capture the third occupied frame.
        if self.occupied_frames >= 2 and (motion <= .015 or self.occupied_frames >= 3):
            await self.capture_frame(body)

    async def run(self):
        while True:
            try:
                async with self.lock:
                    await self.tick()
            except (httpx.HTTPError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                if self.config.pop("collection", None):
                    self.config["awaitingEmpty"] = True
                    self.save()
                self.state = "error" if self.config.get("pending") else "offline"
                self.error = ("Analysis interrupted. Retrying the saved capture." if self.config.get("pending")
                              else "Camera unavailable. Check camera power and connection.")
                self.connected = False
                self.previous = None
                self.occupied_frames = self.empty_frames = 0
                logging.getLogger("balut.box").warning("Automatic capture interrupted: %s", type(exc).__name__)
            await asyncio.sleep(3 if self.error else .05)


class CameraConnection(BaseModel):
    camera_url: str = Field(alias="cameraUrl", max_length=180)


class EmptyReference(BaseModel):
    empty_confirmed: bool = Field(alias="emptyConfirmed")


class BoxEnabled(BaseModel):
    enabled: bool


class BoxBrightness(BaseModel):
    brightness: int = Field(strict=True, ge=70, le=130)


def camera_owner(box):
    account = box.database.get_operator_account() if not box.config.get("owner") else None
    return box.config.get("owner") or (account["username"] if account else None)


def claim_camera(box, username):
    if camera_owner(box) != username:
        if box.config.get("pending"):
            raise ValueError("Finish the pending analysis before switching accounts.")
        box.require_new_reference()
        box.config.pop("brightness", None)
        box.config.pop("webcamPaused", None)
        box.config["latched"] = False
        box.config.pop("resultId", None)
        box.result, box.preview = None, None
    box.config["owner"] = username


def private_camera_status(box, username, value=None):
    value = box.status() if value is None else value
    owner = camera_owner(box)
    if owner and owner != username:
        value.update(preview=None, result=None, calibrated=False, enabled=False, error=None,
                     state="needs_reference" if value["connected"] else "not_connected")
        value.pop("eggPresence", None)
        value.pop("brightness", None)
    return value


def box_router(box, settings):
    router = APIRouter(prefix="/api/v1/box")

    @router.get("/status")
    def status(request: Request, preview: bool = True):
        actor = require_box_operator(request, settings)
        value = private_camera_status(box, actor)
        if not preview:
            value["preview"] = None
        return value

    async def mutate(request, action, claim=False):
        actor = require_box_operator(request, settings)
        try:
            await asyncio.wait_for(box.lock.acquire(), timeout=5)
        except TimeoutError as exc:
            raise HTTPException(status_code=409, detail="Camera is busy. Try again in a moment.")
        try:
            if claim:
                claim_camera(box, actor)
            elif camera_owner(box) not in (None, actor):
                raise ValueError("Save an empty view with your account before using this camera.")
            await action()
            box.config["owner"] = actor
            box.save()
        except (httpx.HTTPError, OSError, ValueError) as exc:
            detail = str(exc) if isinstance(exc, ValueError) else "Cannot reach the camera. Check its address and connection."
            raise HTTPException(status_code=400, detail=detail) from exc
        finally:
            box.lock.release()
        return private_camera_status(box, actor)

    @router.post("/connect")
    async def connect(payload: CameraConnection, request: Request):
        return await mutate(request, lambda: box.connect(payload.camera_url), claim=True)

    @router.post("/reference")
    async def reference(payload: EmptyReference, request: Request):
        if not payload.empty_confirmed:
            raise HTTPException(status_code=400, detail="Remove the egg and confirm the box is empty.")
        return await mutate(request, box.calibrate, claim=True)

    @router.post("/brightness")
    async def brightness(payload: BoxBrightness, request: Request):
        async def change():
            box.config["brightness"] = payload.brightness
        return await mutate(request, change)

    @router.post("/enabled")
    async def enabled(payload: BoxEnabled, request: Request):
        async def change():
            box.enable(payload.enabled)
        return await mutate(request, change)

    return router
