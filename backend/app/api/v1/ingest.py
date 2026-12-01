"""
Ingestion & Input Channels API:
Handles Digialm response sheet parsing (URL and HTML), bulk CSV/TSV ingestion,
and sample paper template generation for exam-day student input.
"""

from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from backend.app.api.v1.submissions import submit_student_exam_paper
from backend.app.core.auth import verify_counsellor_access
from backend.app.core.sample_questions import get_sample_paper, sync_sample_paper_to_db
from backend.app.db.models import AnswerKeyItemModel, AnswerKeyModel, QuestionModel
from backend.app.db.session import get_db
from backend.app.schemas.submission import (
    BulkCsvImportRequest,
    BulkCsvImportResponse,
    ResponseItemSchema,
    ResponseSheetParseHtmlRequest,
    ResponseSheetParseUrlRequest,
    ResponseSheetSubmitRequest,
    StudentSubmissionCreateSchema,
)
from backend.app.services.bulk_importer import process_bulk_import
from backend.app.services.response_sheet_parser import (
    ParsedResponseSheet,
    fetch_and_parse_response_sheet_url,
    match_parsed_questions_to_canonical,
    parse_tcs_response_sheet,
)

router = APIRouter(prefix="/ingest", tags=["Ingestion & Input Channels"])


def _format_parse_preview(parsed: ParsedResponseSheet) -> Dict[str, Any]:
    type_counts = {"MCQ": 0, "MSQ": 0, "NAT": 0}
    for q in parsed.questions:
        if q.question_type in type_counts:
            type_counts[q.question_type] += 1
    return {
        "status": "success",
        "candidate_name": parsed.candidate_name,
        "roll_number": parsed.roll_number,
        "paper_code": parsed.paper_code,
        "session_id": parsed.session_id,
        "subject_title": parsed.subject_title,
        "test_date": parsed.test_date,
        "test_time": parsed.test_time,
        "total_questions": parsed.total_questions,
        "attempted_count": parsed.attempted_count,
        "skipped_count": parsed.skipped_count,
        "question_type_counts": type_counts,
        "questions": [q.__dict__ for q in parsed.questions],
    }


@router.post("/response-sheet/parse-url")
@router.post("/parse-response-sheet-url")
async def parse_response_sheet_url_endpoint(payload: ResponseSheetParseUrlRequest):
    """
    Parses live TCS iON Digialm response sheet URL without saving,
    returning extracted candidate info and question answers for preview.
    """
    try:
        parsed = await fetch_and_parse_response_sheet_url(payload.url)
        return _format_parse_preview(parsed)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/response-sheet/parse-html")
@router.post("/parse-response-sheet-html")
def parse_response_sheet_html_endpoint(payload: ResponseSheetParseHtmlRequest):
    """
    Parses raw HTML text of a TCS iON response sheet without saving.
    """
    try:
        parsed = parse_tcs_response_sheet(payload.html_content)
        if not parsed.questions:
            raise ValueError("No question panels found in the provided HTML.")
        return _format_parse_preview(parsed)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"HTML parsing error: {str(exc)}")


@router.post("/response-sheet/submit")
@router.post("/submit-response-sheet")
async def submit_response_sheet_endpoint(
    payload: ResponseSheetSubmitRequest, db: Session = Depends(get_db)
):
    """
    All-in-One Digialm Ingestion:
    Parses response sheet from URL or HTML, maps responses to active faculty/official key,
    grades, normalizes, predicts rank, matches colleges/PSUs, and saves to database.
    """
    try:
        if payload.url:
            parsed = await fetch_and_parse_response_sheet_url(payload.url)
        elif payload.html_content:
            parsed = parse_tcs_response_sheet(payload.html_content)
        else:
            raise ValueError("Either 'url' or 'html_content' must be provided.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Response sheet ingestion error: {str(exc)}")

    if not parsed.questions:
        raise HTTPException(
            status_code=400,
            detail="No question panels found in response sheet HTML. Ensure it is a valid TCS iON response sheet.",
        )

    paper_code = parsed.paper_code
    resolved_session_id = payload.session_id or parsed.session_id or 1

    # Check active answer key for this paper; auto-sync official GATE 2026 key if missing
    active_key = (
        db.query(AnswerKeyModel)
        .filter(AnswerKeyModel.paper_code == paper_code, AnswerKeyModel.status == "ACTIVE")
        .order_by(AnswerKeyModel.version.desc())
        .first()
    )

    if not active_key or active_key.key_type == "OFFICIAL_IIT":
        try:
            sync_sample_paper_to_db(db, paper_code, resolved_session_id)
            active_key = (
                db.query(AnswerKeyModel)
                .filter(AnswerKeyModel.paper_code == paper_code, AnswerKeyModel.status == "ACTIVE")
                .order_by(AnswerKeyModel.version.desc())
                .first()
            )
        except ValueError:
            pass

    if not active_key:
        raise HTTPException(
            status_code=400,
            detail=f"No active answer key found for paper {paper_code}. Faculty must publish key v1.",
        )

    # Fetch active key questions (scoped to the resolved session if session-prefixed IDs exist)
    all_key_items = (
        db.query(AnswerKeyItemModel)
        .filter(AnswerKeyItemModel.key_id == active_key.key_id)
        .all()
    )

    # If a full response sheet (>= 30 questions) is submitted while active_key is an incomplete
    # partial/test key (< 65 items), auto-sync and use the official 65-question GATE 2026 key.
    if len(parsed.questions) >= 30 and len(all_key_items) < 65 and active_key.key_type != "OFFICIAL_IIT":
        try:
            sync_sample_paper_to_db(db, paper_code, resolved_session_id)
            official_key = (
                db.query(AnswerKeyModel)
                .filter(
                    AnswerKeyModel.paper_code == paper_code,
                    AnswerKeyModel.key_type == "OFFICIAL_IIT",
                    AnswerKeyModel.status == "ACTIVE",
                )
                .order_by(AnswerKeyModel.version.desc())
                .first()
            )
            if official_key:
                active_key = official_key
            all_key_items = (
                db.query(AnswerKeyItemModel)
                .filter(AnswerKeyItemModel.key_id == active_key.key_id)
                .all()
            )
        except ValueError:
            pass

    session_prefix = f"{paper_code}-S{resolved_session_id}-"
    session_scoped_items = [it for it in all_key_items if it.question_id.startswith(session_prefix)]
    key_items = session_scoped_items if session_scoped_items else all_key_items

    key_qids = {item.question_id for item in key_items}
    q_meta_map = {
        q.question_id: q
        for q in db.query(QuestionModel).filter(QuestionModel.paper_code == paper_code).all()
    }

    parsed_by_qid = {q.question_id: q for q in parsed.questions}
    direct_qid_hits = sum(1 for qid in parsed_by_qid if qid in key_qids)

    # Use canonical question-text & option-deshuffling matcher when grading against OFFICIAL_IIT paper
    canonical_mapped: Dict[str, Dict[str, Any]] = {}
    if direct_qid_hits == 0 and session_scoped_items:
        try:
            canon_paper = get_sample_paper(paper_code, resolved_session_id)
            canonical_mapped = match_parsed_questions_to_canonical(parsed, canon_paper["questions"])
        except Exception:
            canonical_mapped = {}

    # Map parsed responses to question IDs in key
    response_items = []
    for item in key_items:
        qid = item.question_id

        if qid in canonical_mapped:
            cm = canonical_mapped[qid]
            response_items.append(
                ResponseItemSchema(
                    question_id=qid,
                    status=cm["status"],
                    marked_options=cm["marked_options"],
                    nat_value=cm["nat_value"],
                )
            )
            continue

        parsed_q = parsed_by_qid.get(qid)
        if not parsed_q:
            q_meta = q_meta_map.get(qid)
            if q_meta and 1 <= q_meta.question_number <= len(parsed.questions):
                parsed_q = parsed.questions[q_meta.question_number - 1]

        if parsed_q and parsed_q.status == "ATTEMPTED":
            response_items.append(
                ResponseItemSchema(
                    question_id=qid,
                    status="ATTEMPTED",
                    marked_options=parsed_q.chosen_options,
                    nat_value=parsed_q.given_answer,
                )
            )
        else:
            response_items.append(
                ResponseItemSchema(
                    question_id=qid,
                    status="SKIPPED",
                    marked_options=None,
                    nat_value=None,
                )
            )

    candidate_name = (
        payload.student_name
        if payload.student_name and payload.student_name.strip() and payload.student_name.strip() != "Student Candidate"
        else parsed.candidate_name
    ) or "GATE Candidate"

    sub_schema = StudentSubmissionCreateSchema(
        student_phone=payload.student_phone,
        student_name=candidate_name,
        student_email=payload.student_email,
        student_category=payload.student_category,
        btech_percentage=payload.btech_percentage,
        candidate_age=payload.candidate_age,
        has_valid_ncl=payload.has_valid_ncl,
        pw_batch_id=payload.pw_batch_id or f"Digialm_{parsed.roll_number}",
        paper_code=paper_code,
        session_id=resolved_session_id,
        responses=response_items,
    )

    result = submit_student_exam_paper(sub_schema, db)
    result["parsed_meta"] = {
        "roll_number": parsed.roll_number,
        "test_date": parsed.test_date,
        "test_time": parsed.test_time,
        "detected_session_id": resolved_session_id,
        "total_questions": parsed.total_questions,
        "attempted_count": parsed.attempted_count,
        "skipped_count": parsed.skipped_count,
    }
    return result


@router.post("/bulk-csv", response_model=BulkCsvImportResponse)
def bulk_csv_import_endpoint(
    payload: BulkCsvImportRequest,
    db: Session = Depends(get_db),
    _auth: str = Depends(verify_counsellor_access),  # SECURITY: auth required for bulk write
):
    """
    Offline Counselling Drive Bulk Ingestion:
    Processes CSV or TSV of student records, grades or scores them, and categorizes leads.
    Requires counsellor authentication to prevent unauthenticated mass data injection.
    """
    # SECURITY: enforce payload size limit (5 MB = ~50 k student rows)
    _MAX_CSV_BYTES = 5 * 1024 * 1024
    if len(payload.csv_content.encode("utf-8")) > _MAX_CSV_BYTES:
        raise HTTPException(status_code=413, detail="CSV payload exceeds 5 MB limit.")
    try:
        res = process_bulk_import(payload.csv_content, db)
        if res.successful_count > 0:
            from backend.app.core.realtime import notify_analytics_update
            notify_analytics_update()
        return BulkCsvImportResponse(
            total_rows=res.total_rows,
            successful_count=res.successful_count,
            failed_count=res.failed_count,
            errors=res.errors,
            lead_distribution=res.lead_distribution,
            successful_phones=res.successful_phones,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Bulk import failed: {str(exc)}")


@router.get("/sample-paper/{paper_code}")
def get_sample_exam_paper(
    paper_code: str,
    session_id: int = Query(1, ge=1, le=2, description="Session / Shift ID (1 or 2)"),
    db: Session = Depends(get_db)
):
    """
    Generates the 65-question GATE paper blueprint for exam-day interactive form.
    Returns authentic, discipline-tailored questions with section breakdown, formulas,
    realistic MCQ/MSQ options, and NAT parameters for the selected branch and session.
    Automatically syncs questions and faculty answer key to database.
    """
    clean_paper = paper_code.upper().strip()
    return sync_sample_paper_to_db(db, clean_paper, session_id)
