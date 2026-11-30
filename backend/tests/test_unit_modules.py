"""Isolated unit tests for Bantay backend modules, schemas, and domain rules."""

from __future__ import annotations

import datetime as dt
import time

import numpy as np
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from bantay_backend.api.enrollment_sessions import SessionStore
from bantay_backend.models import BehaviorFlag, FaceEmbedding, FlagType, Lab, Person
from bantay_backend.schemas import CameraCreate, CameraZone, PersonCreate, mask_rtsp_url
from bantay_backend.services.camera_worker import FrameBuffer, _placeholder_jpeg
from bantay_backend.services.entry_logging import record_entry, save_snapshot
from bantay_backend.services.recognition import DetectedFace, FacePose, NullEngine, l2_normalize


# -- Recognition math & primitives (FR-03) ------------------------------
def test_l2_normalize_unit_length_and_zero_vector():
    vec = np.array([3.0, 4.0], dtype=np.float32)
    normed = l2_normalize(vec)
    assert np.isclose(np.linalg.norm(normed), 1.0)
    assert np.allclose(normed, [0.6, 0.8])

    zero = np.zeros(512, dtype=np.float32)
    assert np.allclose(l2_normalize(zero), zero)


def test_detected_face_area_handles_normal_and_degenerate_boxes(embedding):
    normal = DetectedFace(bbox=(10.0, 20.0, 110.0, 220.0), det_score=0.95, embedding=embedding(1))
    inverted = DetectedFace(bbox=(100.0, 100.0, 50.0, 80.0), det_score=0.5, embedding=embedding(1))
    assert normal.area == 20_000.0
    assert inverted.area == 0.0


def test_null_engine_detects_nothing():
    eng = NullEngine("unit-test")
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    assert eng.is_ready() is False
    assert eng.detect(frame) == []
    assert eng.detect_pose(frame) is None


# -- Schemas, sanitization & credential masking (FR-01, FR-02, FR-12) ---
def test_person_create_strips_whitespace_and_rejects_blank():
    p = PersonCreate(id_number="  2022-00123  ", full_name="  Maria Santos  ")
    assert p.id_number == "2022-00123"
    assert p.full_name == "Maria Santos"

    with pytest.raises(ValidationError):
        PersonCreate(id_number="   ", full_name="Valid Name")


def test_mask_rtsp_url_hides_credentials_only():
    assert mask_rtsp_url("rtsp://admin:s3cr3t!@192.168.8.129:554/live/ch0") == (
        "rtsp://admin:****@192.168.8.129:554/live/ch0"
    )
    assert mask_rtsp_url("http://192.168.8.124:4747/video") == "http://192.168.8.124:4747/video"
    assert mask_rtsp_url(None) is None


def test_camera_create_cleans_accidental_double_protocol_and_validates_zones():
    cam = CameraCreate(
        lab_id=1,
        name="Entrance",
        role="ENTRY",
        rtsp_url="  rtsp://http://192.168.8.124:4747/video  ",
        zones=[CameraZone(name="Door", kind="door", x=0.1, y=0.1, w=0.3, h=0.8)],
    )
    assert cam.rtsp_url == "http://192.168.8.124:4747/video"
    assert cam.zones[0].kind == "door"

    with pytest.raises(ValidationError):
        CameraZone(name="Bad", kind="workstation", x=0.0, y=0.0, w=0.0, h=0.5)


# -- FrameBuffer & offline placeholder (FR-02, FR-09) -------------------
def test_frame_buffer_stores_and_evicts_stale_frames():
    buf = FrameBuffer()
    assert buf.get() is None
    sample = _placeholder_jpeg("Camera 1: offline")
    assert sample[:2] == b"\xff\xd8"

    buf.set(sample)
    assert buf.get(max_age=2.5) == sample
    time.sleep(0.03)
    assert buf.get(max_age=0.01) is None

    buf.set(sample)
    buf.clear()
    assert buf.get() is None


# -- Enrollment validation & face management (FR-01) --------------------
def test_enrollment_quality_and_single_face_rules(client, embedding, jpeg_bytes, use_stub_engine):
    person = client.post(
        "/api/v1/persons",
        json={"id_number": "2022-00999", "full_name": "Ana Reyes", "consent_given": True},
    ).json()

    f_good = DetectedFace((10, 10, 90, 90), 0.88, embedding(10))
    f_low = DetectedFace((10, 10, 90, 90), 0.35, embedding(11))
    stub = use_stub_engine([f_good])

    # 1) Valid single face accepted
    r1 = client.post(
        f"/api/v1/persons/{person['id']}/faces",
        files=[("files", ("front.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert len(r1["accepted"]) == 1
    assert r1["meets_minimum"] is False

    # 2) Low det_score rejected
    stub.faces = [f_low]
    r2 = client.post(
        f"/api/v1/persons/{person['id']}/faces",
        files=[("files", ("blurry.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert len(r2["accepted"]) == 0
    assert "quality" in r2["rejected"][0]["reason"].lower()

    # 3) Multiple faces in frame rejected
    stub.faces = [f_good, DetectedFace((100, 10, 150, 90), 0.90, embedding(12))]
    r3 = client.post(
        f"/api/v1/persons/{person['id']}/faces",
        files=[("files", ("crowd.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert len(r3["accepted"]) == 0
    assert "2 faces" in r3["rejected"][0]["reason"]

    # 4) Empty / non-image rejected
    r4 = client.post(
        f"/api/v1/persons/{person['id']}/faces",
        files=[
            ("files", ("empty.jpg", b"", "image/jpeg")),
            ("files", ("corrupt.jpg", b"not-a-jpeg", "image/jpeg")),
        ],
    ).json()
    assert len(r4["rejected"]) == 2

    # 5) Delete individual embedding
    emb_id = r1["accepted"][0]["id"]
    assert client.delete(f"/api/v1/persons/{person['id']}/faces/{emb_id}").status_code == 204
    assert client.get(f"/api/v1/persons/{person['id']}").json()["embedding_count"] == 0


def test_person_update_and_filters(client, embedding, jpeg_bytes, use_stub_engine):
    p1 = client.post(
        "/api/v1/persons",
        json={"id_number": "F-100", "full_name": "Prof. Cruz", "person_type": "FACULTY", "consent_given": True},
    ).json()
    p2 = client.post(
        "/api/v1/persons",
        json={"id_number": "S-200", "full_name": "Mark Lim", "person_type": "STUDENT", "consent_given": False},
    ).json()

    use_stub_engine([DetectedFace((0, 0, 80, 80), 0.92, embedding(21))])
    client.post(
        f"/api/v1/persons/{p1['id']}/faces",
        files=[("files", ("a.jpg", jpeg_bytes(), "image/jpeg"))],
    )

    assert client.get("/api/v1/persons", params={"person_type": "FACULTY"}).json()["total"] == 1
    assert client.get("/api/v1/persons", params={"enrolled_only": True}).json()["total"] == 1

    upd = client.patch(f"/api/v1/persons/{p2['id']}", json={"active": False, "consent_given": True}).json()
    assert upd["active"] is False
    assert upd["consent_given"] is True
    assert upd["consent_signed_at"] is not None
    assert client.get("/api/v1/persons", params={"active": True}).json()["total"] == 1


# -- Mobile enrollment session unit checks (FR-01) ----------------------
def test_session_store_disk_reload_and_expiry():
    s1 = SessionStore()
    sess = s1.create()
    sid = sess.id

    # A fresh store instance reloads persisted meta.json from disk
    s2 = SessionStore()
    loaded = s2.get(sid)
    assert loaded is not None
    assert loaded.id == sid

    # Expired session is purged on read
    loaded.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=5)
    assert s2.get(sid) is None


def test_pose_endpoint_returns_head_orientation(client, jpeg_bytes, use_stub_engine):
    pose = FacePose(
        yaw_deg=-18.5,
        pitch_deg=4.2,
        roll_deg=1.0,
        nose_x_ratio=-0.24,
        nose_y_ratio=0.55,
        center_x=0.51,
        center_y=0.49,
        size=0.38,
        det_score=0.94,
    )
    use_stub_engine(pose=pose)
    r = client.post(
        "/api/v1/recognize/pose",
        files=[("file", ("frame.jpg", jpeg_bytes(), "image/jpeg"))],
    )
    assert r.status_code == 200
    body = r.json()
    assert body["detected"] is True
    assert body["pose"]["yaw_deg"] == -18.5


# -- Schedule & snapshot unit rules (FR-05, FR-06, FR-07) ---------------
def test_save_snapshot_writes_jpeg_when_frame_present():
    frame = np.full((80, 100, 3), 128, dtype=np.uint8)
    rel = save_snapshot(frame)
    assert rel is not None and rel.startswith("snapshots/unknown_")
    assert save_snapshot(None) is None


def test_overnight_and_daytime_schedule_flags(db, embedding):
    person = Person(id_number="2023-001", full_name="Carlo Castro", consent_given=True)
    db.add(person)
    db.flush()

    vec = embedding(55)
    db.add(FaceEmbedding(person_id=person.id, embedding=vec.tolist(), det_score=0.9))
    lab = Lab(
        name="Lab Schedule",
        open_time=dt.time(7, 0),
        close_time=dt.time(18, 0),
        match_threshold=0.45,
        cooldown_seconds=0,
    )
    db.add(lab)
    db.commit()

    # Inside hours (10:00) -> no UNAUTHORIZED_USE flag
    record_entry(db, lab=lab, camera=None, embedding=vec, now=dt.datetime(2026, 11, 28, 10, 0, tzinfo=dt.UTC))
    db.commit()
    assert db.get(Lab, lab.id) is not None
    c0 = db.scalar(select(func.count()).select_from(BehaviorFlag).where(BehaviorFlag.type == FlagType.UNAUTHORIZED_USE))
    assert c0 == 0

    # Outside hours (22:00) -> UNAUTHORIZED_USE flag created
    record_entry(db, lab=lab, camera=None, embedding=vec, now=dt.datetime(2026, 11, 28, 22, 0, tzinfo=dt.UTC))
    db.commit()
    c1 = db.scalar(select(func.count()).select_from(BehaviorFlag).where(BehaviorFlag.type == FlagType.UNAUTHORIZED_USE))
    assert c1 == 1
