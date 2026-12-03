import asyncio
import csv
import io
import json
import urllib.parse
from datetime import datetime, timezone
from typing import Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.app.core.auth import (
    COUNSELLOR_PASSWORD,
    check_passcode,
    generate_session_token,
    verify_counsellor_access,
)
from backend.app.core.realtime import broadcaster, notify_analytics_update
from backend.app.core.knowledge_base import (
    get_branch_matrix,
    get_ccmt_cutoffs,
    get_coap_cutoffs,
    get_psu_cutoffs,
)
from backend.app.core.matcher import match_options_for_student
from backend.app.db.models import (
    CounsellorCallLogModel,
    EvaluationResultModel,
    StudentSubmissionModel,
)
from backend.app.db.session import SessionLocal, get_db
from backend.app.schemas.counsellor import (
    CallLogCreateSchema,
    CallLogResponseSchema,
    LeadSummaryAnalyticsSchema,
)
from backend.app.services.report_generator import generate_student_diagnostic_pdf

router = APIRouter(prefix="/counsellor", tags=["Counsellor Operations"])


def _safe_filename(value: str) -> str:
    """Strip characters that could escape a Content-Disposition header."""
    import re
    return re.sub(r'[^\w\-]', '_', value)


class CounsellorLoginSchema(BaseModel):
    passcode: str
    counsellor_name: Optional[str] = "PW Counsellor"


@router.post("/auth/login")
def counsellor_login(payload: CounsellorLoginSchema, request: Request):
    """
    Authenticates counsellor with passcode (default: 'Counsellor@123' or 'Councellor@123')
    and returns a signed session token.
    """
    if not check_passcode(payload.passcode):
        raise HTTPException(
            status_code=401,
            detail="Invalid counsellor passcode. Access denied. Default passcode: Counsellor@123",
        )
    name = (payload.counsellor_name or "PW Counsellor").strip()
    token = generate_session_token(name)
    response = JSONResponse(
        content={
            "status": "authenticated",
            "access_token": token,
            "token_type": "bearer",
            "counsellor_name": name,
        }
    )
    import os
    is_https = request.url.scheme == "https" and os.getenv("ENVIRONMENT") == "production"
    response.set_cookie(
        key="counsellor_token",
        value=token,
        max_age=86400 * 7,
        httponly=True,
        secure=is_https,
        samesite="lax" if not is_https else "strict",
    )
    return response


@router.get("/auth/verify")
def verify_session(_auth: str = Depends(verify_counsellor_access)):
    """
    Verifies that the current counsellor session token or passcode is valid.
    """
    return {"status": "authenticated", "valid": True}


@router.post("/seed-data")
def seed_demo_leads(
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Populates sample student leads, evaluations, and past call logs.
    """
    from backend.app.db.seed import seed_database
    count = seed_database(db, force=True)
    return {"status": "success", "message": f"Successfully populated {count} sample student leads", "count": count}


@router.post("/clear-mock-data")
def clear_mock_data(
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Clears all student submissions, evaluation results, call logs, and legacy
    paper/key rows so the system starts clean with real GATE 2026 data only.
    """
    from backend.app.db.models import (
        AnswerKeyItemModel,
        AnswerKeyModel,
        PaperModel,
        QuestionModel,
        StudentResponseModel,
    )

    deleted_calls = db.query(CounsellorCallLogModel).delete()
    deleted_evals = db.query(EvaluationResultModel).delete()
    db.query(StudentResponseModel).delete()
    deleted_subs = db.query(StudentSubmissionModel).delete()
    db.query(AnswerKeyItemModel).delete()
    db.query(AnswerKeyModel).delete()
    db.query(QuestionModel).delete()
    db.query(PaperModel).delete()
    db.commit()
    notify_analytics_update()
    return {
        "status": "success",
        "message": f"Cleared {deleted_subs} student leads, {deleted_evals} evaluations, {deleted_calls} call logs, and reset papers/keys to GATE 2026.",
        "deleted_submissions": deleted_subs,
    }


@router.get("/students")
def list_students(
    search: Optional[str] = Query(None, description="Search by phone, name, or email"),
    lead_classification: Optional[str] = Query(None, description="SUPER_TOPPER, PSU_AND_TOP_IIT, NIT_PROSPECT, NURTURE_REPEATER"),
    lead_priority: Optional[str] = Query(None, description="Alias for lead_classification"),
    call_disposition: Optional[str] = Query(None, description="PENDING, INTERESTED_IN_BATCH, COAP_COUNSELLING_BOOKED, etc."),
    paper_code: Optional[str] = Query(None),
    min_negative_lost: Optional[float] = Query(None, description="Filter candidates who lost >= X marks to negatives"),
    high_negatives_only: Optional[bool] = Query(None, description="If true, filter candidates losing >= 8 marks to negatives"),
    max_air: Optional[int] = Query(None, description="Filter candidates with predicted AIR <= max_air"),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Counsellor operations list with live lead prioritization, negative marking,
    and call disposition filtering.
    """
    query = (
        db.query(StudentSubmissionModel, EvaluationResultModel)
        .join(EvaluationResultModel, StudentSubmissionModel.submission_id == EvaluationResultModel.submission_id)
        .filter(StudentSubmissionModel.is_active == True)
    )

    if search:
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            (StudentSubmissionModel.student_phone.like(search_pattern))
            | (StudentSubmissionModel.student_name.ilike(search_pattern))
            | (StudentSubmissionModel.student_email.ilike(search_pattern))
        )

    effective_lead = lead_classification or lead_priority
    if effective_lead:
        query = query.filter(EvaluationResultModel.lead_classification == effective_lead.upper().strip())

    if call_disposition:
        query = query.filter(StudentSubmissionModel.call_disposition == call_disposition.upper().strip())

    if paper_code:
        query = query.filter(StudentSubmissionModel.paper_code == paper_code.upper().strip())

    effective_min_neg = min_negative_lost if min_negative_lost is not None else (8.0 if high_negatives_only else None)
    if effective_min_neg is not None:
        query = query.filter(EvaluationResultModel.marks_lost_to_negatives >= effective_min_neg)

    if max_air is not None:
        query = query.filter(EvaluationResultModel.predicted_air <= max_air)

    query = query.order_by(EvaluationResultModel.gate_score.desc()).limit(limit)
    rows = query.all()

    results = []
    for sub, ev in rows:
        is_direct = (ev.correct_count == 0 and ev.incorrect_count == 0 and ev.unattempted_count == 0)
        results.append(
            {
                "submission_id": sub.submission_id,
                "student_phone": sub.student_phone,
                "student_name": sub.student_name,
                "student_email": sub.student_email,
                "paper_code": sub.paper_code,
                "category": sub.student_category or "GEN",
                "student_category": sub.student_category or "GEN",
                "pw_batch_id": sub.pw_batch_id,
                "submission_mode": "DIRECT_SCORE" if is_direct else "OMR_BUBBLED",
                "raw_score": ev.raw_score_total,
                "marks_lost_to_negatives": ev.marks_lost_to_negatives,
                "gate_score": ev.gate_score,
                "predicted_air": ev.predicted_air,
                "air_range": f"{ev.air_range_min} - {ev.air_range_max}",
                "air_prediction_range": f"{ev.air_range_min} - {ev.air_range_max}",
                "lead_classification": ev.lead_classification or "NORMAL",
                "lead_priority": ev.lead_classification or "NORMAL",
                "call_disposition": sub.call_disposition or "PENDING",
                "last_contacted_at": sub.last_contacted_at.isoformat() if sub.last_contacted_at else None,
                "submitted_at": sub.submitted_at.isoformat(),
            }
        )

    return {"total": len(results), "students": results}


def _fetch_active_student_submission(
    db: Session,
    phone: str,
    submission_id: Optional[str] = None,
):
    """
    Fetches the exact submission requested by submission_id, or falls back to the
    highest-scoring / latest active submission for the given phone number.
    """
    query = (
        db.query(StudentSubmissionModel, EvaluationResultModel)
        .join(EvaluationResultModel, StudentSubmissionModel.submission_id == EvaluationResultModel.submission_id)
        .filter(StudentSubmissionModel.student_phone == phone.strip(), StudentSubmissionModel.is_active == True)
    )
    if submission_id:
        exact = query.filter(StudentSubmissionModel.submission_id == submission_id.strip()).first()
        if exact:
            return exact
    return query.order_by(
        EvaluationResultModel.gate_score.desc(),
        StudentSubmissionModel.submitted_at.desc(),
    ).first()


@router.get("/students/{phone}")
def get_student_counselling_profile(
    phone: str,
    submission_id: Optional[str] = Query(None, description="Specific submission ID when candidate has multiple papers"),
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Full Counsellor Diagnostic Profile:
    Returns student details, marks breakdown, complete choice lists
    (COAP, CCMT, PSUs, and Cross-Discipline options), and past call history.
    """
    row = _fetch_active_student_submission(db, phone, submission_id)

    if not row:
        raise HTTPException(status_code=404, detail=f"No active submission found for phone {phone}")

    sub, ev = row

    # Generate full real-time choice matching using Phase 2 knowledge base
    summary = match_options_for_student(
        gate_score=ev.gate_score,
        predicted_air=ev.predicted_air,
        paper_code=sub.paper_code,
        category=sub.student_category or "GEN",
        btech_percentage=sub.btech_percentage or 70.0,
        candidate_age=sub.candidate_age or 23,
        has_valid_ncl=sub.has_valid_ncl if sub.has_valid_ncl is not None else True,
        include_cross_discipline=True,
        historical_coap_data=get_coap_cutoffs(),
        historical_ccmt_data=get_ccmt_cutoffs(),
        historical_psu_data=get_psu_cutoffs(),
        branch_matrix_data=get_branch_matrix(),
    )

    # Fetch chronological call history
    call_logs = (
        db.query(CounsellorCallLogModel)
        .filter(CounsellorCallLogModel.submission_id == sub.submission_id)
        .order_by(CounsellorCallLogModel.logged_at.desc())
        .all()
    )

    coap_dicts = [o.__dict__ for o in summary.coap_options]
    ccmt_dicts = [o.__dict__ for o in summary.ccmt_options]
    psu_dicts = [o.__dict__ for o in summary.psu_options]
    inter_dicts = [o.__dict__ for o in summary.interdisciplinary_options]

    is_direct = (ev.correct_count == 0 and ev.incorrect_count == 0 and ev.unattempted_count == 0)
    return {
        "submission_id": sub.submission_id,
        "student_phone": sub.student_phone,
        "student_name": sub.student_name,
        "student_email": sub.student_email,
        "category": sub.student_category or "GEN",
        "btech_percentage": sub.btech_percentage,
        "candidate_age": sub.candidate_age,
        "has_valid_ncl": sub.has_valid_ncl,
        "pw_batch_id": sub.pw_batch_id,
        "submission_mode": "DIRECT_SCORE" if is_direct else "OMR_BUBBLED",
        "paper_code": sub.paper_code,
        "call_disposition": sub.call_disposition or "PENDING",
        "last_contacted_at": sub.last_contacted_at.isoformat() if sub.last_contacted_at else None,
        "raw_score_total": ev.raw_score_total,
        "raw_score_aptitude": ev.raw_score_aptitude,
        "raw_score_core": ev.raw_score_core,
        "marks_lost_to_negatives": ev.marks_lost_to_negatives,
        "correct_count": ev.correct_count,
        "incorrect_count": ev.incorrect_count,
        "unattempted_count": ev.unattempted_count,
        "normalized_marks": ev.normalized_marks,
        "gate_score": ev.gate_score,
        "predicted_air": ev.predicted_air,
        "air_range": f"{ev.air_range_min} - {ev.air_range_max}",
        "lead_classification": ev.lead_classification,
        "coap_options": coap_dicts,
        "ccmt_options": ccmt_dicts,
        "psu_options": psu_dicts,
        "interdisciplinary_options": inter_dicts,
        "coap_matches": coap_dicts,
        "ccmt_matches": ccmt_dicts,
        "psu_matches": psu_dicts,
        "interdisciplinary_matches": inter_dicts,
        "call_history": [
            {
                "log_id": log.log_id,
                "counsellor_name": log.counsellor_name,
                "call_disposition": log.call_disposition,
                "notes": log.notes,
                "follow_up_date": log.follow_up_date,
                "logged_at": log.logged_at.isoformat(),
            }
            for log in call_logs
        ],
    }


@router.post("/students/{phone}/call-log", response_model=CallLogResponseSchema)
def log_student_call(
    phone: str,
    payload: CallLogCreateSchema,
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Records a counsellor phone call, updates lead disposition, and sets follow-up reminders.
    """
    clean_phone = phone.strip()
    sub = (
        db.query(StudentSubmissionModel)
        .filter(StudentSubmissionModel.student_phone == clean_phone, StudentSubmissionModel.is_active == True)
        .first()
    )

    if not sub:
        raise HTTPException(status_code=404, detail=f"No active submission found for phone {clean_phone}")

    now_utc = datetime.now(timezone.utc)

    # Create Call Log record
    call_log = CounsellorCallLogModel(
        submission_id=sub.submission_id,
        student_phone=clean_phone,
        counsellor_name=payload.counsellor_name,
        call_disposition=payload.call_disposition,
        notes=payload.notes,
        follow_up_date=payload.follow_up_date,
        logged_at=now_utc,
    )
    db.add(call_log)

    # Update latest status on student submission record
    sub.call_disposition = payload.call_disposition
    sub.last_contacted_at = now_utc

    db.commit()
    db.refresh(call_log)
    notify_analytics_update()

    return CallLogResponseSchema(
        log_id=call_log.log_id,
        submission_id=call_log.submission_id,
        student_phone=call_log.student_phone,
        counsellor_name=call_log.counsellor_name,
        call_disposition=call_log.call_disposition,
        notes=call_log.notes,
        follow_up_date=call_log.follow_up_date,
        logged_at=call_log.logged_at.isoformat(),
    )


@router.get("/students/{phone}/call-history", response_model=List[CallLogResponseSchema])
def get_student_call_history(
    phone: str,
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Returns chronological call logs for a specific candidate phone number.
    """
    clean_phone = phone.strip()
    logs = (
        db.query(CounsellorCallLogModel)
        .filter(CounsellorCallLogModel.student_phone == clean_phone)
        .order_by(CounsellorCallLogModel.logged_at.desc())
        .all()
    )

    return [
        CallLogResponseSchema(
            log_id=log.log_id,
            submission_id=log.submission_id,
            student_phone=log.student_phone,
            counsellor_name=log.counsellor_name,
            call_disposition=log.call_disposition,
            notes=log.notes,
            follow_up_date=log.follow_up_date,
            logged_at=log.logged_at.isoformat(),
        )
        for log in logs
    ]


@router.get("/students/{phone}/telephony-link")
def get_telephony_links(
    phone: str,
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Generates standard click-to-call deep links (tel:, SIP, and WhatsApp)
    with pre-filled diagnostic report text for instant communication.
    """
    clean_phone = phone.strip()
    # Format phone without leading zeroes
    digits = "".join([c for c in clean_phone if c.isdigit()])
    if len(digits) == 10:
        intl_phone = f"91{digits}"
    else:
        intl_phone = digits

    # Generate summary text for WA links
    row = (
        db.query(StudentSubmissionModel, EvaluationResultModel)
        .join(EvaluationResultModel, StudentSubmissionModel.submission_id == EvaluationResultModel.submission_id)
        .filter(StudentSubmissionModel.student_phone == clean_phone, StudentSubmissionModel.is_active == True)
        .first()
    )

    wa_text = "Hello from Physics Wallah Counselling Team!"
    if row:
        sub, ev = row
        wa_text = (
            f"Hello {sub.student_name}! Here is your PW GATE {sub.paper_code} Diagnostic Summary:\n"
            f"• Raw Score: {ev.raw_score_total:.2f} / 100\n"
            f"• Predicted GATE Score: {ev.gate_score} / 1000\n"
            f"• Estimated AIR: {ev.air_range_min} - {ev.air_range_max}\n"
            f"• Priority: {ev.lead_classification}\n"
            f"Our counselling mentor is available to guide your COAP / CCMT choices."
        )

    encoded_text = urllib.parse.quote(wa_text)

    return {
        "student_phone": clean_phone,
        "tel_uri": f"tel:+{intl_phone}",
        "sip_uri": f"sip:{intl_phone}@pw-telephony.local",
        "wa_web_link": f"https://wa.me/{intl_phone}?text={encoded_text}",
        "wa_api_link": f"https://api.whatsapp.com/send?phone={intl_phone}&text={encoded_text}",
    }


def compute_lead_summary_analytics(db: Session) -> LeadSummaryAnalyticsSchema:
    """
    Computes real-time lead analytics metrics across all active candidate submissions.
    """
    rows = (
        db.query(
            EvaluationResultModel.lead_classification,
            EvaluationResultModel.marks_lost_to_negatives,
            StudentSubmissionModel.call_disposition,
        )
        .join(StudentSubmissionModel, StudentSubmissionModel.submission_id == EvaluationResultModel.submission_id)
        .filter(StudentSubmissionModel.is_active == True)
        .all()
    )

    total = len(rows)
    super_topper = 0
    psu_iit = 0
    nit_prospect = 0
    nurture = 0
    high_neg = 0
    total_neg_lost = 0.0
    disp_counts: Dict[str, int] = {}

    for lead_cls, neg_lost, disp in rows:
        lead_cls_clean = (lead_cls or "NURTURE_REPEATER").upper()
        if lead_cls_clean == "SUPER_TOPPER":
            super_topper += 1
        elif lead_cls_clean == "PSU_AND_TOP_IIT":
            psu_iit += 1
        elif lead_cls_clean == "NIT_PROSPECT":
            nit_prospect += 1
        else:
            nurture += 1

        if neg_lost and neg_lost >= 8.0:
            high_neg += 1
        if neg_lost:
            total_neg_lost += neg_lost

        d_key = (disp or "PENDING").upper()
        disp_counts[d_key] = disp_counts.get(d_key, 0) + 1

    avg_neg = round(total_neg_lost / total, 2) if total > 0 else 0.0

    priority_counts = {
        "SUPER_TOPPER": super_topper,
        "PSU_AND_TOP_IIT": psu_iit,
        "NIT_PROSPECT": nit_prospect,
        "NURTURE_REPEATER": nurture,
    }

    return LeadSummaryAnalyticsSchema(
        total_submissions=total,
        super_topper_count=super_topper,
        psu_and_top_iit_count=psu_iit,
        nit_prospect_count=nit_prospect,
        nurture_repeater_count=nurture,
        disposition_counts=disp_counts,
        priority_counts=priority_counts,
        high_negative_marks_count=high_neg,
        high_negative_marks_candidates=high_neg,
        avg_marks_lost_to_negatives=avg_neg,
    )


@router.get("/analytics/lead-summary", response_model=LeadSummaryAnalyticsSchema)
def get_lead_summary_analytics(
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Real-time operational dashboard analytics:
    Lead priority counts, disposition status distribution, and negative marks analysis.
    """
    return compute_lead_summary_analytics(db)


@router.get("/analytics/stream")
async def stream_lead_summary_analytics(
    request: Request,
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Real-time Server-Sent Events (SSE) stream for live counsellor KPI counts.
    Pushes data immediately on connection, whenever changes are detected,
    or on a 3-second heartbeat.
    """
    queue = await broadcaster.subscribe()

    async def event_generator():
        try:
            last_json = None
            while True:
                if await request.is_disconnected():
                    break

                with SessionLocal() as db:
                    analytics = compute_lead_summary_analytics(db)
                    data_dict = analytics.model_dump()
                    json_str = json.dumps(data_dict)

                if json_str != last_json:
                    last_json = json_str
                    yield f"event: update\ndata: {json_str}\n\n"
                else:
                    yield f"event: ping\ndata: {{}}\n\n"

                try:
                    await asyncio.wait_for(queue.get(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
        finally:
            broadcaster.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/export/csv")
def export_students_csv(
    paper_code: Optional[str] = Query(None),
    lead_classification: Optional[str] = Query(None),
    lead_priority: Optional[str] = Query(None),
    call_disposition: Optional[str] = Query(None),
    min_negative_lost: Optional[float] = Query(None),
    high_negatives_only: Optional[bool] = Query(None),
    max_air: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Exports filtered candidate leads to a formatted CSV file for offline calling teams.
    """
    query = (
        db.query(StudentSubmissionModel, EvaluationResultModel)
        .join(EvaluationResultModel, StudentSubmissionModel.submission_id == EvaluationResultModel.submission_id)
        .filter(StudentSubmissionModel.is_active == True)
    )

    if paper_code:
        query = query.filter(StudentSubmissionModel.paper_code == paper_code.upper().strip())
    effective_lead = lead_classification or lead_priority
    if effective_lead:
        query = query.filter(EvaluationResultModel.lead_classification == effective_lead.upper().strip())
    if call_disposition:
        query = query.filter(StudentSubmissionModel.call_disposition == call_disposition.upper().strip())
    effective_min_neg = min_negative_lost if min_negative_lost is not None else (8.0 if high_negatives_only else None)
    if effective_min_neg is not None:
        query = query.filter(EvaluationResultModel.marks_lost_to_negatives >= effective_min_neg)
    if max_air is not None:
        query = query.filter(EvaluationResultModel.predicted_air <= max_air)

    query = query.order_by(EvaluationResultModel.gate_score.desc())
    rows = query.all()

    output = io.StringIO()
    writer = csv.writer(output)

    # Header Row
    writer.writerow([
        "Student Name",
        "Phone",
        "Email",
        "Category",
        "Paper Code",
        "Batch",
        "Raw Score",
        "Marks Lost Negatives",
        "Predicted GATE Score",
        "Estimated AIR",
        "AIR Band Min",
        "AIR Band Max",
        "Lead Classification",
        "Call Disposition",
        "Last Contacted At",
        "Submitted At",
    ])

    for sub, ev in rows:
        writer.writerow([
            sub.student_name,
            sub.student_phone,
            sub.student_email or "",
            sub.student_category,
            sub.paper_code,
            sub.pw_batch_id or "",
            f"{ev.raw_score_total:.2f}",
            f"{ev.marks_lost_to_negatives:.2f}",
            ev.gate_score,
            ev.predicted_air,
            ev.air_range_min,
            ev.air_range_max,
            ev.lead_classification,
            sub.call_disposition or "PENDING",
            sub.last_contacted_at.isoformat() if sub.last_contacted_at else "",
            sub.submitted_at.isoformat(),
        ])

    output.seek(0)
    filename = f"PW_GATE_Leads_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
    # SECURITY: filename is fully controlled (timestamp only) – safe by construction.
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/students/{phone}/whatsapp-summary")
def generate_whatsapp_summary(
    phone: str,
    submission_id: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Generates a 1-click dynamic summary for counsellors to share via WhatsApp,
    featuring candidate diagnostic metrics and their specific Safe/Target colleges.
    """
    row = _fetch_active_student_submission(db, phone, submission_id)

    if not row:
        raise HTTPException(status_code=404, detail="Student submission not found")

    sub, ev = row

    # Live matching
    summary = match_options_for_student(
        gate_score=ev.gate_score,
        predicted_air=ev.predicted_air,
        paper_code=sub.paper_code,
        category=sub.student_category or "GEN",
        btech_percentage=sub.btech_percentage or 70.0,
        candidate_age=sub.candidate_age or 23,
        has_valid_ncl=sub.has_valid_ncl if sub.has_valid_ncl is not None else True,
        include_cross_discipline=True,
        historical_coap_data=get_coap_cutoffs(),
        historical_ccmt_data=get_ccmt_cutoffs(),
        historical_psu_data=get_psu_cutoffs(),
        branch_matrix_data=get_branch_matrix(),
    )

    # Format top choices
    safe_coap = [f"{o.institution_name} ({o.program_name})" for o in summary.coap_options if o.match_tier == "SAFE"][:2]
    target_coap = [f"{o.institution_name} ({o.program_name})" for o in summary.coap_options if o.match_tier == "TARGET"][:2]
    safe_ccmt = [f"{o.institution_name} ({o.program_name})" for o in summary.ccmt_options if o.match_tier == "SAFE"][:2]
    psu_eligible = [f"{p.psu_name} ({p.post_name})" for p in summary.psu_options if p.is_eligible][:2]
    interdisc = [f"{o.institution_name} ({o.program_name})" for o in summary.interdisciplinary_options][:2]

    msg = (
        f"🎯 *PW GATE Academic & Counselling Diagnostic*\n\n"
        f"👤 *Candidate:* {sub.student_name}\n"
        f"📱 *Phone:* {sub.student_phone}\n"
        f"📚 *Branch:* GATE {sub.paper_code} | *Category:* {sub.student_category}\n\n"
        f"📊 *Performance Summary:*\n"
        f"• Raw Score: {ev.raw_score_total:.2f} / 100\n"
        f"• Marks Lost to Negatives: -{ev.marks_lost_to_negatives:.2f}\n"
        f"• Predicted GATE Score: {ev.gate_score} / 1000\n"
        f"• Estimated AIR Band: {ev.air_range_min} - {ev.air_range_max}\n"
        f"• Lead Priority: *{ev.lead_classification}*\n\n"
        f"🏛️ *Top Matching Recommendations:*\n"
    )

    if safe_coap:
        msg += f"• *Safe (IITs/COAP):* {', '.join(safe_coap)}\n"
    if target_coap:
        msg += f"• *Target (IITs/COAP):* {', '.join(target_coap)}\n"
    if psu_eligible:
        msg += f"• *PSU Shortlist Chance:* {', '.join(psu_eligible)}\n"
    if safe_ccmt:
        msg += f"• *Safe (NITs/CCMT):* {', '.join(safe_ccmt)}\n"
    if interdisc:
        msg += f"• *Cross-Discipline:* {', '.join(interdisc)}\n"

    if not safe_coap and not target_coap and not safe_ccmt:
        msg += "• *Target Batches:* Advise reviewing negative marks; strong candidate for PW rank-improvement batches.\n"

    msg += "\n_Powered by Physics Wallah In-House Counselling Operations Engine_"

    return {"phone": sub.student_phone, "whatsapp_text": msg}


@router.get("/students/{phone}/pdf")
def download_student_diagnostic_pdf(
    phone: str,
    submission_id: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),
):
    """
    Generates and streams a 1-page PW-branded Student Diagnostic PDF scorecard
    for counselling sessions and direct candidate delivery.
    """
    row = _fetch_active_student_submission(db, phone, submission_id)

    if not row:
        raise HTTPException(status_code=404, detail="Student submission not found")

    sub, ev = row

    summary = match_options_for_student(
        gate_score=ev.gate_score,
        predicted_air=ev.predicted_air,
        paper_code=sub.paper_code,
        category=sub.student_category or "GEN",
        btech_percentage=sub.btech_percentage or 70.0,
        candidate_age=sub.candidate_age or 23,
        has_valid_ncl=sub.has_valid_ncl if sub.has_valid_ncl is not None else True,
        include_cross_discipline=True,
        historical_coap_data=get_coap_cutoffs(),
        historical_ccmt_data=get_ccmt_cutoffs(),
        historical_psu_data=get_psu_cutoffs(),
        branch_matrix_data=get_branch_matrix(),
    )

    student_dict = {
        "name": sub.student_name,
        "phone": sub.student_phone,
        "email": sub.student_email,
        "category": sub.student_category,
        "paper_code": sub.paper_code,
        "batch": sub.pw_batch_id or "PW Student",
        "has_valid_ncl": sub.has_valid_ncl,
    }

    eval_dict = {
        "raw_score_total": ev.raw_score_total,
        "raw_score_aptitude": ev.raw_score_aptitude,
        "raw_score_core": ev.raw_score_core,
        "marks_lost_to_negatives": ev.marks_lost_to_negatives,
        "gate_score": ev.gate_score,
        "predicted_air": ev.predicted_air,
        "air_range": f"{ev.air_range_min} - {ev.air_range_max}",
        "lead_classification": ev.lead_classification,
    }

    matches_dict = {
        "coap_options": [o.__dict__ for o in summary.coap_options],
        "ccmt_options": [o.__dict__ for o in summary.ccmt_options],
        "psu_options": [o.__dict__ for o in summary.psu_options],
        "interdisciplinary_options": [o.__dict__ for o in summary.interdisciplinary_options],
    }

    pdf_buffer = generate_student_diagnostic_pdf(student_dict, eval_dict, matches_dict)

    return StreamingResponse(
        pdf_buffer,
        media_type="application/pdf",
        # SECURITY: strip non-alphanumeric chars from phone before embedding in header
        headers={"Content-Disposition": f'attachment; filename="PW_GATE_Diagnostic_{_safe_filename(phone)}.pdf"'},
    )
