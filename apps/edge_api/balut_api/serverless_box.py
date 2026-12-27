"""Run the existing capture state machine per upload, under a shared database lease."""
import asyncio
import hashlib
import re
import time
from copy import deepcopy
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .automatic_box import AutomaticBox, CameraConnection, EmptyReference, BoxEnabled, empty_view_matches, prepare_camera_frame, CAMERA_FRAMING_VERSION
from .automatic_box import BoxBrightness, camera_owner, claim_camera, emeet_holder_presence, inspect_frame, private_camera_status
from .model_service import decode_jpeg, WEBCAM_ROTATION_KEY, WEBCAM_VIEW_SPACING
from .remote_camera import USB_ORIGIN
from .box_display import box_display_code
from .security import require_box_operator, require_idempotency_key
from .supabase_store import CloudStorageError


class SavedBox(AutomaticBox):
    def __init__(self, database, evidence, predict, save_snapshot, snapshot, token=None, webcam_view_rank=None):
        super().__init__(database, evidence, predict)
        self.save_snapshot, self.token = save_snapshot, token
        self.webcam_view_rank = webcam_view_rank
        self.config = snapshot.get("config", {"cameraUrl": USB_ORIGIN, "enabled": False})
        self.predict = lambda body, key: predict(body, key, self.config.get("owner"))
        for name in ("state", "error", "preview", "result", "previous", "occupied_frames", "empty_frames"):
            if name in snapshot:
                setattr(self, name, snapshot[name])
        self.received = snapshot.get("received", 0)
        self.frames = snapshot.get("frames", [])
        self.seen = snapshot.get("seen", [])
        self.connected = bool(self.received and time.time() - self.received <= 12)
        self.body = None
        self.stationary_frame = False
        self.stationary_views = None
        self.committed = deepcopy(self.snapshot())

    def snapshot(self):
        return {name: getattr(self, name) for name in (
            "config", "state", "error", "preview", "result", "previous", "occupied_frames", "empty_frames",
            "received", "frames", "seen")}

    def save(self, release=False):
        snapshot = self.snapshot()
        saved = self.save_snapshot(self.token, snapshot, release)
        if not saved:
            raise CloudStorageError("Camera lease expired; retry the saved capture")
        self.committed = deepcopy(snapshot)

    async def fetch(self, origin):
        if origin != USB_ORIGIN or self.body is None:
            raise ValueError("Start the USB cloud connector first.")
        return self.body

    async def read_frame(self, origin):
        body, samples = await super().read_frame(origin)
        self.frames = (self.frames + [samples])[-3:]
        return body, samples

    def reference_ready(self):
        if self.config.get("cameraKind") == "webcam" and any(
            emeet_holder_presence(frame) in {"present", "obstructed"} for frame in self.frames
        ):
            return False
        return self.config.get("framingVersion") == CAMERA_FRAMING_VERSION and self.connected and len(self.frames) == 3 and all(
            empty_view_matches(samples, self.frames[0]) for samples in self.frames[1:])

    def require_new_reference(self):
        self.config.pop("webcamViews", None)
        self.config.pop("webcamScanAttempts", None)
        self.config.pop("webcamRetryAfter", None)
        self.config.pop("referenceDeadline", None)
        self.error = None
        super().require_new_reference()

    def request_reference(self):
        if self.config.get("pending"):
            raise ValueError("Finish the pending analysis before resetting the empty view.")
        if not self.connected:
            raise ValueError("Reconnect the camera before saving the empty view.")
        self.require_new_reference()
        # Cached frames can still contain the egg removed just before confirmation.
        self.config["referenceDeadline"] = time.time() + 45
        self.config["framingVersion"] = CAMERA_FRAMING_VERSION
        self.frames = []
        self.state, self.result = "calibrating", None

    async def tick(self):
        previous_error = self.error
        # Existing webcam calibrations can adopt the lit-holder detector after an upgrade.
        if (self.config.get("cameraKind") == "webcam" and self.config.get("reference")
                and self.config.get("enabled") and "emeetHolder" not in self.config):
            if emeet_holder_presence(self.config["reference"]) == "empty":
                self.config["emeetHolder"] = True
        await super().tick()
        if (self.config.get("cameraKind") == "webcam" and "emeetHolder" not in self.config
                and (self.state == "needs_reference" or self.config.get("enabled"))
                and not self.config.get("referenceDeadline") and len(self.frames) == 3):
            observations = {emeet_holder_presence(frame) for frame in self.frames}
            if observations == {"obstructed"} or (observations == {"present"} and self.screen):
                self.state = self.screen or "object_detected"
            elif observations in ({"empty"}, {"present"}):
                presence = observations.pop()
                self.config.update(emeetHolder=True, enabled=not self.config.get("webcamPaused"), eggPresence=presence)
                if self.state == "needs_reference":
                    self.state = ("paused" if not self.config["enabled"] else
                                  "waiting" if presence == "empty" else "settling")
        if self.state == "waiting":
            self.config.pop("webcamScanAttempts", None)
            self.config.pop("webcamRetryAfter", None)
        deadline = self.config.get("referenceDeadline")
        if deadline:
            if time.time() > deadline:
                self.config.pop("referenceDeadline")
                self.state, self.error = "needs_reference", "No steady empty view was saved. Keep the box empty, steady the camera and lighting, then save again."
            elif self.reference_ready():
                self.calibrate_saved()
            else:
                self.state = "calibrating"
        elif not self.config.get("enabled"):
            self.error = previous_error
        if self.state != "settling":
            self.config.pop("webcamViews", None)
            self.config.pop("stationaryRequested", None)
            self.config.pop("stationaryRequestedAt", None)

    async def capture_frame(self, body):
        if self.config.get("cameraKind") == "webcam":
            now = time.time()
            if now < self.config.get("webcamRetryAfter", 0):
                if not self.config.get("webcamScanAttempts"):
                    self.state = "balut_unconfirmed"
                return
            views = self.config.get("webcamViews", [])
            spacing = WEBCAM_VIEW_SPACING if self.webcam_view_rank else .5
            window = 45 if self.webcam_view_rank else 15
            if views and (now - views[0]["at"] > window or self.webcam_view_rank and "rank" not in views[0]):
                self.config.pop("webcamViews", None)
                views = []
            digest = hashlib.sha256(body).hexdigest()
            if any(view["hash"] == digest for view in views) or views and now - views[-1]["at"] < spacing:
                return
            current = {"hash": digest, "at": now}
            if self.webcam_view_rank:
                current["rank"] = await run_in_threadpool(self.webcam_view_rank, body)
                if current["rank"] is None:
                    self.config.pop("webcamViews", None)
                    self.config.update(eggPresence="unknown", webcamRetryAfter=now + WEBCAM_VIEW_SPACING)
                    self.state = "balut_unconfirmed"
                    return
            if not self.webcam_view_rank or len(views) % 2 == 0 or current["rank"] > views[-1]["rank"]:
                await run_in_threadpool(self.evidence.store_jpeg, body, digest)
            views.append(current)
            self.config["webcamViews"] = views
            if len(views) < (6 if self.webcam_view_rank else 3):
                return
            if self.webcam_view_rank:
                views = [max(views[i:i+2], key=lambda view: view["rank"]) for i in (0, 2, 4)]
            for view in views:
                if not await run_in_threadpool(self.evidence.contains, view["hash"]):
                    raise ValueError("Webcam scan evidence is unavailable; remove the egg and retry.")
            bodies = [self.evidence.path_for(view["hash"]).read_bytes() for view in views]
            self.config.pop("webcamViews", None)
            await super().capture_frame(bodies, key_prefix=WEBCAM_ROTATION_KEY if self.webcam_view_rank else None)
            return
        if self.config.get("stationaryCapture") and not self.stationary_frame:
            self.config["stationaryRequested"] = True
            self.config.setdefault("stationaryRequestedAt", time.time())
            return
        self.config.pop("stationaryRequested", None)
        self.config.pop("stationaryRequestedAt", None)
        if self.stationary_views:
            # tick() screened the first view. A paused USB batch can change between angles.
            views = [body]
            for raw in self.stationary_views[1:]:
                view = prepare_camera_frame(raw)
                samples, _, blocked = inspect_frame(view)
                empty = empty_view_matches(samples, self.config["reference"])
                if blocked or empty:
                    self.state = "checking_empty" if empty else blocked
                    self.occupied_frames = 0
                    return
                views.append(view)
            body = views
        await super().capture_frame(body, stationary=self.stationary_frame)

    def status(self):
        result = super().status()
        result["cloudCapture"] = True
        if self.config.get("cameraKind") == "webcam" and self.connected:
            presence = self.config.get("eggPresence", "unknown") if self.config.get("enabled") else "unknown"
            if presence == "present" and (self.state != "remove_egg" or not self.result
                    or self.result.get("sourcePrediction") not in {"DAY_16", "DAY_18"}):
                presence = "unknown"
            result["eggPresence"] = presence
        if self.config.get("stationaryCapture") or self.config.get("cameraKind") == "webcam":
            result["targetViews"] = 3
        if self.config.get("webcamViews") and self.connected and self.config.get("enabled"):
            samples = len(self.config["webcamViews"])
            result.update(state="capturing_views", capturedViews=samples // 2 if self.webcam_view_rank else samples)
        if (self.config.get("stationaryRequested") and self.config.get("enabled")
                and 0 <= time.time() - self.config.get("stationaryRequestedAt", 0) <= 90):
            result.update(state="capturing_views", connected=True, targetViews=3)
            return result
        if not self.connected:
            result.update(state="offline", error="Connect the webcam in Box setup to receive fresh camera frames.", preview=None)
        return result

    def enable(self, enabled):
        self.config.pop("webcamViews", None)
        self.config.pop("webcamScanAttempts", None)
        self.config.pop("webcamRetryAfter", None)
        if self.config.get("cameraKind") == "webcam":
            self.config["webcamPaused"] = not enabled
        super().enable(enabled)

    async def finish_pending(self):
        self.state, self.error = "analyzing", None
        self.save()
        try:
            await super().finish_pending()
            if self.config.get("cameraKind") == "webcam" and self.result and self.result["recaptureRequested"]:
                attempts = self.config.get("webcamScanAttempts", 0) + 1
                self.config["webcamScanAttempts"] = attempts
                # Bound repeated inference on one egg; never weaken the model's acceptance gates.
                if attempts < 3:
                    self.config.update(latched=False, webcamRetryAfter=time.time() + 2)
                    self.previous = None
                    self.occupied_frames = 0
                    self.state = "settling"
                self.save()
        except (OSError, RuntimeError, ValueError):
            self.state, self.error = "error", "Capture saved. The next camera upload will retry analysis."
            self.save()
            raise

    def calibrate_saved(self):
        if self.config.get("pending"):
            raise ValueError("Finish the pending analysis before resetting the empty view.")
        if not self.connected or len(self.frames) != 3:
            raise ValueError("Wait for three fresh camera frames before saving the empty view.")
        if not self.reference_ready():
            raise ValueError("The view is moving. Leave the box empty and try again.")
        self.config.update(reference=self.frames[-1], enabled=True, latched=False, framingVersion=CAMERA_FRAMING_VERSION)
        if self.config.get("cameraKind") == "webcam":
            self.config.pop("webcamPaused", None)
            self.config["emeetHolder"] = emeet_holder_presence(self.frames[-1]) == "empty"
            self.config["eggPresence"] = "empty"
        self.config.pop("webcamViews", None)
        self.config.pop("webcamScanAttempts", None)
        self.config.pop("webcamRetryAfter", None)
        self.config.pop("collection", None)
        self.config.pop("awaitingEmpty", None)
        self.config.pop("referenceDeadline", None)
        self.config.pop("resultId", None)
        self.result, self.previous, self.error = None, None, None
        self.occupied_frames = self.empty_frames = 0
        self.state = "waiting"


class ServerlessBox:
    def __init__(self, database, evidence, predict, cloud, webcam_view_rank=None):
        self.database, self.evidence, self.predict, self.cloud = database, evidence, predict, cloud
        self.webcam_view_rank = webcam_view_rank

    def box(self, snapshot, token=None):
        return SavedBox(self.database, self.evidence, self.predict, self.save_snapshot, snapshot, token, self.webcam_view_rank)

    def save_snapshot(self, token, snapshot, release):
        return self.cloud.request("POST", "/rest/v1/rpc/balut_save_camera", json={
            "p_token": token, "p_value": snapshot, "p_release": release}).json()

    def claim_snapshot(self, token):
        return self.cloud.request("POST", "/rest/v1/rpc/balut_claim_camera", json={"p_token": token}).json()

    def read_snapshot(self, preview):
        fields = ["config", "state", "error", "result", "received"]
        if preview:
            fields.append("preview")
        selection = ",".join(f"{name}:value->{name}" for name in fields)
        rows = self.cloud.request("GET", "/rest/v1/balut_camera", params={"id": "eq.1", "select": selection}).json()
        if not rows:
            raise CloudStorageError("Shared camera state is missing")
        return {name: value for name, value in rows[0].items() if value is not None}

    def status(self, preview=True, owner=None):
        saved = self.box(self.read_snapshot(preview))
        return private_camera_status(saved, owner) if owner is not None else saved.status()

    def mutate(self, action):
        token = str(uuid4())
        snapshot = self.claim_snapshot(token)
        if snapshot is None:
            raise HTTPException(409, "Camera is busy. Try again in a moment.", headers={"Retry-After": "1"})
        box = self.box(snapshot, token)
        try:
            response = action(box)
        except Exception:
            # Preserve any durable pending capture, even when inference or the response fails.
            try:
                self.box(box.committed, token).save(release=True)
            except CloudStorageError:
                pass
            raise
        box.save(release=True)
        return response

    async def receive(self, body, key, camera_session="signed-usb", owner=None):
        return await run_in_threadpool(self.receive_frame, body, key, camera_session, owner)

    def receive_frame(self, body, key, camera_session="signed-usb", owner=None):
        webcam = re.fullmatch(r"webcam-([0-9a-f-]{36})-[1-9][0-9]*", key)
        if key.startswith("webcam-") and (not webcam or camera_session != "browser-" + webcam[1]):
            raise HTTPException(400, "Webcam frames require the matching browser camera session")
        motor_frame = re.fullmatch(r"usb-motor-(preview|still|views)-([0-9a-f]{32})-[1-9][0-9]*", key)
        if key.startswith("usb-motor-"):
            if not motor_frame or camera_session != "signed-usb":
                raise HTTPException(400, "Motor capture requires the signed local USB connector")
            camera_session += "-motor-" + motor_frame[2]
        multiview = bool(motor_frame and motor_frame[1] == "views")
        bodies = body if isinstance(body, list) else [body]
        if multiview != isinstance(body, list) or multiview and len(bodies) != 3:
            raise HTTPException(400, "Send exactly three paused views for a multiangle scan")
        limit = 512 * 1024 if webcam else 128 * 1024
        if any(not isinstance(view, bytes) or not 4 < len(view) <= limit for view in bodies):
            raise HTTPException(413, "Webcam frame exceeds 512 KB" if webcam else "USB frame exceeds 128 KB")
        if multiview and len({hashlib.sha256(view).digest() for view in bodies}) != 3:
            raise HTTPException(400, "Multiangle scan requires three distinct camera frames")
        try:
            sizes = []
            for view in bodies:
                with decode_jpeg(view) as image:
                    sizes.append(list(image.size))
                    allowed = {(1920, 1080), (1280, 720), (640, 480)} if webcam else {(640, 480), (800, 600)}
                    if image.size not in allowed:
                        raise ValueError("Expected a 1080p, 720p or VGA webcam frame" if webcam else "Expected a 640 by 480 or 800 by 600 box camera frame")
            source_size = sizes[0]
            if any(size != source_size for size in sizes):
                raise ValueError("All camera views must have the same dimensions")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        digest = hashlib.sha256(b"".join(len(view).to_bytes(4, "big") + view for view in bodies)).hexdigest() if multiview else hashlib.sha256(body).hexdigest()

        def process(box):
            if owner is not None:
                if camera_owner(box) not in (None, owner) and box.connected:
                    raise HTTPException(409, "Save an empty view with your account before using this camera.")
                claim_camera(box, owner)
            def response(repeated):
                result = {"accepted": True, "repeated": repeated}
                if camera_session.startswith("signed-usb"):
                    result["displayLabel"] = box_display_code(box)
                if motor_frame:
                    result["captureRequested"] = bool(box.config.get("stationaryRequested"))
                return result

            seen = dict(box.seen)
            if key in seen:
                if seen[key] != digest:
                    raise HTTPException(409, "Frame key already used for different bytes")
                if box.config.get("pending"):
                    asyncio.run(box.finish_pending())
                return response(True)
            now = time.time()
            if box.received and now - box.received < .2:
                raise HTTPException(429, "Send at most five frames per second")
            if box.config.get("pending"):
                asyncio.run(box.finish_pending())
            expected_views = (multiview and box.config.get("stationaryRequested") and box.config.get("enabled")
                              and box.config.get("cameraSession") == camera_session
                              and 0 <= now - box.config.get("stationaryRequestedAt", 0) <= 90)
            if multiview and not expected_views:
                raise HTTPException(409, "Scan expired or was not requested; remove the egg before retrying")
            framing_changed = (box.config.get("sourceSize", [640, 480]) != source_size
                               or box.config.get("framingVersion") != CAMERA_FRAMING_VERSION
                               or box.config.get("cameraKind", "serial") != ("webcam" if webcam else "serial"))
            # Keep the armed state through short USB retry gaps; status still reports missing previews after 12 seconds.
            reconnect_seconds = 45 if motor_frame else 12
            if framing_changed or box.config.get("cameraSession") != camera_session or box.received and now - box.received > reconnect_seconds and not expected_views:
                box.config.pop("webcamViews", None)
                if not framing_changed and (box.config.get("reference") or box.config.get("emeetHolder")):
                    # The lit holder can recognize an egg at startup. A finished egg must leave first.
                    box.config["awaitingEmpty"] = bool(not box.config.get("emeetHolder")
                                                       or box.config.get("latched") or box.config.get("resultId"))
                    box.enable(bool(box.config.get("enabled")))
                else:
                    box.require_new_reference()
                box.frames = []
            box.config["cameraSession"] = camera_session
            box.config["cameraKind"] = "webcam" if webcam else "serial"
            box.config["sourceSize"] = source_size
            box.config["framingVersion"] = CAMERA_FRAMING_VERSION
            box.config["stationaryCapture"] = bool(motor_frame)
            box.stationary_frame = bool(motor_frame and motor_frame[1] in {"still", "views"})
            box.stationary_views = bodies if multiview else None
            box.body, box.received, box.connected = bodies[0], now, True
            # 256 entries cover the entire 30-second signature window at the maximum frame rate.
            box.seen = (box.seen + [[key, digest]])[-256:]
            # Save the upload identity with durable pending evidence before inference can fail.
            asyncio.run(box.tick())
            return response(False)

        return self.mutate(process)


def serverless_box_router(box, settings):
    router = APIRouter(prefix="/api/v1/box")

    def change(request, action, claim=False):
        actor = require_box_operator(request, settings)
        def apply(saved):
            if claim:
                claim_camera(saved, actor)
            elif camera_owner(saved) not in (None, actor):
                raise ValueError("Save an empty view with your account before using this camera.")
            action(saved)
            saved.config["owner"] = actor
            return private_camera_status(saved, actor)
        try:
            return box.mutate(apply)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/status")
    def status(request: Request, preview: bool = True):
        actor = require_box_operator(request, settings)
        return box.status(preview=preview, owner=actor)

    @router.post("/frame")
    async def browser_frame(request: Request):
        actor = require_box_operator(request, settings)
        if request.headers.get("Content-Type") != "image/jpeg" or request.url.query:
            raise HTTPException(400, "Send a single USB camera JPEG.")
        try:
            camera_session = str(UUID(request.headers.get("X-Balut-Camera-Session", "")))
        except ValueError as exc:
            raise HTTPException(400, "Reconnect the USB camera from this page.") from exc
        try:
            return await box.receive(await request.body(), require_idempotency_key(request), "browser-" + camera_session, owner=actor)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/connect")
    def connect(payload: CameraConnection, request: Request):
        def reset(saved):
            if payload.camera_url != USB_ORIGIN:
                raise ValueError("Use the USB box connector address.")
            if not saved.connected:
                raise ValueError("Start the USB cloud connector first.")
            if saved.config.get("pending"):
                raise ValueError("Finish the pending analysis before changing cameras.")
            saved.require_new_reference()
            saved.state = "needs_reference"
        return change(request, reset, claim=True)

    @router.post("/reference")
    def reference(payload: EmptyReference, request: Request):
        if not payload.empty_confirmed:
            raise HTTPException(400, "Remove the egg and confirm the box is empty.")
        return change(request, lambda saved: saved.request_reference(), claim=True)

    @router.post("/brightness")
    def brightness(payload: BoxBrightness, request: Request):
        return change(request, lambda saved: saved.config.update(brightness=payload.brightness))

    @router.post("/enabled")
    def enabled(payload: BoxEnabled, request: Request):
        def toggle(saved):
            if payload.enabled and not saved.connected:
                raise ValueError("Reconnect the camera and save a fresh empty view first.")
            saved.enable(payload.enabled)
        return change(request, toggle)

    return router
