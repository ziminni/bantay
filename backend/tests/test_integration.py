"""Cross-component integration tests (IT-01 to IT-08) for Bantay."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from bantay_backend.api.enrollment_sessions import SessionStore
from bantay_backend.config import settings
from bantay_backend.models import EntryLog, EntryStatus, Lab
from bantay_backend.services.camera_worker import CameraWorker, manager
from bantay_backend.services.recognition import DetectedFace


def test_it01_enrollment_to_pgvector_recognition_roundtrip(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """IT-01: Enrollment API -> Recognition Engine -> pgvector cosine search without storing raw photos."""
    person = client.post(
        "/api/v1/persons",
        json={"id_number": "2021-10001", "full_name": "Shauntie Velasco", "consent_given": True},
    ).json()

    base = embedding(101)
    stub = use_stub_engine([DetectedFace((20, 20, 100, 100), 0.93, base)])
    enroll = client.post(
        f"/api/v1/persons/{person['id']}/faces",
        files=[
            ("files", ("angle1.jpg", jpeg_bytes((10, 20, 30)), "image/jpeg")),
            ("files", ("angle2.jpg", jpeg_bytes((20, 30, 40)), "image/jpeg")),
            ("files", ("angle3.jpg", jpeg_bytes((30, 40, 50)), "image/jpeg")),
        ],
    )
    assert enroll.status_code == 200
    body = enroll.json()
    assert body["total_embeddings"] == 3
    assert body["meets_minimum"] is True

    # Raw enrollment uploads are never saved under media_root
    media_files = list(Path(settings.media_root).rglob("*angle*.jpg"))
    assert media_files == []

    # Query via /recognize against pgvector
    stub.faces = [DetectedFace((15, 15, 95, 95), 0.91, base)]
    rec = client.post(
        "/api/v1/recognize",
        files=[("file", ("probe.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert len(rec["faces"]) == 1
    assert rec["faces"][0]["accepted"] is True
    assert rec["faces"][0]["match"]["person_id"] == person["id"]
    assert rec["faces"][0]["match"]["similarity"] > 0.99


def test_it02_door_recognition_largest_face_and_cooldown_across_labs(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """IT-02: Door /recognize/log selects closest (largest) face, enforces lab cooldown, allows other labs."""
    lab1 = client.post("/api/v1/labs", json={"name": "CL-1", "cooldown_seconds": 120}).json()
    lab2 = client.post("/api/v1/labs", json={"name": "CL-2", "cooldown_seconds": 120}).json()
    cam1 = client.post(
        "/api/v1/cameras",
        json={"lab_id": lab1["id"], "name": "CL-1 Door", "role": "ENTRY", "rtsp_url": "rtsp://10.0.0.1/live"},
    ).json()

    front_person = client.post(
        "/api/v1/persons",
        json={"id_number": "2021-10002", "full_name": "Jan Eduard Sanchez", "consent_given": True},
    ).json()
    bg_person = client.post(
        "/api/v1/persons",
        json={"id_number": "2021-10003", "full_name": "Jay Culanculan", "consent_given": True},
    ).json()

    emb_front = embedding(201)
    emb_bg = embedding(202)
    stub = use_stub_engine([DetectedFace((10, 10, 90, 90), 0.95, emb_front)])
    client.post(f"/api/v1/persons/{front_person['id']}/faces", files=[("files", ("f.jpg", jpeg_bytes(), "image/jpeg"))])
    stub.faces = [DetectedFace((10, 10, 90, 90), 0.95, emb_bg)]
    client.post(f"/api/v1/persons/{bg_person['id']}/faces", files=[("files", ("b.jpg", jpeg_bytes(), "image/jpeg"))])

    # Frame contains small background face and large foreground face at the door
    stub.faces = [
        DetectedFace((5, 5, 25, 25), 0.85, emb_bg),
        DetectedFace((10, 10, 110, 110), 0.96, emb_front),
    ]
    first = client.post(
        f"/api/v1/recognize/log?lab_id={lab1['id']}&camera_id={cam1['id']}",
        files=[("file", ("door1.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert first["logged"] is True
    assert first["matched_person_id"] == front_person["id"]

    # Immediate repeat at CL-1 suppressed by cooldown
    repeat = client.post(
        f"/api/v1/recognize/log?lab_id={lab1['id']}&camera_id={cam1['id']}",
        files=[("file", ("door2.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert repeat["logged"] is False
    assert repeat["reason"] == "cooldown"

    # Immediate entry at CL-2 succeeds independently
    other_lab = client.post(
        f"/api/v1/recognize/log?lab_id={lab2['id']}",
        files=[("file", ("door3.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert other_lab["logged"] is True
    assert other_lab["entry"]["lab_id"] == lab2["id"]


def test_it03_unknown_visitor_snapshot_and_incident_deduplication(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """IT-03: Unknown face below threshold saves snapshot, raises UNKNOWN_PERSON flag, and merges repeat angles."""
    lab = client.post("/api/v1/labs", json={"name": "CL-3", "match_threshold": 0.50, "cooldown_seconds": 120}).json()
    cam = client.post(
        "/api/v1/cameras",
        json={"lab_id": lab["id"], "name": "Door Cam", "role": "ENTRY", "rtsp_url": "rtsp://10.0.0.3/live"},
    ).json()

    use_stub_engine([DetectedFace((10, 10, 100, 100), 0.90, embedding(999))])

    first = client.post(
        f"/api/v1/recognize/log?lab_id={lab['id']}&camera_id={cam['id']}",
        files=[("file", ("unk1.jpg", jpeg_bytes((80, 80, 80)), "image/jpeg"))],
    ).json()
    assert first["logged"] is True
    assert first["reason"] == "below_threshold_unknown"
    assert first["entry"]["status"] == "UNKNOWN"
    assert first["entry"]["snapshot_path"].startswith("snapshots/unknown_")

    # Second detection within 60 s appends snapshot to existing PENDING flag without creating a second entry/flag
    second = client.post(
        f"/api/v1/recognize/log?lab_id={lab['id']}&camera_id={cam['id']}",
        files=[("file", ("unk2.jpg", jpeg_bytes((120, 120, 120)), "image/jpeg"))],
    ).json()
    assert second["logged"] is False
    assert second["reason"] == "cooldown"

    flags = client.get("/api/v1/flags", params={"lab_id": lab["id"], "type": "UNKNOWN_PERSON"}).json()
    assert len(flags) == 1
    assert len(flags[0]["snapshot_paths"]) == 2


def test_it04_schedule_guard_integrates_entry_logging_with_unauthorized_flag(
    client, db, embedding
):
    """IT-04: Entry outside laboratory open_time..close_time automatically creates UNAUTHORIZED_USE flag."""
    from bantay_backend.models import FaceEmbedding
    from bantay_backend.services.entry_logging import record_entry

    lab_resp = client.post(
        "/api/v1/labs",
        json={"name": "CL-Hours", "open_time": "08:00:00", "close_time": "17:00:00", "cooldown_seconds": 0},
    ).json()
    person_resp = client.post(
        "/api/v1/persons",
        json={"id_number": "2021-10004", "full_name": "Carlos Castro", "consent_given": True},
    ).json()
    vec = embedding(404)
    db.add(FaceEmbedding(person_id=person_resp["id"], embedding=vec.tolist(), det_score=0.95))
    db.commit()

    lab = db.get(Lab, lab_resp["id"])
    # 14:00 -> within schedule, no flag
    record_entry(db, lab=lab, camera=None, embedding=vec, now=dt.datetime(2026, 11, 28, 14, 0, tzinfo=dt.UTC))
    db.commit()
    assert client.get("/api/v1/flags", params={"lab_id": lab.id}).json() == []

    # 20:30 -> outside schedule, UNAUTHORIZED_USE flag raised
    record_entry(db, lab=lab, camera=None, embedding=vec, now=dt.datetime(2026, 11, 28, 20, 30, tzinfo=dt.UTC))
    db.commit()
    flags = client.get("/api/v1/flags", params={"lab_id": lab.id, "type": "UNAUTHORIZED_USE"}).json()
    assert len(flags) == 1
    assert flags[0]["evidence"]["rule_set"] == "Schedule"


def test_it05_behavior_flag_correlates_persons_inside_window(client, db):
    """IT-05: Flag retrieval correlates unique persons who entered the same lab within the prior 3 hours."""
    lab1 = client.post("/api/v1/labs", json={"name": "CL-Corr-1"}).json()
    lab2 = client.post("/api/v1/labs", json={"name": "CL-Corr-2"}).json()
    p_recent = client.post("/api/v1/persons", json={"id_number": "P-1", "full_name": "Inside Student", "consent_given": True}).json()
    p_stale = client.post("/api/v1/persons", json={"id_number": "P-2", "full_name": "Earlier Student", "consent_given": True}).json()
    p_other = client.post("/api/v1/persons", json={"id_number": "P-3", "full_name": "Other Lab Student", "consent_given": True}).json()

    t0 = dt.datetime(2026, 11, 29, 6, 0, tzinfo=dt.UTC)
    e_recent = EntryLog(person_id=p_recent["id"], lab_id=lab1["id"], entered_at=t0 - dt.timedelta(minutes=40), status=EntryStatus.MATCHED)
    e_dup = EntryLog(person_id=p_recent["id"], lab_id=lab1["id"], entered_at=t0 - dt.timedelta(minutes=10), status=EntryStatus.MATCHED)
    e_stale = EntryLog(person_id=p_stale["id"], lab_id=lab1["id"], entered_at=t0 - dt.timedelta(hours=4), status=EntryStatus.MATCHED)
    e_other = EntryLog(person_id=p_other["id"], lab_id=lab2["id"], entered_at=t0 - dt.timedelta(minutes=15), status=EntryStatus.MATCHED)
    db.add_all([e_recent, e_dup, e_stale, e_other])
    db.commit()
    db.refresh(e_dup)

    flag = client.post(
        "/api/v1/flags",
        json={
            "type": "RUNNING",
            "lab_id": lab1["id"],
            "occurred_at": t0.isoformat(),
            "evidence": {"rule_set": "r1", "metric": "Hip speed", "value": 2.1, "threshold": 1.5, "unit": "bh/s", "direction": "above"},
        },
    ).json()

    assert len(flag["persons_inside"]) == 1
    assert flag["persons_inside"][0]["person"]["id"] == p_recent["id"]

    reviewed = client.patch(
        f"/api/v1/flags/{flag['id']}",
        json={"status": "CONFIRMED", "note": "Running verified on CCTV", "responsible_entry_ids": [e_dup.id]},
    ).json()
    assert reviewed["persons_inside"][0]["responsible"] is True


def test_it06_mobile_qr_session_to_desktop_enrollment_handoff(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """IT-06: Mobile companion uploads selfies to QR session -> disk reload -> desktop fetches & enrolls."""
    sess = client.post("/api/v1/enrollment-sessions").json()
    sid = sess["session_id"]

    raw_frames = [jpeg_bytes((40, 50, 60)), jpeg_bytes((50, 60, 70)), jpeg_bytes((60, 70, 80))]
    up = client.post(
        f"/api/v1/enrollment-sessions/{sid}/photos",
        files=[("files", (f"pose_{i}.jpg", f, "image/jpeg")) for i, f in enumerate(raw_frames)],
    )
    assert up.status_code == 200
    assert up.json()["photo_count"] == 3

    # Simulate desktop polling after session store reload from disk
    reloaded = SessionStore().get(sid)
    assert reloaded is not None and len(reloaded.photos) == 3

    downloaded = [
        client.get(f"/api/v1/enrollment-sessions/{sid}/photos/{i}").content for i in range(3)
    ]
    assert downloaded == raw_frames

    person = client.post(
        "/api/v1/persons",
        json={"id_number": "2021-10006", "full_name": "Mobile Enrollee", "consent_given": True},
    ).json()
    use_stub_engine([DetectedFace((10, 10, 95, 95), 0.91, embedding(606))])
    enrolled = client.post(
        f"/api/v1/persons/{person['id']}/faces",
        files=[("files", (f"m_{i}.jpg", b, "image/jpeg")) for i, b in enumerate(downloaded)],
    ).json()
    assert enrolled["meets_minimum"] is True
    assert enrolled["total_embeddings"] == 3

    assert client.delete(f"/api/v1/enrollment-sessions/{sid}").status_code == 204
    assert client.get(f"/api/v1/enrollment-sessions/{sid}").status_code == 404


def test_it07_camera_worker_buffer_zones_and_snapshot_serving(client, jpeg_bytes):
    """IT-07: Camera configuration, zone persistence, live FrameBuffer serving, and fallback to offline frame."""
    lab = client.post("/api/v1/labs", json={"name": "CL-Stream"}).json()
    cam = client.post(
        "/api/v1/cameras",
        json={"lab_id": lab["id"], "name": "Room Cam 1", "role": "ROOM", "rtsp_url": "rtsp://10.0.0.9/ch0"},
    ).json()

    zones = [
        {"name": "Door", "kind": "door", "x": 0.05, "y": 0.1, "w": 0.2, "h": 0.8},
        {"name": "Instructor PC", "kind": "restricted", "x": 0.7, "y": 0.2, "w": 0.25, "h": 0.4},
    ]
    z_resp = client.put(f"/api/v1/cameras/{cam['id']}/zones", json=zones)
    assert z_resp.status_code == 200
    assert len(z_resp.json()["zones"]) == 2

    # Inject a live frame into CameraManager's worker buffer
    live_jpeg = jpeg_bytes((10, 200, 10))
    worker = CameraWorker(cam["id"], cam["name"], "rtsp://10.0.0.9/ch0", "ROOM", lab["id"])
    worker.buffer.set(live_jpeg)
    manager._workers[cam["id"]] = worker
    try:
        snap_live = client.get(f"/api/v1/cameras/{cam['id']}/snapshot.jpg")
        assert snap_live.status_code == 200
        assert snap_live.content == live_jpeg

        worker.buffer.clear()
        snap_offline = client.get(f"/api/v1/cameras/{cam['id']}/snapshot.jpg")
        assert snap_offline.status_code == 200
        assert snap_offline.content != live_jpeg
        assert snap_offline.content[:2] == b"\xff\xd8"
    finally:
        manager._workers.pop(cam["id"], None)


def test_it08_utc_storage_to_manila_dashboard_aggregation(client, db):
    """IT-08: UTC timestamps across midnight roll over accurately on Asia/Manila (UTC+8) /stats/today."""
    lab1 = client.post("/api/v1/labs", json={"name": "Manila-Lab-A"}).json()
    lab2 = client.post("/api/v1/labs", json={"name": "Manila-Lab-B"}).json()
    p = client.post("/api/v1/persons", json={"id_number": "MNL-1", "full_name": "Manila Tester", "consent_given": True}).json()

    now_local = dt.datetime.now(settings.tzinfo)
    midnight_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)

    db.add_all(
        [
            # 23:45 yesterday PHT -> excluded
            EntryLog(person_id=p["id"], lab_id=lab1["id"], entered_at=(midnight_local - dt.timedelta(minutes=15)).astimezone(dt.UTC), status=EntryStatus.MATCHED),
            # 00:20 today PHT (16:20 previous UTC date) -> included in hour 0
            EntryLog(person_id=p["id"], lab_id=lab1["id"], entered_at=(midnight_local + dt.timedelta(minutes=20)).astimezone(dt.UTC), status=EntryStatus.MATCHED),
            # 07:45 today PHT (23:45 previous UTC date) -> included in hour 7
            EntryLog(person_id=None, lab_id=lab2["id"], entered_at=(midnight_local + dt.timedelta(hours=7, minutes=45)).astimezone(dt.UTC), status=EntryStatus.UNKNOWN),
        ]
    )
    db.commit()

    stats = client.get("/api/v1/stats/today").json()
    assert stats["entries_today"] == 2
    assert stats["distinct_persons_today"] == 1
    assert stats["unknown_today"] == 1
    buckets = {b["hour"]: b["count"] for b in stats["entries_per_hour"]}
    assert buckets[0] == 1
    assert buckets[7] == 1
    per_lab = {row["lab_name"]: row["count"] for row in stats["per_lab"]}
    assert per_lab == {"Manila-Lab-A": 1, "Manila-Lab-B": 1}
