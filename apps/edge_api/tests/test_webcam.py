import base64
import io
import json
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from balut_api.main import create_app
from balut_api.model_service import ModelService
from balut_api.serverless_box import ServerlessBox
from balut_api.supabase_store import Supabase, SupabaseEvidence
from test_automatic_box import make_box
from test_production import settings_for
from test_serverless import shared
from test_supabase_store import provider, URL, SECRET

SESSION = "12345678-1234-4234-8234-123456789012"

def test_local_browser_webcam_replays_frames_after_restart_and_leases_state(tmp_path, monkeypatch):
    from balut_api.local_webcam import LocalWebcamBox
    from test_production import operator_headers

    settings = settings_for(tmp_path, local_browser_webcam=True)
    now = [time.time()]
    monkeypatch.setattr("balut_api.local_webcam.time.time", lambda: now[0])
    headers = {**operator_headers("webcam-" + SESSION + "-1"), "X-Balut-Camera-Session": SESSION}
    body = lit_holder_frame()
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        assert client.post("/api/v1/box/frame", content=body, headers=headers).json()["accepted"]
        response = client.post("/api/v1/box/brightness", json={"brightness": 120},
                               headers={**headers, "Content-Type": "application/json"})
        assert response.status_code == 200 and response.json()["brightness"] == 120
        worker = client.app.state.box
        assert isinstance(worker, LocalWebcamBox)
        snapshot = worker.claim_snapshot("first")
        assert snapshot["config"]["cameraKind"] == "webcam" and worker.claim_snapshot("next") is None
        now[0] += 121
        assert worker.claim_snapshot("next") == snapshot
        assert not worker.save_snapshot("first", {}, True)
        assert worker.save_snapshot("next", snapshot, True)
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as restarted:
        assert restarted.get("/api/v1/box/status", headers=headers).json()["brightness"] == 120
        assert restarted.post("/api/v1/box/frame", content=body, headers=headers).json()["repeated"]
        assert restarted.get("/api/v1/box/status?preview=false", headers=headers).json()["preview"] is None


def lit_holder_frame(occupied=False, angle=0):
    image = Image.new("RGB", (640, 480), (28, 23, 23))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 308, 640, 480), fill=(215, 211, 208))
    draw.ellipse((205, 350, 435, 504), fill=(45, 46, 47))
    draw.ellipse((227, 363, 413, 476), fill=(253, 253, 251))
    if occupied:
        draw.ellipse((210, 115, 425, 434), fill=(57 + angle % 50, 11, 20))
    output = io.BytesIO()
    image.save(output, "JPEG", quality=90)
    return output.getvalue()


def holder_sample(kind, angle):
    image = Image.open(io.BytesIO(lit_holder_frame())).convert("RGB")
    draw = ImageDraw.Draw(image)
    if kind == "dim":
        image = image.point(lambda x: int(x * .68))
    else:
        color = {"rice": (150, 147, 135), "warm_rice": (140, 65, 40), "white": (240, 239, 237),
                 "paper": (180, 177, 170), "blue": (10, 30, 160), "block": (95, 30, 15),
                 "clear": (235, 155, 55), "pale": (210, 190, 120)}[kind]
        shape = draw.rectangle if kind in {"paper", "block"} else draw.ellipse
        shape((210 + angle, 115, 425 + angle, 434), fill=color)
        if kind in {"rice", "warm_rice"}:
            grain = (215, 211, 195) if kind == "rice" else (220, 120, 110)
            for y in range(165, 360, 8):
                for x in range(255, 370, 11):
                    draw.ellipse((x + angle, y, x + angle + 7, y + 4), fill=grain)
    output = io.BytesIO()
    image.save(output, "JPEG", quality=90)
    return output.getvalue()


@pytest.mark.parametrize("kind,expected", [
    ("rice", "object_detected"), ("white", "object_detected"),
    ("warm_rice", "object_detected"), ("paper", "object_detected"),
    ("block", "object_detected"), ("blue", "object_detected"),
    ("dim", "waiting"), ("clear", "balut_unconfirmed"), ("pale", "balut_unconfirmed"),
])
def test_holder_screens_before_grading(tmp_path, shared, monkeypatch, kind, expected):
    local, predictions = make_box(tmp_path)
    worker = ServerlessBox(local.database, local.evidence, local.predict, Supabase(URL, SECRET))
    now = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    def send(body):
        now[0] += 1
        worker.receive_frame(body, f"webcam-{SESSION}-{round(now[0])}", "browser-" + SESSION)
        return worker.status()

    for _ in range(4):
        send(lit_holder_frame())
    for i in range(6):
        status = send(holder_sample(kind, i))
        assert status["state"] not in {"settling", "capturing_views", "remove_egg"}
    assert not predictions and status["result"] is None
    assert status["state"] == expected
    assert status["eggPresence"] == ("empty" if kind == "dim" else "unknown")
    send(lit_holder_frame())
    assert send(lit_holder_frame())["state"] == "waiting"


def test_white_object_at_startup_cannot_be_saved_as_empty_or_complete_a_partial_scan(tmp_path, shared, monkeypatch):
    local, predictions = make_box(tmp_path)
    worker = ServerlessBox(local.database, local.evidence, local.predict, Supabase(URL, SECRET))
    now = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    def send(body):
        now[0] += 1
        worker.receive_frame(body, f"webcam-{SESSION}-{round(now[0])}", "browser-" + SESSION)
        return worker.status()

    for _ in range(4):
        status = send(holder_sample("white", 0))
    assert status["state"] == "object_detected" and not status["enabled"]
    worker.mutate(lambda box: box.request_reference())
    for _ in range(4):
        status = send(holder_sample("white", 0))
    assert not status["calibrated"]
    for _ in range(3):
        status = send(lit_holder_frame())
    assert status["calibrated"] and status["state"] == "waiting"
    send(lit_holder_frame(True, 1))
    assert send(lit_holder_frame(True, 2))["state"] == "capturing_views"
    assert send(holder_sample("paper", 0))["state"] == "object_detected"
    assert not shared["camera"]["config"].get("webcamViews") and not predictions
    for i in range(5):
        status = send(lit_holder_frame(True, i))
    assert len(predictions) == 1 and status["state"] == "remove_egg"
    assert send(holder_sample("rice", 0))["result"] is None


def test_unknown_view_cancels_partial_scan_and_allows_a_fresh_sample(tmp_path, shared, monkeypatch):
    local, predictions = make_box(tmp_path)
    now = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    rank = [True, 1.0]
    worker = ServerlessBox(local.database, local.evidence, local.predict, Supabase(URL, SECRET), lambda _: rank)

    def send(occupied, i):
        now[0] += 2.2
        worker.receive_frame(lit_holder_frame(occupied, i), f"webcam-{SESSION}-{i}", "browser-" + SESSION)
        return worker.status()

    for i in range(1, 5):
        send(False, i)
    send(True, 5)
    status = send(True, 6)
    assert status["state"] == "capturing_views" and status["eggPresence"] == "unknown"
    rank = None
    for i in range(7, 15):
        result = send(True, i)
        assert result["state"] == "balut_unconfirmed" and result["eggPresence"] == "unknown"
        assert result["result"] is None and not predictions
        assert not shared["camera"]["config"].get("webcamViews")
    send(False, 15)
    assert send(False, 16)["state"] == "waiting"
    rank = [True, 1.0]
    for i in range(17, 29):
        status = send(True, i)
    assert status["state"] == "remove_egg" and len(predictions) == 1


def test_unfamiliar_final_view_prevents_history_even_when_two_agree(tmp_path, monkeypatch):
    from test_production import operator_headers

    now = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    settings = settings_for(tmp_path, local_browser_webcam=True)
    calls = []
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        service = client.app.state.model_service
        service.analysis_model_id = "egg-grade"

        def mixed_views(model, bodies):
            calls.append(model)
            return {"sourcePrediction": "DAY_16", "multiView": {"views": [
                {"recaptureReasons": []}, {"recaptureReasons": []},
                {"recaptureReasons": ["UNFAMILIAR_APPEARANCE"]}]}}

        monkeypatch.setattr(service, "predict_views", mixed_views)
        for i in range(1, 21):
            now[0] += 2.1
            headers = {**operator_headers(f"webcam-{SESSION}-{i}"), "X-Balut-Camera-Session": SESSION}
            frame = client.post("/api/v1/box/frame", content=lit_holder_frame(5 <= i <= 18, i), headers=headers)
            assert frame.status_code == 200
            status = client.get("/api/v1/box/status?preview=false", headers=headers).json()
            assert status["result"] is None and status["eggPresence"] != "present"
            if 12 <= i <= 18:
                assert status["state"] == "balut_unconfirmed"
        assert calls == ["egg-grade"] and status["state"] == "waiting"
        assert client.get("/api/v1/model-predictions?limit=50", headers=headers).json()["items"] == []


def test_active_emeet_fixture_passes_screen_and_model_at_default_brightness():
    from balut_api.automatic_box import emeet_holder_presence, inspect_frame
    from balut_api.model_service import active_registry
    path = active_registry(Path(__file__).parents[3])
    entry = json.loads(path.read_text())["models"][0]
    sample = (path.parent / entry["known_answer"]["path"]).read_bytes()
    samples, _, blocked = inspect_frame(sample)
    assert blocked is None and emeet_holder_presence(samples) == "present"
    if not (path.parent / entry["model"]["path"]).is_file():
        pytest.skip("Assemble the active model to test inference")
    service = ModelService()
    service.load(path, None)
    assert service.webcam_view_rank(sample) is not None
    # A smooth warm oval covers the lamp and clears the color/shape checks.
    # It must still match the camera model before entering a scan.
    mimic = lit_holder_frame(True, 11)
    samples, _, blocked = inspect_frame(mimic)
    assert blocked is None and emeet_holder_presence(samples) == "present"
    assert service.webcam_view_rank(mimic) is None
    assert service.predict(entry["id"], sample)["sourcePrediction"] == entry["expected_prediction"]


def test_lit_webcam_automatically_detects_empty_egg_and_removal(tmp_path, shared, monkeypatch):
    local, predictions = make_box(tmp_path)
    now = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    cloud = Supabase(URL, SECRET)
    def worker():
        return ServerlessBox(local.database, local.evidence, local.predict, cloud)
    def send(occupied, session=SESSION):
        now[0] += 1
        n = round(now[0])
        worker().receive_frame(lit_holder_frame(occupied, n), f"webcam-{session}-{n}", "browser-" + session, owner="operator")
        return worker().status()
    for _ in range(5): status = send(False)
    assert status["state"] == "waiting" and status["enabled"] and status["eggPresence"] == "empty"
    for _ in range(12): status = send(True)
    assert status["state"] == "remove_egg" and status["eggPresence"] == "present" and len(predictions) == 1
    for _ in range(4): status = send(False)
    assert status["state"] == "waiting" and status["result"] is None
    for _ in range(12): status = send(True, "87654321-1234-4234-8234-123456789012")
    assert status["state"] == "remove_egg" and len(predictions) == 2


def test_webcam_startup_with_egg_and_pause_across_camera_reconnect(tmp_path, shared, monkeypatch):
    local, predictions = make_box(tmp_path)
    worker = ServerlessBox(local.database, local.evidence, local.predict, Supabase(URL, SECRET))
    now = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])

    def send(body, session=SESSION):
        now[0] += 1
        worker.receive_frame(body, f"webcam-{session}-{round(now[0])}", "browser-" + session)

    for _ in range(4):
        send(webcam_frame())
    assert worker.status()["eggPresence"] == "unknown" and not worker.status()["enabled"]
    for angle in range(10):
        send(lit_holder_frame(True, angle))
    assert worker.status()["eggPresence"] == "present" and len(predictions) == 1
    assert not shared["camera"]["config"].get("reference")
    worker.mutate(lambda box: box.enable(False))
    for _ in range(5):
        send(lit_holder_frame(), "87654321-1234-4234-8234-123456789012")
    assert worker.status()["state"] == "paused" and len(predictions) == 1


def webcam_frame(occupied=False, variation=0, size=(1920, 1080)):
    image = Image.new("RGB", size, (40, 40, 40))
    if occupied:
        w, h = size
        ImageDraw.Draw(image).ellipse((w * .3 + variation, h * .15, w * .7, h * .9), fill=(210, 190, 120))
    output = io.BytesIO()
    image.save(output, "JPEG", quality=90)
    return output.getvalue()


def test_frame_rank_measures_detail_inside_the_shell():
    def view(detail, lamp):
        image = Image.new("RGB", (640, 360), (40, 15, 18))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 300, 639, 359), fill=(lamp,) * 3)
        draw.rectangle((313, 121, 359, 259), fill=(detail, 15, 18))
        output = io.BytesIO()
        image.save(output, "JPEG", quality=94)
        return output.getvalue()

    service = ModelService()
    detail = service.webcam_view_rank(view(160, 50))[1]
    assert detail > service.webcam_view_rank(view(40, 255))[1] + 50
    assert abs(detail - service.webcam_view_rank(view(160, 255))[1]) < 1


@pytest.mark.parametrize("always_blurry", [False, True])
def test_rotating_webcam_selects_one_view_per_pair_and_finishes_with_blur(tmp_path, shared, monkeypatch, always_blurry):
    local, _ = make_box(tmp_path)
    now, ranked, analyzed = [time.time()], [], []
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    start = now[0]

    def rank(body):
        i = len(ranked)
        score = [not always_blurry and i % 2 == 1, 6 - i]
        ranked.append((score, now[0], body))
        return score

    def predict(bodies, key, owner=None):
        analyzed.append(bodies)
        assert key.startswith("box-webcam-rotation-")
        return local.predict(bodies, key, owner)

    # Each upload creates another serverless worker.
    def send(i, occupied):
        now[0] += .5
        body = lit_holder_frame(occupied, i)
        box = ServerlessBox(local.database, local.evidence, predict, Supabase(URL, SECRET), rank)
        box.receive_frame(body, f"webcam-{SESSION}-{i}", "browser-" + SESSION)

    for i in range(1, 6):
        send(i, False)
    start = now[0]
    for i in range(6, 32):
        send(i, True)
    assert len(analyzed) == 1
    assert len(ranked) == 6
    winners = [max(ranked[i:i+2], key=lambda record: record[0]) for i in (0, 2, 4)]
    assert analyzed[0] == [body for _, _, body in winners]
    first, middle, last = (at for _, at, _ in winners)
    assert middle - first >= 2 and last - middle >= 2
    assert last - start <= 13


def test_site_allows_own_webcam_but_not_microphone(tmp_path):
    app = create_app(settings_for(tmp_path))
    with TestClient(app) as client:
        policy = client.get("/health").headers["permissions-policy"]
        assert "camera=(self)" in policy
        assert "microphone=()" in policy
    config = json.loads((Path(__file__).parents[3] / "vercel.json").read_text())
    headers = {h["key"]: h["value"] for h in config["headers"][0]["headers"]}
    assert "camera=(self)" in headers["Permissions-Policy"]


def test_webcam_1080p_keeps_orientation_and_uses_three_fresh_stream_frames(tmp_path, shared, monkeypatch):
    local, predictions = make_box(tmp_path)
    now = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    sequence = 0
    def worker():
        return ServerlessBox(local.database, local.evidence, local.predict, Supabase(URL, SECRET))
    def send(occupied=False, variation=0, session=SESSION):
        nonlocal sequence
        sequence += 1
        now[0] += 1
        return worker().receive_frame(webcam_frame(occupied, variation), f"webcam-{session}-{sequence}", "browser-" + session, owner="operator")
    for _ in range(3):
        send()
    worker().mutate(lambda box: box.calibrate_saved())
    with Image.open(io.BytesIO(base64.b64decode(worker().status()["preview"]))) as preview:
        assert preview.size == (800, 450)
    for _ in range(4):
        send(True)
    assert not predictions  # Repeated identical frames cannot complete a scan.
    assert worker().status()["state"] == "capturing_views"
    send(True, 8)
    send(True, 16)
    assert len(predictions) == 1 and predictions[0].startswith("box-webcam-views-")
    assert worker().status()["state"] == "remove_egg"
    for i in range(5):
        send(True, i * 4)
    assert len(predictions) == 1
    send()
    send()
    assert worker().status()["state"] == "waiting"


def test_webcam_mode_requires_matching_browser_session_and_retains_serial_limits(tmp_path, shared):
    local, _ = make_box(tmp_path)
    worker = ServerlessBox(local.database, local.evidence, local.predict, Supabase(URL, SECRET))
    for key, session in ((f"webcam-{SESSION}-1", "signed-usb"), (f"webcam-{SESSION}-1", "browser-wrong"), ("old-serial-frame", "signed-usb")):
        with pytest.raises(HTTPException):
            worker.receive_frame(webcam_frame(), key, session)


@pytest.mark.parametrize("interruption", ["none", "reconnect", "pause", "empty", "expiry"])
def test_webcam_partial_scan_survives_cold_workers_but_not_interrupted_eggs(tmp_path, shared, monkeypatch, interruption):
    local, predictions = make_box(tmp_path)
    now, sequence = [time.time()], 0
    session = SESSION
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])
    cloud = Supabase(URL, SECRET)
    def worker():
        evidence = SupabaseEvidence(tmp_path / f"worker-{sequence}", cloud)
        return ServerlessBox(local.database, evidence, local.predict, cloud)
    def send(occupied=False, variation=0):
        nonlocal sequence
        sequence += 1
        now[0] += 1
        return worker().receive_frame(webcam_frame(occupied, variation), f"webcam-{session}-{sequence}", "browser-" + session)
    for _ in range(3): send()
    worker().mutate(lambda box: box.calibrate_saved())
    send(True)
    send(True)
    assert len(shared["camera"]["config"]["webcamViews"]) == 1
    if interruption == "reconnect": session = "87654321-1234-4234-8234-123456789012"
    elif interruption == "pause": worker().mutate(lambda box: box.enable(False))
    elif interruption == "empty": send()
    elif interruption == "expiry": now[0] += 20
    send(True, 10)
    send(True, 20)
    assert len(predictions) == (1 if interruption == "none" else 0)


@pytest.mark.parametrize("accepted_pass", [2, None])
def test_webcam_retries_uncertain_video_automatically_then_stops(tmp_path, shared, monkeypatch, accepted_pass):
    local, _ = make_box(tmp_path)
    now, sequence, attempts = [time.time()], 0, []
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: now[0])

    def predict(bodies, key, owner=None):
        attempts.append(key)
        accepted = len(attempts) == accepted_pass
        return {"predictionId": key, "sourcePrediction": "DAY_16" if accepted else None,
                "analysisOutcome": "CLASSIFIED" if accepted else "RECAPTURE_REQUIRED",
                "recaptureRequested": not accepted, "recaptureReasons": [] if accepted else ["UNFAMILIAR_APPEARANCE"]}

    def worker():
        return ServerlessBox(local.database, local.evidence, predict, Supabase(URL, SECRET))

    def send(occupied=False):
        nonlocal sequence
        sequence += 1
        now[0] += 1
        body = webcam_frame(occupied, sequence % 24)
        key = f"webcam-{SESSION}-{sequence}"
        worker().receive_frame(body, key, "browser-" + SESSION)
        # A repeated upload must not spend another scan pass.
        worker().receive_frame(body, key, "browser-" + SESSION)

    for _ in range(3): send()
    worker().mutate(lambda box: box.calibrate_saved())
    for _ in range(4): send(True)
    assert len(attempts) == 1
    assert worker().status()["state"] == "settling"
    assert not shared["camera"]["config"]["latched"]
    for _ in range(24): send(True)
    assert len(attempts) == (accepted_pass or 3)
    assert len(set(attempts)) == len(attempts)
    assert worker().status()["state"] == ("remove_egg" if accepted_pass else "recapture")
    assert shared["camera"]["config"]["latched"]
    send()
    send()
    assert worker().status()["state"] == "waiting"
    assert not shared["camera"]["config"].get("webcamScanAttempts")
    for _ in range(4): send(True)
    assert len(attempts) == (accepted_pass or 3) + 1
    assert worker().status()["state"] == "settling"
