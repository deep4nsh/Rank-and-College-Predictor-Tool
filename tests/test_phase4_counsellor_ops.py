from fastapi.testclient import TestClient
from backend.app.db.models import Base
from backend.app.db.session import engine
from backend.app.main import app

client = TestClient(app)


def setup_module():
    Base.metadata.create_all(bind=engine)
    from backend.app.db.session import SessionLocal
    from backend.app.db.models import CounsellorCallLogModel
    with SessionLocal() as db:
        db.query(CounsellorCallLogModel).filter_by(student_phone="9876500001").delete()
        db.commit()


def test_counsellor_call_logging_and_history():
    # 1. Create a student submission
    key_payload = {
        "paper_code": "CS",
        "version": 99,
        "key_type": "FACULTY_EXAM_DAY",
        "author_name": "PW Faculty",
        "items": [
            {"question_id": "CS-Q1", "question_number": 1, "section": "APTITUDE", "question_type": "MCQ", "marks_correct": 1.0, "valid_options": [["B"]]},
            {"question_id": "CS-Q2", "question_number": 2, "section": "CORE", "question_type": "MCQ", "marks_correct": 2.0, "valid_options": [["A"]]},
        ],
    }
    client.post("/api/v1/keys", json=key_payload)

    phone = "9876500001"
    sub_payload = {
        "student_phone": phone,
        "student_name": "Rohan Mehra",
        "student_email": "rohan@example.com",
        "student_category": "GEN",
        "paper_code": "CS",
        "session_id": 1,
        "responses": [
            {"question_id": "CS-Q1", "status": "ATTEMPTED", "marked_options": ["B"]},  # +1
            {"question_id": "CS-Q2", "status": "ATTEMPTED", "marked_options": ["C"]},  # wrong -> -2/3 marks
        ],
    }
    res_sub = client.post("/api/v1/submissions", json=sub_payload)
    assert res_sub.status_code == 200

    # 2. Verify initial call disposition is PENDING
    res_prof = client.get(f"/api/v1/counsellor/students/{phone}")
    assert res_prof.status_code == 200
    assert res_prof.json()["call_disposition"] == "PENDING"
    assert len(res_prof.json()["call_history"]) == 0

    # 3. Log first call
    log_payload_1 = {
        "counsellor_name": "Pooja Sharma",
        "call_disposition": "CONNECTED_FOLLOW_UP",
        "notes": "Candidate was travelling. Asked to call back tomorrow afternoon.",
        "follow_up_date": "2026-11-23",
    }
    res_log1 = client.post(f"/api/v1/counsellor/students/{phone}/call-log", json=log_payload_1)
    assert res_log1.status_code == 200
    log1_data = res_log1.json()
    assert log1_data["call_disposition"] == "CONNECTED_FOLLOW_UP"
    assert log1_data["counsellor_name"] == "Pooja Sharma"

    # 4. Log second call
    log_payload_2 = {
        "counsellor_name": "Pooja Sharma",
        "call_disposition": "INTERESTED_IN_BATCH",
        "notes": "Interested in PW GATE Dropper Batch for Rank Improvement. Follow-up discount offered.",
        "follow_up_date": "2026-11-25",
    }
    res_log2 = client.post(f"/api/v1/counsellor/students/{phone}/call-log", json=log_payload_2)
    assert res_log2.status_code == 200

    # 5. Verify student disposition updated to latest
    res_prof2 = client.get(f"/api/v1/counsellor/students/{phone}")
    assert res_prof2.status_code == 200
    prof2_data = res_prof2.json()
    assert prof2_data["call_disposition"] == "INTERESTED_IN_BATCH"
    assert prof2_data["last_contacted_at"] is not None
    assert len(prof2_data["call_history"]) == 2

    # 6. Verify chronological call history endpoint
    res_hist = client.get(f"/api/v1/counsellor/students/{phone}/call-history")
    assert res_hist.status_code == 200
    hist = res_hist.json()
    assert len(hist) == 2
    assert hist[0]["call_disposition"] == "INTERESTED_IN_BATCH"  # latest first
    assert hist[1]["call_disposition"] == "CONNECTED_FOLLOW_UP"


def test_telephony_click_to_call_links():
    phone = "9876500001"
    res = client.get(f"/api/v1/counsellor/students/{phone}/telephony-link")
    assert res.status_code == 200
    data = res.json()
    assert data["student_phone"] == phone
    assert data["tel_uri"] == "tel:+919876500001"
    assert "sip:919876500001@pw-telephony.local" in data["sip_uri"]
    assert "https://wa.me/919876500001" in data["wa_web_link"]
    assert "Rohan" in data["wa_web_link"]


def test_lead_summary_analytics():
    res = client.get("/api/v1/counsellor/analytics/lead-summary")
    assert res.status_code == 200
    data = res.json()
    assert data["total_submissions"] >= 1
    assert "INTERESTED_IN_BATCH" in data["disposition_counts"]
    assert data["avg_marks_lost_to_negatives"] >= 0.0
    # Verify backward/forward compatibility fields for real-time counsellor KPI cards
    assert "priority_counts" in data
    assert "SUPER_TOPPER" in data["priority_counts"]
    assert "PSU_AND_TOP_IIT" in data["priority_counts"]
    assert "high_negative_marks_candidates" in data


def test_lead_summary_realtime_stream_endpoint():
    """
    Verifies that /analytics/stream provides valid Server-Sent Events (SSE)
    and delivers instant real-time KPI counts.
    """
    with client.stream("GET", "/api/v1/counsellor/analytics/stream") as stream:
        assert stream.status_code == 200
        assert "text/event-stream" in stream.headers["content-type"]
        # Read the first event
        for line in stream.iter_lines():
            if line and line.startswith("data: "):
                import json
                payload = json.loads(line[6:])
                assert "total_submissions" in payload
                assert "priority_counts" in payload
                break


def test_export_leads_csv():
    res = client.get("/api/v1/counsellor/export/csv?paper_code=CS")
    assert res.status_code == 200
    assert "text/csv" in res.headers["content-type"]
    assert "attachment; filename=PW_GATE_Leads_" in res.headers["content-disposition"]
    csv_text = res.text
    assert "Student Name,Phone,Email" in csv_text
    assert "Rohan Mehra" in csv_text
    assert "9876500001" in csv_text
    assert "INTERESTED_IN_BATCH" in csv_text


def test_counsellor_contact_card_popup_replaces_tel_dialing():
    """
    Verifies that counsellor laptop workstation mode strictly forbids
    OS-level tel: call initiation and instead opens an interactive Contact Details Card
    with copy buttons and WhatsApp Web links.
    """
    # 1. Verify students list includes student_email for contact card
    res_students = client.get("/api/v1/counsellor/students?search=9876500001")
    assert res_students.status_code == 200
    data = res_students.json()
    assert data["total"] >= 1
    student = data["students"][0]
    assert "student_email" in student
    assert student["student_email"] == "rohan@example.com"

    # 2. Verify /counsellor portal has zero tel: links and provides contact modal
    res_counsellor = client.get("/counsellor")
    assert res_counsellor.status_code == 200
    counsellor_html = res_counsellor.text

    # Must NOT contain tel: link or direct dial button
    assert 'href="tel:' not in counsellor_html
    assert "modal-tel-btn" not in counsellor_html
    assert "Dial Tel" not in counsellor_html

    # Must contain contact card popup components
    assert "openContactModal" in counsellor_html
    assert "modal-phone-display" in counsellor_html
    assert "copyModalPhone" in counsellor_html
    assert "Copy Number" in counsellor_html
    assert "Laptop Workstation Mode:" in counsellor_html
    assert "WhatsApp Web" in counsellor_html

    # 3. Verify student exam portal at / and /student is clean and has NO counsellor CRM lead table
    res_student = client.get("/")
    assert res_student.status_code == 200
    student_html = res_student.text
    assert "Student Personal & Academic Details" in student_html
    assert "meta-phone" in student_html
    assert "counsellor-table-body" not in student_html
    assert "analytics-kpi-bar" not in student_html
    # Student portal shows only rank predictions + Knowledge Gate-style matrix (no college/PSU tables)
    assert "pred-pane-coap" not in student_html
    assert "pred-pane-ccmt" not in student_html
    assert "pred-pane-psu" not in student_html
    assert "matrix-tab-btn-question-wise" in student_html
    assert "matrix-tab-btn-attempt" in student_html
    assert "matrix-tab-btn-marks" in student_html
    assert "Overall Attempt Distribution" in student_html
    assert "Overall Marks Distribution" in student_html

    res_student2 = client.get("/student")
    assert res_student2.status_code == 200


def test_counsellor_password_auth_and_token_protection():
    """
    Verifies that the counsellor portal is protected with passcode 'Councellor@123',
    issuing valid session tokens and returning 401 Unauthorized for invalid or missing credentials.
    """
    # 1. Invalid Passcode Rejection
    res_wrong = client.post("/api/v1/counsellor/auth/login", json={"passcode": "WrongPass@123"})
    assert res_wrong.status_code == 401
    assert "Invalid counsellor passcode" in res_wrong.json()["detail"]

    # 2. Valid Passcode Login
    res_login = client.post(
        "/api/v1/counsellor/auth/login",
        json={"passcode": "Councellor@123", "counsellor_name": "Pooja Sharma"},
    )
    assert res_login.status_code == 200
    login_data = res_login.json()
    assert login_data["status"] == "authenticated"
    assert "access_token" in login_data
    assert login_data["counsellor_name"] == "Pooja Sharma"
    token = login_data["access_token"]

    # 3. Access Protected Route with Invalid Token -> 401
    client.cookies.clear()
    res_unauth = client.get(
        "/api/v1/counsellor/students",
        headers={"X-Counsellor-Passcode": "invalid_token_123"},
    )
    assert res_unauth.status_code == 401

    # 4. Access Protected Route with Valid Bearer Token -> 200
    res_auth = client.get(
        "/api/v1/counsellor/students",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_auth.status_code == 200
    assert "students" in res_auth.json()

    # 5. Verify Session Endpoint
    res_verify = client.get(
        "/api/v1/counsellor/auth/verify",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res_verify.status_code == 200
    assert res_verify.json()["valid"] is True


def test_portal_mode_routing_separation():
    """
    Verifies that PORTAL_MODE strictly serves only the enabled portal:
    - 'student' mode: root / serves student CBT; /counsellor returns 404.
    - 'counsellor' mode: root / serves counsellor CRM; /student returns 404.
    """
    from backend.app import main

    orig_mode = main.PORTAL_MODE
    try:
        # 1. Test PORTAL_MODE = 'student'
        main.PORTAL_MODE = "student"
        res_root_s = client.get("/")
        assert res_root_s.status_code == 200
        assert "Student Personal & Academic Details" in res_root_s.text
        res_counsellor_s = client.get("/counsellor")
        assert res_counsellor_s.status_code == 404

        # 2. Test PORTAL_MODE = 'counsellor'
        main.PORTAL_MODE = "counsellor"
        res_root_c = client.get("/")
        assert res_root_c.status_code == 200
        assert "PW Counsellor Station" in res_root_c.text
        res_student_c = client.get("/student")
        assert res_student_c.status_code == 404

    finally:
        main.PORTAL_MODE = orig_mode


def test_counsellor_predictor_topper_matches_and_multi_paper_submission_id():
    """
    Verifies that:
    1. If a student phone has an earlier low-score submission on one paper and a later topper
       submission on another paper, /counsellor/students/{phone} resolves to the topper by
       default AND supports explicit ?submission_id=... selection (never returning 0 predictions).
    2. /api/v1/predictor/quick-estimate supports both RAW (0-100) and GATE (100-1000) modes,
       returning non-zero COAP, CCMT, PSU, and cross-discipline predictions for toppers.
    3. /counsellor UI includes CH/IN branch options, GATE score mode toggle, and submission_id propagation.
    """
    res_login = client.post(
        "/api/v1/counsellor/auth/login",
        json={"passcode": "Councellor@123", "counsellor_name": "Test Counsellor"},
    )
    assert res_login.status_code == 200
    headers = {"Authorization": f"Bearer {res_login.json()['access_token']}"}

    phone = "9876599991"
    # Earlier low score on ME
    low_sub = client.post(
        "/api/v1/submissions",
        json={
            "student_phone": phone,
            "student_name": "Topper Multi Paper",
            "student_category": "GEN",
            "btech_percentage": 85.0,
            "candidate_age": 22,
            "has_valid_ncl": True,
            "paper_code": "ME",
            "session_id": 1,
            "direct_raw_score": 5.0,
            "responses": [],
        },
    )
    assert low_sub.status_code == 200
    low_sub_id = low_sub.json()["submission_id"]

    # Topper score on CS
    top_sub = client.post(
        "/api/v1/submissions",
        json={
            "student_phone": phone,
            "student_name": "Topper Multi Paper",
            "student_category": "GEN",
            "btech_percentage": 85.0,
            "candidate_age": 22,
            "has_valid_ncl": True,
            "paper_code": "CS",
            "session_id": 1,
            "direct_raw_score": 90.0,
            "responses": [],
        },
    )
    assert top_sub.status_code == 200
    top_sub_id = top_sub.json()["submission_id"]
    assert top_sub.json()["gate_score"] >= 820

    # Without submission_id -> prioritizes topper CS submission (never 0 matches from old ME row)
    prof_top = client.get(f"/api/v1/counsellor/students/{phone}", headers=headers)
    assert prof_top.status_code == 200
    d_top = prof_top.json()
    assert d_top["submission_id"] == top_sub_id
    assert d_top["paper_code"] == "CS"
    assert d_top["gate_score"] >= 820
    assert len(d_top["coap_options"]) > 0
    assert len(d_top["ccmt_options"]) > 0
    assert len(d_top["psu_options"]) > 0
    assert len(d_top["interdisciplinary_options"]) > 0

    # With explicit submission_id for low ME row -> fetches exact row
    prof_low = client.get(f"/api/v1/counsellor/students/{phone}?submission_id={low_sub_id}", headers=headers)
    assert prof_low.status_code == 200
    assert prof_low.json()["submission_id"] == low_sub_id
    assert prof_low.json()["paper_code"] == "ME"

    # Quick-estimate GATE score mode for simulator
    sim_res = client.get("/api/v1/predictor/quick-estimate?score=920&score_mode=GATE&paper_code=CS&category=GEN")
    assert sim_res.status_code == 200
    sim_data = sim_res.json()
    assert sim_data["approx_gate_score"] == 920
    assert sim_data["coap_matches_count"] > 0
    assert sim_data["ccmt_matches_count"] > 0
    assert sim_data["psu_matches_count"] > 0
    assert sim_data["interdisciplinary_matches_count"] > 0

    # Verify /counsellor HTML wiring
    html = client.get("/counsellor").text
    assert "sim-score-mode" in html
    assert "handleSimScoreModeChange" in html
    assert "Interdisciplinary & Cross-Branch Options" in html
    assert "s.submission_id" in html
    assert '<option value="CH">' in html
    assert '<option value="IN">' in html

