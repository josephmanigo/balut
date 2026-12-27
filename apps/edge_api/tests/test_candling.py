"""Camera regression tests. Smooth synthetic shells are not species labels."""
import io
import json
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter

from balut_api.automatic_box import apply_brightness
from balut_api.main import create_app
from balut_api.model_service import active_registry, sha256_file
from test_production import operator_headers, settings_for
from test_webcam import SESSION, lit_holder_frame


@pytest.fixture
def camera(tmp_path):
    path = active_registry(Path(__file__).parents[3])
    entry = json.loads(path.read_text())["models"][0]
    if not (path.parent / entry["model"]["path"]).is_file():
        pytest.skip("Assemble the active model before testing the camera")
    settings = settings_for(tmp_path, local_browser_webcam=True,
                            model_registry_path=path, model_registry_sha256=sha256_file(path))
    with Image.open(path.parent / entry["known_answer"]["path"]) as fixture:
        background = fixture.resize((640, 480))
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        yield client, background


def jpeg(image, quality):
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def smooth_shell(background):
    # Cover the sample with a smooth oval lit from below. Leave the box intact.
    base = np.full((480, 640, 3), (30, 23, 33), dtype=float)
    intensity = np.clip((np.arange(480) - 248) / 182, 0, 1) ** 4
    base += intensity[:, None, None] * [210, 100.8, 88.2]
    mask = Image.new("L", background.size)
    ImageDraw.Draw(mask).ellipse((228, 126, 436, 436), fill=255)
    view = background.copy()
    view.paste(Image.fromarray(base.astype("uint8")), mask=mask.filter(ImageFilter.GaussianBlur(3)))
    return view


def test_smooth_shell_cannot_enter_capture_or_history(camera, monkeypatch):
    client, background = camera
    shell = smooth_shell(background)
    clock = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: clock[0])
    for i in range(1, 21):
        clock[0] += 2.1
        headers = {**operator_headers(f"webcam-{SESSION}-{i}"), "X-Balut-Camera-Session": SESSION}
        occupied = 5 <= i <= 18
        frame = jpeg(shell, 78 + i) if occupied else lit_holder_frame()
        assert client.post("/api/v1/box/frame", content=frame, headers=headers).status_code == 200
        status = client.get("/api/v1/box/status?preview=false", headers=headers).json()
        assert status["result"] is None and status["eggPresence"] != "present"
        if 7 <= i <= 18:
            assert status["state"] == "balut_unconfirmed"
    assert status["state"] == "waiting"
    assert not client.app.state.database.list_predictions()


def test_fast_swap_to_smooth_shell_hides_previous_grade(camera, monkeypatch):
    client, background = camera
    shell = smooth_shell(background)
    clock = [time.time()]
    monkeypatch.setattr("balut_api.serverless_box.time.time", lambda: clock[0])
    for i in range(1, 19):
        clock[0] += 2.1
        headers = {**operator_headers(f"webcam-{SESSION}-{i}"), "X-Balut-Camera-Session": SESSION}
        frame = lit_holder_frame() if i < 5 else jpeg(background if i < 15 else shell, 80 + i)
        assert client.post("/api/v1/box/frame", content=frame, headers=headers).status_code == 200
        status = client.get("/api/v1/box/status?preview=false", headers=headers).json()
        if i == 14:
            assert status["result"]["sourcePrediction"] == "DAY_18"
        if i >= 15:
            assert status["state"] == "balut_unconfirmed"
            assert status["result"] is None and status["eggPresence"] == "unknown"
    assert len(client.app.state.database.list_predictions()) == 1


def test_familiar_background_alone_cannot_earn_an_age(camera):
    client, background = camera
    box = client.app.state.box
    shell = smooth_shell(background)
    views = [jpeg(shell, q) for q in (86, 90, 94)]
    assert box.predict(views, "box-webcam-rotation-smooth") is None
    assert box.predict(views[0], "box-still-smooth") is None
    assert not client.app.state.database.list_predictions()


@pytest.mark.parametrize("brightness", [70, 100, 130])
def test_reference_can_still_be_graded(camera, brightness):
    client, background = camera
    frames = [jpeg(background, q) for q in (85, 90, 94)]
    model = client.app.state.model_service
    assert all(model.webcam_view_rank(body) is not None for body in frames)
    views = [apply_brightness(frame, brightness) for frame in frames]
    result = client.app.state.box.predict(views, "box-webcam-rotation-supported")
    assert result["sourcePrediction"] == "DAY_18"
    assert len(client.app.state.database.list_predictions()) == 1


@pytest.mark.parametrize("change", ["one_blurry", "weak_match", "narrow_margin", "conflicting_age"])
def test_all_three_age_views_must_be_strong(camera, monkeypatch, change):
    client, background = camera
    model = client.app.state.model_service
    frames = [jpeg(background, q) for q in (85, 90, 94)]
    original = model._predict

    def uncertain(model_id, body, camera=False):
        view = original(model_id, body, camera)
        if body == frames[-1]:
            if change == "one_blurry":
                view.update(sourcePrediction=None, recaptureRequested=True, analysisOutcome="RECAPTURE_REQUIRED",
                            recaptureReasons=["IMAGE_TOO_BLURRY"])
            elif change == "weak_match":
                view["nearestTrainingCosine"] = .92
            elif change == "conflicting_age":
                view["sourcePrediction"] = "DAY_16"
            else:
                view["decisionMargin"] = .01
        return view

    monkeypatch.setattr(model, "_predict", uncertain)
    assert client.app.state.box.predict(frames, "box-webcam-rotation-uncertain") is None
    assert not client.app.state.database.list_predictions()
