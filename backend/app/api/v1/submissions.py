from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
import numpy as np
from sqlalchemy.orm import Session
from backend.app.core.grader import QuestionRule, StudentAnswer, grade_paper
from backend.app.core.matcher import match_options_for_student
from backend.app.core.normalizer import normalize_gate_score
from backend.app.core.rank_spline import MonotonicRankEngine
from backend.app.core.realtime import notify_analytics_update
from backend.app.core.sample_questions import ensure_official_key_in_db, get_nat_ranges_map
from backend.app.core.knowledge_base import (
    get_branch_matrix,
    get_ccmt_cutoffs,
    get_coap_cutoffs,
    get_psu_cutoffs,
)
from backend.app.db.models import (
    AnswerKeyItemModel,
    AnswerKeyModel,
    EvaluationResultModel,
    PaperModel,
    QuestionModel,
    StudentResponseModel,
    StudentSubmissionModel,
)
from backend.app.db.session import get_db
from backend.app.schemas.submission import StudentSubmissionCreateSchema

router = APIRouter(prefix="/submissions", tags=["Student Submissions"])


def get_live_sessions_scores(paper_code: str, db: Session) -> dict:
    """
    Fetches all active candidate raw scores grouped by shift/session
    for live dynamic multi-session normalization on exam day.
    """
    rows = (
        db.query(StudentSubmissionModel.session_id, EvaluationResultModel.raw_score_total)
        .join(EvaluationResultModel, StudentSubmissionModel.submission_id == EvaluationResultModel.submission_id)
        .filter(StudentSubmissionModel.paper_code == paper_code.upper().strip(), StudentSubmissionModel.is_active == True)
        .all()
    )
    res = {}
    for s_id, score in rows:
        res.setdefault(s_id, []).append(score)
    return res


@router.post("")
def submit_student_exam_paper(
    payload: StudentSubmissionCreateSchema, db: Session = Depends(get_db)
):
    """
    Primary Exam Day Endpoint:
    Receives student marked paper, auto-evaluates against active faculty key,
    computes scores, predicted rank, and college/PSU matches.
    """
    clean_paper = payload.paper_code.upper().strip()

    # Check active key
    active_key = (
        db.query(AnswerKeyModel)
        .filter(AnswerKeyModel.paper_code == clean_paper, AnswerKeyModel.status == "ACTIVE")
        .order_by(AnswerKeyModel.version.desc())
        .first()
    )

    if not active_key:
        from backend.app.core.sample_questions import sync_sample_paper_to_db
        sync_sample_paper_to_db(db, clean_paper, payload.session_id or 1)
        active_key = (
            db.query(AnswerKeyModel)
            .filter(AnswerKeyModel.paper_code == clean_paper, AnswerKeyModel.status == "ACTIVE")
            .order_by(AnswerKeyModel.version.desc())
            .first()
        )

    if not active_key:
        raise HTTPException(
            status_code=400,
            detail=f"No active answer key available for {clean_paper}. Faculty must publish key v1.",
        )

    # Deactivate any previous submissions for this student on this paper (idempotent upsert)
    db.query(StudentSubmissionModel).filter(
        StudentSubmissionModel.student_phone == payload.student_phone,
        StudentSubmissionModel.paper_code == clean_paper,
    ).update({"is_active": False})

    # Create submission record
    submission = StudentSubmissionModel(
        student_phone=payload.student_phone,
        student_name=payload.student_name,
        student_email=payload.student_email,
        student_category=payload.student_category,
        btech_percentage=payload.btech_percentage,
        candidate_age=payload.candidate_age,
        has_valid_ncl=payload.has_valid_ncl,
        pw_batch_id=payload.pw_batch_id,
        paper_code=clean_paper,
        session_id=payload.session_id,
        is_active=True,
    )
    db.add(submission)
    db.flush()

    # Mode A: Direct Raw Score Mode (Bypass OMR bubbling)
    if payload.direct_raw_score is not None:
        raw_score = float(payload.direct_raw_score)
        live_scores = get_live_sessions_scores(clean_paper, db)
        live_scores.setdefault(payload.session_id, []).append(raw_score)

        norm_result = normalize_gate_score(
            paper_code=clean_paper,
            session_id=payload.session_id,
            raw_score=raw_score,
            all_sessions_scores=live_scores,
        )

        # Compute shift live mean for difficulty drift if enough sample size exists
        session_scores = live_scores.get(payload.session_id, [])
        live_mean = float(np.mean(session_scores)) if len(session_scores) >= 30 else None

        rank_engine = MonotonicRankEngine(clean_paper)
        rank_pred = rank_engine.predict_rank(
            norm_result.normalized_marks,
            live_mean=live_mean,
            sample_size=len(session_scores),
        )

        rec_summary = match_options_for_student(
            gate_score=norm_result.gate_score,
            predicted_air=rank_pred.predicted_air,
            paper_code=clean_paper,
            category=payload.student_category,
            btech_percentage=payload.btech_percentage,
            candidate_age=payload.candidate_age,
            has_valid_ncl=payload.has_valid_ncl,
            historical_coap_data=get_coap_cutoffs(),
            historical_ccmt_data=get_ccmt_cutoffs(),
            historical_psu_data=get_psu_cutoffs(),
            branch_matrix_data=get_branch_matrix(),
        )

        eval_model = EvaluationResultModel(
            submission_id=submission.submission_id,
            key_id=active_key.key_id if active_key else None,
            raw_score_total=raw_score,
            raw_score_aptitude=0.0,
            raw_score_core=0.0,
            marks_lost_to_negatives=0.0,
            correct_count=0,
            incorrect_count=0,
            unattempted_count=0,
            normalized_marks=norm_result.normalized_marks,
            gate_score=norm_result.gate_score,
            predicted_air=rank_pred.predicted_air,
            air_range_min=rank_pred.air_range_min,
            air_range_max=rank_pred.air_range_max,
            lead_classification=rec_summary.lead_classification,
        )
        db.add(eval_model)
        db.commit()
        notify_analytics_update()

        return {
            "status": "success",
            "submission_id": submission.submission_id,
            "student_name": payload.student_name,
            "student_phone": payload.student_phone,
            "paper_code": clean_paper,
            "session_id": payload.session_id,
            "category": payload.student_category,
            "key_version": active_key.version if active_key else 1,
            "key_type": active_key.key_type if active_key else "DIRECT_SCORE",
            "raw_score": raw_score,
            "raw_score_total": raw_score,
            "raw_score_aptitude": 0.0,
            "raw_score_core": 0.0,
            "marks_lost_to_negatives": 0.0,
            "correct_count": 0,
            "incorrect_count": 0,
            "unattempted_count": 0,
            "normalized_marks": norm_result.normalized_marks,
            "gate_score": norm_result.gate_score,
            "predicted_air": rank_pred.predicted_air,
            "air_range": f"{rank_pred.air_range_min} - {rank_pred.air_range_max}",
            "lead_classification": rec_summary.lead_classification,
            "prediction_transparency": {
                "evaluation_mode": "DIRECT_SCORE",
                "is_multi_session": norm_result.is_multi_session,
                "sample_size_used": norm_result.sample_size_used,
                "session_mean": round(norm_result.session_mean, 2),
                "session_std": round(norm_result.session_std, 2),
                "drift_factor": rank_pred.drift_factor,
                "confidence_level": rank_pred.confidence_level,
                "target_year": rank_pred.target_year,
                "key_source": "Direct Raw Score (User Provided)",
                "cutoff_methodology": "Weighted Moving Average (50% 2026 + 30% 2025 + 20% 2024)",
            },
            "coap_options": [o.__dict__ for o in rec_summary.coap_options],
            "ccmt_options": [o.__dict__ for o in rec_summary.ccmt_options],
            "psu_options": [o.__dict__ for o in rec_summary.psu_options],
            "interdisciplinary_options": [o.__dict__ for o in rec_summary.interdisciplinary_options],
            "coap_matches": [o.__dict__ for o in rec_summary.coap_options],
            "ccmt_matches": [o.__dict__ for o in rec_summary.ccmt_options],
            "psu_matches": [o.__dict__ for o in rec_summary.psu_options],
            "interdisciplinary_matches": [o.__dict__ for o in rec_summary.interdisciplinary_options],
            "ambitious": [o.__dict__ for o in rec_summary.coap_options + rec_summary.ccmt_options if o.match_tier == "AMBITIOUS"],
            "target": [o.__dict__ for o in rec_summary.coap_options + rec_summary.ccmt_options if o.match_tier == "TARGET"],
            "safe": [o.__dict__ for o in rec_summary.coap_options + rec_summary.ccmt_options if o.match_tier == "SAFE"],
        }

    # Mode B: Digital OMR Response Sheet Mode
    # Deduplicate student responses by question_id (preserving latest)
    deduped_responses = {}
    for resp in (payload.responses or []):
        deduped_responses[resp.question_id] = resp

    # Build question rules from active key
    key_items = db.query(AnswerKeyItemModel).filter(AnswerKeyItemModel.key_id == active_key.key_id).all()

    # Ensure all question IDs exist in QuestionModel to satisfy foreign keys
    existing_qids = {
        q[0] for q in db.query(QuestionModel.question_id).all()
    }
    missing_qids = set(deduped_responses.keys()) - existing_qids
    if missing_qids:
        from backend.app.core.sample_questions import sync_sample_paper_to_db
        sync_sample_paper_to_db(db, clean_paper, payload.session_id or 1)
        existing_qids = {
            q[0] for q in db.query(QuestionModel.question_id).all()
        }
        still_missing = missing_qids - existing_qids
        if still_missing:
            for idx, mqid in enumerate(still_missing, start=1):
                key_it = next((it for it in key_items if it.question_id == mqid), None)
                q_type = "NAT" if (key_it and key_it.nat_min is not None) else "MCQ"
                new_q = QuestionModel(
                    question_id=mqid,
                    paper_code=clean_paper,
                    question_number=idx,
                    section="CORE",
                    question_type=q_type,
                    marks_correct=1.0,
                    marks_negative=0.0 if q_type in ["MSQ", "NAT"] else 0.33,
                    subject_tag="Exam Paper",
                )
                db.add(new_q)
            db.flush()

    # Store individual student responses
    for qid, resp in deduped_responses.items():
        r_model = StudentResponseModel(
            submission_id=submission.submission_id,
            question_id=qid,
            status=resp.status,
            student_options_json=json.dumps(resp.marked_options) if resp.marked_options else None,
            student_nat_value=resp.nat_value,
        )
        db.add(r_model)

    # Build question rules from active key (scoped to session if session-prefixed IDs exist)
    key_items = db.query(AnswerKeyItemModel).filter(AnswerKeyItemModel.key_id == active_key.key_id).all()
    session_prefix = f"{clean_paper}-S{payload.session_id}-"
    session_key_items = [it for it in key_items if it.question_id.startswith(session_prefix)]
    uses_official_qids = any(qid.startswith(session_prefix) for qid in deduped_responses)
    if len(deduped_responses) >= 30 and len(session_key_items) < 65 and uses_official_qids:
        try:
            active_key = ensure_official_key_in_db(db, clean_paper, payload.session_id)
            key_items = db.query(AnswerKeyItemModel).filter(AnswerKeyItemModel.key_id == active_key.key_id).all()
            session_key_items = [it for it in key_items if it.question_id.startswith(session_prefix)]
        except ValueError:
            pass
    if session_key_items:
        key_items = session_key_items
    q_map = {q.question_id: q for q in db.query(QuestionModel).filter(QuestionModel.paper_code == clean_paper).all()}
    nat_ranges_map = get_nat_ranges_map(clean_paper, payload.session_id) if active_key.key_type == "OFFICIAL_IIT" else {}

    rules = []
    for item in key_items:
        q_meta = q_map.get(item.question_id)
        if item.nat_min is not None or item.nat_max is not None:
            q_type = "NAT"
        elif q_meta:
            q_type = q_meta.question_type
        else:
            q_type = "MCQ"
        section = q_meta.section if q_meta else "CORE"
        marks_corr = Fraction(2, 1) if (q_meta and q_meta.marks_correct == 2.0) else Fraction(1, 1)
        marks_neg = Fraction(2, 3) if marks_corr == 2 else Fraction(1, 3)

        valid_mcq = []
        valid_msq = []
        if item.valid_options_json:
            parsed = json.loads(item.valid_options_json)
            if q_type == "MCQ":
                valid_mcq = [opt[0] for opt in parsed if opt]
            elif q_type == "MSQ":
                valid_msq = [{str(o) for o in opt_set} for opt_set in parsed]

        rules.append(
            QuestionRule(
                question_id=item.question_id,
                question_number=q_meta.question_number if q_meta else 1,
                question_type=q_type,
                section=section,
                marks_correct=marks_corr,
                marks_negative=Fraction(0, 1) if q_type in ["MSQ", "NAT"] else marks_neg,
                is_mta=item.is_mta,
                valid_mcq_options=valid_mcq,
                valid_msq_sets=valid_msq,
                nat_min=Decimal(str(item.nat_min)) if item.nat_min is not None else None,
                nat_max=Decimal(str(item.nat_max)) if item.nat_max is not None else None,
                nat_ranges=nat_ranges_map.get(item.question_id),
            )
        )

    # Convert student responses to grader format
    student_answers = [
        StudentAnswer(
            question_id=r.question_id,
            status=r.status,
            marked_options=r.marked_options,
            nat_value=r.nat_value,
        )
        for r in deduped_responses.values()
    ]

    # Evaluate paper
    summary = grade_paper(rules, student_answers)

    # Build human-readable key display map for auditable student scorecard
    key_display_map = {}
    for item in key_items:
        if item.is_mta:
            key_display_map[item.question_id] = "MTA (Marks to All)"
        elif item.valid_options_json:
            try:
                parsed = json.loads(item.valid_options_json)
                if parsed and isinstance(parsed, list):
                    if isinstance(parsed[0], list):
                        key_display_map[item.question_id] = " or ".join([", ".join(opt_set) for opt_set in parsed])
                    else:
                        key_display_map[item.question_id] = ", ".join(parsed)
            except Exception:
                key_display_map[item.question_id] = str(item.valid_options_json)
        elif nat_ranges_map.get(item.question_id):
            key_display_map[item.question_id] = " OR ".join(
                f"{lo}" if lo == hi else f"{lo} to {hi}" for lo, hi in nat_ranges_map[item.question_id]
            )
        elif item.nat_min is not None and item.nat_max is not None:
            if item.nat_min == item.nat_max:
                key_display_map[item.question_id] = f"{item.nat_min}"
            else:
                key_display_map[item.question_id] = f"{item.nat_min} to {item.nat_max}"
        else:
            key_display_map[item.question_id] = "--"

    # Build question breakdown
    question_breakdown = []
    for qr in summary.question_results:
        q_meta = q_map.get(qr.question_id)
        resp = deduped_responses.get(qr.question_id)
        student_ans = "--"
        if resp:
            if resp.marked_options:
                student_ans = ", ".join(resp.marked_options)
            elif resp.nat_value:
                student_ans = str(resp.nat_value)

        question_breakdown.append({
            "question_number": qr.question_number,
            "question_id": qr.question_id,
            "question_type": qr.question_type,
            "section": qr.section,
            "subject_tag": q_meta.subject_tag if q_meta and q_meta.subject_tag else "Core Engineering",
            "is_attempted": qr.is_attempted,
            "is_correct": qr.is_correct,
            "is_negative": qr.is_negative,
            "is_mta": qr.is_mta,
            "marks_awarded": float(qr.marks_awarded),
            "marks_lost": float(qr.marks_lost),
            "max_marks": float(q_meta.marks_correct) if q_meta else (2.0 if (qr.marks_awarded > 1.0 or qr.marks_lost > 0.5) else 1.0),
            "student_answer": student_ans,
            "official_key": key_display_map.get(qr.question_id, "--"),
        })
    question_breakdown.sort(key=lambda item: item["question_number"])

    # Fetch live session scores from DB to dynamically calculate shift stats
    live_scores = get_live_sessions_scores(clean_paper, db)
    live_scores.setdefault(payload.session_id, []).append(summary.total_raw_score)

    # Normalization & GATE score calculation
    norm_result = normalize_gate_score(
        paper_code=clean_paper,
        session_id=payload.session_id,
        raw_score=summary.total_raw_score,
        all_sessions_scores=live_scores,
    )

    # Predict rank via PCHIP spline with live shift drift calibration
    session_scores = live_scores.get(payload.session_id, [])
    live_mean = float(np.mean(session_scores)) if len(session_scores) >= 30 else None
    rank_engine = MonotonicRankEngine(clean_paper)
    rank_pred = rank_engine.predict_rank(
        norm_result.normalized_marks,
        live_mean=live_mean,
        sample_size=len(session_scores),
    )

    # Match colleges & PSUs
    rec_summary = match_options_for_student(
        gate_score=norm_result.gate_score,
        predicted_air=rank_pred.predicted_air,
        paper_code=clean_paper,
        category=payload.student_category,
        btech_percentage=payload.btech_percentage,
        candidate_age=payload.candidate_age,
        has_valid_ncl=payload.has_valid_ncl,
        historical_coap_data=get_coap_cutoffs(),
        historical_ccmt_data=get_ccmt_cutoffs(),
        historical_psu_data=get_psu_cutoffs(),
        branch_matrix_data=get_branch_matrix(),
    )

    # Store Evaluation Result in DB
    eval_model = EvaluationResultModel(
        submission_id=submission.submission_id,
        key_id=active_key.key_id,
        raw_score_total=summary.total_raw_score,
        raw_score_aptitude=summary.aptitude_score,
        raw_score_core=summary.core_score,
        marks_lost_to_negatives=summary.marks_lost_to_negatives,
        correct_count=summary.correct_count,
        incorrect_count=summary.incorrect_count,
        unattempted_count=summary.unattempted_count,
        normalized_marks=norm_result.normalized_marks,
        gate_score=norm_result.gate_score,
        predicted_air=rank_pred.predicted_air,
        air_range_min=rank_pred.air_range_min,
        air_range_max=rank_pred.air_range_max,
        lead_classification=rec_summary.lead_classification,
    )
    db.add(eval_model)
    db.commit()
    notify_analytics_update()

    return {
        "status": "success",
        "submission_id": submission.submission_id,
        "student_name": payload.student_name,
        "student_phone": payload.student_phone,
        "paper_code": clean_paper,
        "session_id": payload.session_id,
        "category": payload.student_category,
        "key_version": active_key.version,
        "key_type": active_key.key_type,
        "raw_score": summary.total_raw_score,
        "raw_score_total": summary.total_raw_score,
        "raw_score_aptitude": summary.aptitude_score,
        "raw_score_core": summary.core_score,
        "marks_lost_to_negatives": summary.marks_lost_to_negatives,
        "correct_count": summary.correct_count,
        "incorrect_count": summary.incorrect_count,
        "unattempted_count": summary.unattempted_count,
        "normalized_marks": norm_result.normalized_marks,
        "gate_score": norm_result.gate_score,
        "predicted_air": rank_pred.predicted_air,
        "air_range": f"{rank_pred.air_range_min} - {rank_pred.air_range_max}",
        "lead_classification": rec_summary.lead_classification,
        "prediction_transparency": {
            "evaluation_mode": "OMR_OR_DIGIALM",
            "is_multi_session": norm_result.is_multi_session,
            "sample_size_used": norm_result.sample_size_used,
            "session_mean": round(norm_result.session_mean, 2),
            "session_std": round(norm_result.session_std, 2),
            "drift_factor": rank_pred.drift_factor,
            "confidence_level": rank_pred.confidence_level,
            "target_year": rank_pred.target_year,
            "key_source": f"{active_key.key_type} (v{active_key.version})",
            "cutoff_methodology": "Weighted Moving Average (50% 2026 + 30% 2025 + 20% 2024)",
        },
        "coap_options": [o.__dict__ for o in rec_summary.coap_options],
        "ccmt_options": [o.__dict__ for o in rec_summary.ccmt_options],
        "psu_options": [o.__dict__ for o in rec_summary.psu_options],
        "interdisciplinary_options": [o.__dict__ for o in rec_summary.interdisciplinary_options],
        "coap_matches": [o.__dict__ for o in rec_summary.coap_options],
        "ccmt_matches": [o.__dict__ for o in rec_summary.ccmt_options],
        "psu_matches": [o.__dict__ for o in rec_summary.psu_options],
        "interdisciplinary_matches": [o.__dict__ for o in rec_summary.interdisciplinary_options],
        "ambitious": [o.__dict__ for o in rec_summary.coap_options + rec_summary.ccmt_options if o.match_tier == "AMBITIOUS"],
        "target": [o.__dict__ for o in rec_summary.coap_options + rec_summary.ccmt_options if o.match_tier == "TARGET"],
        "safe": [o.__dict__ for o in rec_summary.coap_options + rec_summary.ccmt_options if o.match_tier == "SAFE"],
        "question_breakdown": question_breakdown,
    }
