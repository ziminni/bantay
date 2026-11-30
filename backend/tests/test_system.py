"""End-to-end system tests (ST-01 to ST-08) simulating complete Bantay operational workflows."""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

from sqlalchemy import select

from bantay_backend.config import settings
from bantay_backend.models import EntryLog, EntryStatus, FaceEmbedding, Lab
from bantay_backend.services.entry_logging import record_entry
from bantay_backend.services.recognition import DetectedFace, FacePose


def test_st01_onboarding_and_consent_gated_enrollment_workflow(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """ST-01: Setup lab & cameras -> enforce RA 10173 consent gate -> enroll multi-angle faces -> zero raw image retention."""
    lab = client.post(
        "/api/v1/labs",
        json={"name": "IT Lab 1", "room": "CISC 201", "open_time": "07:00:00", "close_time": "19:00:00"},
    ).json()
    entry_cam = client.post(
        "/api/v1/cameras",
        json={"lab_id": lab["id"], "name": "Front Door", "role": "ENTRY", "rtsp_url": "rtsp://admin:pw123@192.168.8.10:554/ch0"},
    ).json()
    room_cam = client.post(
        "/api/v1/cameras",
        json={"lab_id": lab["id"], "name": "Interior Wide", "role": "ROOM", "rtsp_url": "rtsp://admin:pw123@192.168.8.11:554/ch0"},
    ).json()
    client.put(
        f"/api/v1/cameras/{room_cam['id']}/zones",
        json=[
            {"name": "Doorway", "kind": "door", "x": 0.0, "y": 0.1, "w": 0.15, "h": 0.8},
            {"name": "Row 1 PCs", "kind": "workstation", "x": 0.2, "y": 0.3, "w": 0.5, "h": 0.5},
        ],
    )
    assert client.get(f"/api/v1/labs/{lab['id']}").json()["camera_count"] == 2
    assert "pw123" not in entry_cam["rtsp_url"]

    # Register student without consent -> enrollment blocked (403)
    student = client.post(
        "/api/v1/persons",
        json={"id_number": "2022-30001", "full_name": "Elena Navarro", "person_type": "STUDENT", "consent_given": False},
    ).json()
    blocked = client.post(
        f"/api/v1/persons/{student['id']}/faces",
        files=[("files", ("face1.jpg", jpeg_bytes(), "image/jpeg"))],
    )
    assert blocked.status_code == 403

    # Record signed consent -> upload 3 valid photos + 1 empty rejected
    patched = client.patch(f"/api/v1/persons/{student['id']}", json={"consent_given": True}).json()
    assert patched["consent_signed_at"] is not None

    use_stub_engine([DetectedFace((15, 15, 105, 105), 0.94, embedding(701))])
    res = client.post(
        f"/api/v1/persons/{student['id']}/faces",
        files=[
            ("files", ("center.jpg", jpeg_bytes((20, 20, 20)), "image/jpeg")),
            ("files", ("left.jpg", jpeg_bytes((30, 30, 30)), "image/jpeg")),
            ("files", ("right.jpg", jpeg_bytes((40, 40, 40)), "image/jpeg")),
            ("files", ("bad.jpg", b"", "image/jpeg")),
        ],
    ).json()
    assert len(res["accepted"]) == 3
    assert len(res["rejected"]) == 1
    assert res["meets_minimum"] is True
    assert list(Path(settings.media_root).rglob("center.jpg")) == []


def test_st02_multi_lab_daily_entry_and_cooldown_cycle(
    client, db, embedding, jpeg_bytes, use_stub_engine
):
    """ST-02: Enrolled student & faculty traverse two laboratories with cooldown suppression and post-cooldown re-entry."""
    lab1 = client.post("/api/v1/labs", json={"name": "CL-A", "cooldown_seconds": 120}).json()
    lab2 = client.post("/api/v1/labs", json={"name": "CL-B", "cooldown_seconds": 120}).json()

    s_person = client.post("/api/v1/persons", json={"id_number": "2022-30002", "full_name": "Ramon Diaz", "consent_given": True}).json()
    f_person = client.post("/api/v1/persons", json={"id_number": "FAC-004", "full_name": "Dr. Liza Gomez", "person_type": "FACULTY", "consent_given": True}).json()

    emb_s, emb_f = embedding(711), embedding(712)
    stub = use_stub_engine([DetectedFace((10, 10, 100, 100), 0.95, emb_s)])
    client.post(f"/api/v1/persons/{s_person['id']}/faces", files=[("files", ("s.jpg", jpeg_bytes(), "image/jpeg"))])
    stub.faces = [DetectedFace((10, 10, 100, 100), 0.95, emb_f)]
    client.post(f"/api/v1/persons/{f_person['id']}/faces", files=[("files", ("f.jpg", jpeg_bytes(), "image/jpeg"))])

    # Student & faculty enter CL-A; lingering student frame suppressed; student enters CL-B
    stub.faces = [DetectedFace((10, 10, 100, 100), 0.92, emb_s)]
    assert client.post(f"/api/v1/recognize/log?lab_id={lab1['id']}", files=[("file", ("1.jpg", jpeg_bytes(), "image/jpeg"))]).json()["logged"] is True
    assert client.post(f"/api/v1/recognize/log?lab_id={lab1['id']}", files=[("file", ("2.jpg", jpeg_bytes(), "image/jpeg"))]).json()["reason"] == "cooldown"
    assert client.post(f"/api/v1/recognize/log?lab_id={lab2['id']}", files=[("file", ("3.jpg", jpeg_bytes(), "image/jpeg"))]).json()["logged"] is True

    stub.faces = [DetectedFace((10, 10, 100, 100), 0.94, emb_f)]
    assert client.post(f"/api/v1/recognize/log?lab_id={lab1['id']}", files=[("file", ("4.jpg", jpeg_bytes(), "image/jpeg"))]).json()["logged"] is True

    # Simulate cooldown expiry in CL-A by ageing the student's first CL-A entry
    first_row = db.execute(
        select(EntryLog).where(
            EntryLog.person_id == s_person["id"], EntryLog.lab_id == lab1["id"]
        )
    ).scalar_one()
    first_row.entered_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=180)
    db.commit()

    stub.faces = [DetectedFace((10, 10, 100, 100), 0.93, emb_s)]
    assert client.post(f"/api/v1/recognize/log?lab_id={lab1['id']}", files=[("file", ("5.jpg", jpeg_bytes(), "image/jpeg"))]).json()["logged"] is True

    stats = client.get("/api/v1/stats/today").json()
    assert stats["entries_today"] == 4
    assert stats["distinct_persons_today"] == 2


def test_st03_unknown_visitor_incident_detection_review_and_reopen(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """ST-03: Unknown entrant triggers snapshot + UNKNOWN_PERSON flag -> admin confirms -> admin reopens."""
    lab = client.post("/api/v1/labs", json={"name": "CL-Sec"}).json()
    cam = client.post(
        "/api/v1/cameras",
        json={"lab_id": lab["id"], "name": "Sec Door", "role": "ENTRY", "rtsp_url": "rtsp://10.0.0.20/live"},
    ).json()

    use_stub_engine([DetectedFace((12, 12, 98, 98), 0.89, embedding(888))])
    dec = client.post(
        f"/api/v1/recognize/log?lab_id={lab['id']}&camera_id={cam['id']}",
        files=[("file", ("stranger.jpg", jpeg_bytes((90, 60, 30)), "image/jpeg"))],
    ).json()
    assert dec["logged"] is True
    assert dec["entry"]["status"] == "UNKNOWN"

    counts = client.get("/api/v1/flags/counts", params={"lab_id": lab["id"]}).json()
    assert counts == {"PENDING": 1, "CONFIRMED": 0, "DISMISSED": 0}

    pending = client.get("/api/v1/flags", params={"status": "PENDING", "lab_id": lab["id"]}).json()
    fid = pending[0]["id"]

    confirmed = client.patch(
        f"/api/v1/flags/{fid}",
        json={"status": "CONFIRMED", "note": "Unregistered visitor escorted by technician."},
    ).json()
    assert confirmed["status"] == "CONFIRMED"
    assert client.get("/api/v1/flags/counts", params={"lab_id": lab["id"]}).json()["CONFIRMED"] == 1

    reopened = client.post(f"/api/v1/flags/{fid}/reopen").json()
    assert reopened["status"] == "PENDING"


def test_st04_room_behavior_flagging_and_human_accountability_review(client):
    """ST-04: Two students inside lab -> EQUIPMENT_REMOVAL confirmed with responsible entry; RUNNING false alarm dismissed."""
    lab = client.post("/api/v1/labs", json={"name": "CL-Room"}).json()
    cam = client.post(
        "/api/v1/cameras",
        json={
            "lab_id": lab["id"],
            "name": "Room Overhead",
            "role": "ROOM",
            "rtsp_url": "rtsp://10.0.0.30/ch0",
            "zones": [{"name": "Station 7", "kind": "workstation", "x": 0.3, "y": 0.4, "w": 0.2, "h": 0.2}],
        },
    ).json()

    s1 = client.post("/api/v1/persons", json={"id_number": "S-401", "full_name": "Student One", "consent_given": True}).json()
    s2 = client.post("/api/v1/persons", json={"id_number": "S-402", "full_name": "Student Two", "consent_given": True}).json()
    e1 = client.post("/api/v1/entries", json={"person_id": s1["id"], "lab_id": lab["id"]}).json()["entry"]
    e2 = client.post("/api/v1/entries", json={"person_id": s2["id"], "lab_id": lab["id"]}).json()["entry"]

    theft_flag = client.post(
        "/api/v1/flags",
        json={
            "type": "EQUIPMENT_REMOVAL",
            "lab_id": lab["id"],
            "camera_id": cam["id"],
            "evidence": {
                "rule_set": "r1",
                "metric": "Missing since last wrist contact",
                "value": 34.5,
                "threshold": 30.0,
                "unit": "s",
                "direction": "above",
                "zone": "Station 7",
                "object": "mouse",
            },
        },
    ).json()
    assert len(theft_flag["persons_inside"]) == 2
    assert len(theft_flag["zones"]) == 1

    run_flag = client.post(
        "/api/v1/flags",
        json={
            "type": "RUNNING",
            "lab_id": lab["id"],
            "camera_id": cam["id"],
            "evidence": {"rule_set": "r1", "metric": "Hip midpoint speed", "value": 1.62, "threshold": 1.5, "unit": "bh/s", "direction": "above"},
        },
    ).json()

    rev1 = client.patch(
        f"/api/v1/flags/{theft_flag['id']}",
        json={"status": "CONFIRMED", "note": "Mouse moved to bag at Station 7", "responsible_entry_ids": [e2["id"]]},
    ).json()
    resp_map = {p["entry_id"]: p["responsible"] for p in rev1["persons_inside"]}
    assert resp_map == {e1["id"]: False, e2["id"]: True}

    rev2 = client.patch(
        f"/api/v1/flags/{run_flag['id']}",
        json={"status": "DISMISSED", "note": "Student stepped aside quickly, not running."},
    ).json()
    assert rev2["status"] == "DISMISSED"
    assert client.get("/api/v1/flags/counts", params={"lab_id": lab["id"]}).json() == {
        "PENDING": 0,
        "CONFIRMED": 1,
        "DISMISSED": 1,
    }


def test_st05_after_hours_access_detection_and_confirmation(client, db, embedding):
    """ST-05: Scheduled laboratory raises UNAUTHORIZED_USE on after-hours entry and links the entrant for review."""
    lab_data = client.post(
        "/api/v1/labs",
        json={"name": "CL-Night", "open_time": "07:30:00", "close_time": "17:30:00"},
    ).json()
    person = client.post(
        "/api/v1/persons",
        json={"id_number": "STF-09", "full_name": "Night Visitor", "person_type": "STAFF", "consent_given": True},
    ).json()

    vec = embedding(755)
    db.add(FaceEmbedding(person_id=person["id"], embedding=vec.tolist(), det_score=0.96))
    db.commit()

    lab = db.get(Lab, lab_data["id"])
    assert lab is not None
    night = dt.datetime(2026, 11, 29, 21, 15, tzinfo=dt.UTC)
    outcome = record_entry(db, lab=lab, camera=None, embedding=vec, now=night)
    db.commit()
    assert outcome.logged is True
    assert outcome.entry is not None

    flags = client.get("/api/v1/flags", params={"lab_id": lab.id, "type": "UNAUTHORIZED_USE"}).json()
    assert len(flags) == 1
    assert flags[0]["persons_inside"][0]["person"]["id"] == person["id"]

    confirmed = client.patch(
        f"/api/v1/flags/{flags[0]['id']}",
        json={"status": "CONFIRMED", "note": "Unscheduled evening access.", "responsible_entry_ids": [outcome.entry.id]},
    ).json()
    assert confirmed["status"] == "CONFIRMED"


def test_st06_mobile_companion_guided_enrollment_to_live_door_match(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """ST-06: Guided pose check -> mobile QR 5-angle upload -> desktop enrolls person -> door camera recognizes immediately."""
    lab = client.post("/api/v1/labs", json={"name": "CL-Mobile"}).json()
    person = client.post(
        "/api/v1/persons",
        json={"id_number": "2023-50001", "full_name": "Bianca Torres", "consent_given": True},
    ).json()

    emb = embedding(766)
    pose = FacePose(yaw_deg=0.0, pitch_deg=0.0, roll_deg=0.0, nose_x_ratio=0.0, nose_y_ratio=0.55, center_x=0.5, center_y=0.5, size=0.4, det_score=0.95)
    use_stub_engine([DetectedFace((10, 10, 100, 100), 0.95, emb)], pose=pose)

    assert client.post("/api/v1/recognize/pose", files=[("file", ("p.jpg", jpeg_bytes(), "image/jpeg"))]).json()["detected"] is True

    qr = client.post("/api/v1/enrollment-sessions").json()
    sid = qr["session_id"]
    client.post(
        f"/api/v1/enrollment-sessions/{sid}/photos",
        files=[("files", (f"angle_{i}.jpg", jpeg_bytes((i * 15, 50, 90)), "image/jpeg")) for i in range(5)],
    )
    fetched = [client.get(f"/api/v1/enrollment-sessions/{sid}/photos/{i}").content for i in range(5)]
    enroll = client.post(
        f"/api/v1/persons/{person['id']}/faces",
        files=[("files", (f"angle_{i}.jpg", b, "image/jpeg")) for i, b in enumerate(fetched)],
    ).json()
    assert enroll["total_embeddings"] == 5
    assert enroll["meets_minimum"] is True
    client.delete(f"/api/v1/enrollment-sessions/{sid}")

    door = client.post(
        f"/api/v1/recognize/log?lab_id={lab['id']}",
        files=[("file", ("door.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert door["logged"] is True
    assert door["matched_person_id"] == person["id"]


def test_st07_camera_fleet_shutdown_credential_masking_and_lab_lifecycle(
    client, embedding, jpeg_bytes, use_stub_engine
):
    """ST-07: Add cameras -> mask credentials -> disable all cameras in lab -> protect lab with entries -> deactivate lab."""
    lab = client.post("/api/v1/labs", json={"name": "CL-Ops"}).json()
    cams = [
        client.post(
            "/api/v1/cameras",
            json={"lab_id": lab["id"], "name": f"Cam {i}", "role": role, "rtsp_url": f"rtsp://admin:secret{i}@10.0.1.{i}:554/ch0"},
        ).json()
        for i, role in [(1, "ENTRY"), (2, "ROOM")]
    ]
    for c in cams:
        assert "secret" not in c["rtsp_url"]

    # Turn off all cameras in the lab
    for c in cams:
        off = client.patch(f"/api/v1/cameras/{c['id']}", json={"enabled": False}).json()
        assert off["enabled"] is False
        assert off["status"] == "DISABLED"
        assert client.get(f"/api/v1/cameras/{c['id']}/snapshot.jpg").status_code == 200

    health = client.get("/api/v1/health").json()
    assert health["status"] == "ok"
    assert health["cameras_online"] == 0

    # Record an entry so deleting the lab is refused (409), then deactivate the lab
    person = client.post("/api/v1/persons", json={"id_number": "2023-701", "full_name": "Ops User", "consent_given": True}).json()
    emb = embedding(777)
    use_stub_engine([DetectedFace((10, 10, 100, 100), 0.95, emb)])
    client.post(f"/api/v1/persons/{person['id']}/faces", files=[("files", ("a.jpg", jpeg_bytes(), "image/jpeg"))])
    client.post("/api/v1/entries", json={"person_id": person["id"], "lab_id": lab["id"]})

    assert client.delete(f"/api/v1/labs/{lab['id']}").status_code == 409
    client.patch(f"/api/v1/labs/{lab['id']}", json={"active": False})

    halted = client.post(
        f"/api/v1/recognize/log?lab_id={lab['id']}",
        files=[("file", ("door.jpg", jpeg_bytes(), "image/jpeg"))],
    ).json()
    assert halted["logged"] is False
    assert halted["reason"] == "lab_inactive"


def test_st08_log_search_csv_export_and_nfr_query_latency(client, db):
    """ST-08: Search/filter/export across 250 seeded entries and verify response latency satisfies <2.0 s NFR."""
    lab1 = client.post("/api/v1/labs", json={"name": "CL-Perf-1"}).json()
    lab2 = client.post("/api/v1/labs", json={"name": "CL-Perf-2"}).json()
    p1 = client.post("/api/v1/persons", json={"id_number": "2020-001", "full_name": "Paolo Mendoza", "consent_given": True}).json()
    p2 = client.post("/api/v1/persons", json={"id_number": "2020-002", "full_name": "Grace Villanueva", "consent_given": True}).json()

    base_time = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
    rows = []
    for i in range(250):
        rows.append(
            EntryLog(
                person_id=p1["id"] if i % 3 == 0 else (p2["id"] if i % 3 == 1 else None),
                lab_id=lab1["id"] if i % 2 == 0 else lab2["id"],
                entered_at=base_time + dt.timedelta(seconds=i * 15),
                similarity=0.82 if i % 3 != 2 else 0.28,
                status=EntryStatus.MATCHED if i % 3 != 2 else EntryStatus.UNKNOWN,
            )
        )
    db.add_all(rows)
    db.commit()

    t_start = time.perf_counter()
    filtered = client.get(
        "/api/v1/entries",
        params={"q": "Paolo", "lab_id": lab1["id"], "status": "MATCHED", "size": 25},
    )
    query_elapsed = time.perf_counter() - t_start
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 42
    assert query_elapsed < 2.0

    t_stats = time.perf_counter()
    stats_resp = client.get("/api/v1/stats/today")
    stats_elapsed = time.perf_counter() - t_stats
    assert stats_resp.status_code == 200
    assert stats_elapsed < 2.0

    csv_resp = client.get(
        "/api/v1/entries/export.csv",
        params={"q": "Paolo", "lab_id": lab1["id"], "status": "MATCHED"},
    )
    assert csv_resp.status_code == 200
    lines = csv_resp.text.strip().splitlines()
    assert len(lines) == 43  # 1 header + 42 matching rows
