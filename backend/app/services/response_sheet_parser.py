"""
TCS iON Digialm Response Sheet Parser for GATE:
Extracts candidate information, question numbers, question IDs,
question types (MCQ/MSQ/NAT), chosen options, and entered numerical values
from candidate response sheets.
"""

import ipaddress
import re
import socket
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from bs4 import BeautifulSoup
import httpx


@dataclass
class ParsedQuestion:
    question_number: int
    question_id: str
    question_type: str  # MCQ, MSQ, NAT
    status: str  # ATTEMPTED, SKIPPED
    chosen_options: Optional[List[str]] = None  # e.g., ["A"], ["A", "C"]
    given_answer: Optional[str] = None  # for NAT, e.g., "24.5"
    raw_status: Optional[str] = None  # e.g., "Answered", "Not Answered", "Marked For Review"
    option_ids: Dict[str, str] = field(default_factory=dict)  # {"A": "8232511201", ...}
    section_name: Optional[str] = None
    question_number_in_section: Optional[int] = None
    question_text: str = ""
    option_texts: Dict[str, str] = field(default_factory=dict)
    canonical_qnum_hint: Optional[int] = None
    option_canonical_map: Dict[str, str] = field(default_factory=dict)


@dataclass
class ParsedResponseSheet:
    candidate_name: str
    roll_number: str
    test_date: str
    test_time: str
    subject_title: str
    paper_code: str
    total_questions: int
    attempted_count: int
    skipped_count: int
    questions: List[ParsedQuestion]
    session_id: int = 1


# Paper code map from TCS iON subject strings
SUBJECT_TO_PAPER_MAP = {
    "COMPUTER SCIENCE": "CS",
    "INFORMATION TECHNOLOGY": "CS",
    "DATA SCIENCE": "DA",
    "ARTIFICIAL INTELLIGENCE": "DA",
    "MECHANICAL": "ME",
    "CIVIL": "CE",
    "ELECTRICAL": "EE",
    "ELECTRONICS": "EC",
    "COMMUNICATION": "EC",
    "INSTRUMENTATION": "IN",
    "CHEMICAL": "CH",
}

OPTION_INDEX_TO_LETTER = {
    "1": "A",
    "2": "B",
    "3": "C",
    "4": "D",
    "A": "A",
    "B": "B",
    "C": "C",
    "D": "D",
}


def extract_paper_code_from_subject(subject: str, roll_number: str = "") -> str:
    """
    Extracts canonical 2-letter GATE paper code from subject description or roll number.
    """
    sub_raw = subject or ""
    sub_upper = sub_raw.upper()
    for key, code in SUBJECT_TO_PAPER_MAP.items():
        if key in sub_upper:
            return code
    # Match explicit uppercase GATE paper code tokens (CS, CS1, DA, ES, XE, PI, AE, MT, etc.)
    match = re.search(
        r"\b(CS|DA|ME|CE|EE|EC|IN|CH|ES|XE|PI|AE|MT|AR|BM|BT|CY|EY|GG|MA|NM|PH|ST|XH|XL|GE)[12]?\b",
        sub_raw,
    )
    if match:
        return match.group(1)
    # Fallback to GATE roll number prefix (e.g., ES26S1..., AE26S2...) before defaulting to CS
    roll_match = re.match(r"^([A-Z]{2})\d{2}S\d+", (roll_number or "").strip().upper())
    if roll_match:
        return roll_match.group(1)
    return "CS"


def infer_session_id(
    test_time: str = "",
    subject_title: str = "",
    roll_number: str = "",
    paper_code: str = "CS",
) -> int:
    """
    Infers GATE shift/session (1 = Forenoon, 2 = Afternoon) for multi-session papers (CS, CE).
    Single-session papers (DA, ME, EE, EC, IN, CH) always return 1 even when held in the afternoon.
    """
    if paper_code and paper_code.upper().strip() not in {"CS", "CE"}:
        return 1

    time_u = (test_time or "").upper()
    subj_u = (subject_title or "").upper()
    roll_u = (roll_number or "").upper()

    # Check afternoon start times with word boundaries (avoid matching 12:30 PM as 2:30!)
    if (
        re.search(r"\b(?:2|02|14)\s*:\s*\d{2}\b", time_u)
        or re.search(r"\b(?:14|15)\s*:\s*\d{2}\b", time_u)
        or "AFTERNOON" in time_u
        or "SESSION 2" in time_u
        or "SHIFT 2" in time_u
    ):
        return 2

    # Check subject tags like CS2 / CS 2 / CE2 / CE 2 / S2
    if re.search(r"\b(?:CS|CE)\s*2\b", subj_u) or "SESSION 2" in subj_u or "SHIFT 2" in subj_u:
        return 2

    # Check explicit S2 roll number pattern
    if re.search(r"(?:CS|CE)\d{2}S(?:2|4|6)\b", roll_u):
        return 2

    return 1


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _extract_table_kv_pairs(tbl) -> Dict[str, str]:
    """
    Extracts key-value pairs from a TCS iON table, handling both standard <tr><td>k</td><td>v</td></tr>
    rows AND malformed TCS Digialm tables where <td>Chosen Option :</td><td>A</td> lack a <tr> wrapper.
    """
    props: Dict[str, str] = {}
    if tbl is None:
        return props

    for row in tbl.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"], recursive=False)]
        if not cells:
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) >= 2:
            key = cells[0].rstrip(":").strip()
            val = cells[1].strip()
            if key:
                props[key] = val

    # Also scan flat sequential cells inside the table to catch orphan <td> pairs missing <tr>
    all_cells = [c.get_text(" ", strip=True) for c in tbl.find_all(["td", "th"])]
    i = 0
    while i < len(all_cells) - 1:
        raw_k = all_cells[i].strip()
        if raw_k.endswith(":") or raw_k.lower().rstrip(":").strip() in {
            "question type",
            "question id",
            "status",
            "chosen option",
            "given answer",
            "option 1 id",
            "option 2 id",
            "option 3 id",
            "option 4 id",
        }:
            k_clean = raw_k.rstrip(":").strip()
            v_clean = all_cells[i + 1].strip()
            if k_clean and k_clean not in props:
                props[k_clean] = v_clean
            i += 2
        else:
            i += 1
    return props


def _extract_panel_details(panel) -> Dict[str, Any]:
    """
    Extracts Given Answer (for NAT when placed in questionRowTbl, even without <tr>),
    question number, question text, option texts (A/B/C/D), and GATE image-encoded
    canonical question/option mappings (e.g. ga3q8q.png, cs1q19c.png) from .question-pnl.
    """
    info: Dict[str, Any] = {
        "given_answer_fallback": None,
        "question_number_in_section": None,
        "question_text": "",
        "option_texts": {},
        "canonical_qnum_hint": None,
        "option_canonical_map": {},
    }
    if panel is None:
        return info

    q_tbl = panel.find("table", class_=lambda c: c and "questionRowTbl" in c)
    search_root = q_tbl if q_tbl else panel

    # Extract Given Answer from questionRowTbl (including orphan <td> without <tr>)
    kv = _extract_table_kv_pairs(search_root)
    if "Given Answer" in kv and kv["Given Answer"] not in ("--", "", "None", "null"):
        info["given_answer_fallback"] = kv["Given Answer"]

    # Extract canonical question number hint from first question image filename (e.g. ga3q8q.png, cs1q62qv1.png)
    for img in search_root.find_all("img"):
        src_name = (img.get("name") or img.get("src") or "").split("/")[-1]
        # Skip option images if inside an option cell
        parent_td = img.find_parent(["td", "th"])
        if parent_td and re.match(r"^[A-D1-4]\s*[\.\)]", parent_td.get_text(" ", strip=True)):
            continue
        qm = re.search(r"q(\d+)q(?:v\d+)?\.png", src_name, re.IGNORECASE)
        if qm:
            info["canonical_qnum_hint"] = int(qm.group(1))
            break

    # Extract option texts and image-encoded canonical option letters (e.g. "A. <img ...ga3q8b.png>")
    for cell in search_root.find_all(["td", "th"]):
        cell_cls = " ".join(cell.get("class") or [])
        txt = cell.get_text(" ", strip=True)

        # Check option image mapping
        m_lbl = re.match(r"^(?:Option\s*)?([1-4A-D])\s*[\.\)\:]", txt, re.IGNORECASE)
        if m_lbl:
            disp_letter = OPTION_INDEX_TO_LETTER.get(m_lbl.group(1).upper(), m_lbl.group(1).upper())
            if disp_letter in ("A", "B", "C", "D"):
                opt_img = cell.find("img")
                if opt_img:
                    opt_src = (opt_img.get("name") or opt_img.get("src") or "").split("/")[-1]
                    om = re.search(r"q\d+([a-d])(?:v\d+)?\.png", opt_src, re.IGNORECASE)
                    if om:
                        info["option_canonical_map"][disp_letter] = om.group(1).upper()

        # Check option text
        m_opt = re.match(r"^(?:Option\s*)?([1-4A-D])[\.\)\:]\s*(.+)$", txt, re.IGNORECASE)
        if m_opt:
            raw_lbl = m_opt.group(1).upper()
            letter = OPTION_INDEX_TO_LETTER.get(raw_lbl, raw_lbl)
            opt_val = m_opt.group(2).strip()
            if letter in ("A", "B", "C", "D") and opt_val:
                info["option_texts"][letter] = opt_val
        elif ("rightAns" in cell_cls or "wrngAns" in cell_cls) and txt:
            m_opt2 = re.match(r"^([1-4A-D])\s*[\.\)]\s*(.+)$", txt)
            if m_opt2:
                letter = OPTION_INDEX_TO_LETTER.get(m_opt2.group(1).upper(), m_opt2.group(1).upper())
                if letter in ("A", "B", "C", "D"):
                    info["option_texts"][letter] = m_opt2.group(2).strip()

    # Extract question number & question stem text
    full_q_text = search_root.get_text(" ", strip=True)
    m_qnum = re.search(r"\bQ\.?\s*(\d+)\b", full_q_text)
    if m_qnum:
        try:
            info["question_number_in_section"] = int(m_qnum.group(1))
        except ValueError:
            pass

    # Clean out metadata noise from stem for text matching
    stem_lines = []
    for row in search_root.find_all("tr"):
        if row.find("table", class_=lambda c: c and "menu-tbl" in c):
            continue
        t = row.get_text(" ", strip=True)
        if not t:
            continue
        if re.match(r"^(?:Question\s*Type|Question\s*ID|Option\s*\d\s*ID|Status|Chosen\s*Option|Given\s*Answer|Options)\b", t, re.I):
            continue
        if re.match(r"^(?:Option\s*)?[1-4A-D][\.\)\:]\s*", t, re.I):
            continue
        t_clean = re.sub(r"^Q\.?\s*\d+\s*", "", t).strip()
        if len(t_clean) > 8:
            stem_lines.append(t_clean)
    info["question_text"] = " ".join(stem_lines[:4]).strip()
    return info


def parse_tcs_response_sheet(html_content: str) -> ParsedResponseSheet:
    """
    Parses a TCS iON Digialm HTML response sheet string into structured records.
    Handles varied HTML DOM structures across GATE years (tables, divs, spans).
    """
    soup = BeautifulSoup(html_content, "html.parser")

    # 1. Extract Candidate Header Details
    candidate_name = ""
    roll_number = ""
    test_date = ""
    test_time = ""
    subject_title = ""

    # Digialm candidate details table (usually top table or class main-info)
    header_tables = soup.find_all("table")
    for tbl in header_tables:
        text = tbl.get_text()
        if any(k in text for k in ("Candidate Name", "Roll No", "Participant Name", "Participant ID", "Candidate ID", "Subject")):
            if tbl.find_parent("table", class_=lambda c: c and "menu-tbl" in c):
                continue
            if "menu-tbl" in (tbl.get("class") or []):
                continue
            for row in tbl.find_all("tr"):
                cells = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
                if len(cells) >= 2:
                    label = cells[0].lower()
                    val = cells[1]
                    if ("candidate name" in label or "participant name" in label) and val:
                        candidate_name = val
                    elif ("roll no" in label or "participant id" in label or "candidate id" in label or "registration" in label) and val:
                        roll_number = val
                    elif ("test date" in label or "exam date" in label) and val:
                        test_date = val
                    elif ("test time" in label or "exam time" in label) and val:
                        test_time = val
                    elif "subject" in label and val:
                        subject_title = val

    # Fallback header regex if table parsing missed anything
    if not candidate_name:
        match = re.search(r"(?:Candidate|Participant)\s*Name\s*[:\-]?\s*([A-Za-z\s\.]+)", html_content)
        if match:
            candidate_name = match.group(1).split("\n")[0].strip()

    if not roll_number:
        match = re.search(r"(?:Roll\s*No|Participant\s*ID|Candidate\s*ID)\s*[:\-]?\s*([A-Za-z0-9]+)", html_content)
        if match:
            roll_number = match.group(1).strip()

    if not test_time:
        match = re.search(r"(?:Test|Exam)\s*Time\s*[:\-]?\s*([0-9:]+\s*(?:AM|PM)?\s*-\s*[0-9:]+\s*(?:AM|PM)?)", html_content, re.IGNORECASE)
        if match:
            test_time = match.group(1).strip()

    if not subject_title:
        match = re.search(r"Subject\s*[:\-]?\s*([A-Za-z0-9\s&,]+)", html_content)
        if match:
            subject_title = match.group(1).split("\n")[0].strip()

    paper_code = extract_paper_code_from_subject(subject_title, roll_number)
    session_id = infer_session_id(test_time, subject_title, roll_number, paper_code)

    # 2. Extract Questions
    questions: List[ParsedQuestion] = []

    # Find question blocks: Digialm wraps questions in div.question-pnl or table.menu-tbl
    menu_tables = soup.find_all("table", class_=lambda c: c and "menu-tbl" in c)
    if not menu_tables:
        # Fallback: Find tables containing "Question ID" or "Question Type"
        menu_tables = [t for t in soup.find_all("table") if "Question ID" in t.get_text()]

    q_idx = 1
    for tbl in menu_tables:
        props = _extract_table_kv_pairs(tbl)

        # Inspect parent .question-pnl if available (contains question text, option texts & NAT Given Answer)
        panel = tbl.find_parent(class_=lambda c: c and "question-pnl" in c)
        panel_info = _extract_panel_details(panel)

        # Find nearest preceding section label if present
        section_name = None
        if panel:
            sec_el = panel.find_previous(class_=lambda c: c and ("section-lbl" in c or "grp-lbl" in c))
            if sec_el:
                section_name = sec_el.get_text(" ", strip=True)

        q_id = props.get("Question ID", f"{paper_code}-Q{q_idx}")
        raw_type = props.get("Question Type", "MCQ").upper()
        raw_status = props.get("Status", "Not Answered")
        chosen_opt_raw = props.get("Chosen Option", "--").strip()
        given_ans_raw = props.get("Given Answer", "--").strip()
        if given_ans_raw in ("--", "", "None", "null") and panel_info["given_answer_fallback"]:
            given_ans_raw = panel_info["given_answer_fallback"]

        # Determine Question Type
        q_type = "MCQ"
        if "MSQ" in raw_type:
            q_type = "MSQ"
        elif "NAT" in raw_type or "NUMERICAL" in raw_type:
            q_type = "NAT"
        elif given_ans_raw not in ("--", "", "None", "null"):
            q_type = "NAT"

        # Determine Attempted vs Skipped Status
        status = "SKIPPED"
        chosen_options: Optional[List[str]] = None
        given_answer: Optional[str] = None

        # Check if answered (in TCS iON, "Answered" or "Answered and Marked For Review" counts; pure "Marked For Review" without answering has "--")
        is_answered = (
            "Answered" in raw_status
            and "Not Answered" not in raw_status
        ) or (
            chosen_opt_raw not in ["--", "None", "", "null"]
        ) or (
            given_ans_raw not in ["--", "None", "", "null"]
        )

        if is_answered:
            if q_type == "NAT":
                if given_ans_raw not in ["--", "None", "", "null"]:
                    status = "ATTEMPTED"
                    given_answer = given_ans_raw
            else:
                if chosen_opt_raw not in ["--", "None", "", "null"]:
                    status = "ATTEMPTED"
                    # Handle multiple options in MSQ e.g. "1, 3" or "1,2" or "A, C"
                    raw_parts = [p.strip() for p in chosen_opt_raw.replace(";", ",").split(",")]
                    opts = []
                    for p in raw_parts:
                        mapped = OPTION_INDEX_TO_LETTER.get(p.upper(), p.upper())
                        if mapped in ["A", "B", "C", "D"]:
                            opts.append(mapped)
                    if opts:
                        chosen_options = sorted(list(set(opts)))
                    else:
                        status = "SKIPPED"

        # Extract Option IDs if available
        opt_ids = {}
        for num, letter in [("1", "A"), ("2", "B"), ("3", "C"), ("4", "D")]:
            opt_key = f"Option {num} ID"
            if opt_key in props and props[opt_key] != "--":
                opt_ids[letter] = props[opt_key]

        questions.append(
            ParsedQuestion(
                question_number=q_idx,
                question_id=q_id,
                question_type=q_type,
                status=status,
                chosen_options=chosen_options,
                given_answer=given_answer,
                raw_status=raw_status,
                option_ids=opt_ids,
                section_name=section_name,
                question_number_in_section=panel_info["question_number_in_section"],
                question_text=panel_info["question_text"],
                option_texts=panel_info["option_texts"],
                canonical_qnum_hint=panel_info["canonical_qnum_hint"],
                option_canonical_map=panel_info["option_canonical_map"],
            )
        )
        q_idx += 1

    # If no menu tables found, use regex fallback to extract question blocks
    if not questions:
        pattern = re.compile(
            r"Question\s*ID\s*[:\-]?\s*([0-9]+).*?"
            r"(?:Question\s*Type\s*[:\-]?\s*([A-Za-z]+))?.*?"
            r"(?:Status\s*[:\-]?\s*([A-Za-z\s]+))?.*?"
            r"(?:Chosen\s*Option\s*[:\-]?\s*([0-9A-D,\s\-]+))?.*?"
            r"(?:Given\s*Answer\s*[:\-]?\s*([0-9\.\-\s]+))?",
            re.DOTALL | re.IGNORECASE,
        )
        for idx, match in enumerate(pattern.finditer(html_content), 1):
            q_id = match.group(1).strip()
            q_type_str = (match.group(2) or "MCQ").strip().upper()
            status_str = (match.group(3) or "Not Answered").strip()
            chosen_str = (match.group(4) or "--").strip()
            given_str = (match.group(5) or "--").strip()

            q_type = "MCQ"
            if "MSQ" in q_type_str:
                q_type = "MSQ"
            elif "NAT" in q_type_str or given_str != "--":
                q_type = "NAT"

            stat = "SKIPPED"
            opts = None
            ans = None

            if "Answered" in status_str and "Not Answered" not in status_str:
                if q_type == "NAT" and given_str != "--":
                    stat = "ATTEMPTED"
                    ans = given_str
                elif chosen_str != "--":
                    stat = "ATTEMPTED"
                    opts = [OPTION_INDEX_TO_LETTER.get(p.strip(), p.strip()) for p in chosen_str.split(",") if p.strip() in OPTION_INDEX_TO_LETTER]

            questions.append(
                ParsedQuestion(
                    question_number=idx,
                    question_id=q_id,
                    question_type=q_type,
                    status=stat,
                    chosen_options=opts,
                    given_answer=ans,
                    raw_status=status_str,
                )
            )

    attempted = sum(1 for q in questions if q.status == "ATTEMPTED")
    skipped = len(questions) - attempted

    return ParsedResponseSheet(
        candidate_name=candidate_name or "GATE Candidate",
        roll_number=roll_number or "GATE-UNSPECIFIED",
        test_date=test_date or "N/A",
        test_time=test_time or "N/A",
        subject_title=subject_title or paper_code,
        paper_code=paper_code,
        total_questions=len(questions),
        attempted_count=attempted,
        skipped_count=skipped,
        questions=questions,
        session_id=session_id,
    )


def _deshuffle_parsed_options(pq: ParsedQuestion, canon_q: Dict[str, Any]) -> Optional[List[str]]:
    """
    Maps candidate's displayed option letters (A/B/C/D) back to canonical GATE option letters,
    first via Digialm option image filenames (e.g. ga3q8b.png -> B), then via option text similarity.
    """
    if pq.status != "ATTEMPTED" or not pq.chosen_options:
        return pq.chosen_options

    if pq.option_canonical_map:
        return sorted(list({pq.option_canonical_map.get(opt, opt) for opt in pq.chosen_options}))

    if pq.option_texts and isinstance(canon_q.get("options"), dict) and canon_q["options"]:
        remapped_opts = []
        for chosen_letter in pq.chosen_options:
            chosen_txt = _normalize_text(pq.option_texts.get(chosen_letter, ""))
            if not chosen_txt:
                remapped_opts.append(chosen_letter)
                continue
            best_opt_letter = chosen_letter
            best_opt_ratio = 0.0
            for c_letter, c_txt in canon_q["options"].items():
                r = SequenceMatcher(None, chosen_txt, _normalize_text(c_txt)).ratio()
                if r > best_opt_ratio:
                    best_opt_ratio = r
                    best_opt_letter = c_letter
            remapped_opts.append(best_opt_letter if best_opt_ratio >= 0.65 else chosen_letter)
        return sorted(list(set(remapped_opts)))

    return pq.chosen_options


def match_parsed_questions_to_canonical(
    parsed: ParsedResponseSheet,
    canonical_questions: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """
    Maps parsed Digialm questions (which may have randomized question order and shuffled options)
    to canonical GATE 2026 questions in gate2026_papers.json.
    Returns a dict keyed by canonical question_id -> {"status": ..., "marked_options": ..., "nat_value": ...}.
    """
    mapped: Dict[str, Dict[str, Any]] = {}
    used_canonical_qids = set()

    # Precompute lookups
    canon_by_digialm_id = {
        str(q["digialm_question_id"]): q
        for q in canonical_questions
        if q.get("digialm_question_id")
    }
    canon_norm_stems = {
        q["question_id"]: _normalize_text(q.get("question_text", ""))
        for q in canonical_questions
    }
    canon_by_qnum = {q["question_number"]: q for q in canonical_questions}

    # Check if core-section image hints are section-relative (1..55) or paper-global (11..65)
    core_hints = [
        pq.canonical_qnum_hint
        for pq in parsed.questions
        if pq.canonical_qnum_hint is not None
        and pq.section_name
        and "aptitude" not in pq.section_name.lower()
    ]
    core_hints_are_section_relative = bool(core_hints) and min(core_hints) == 1 and max(core_hints) <= 55

    unmatched_after_digialm_id: List[ParsedQuestion] = []

    # Pass -1: Exact 10-digit Digialm Question ID match (immune to image filename typos)
    for pq in parsed.questions:
        cq = canon_by_digialm_id.get(str(pq.question_id))
        if cq and cq["question_id"] not in used_canonical_qids:
            cqid = cq["question_id"]
            used_canonical_qids.add(cqid)
            mapped[cqid] = {
                "status": pq.status,
                "marked_options": _deshuffle_parsed_options(pq, cq),
                "nat_value": pq.given_answer,
            }
        else:
            unmatched_after_digialm_id.append(pq)

    unmatched_after_img: List[ParsedQuestion] = []

    # Pass 0: Exact image-encoded canonical question & shuffled option mapping
    for pq in unmatched_after_digialm_id:
        if pq.canonical_qnum_hint is None:
            unmatched_after_img.append(pq)
            continue

        target_qnum = pq.canonical_qnum_hint
        if (
            core_hints_are_section_relative
            and pq.section_name
            and "aptitude" not in pq.section_name.lower()
        ):
            target_qnum = 10 + pq.canonical_qnum_hint

        cq = canon_by_qnum.get(target_qnum)
        if not cq or cq["question_id"] in used_canonical_qids:
            unmatched_after_img.append(pq)
            continue

        cqid = cq["question_id"]
        used_canonical_qids.add(cqid)
        mapped[cqid] = {
            "status": pq.status,
            "marked_options": _deshuffle_parsed_options(pq, cq),
            "nat_value": pq.given_answer,
        }

    unmatched_parsed: List[ParsedQuestion] = []

    # Pass 1: Match by question text similarity when question_text is available
    for pq in unmatched_after_img:
        pq_norm = _normalize_text(pq.question_text)
        if len(pq_norm) < 15:
            unmatched_parsed.append(pq)
            continue

        best_qid = None
        best_score = 0.0
        best_canon_q = None
        for cq in canonical_questions:
            cqid = cq["question_id"]
            if cqid in used_canonical_qids:
                continue
            if cq.get("question_type") != pq.question_type:
                continue
            c_norm = canon_norm_stems.get(cqid, "")
            if not c_norm:
                continue
            ratio = SequenceMatcher(None, pq_norm[:220], c_norm[:220]).ratio()
            if ratio > best_score:
                best_score = ratio
                best_qid = cqid
                best_canon_q = cq

        if best_qid and best_score >= 0.72 and best_canon_q is not None:
            used_canonical_qids.add(best_qid)
            mapped[best_qid] = {
                "status": pq.status,
                "marked_options": _deshuffle_parsed_options(pq, best_canon_q),
                "nat_value": pq.given_answer,
            }
        else:
            unmatched_parsed.append(pq)

    # Pass 2: Section-aware Q.No or sequential index fallback for remaining questions
    for pq in unmatched_parsed:
        target_qnum = pq.question_number
        if pq.question_number_in_section and pq.section_name:
            sec_l = pq.section_name.lower()
            if "aptitude" in sec_l and 1 <= pq.question_number_in_section <= 10:
                target_qnum = pq.question_number_in_section
            elif "aptitude" not in sec_l and 1 <= pq.question_number_in_section <= 55:
                target_qnum = 10 + pq.question_number_in_section

        cq = canon_by_qnum.get(target_qnum) or canon_by_qnum.get(pq.question_number)
        if cq and cq["question_id"] not in used_canonical_qids:
            cqid = cq["question_id"]
            used_canonical_qids.add(cqid)
            mapped[cqid] = {
                "status": pq.status,
                "marked_options": pq.chosen_options,
                "nat_value": pq.given_answer,
            }

    return mapped


async def fetch_and_parse_response_sheet_url(url: str) -> ParsedResponseSheet:
    """
    Fetches candidate response sheet from live TCS iON Digialm URL
    and parses into structured records.

    SECURITY: Only allow requests to known TCS iON / Digialm / official IIT GATE domains.
    Private IPs, localhost, and cloud metadata endpoints are explicitly blocked.
    """
    clean_url = url.strip().split("#", 1)[0]
    if not clean_url.startswith(("http://", "https://")):
        raise ValueError("Invalid URL: must begin with http:// or https://")

    parsed_url = urlparse(clean_url)
    hostname = (parsed_url.hostname or "").lower()

    # --- SSRF Allowlist: only TCS iON / Digialm / Official IIT GATE domains are trusted ---
    _ALLOWED_DOMAINS = {
        "cdn.digialm.com",
        "cdn3.digialm.com",
        "cdn4.digialm.com",
        "www.digialm.com",
        "digialm.com",
        "iitbombay.digialm.com",
        "online.tcsion.com",
        "tcs.digialm.com",
    }
    _ALLOWED_SUFFIXES = (
        ".digialm.com",
        ".tcsion.com",
        ".tcs.com",
        ".iitg.ac.in",
        ".iitr.ac.in",
        ".iisc.ac.in",
        ".iitk.ac.in",
        ".iitb.ac.in",
        ".iitd.ac.in",
        ".iitm.ac.in",
        ".iitkgp.ac.in",
    )

    allowed = hostname in _ALLOWED_DOMAINS or any(
        hostname.endswith(s) for s in _ALLOWED_SUFFIXES
    )

    if not allowed:
        raise ValueError(
            f"URL hostname '{hostname}' is not on the allowed Digialm/TCS iON domain list. "
            "Only official TCS iON response sheet URLs are accepted."
        )

    # Block private / link-local / loopback IP literals and resolved DNS IPs
    try:
        addr = ipaddress.ip_address(hostname)
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
            raise ValueError("URL resolves to a private/reserved IP address.")
    except ValueError as exc:
        if "private" in str(exc) or "reserved" in str(exc) or "loopback" in str(exc):
            raise

    try:
        resolved_infos = socket.getaddrinfo(hostname, None)
        for info in resolved_infos:
            ip_str = info[4][0]
            ip_obj = ipaddress.ip_address(ip_str)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
                raise ValueError("URL hostname resolves to a private or internal IP address.")
    except socket.gaierror:
        # Let httpx handle DNS failure cleanly if offline/test environment
        pass

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
    }

    try:
        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            max_redirects=5,
        ) as client:
            resp = await client.get(clean_url, headers=headers)
            if resp.status_code != 200:
                raise ValueError(
                    f"Digialm server returned HTTP {resp.status_code}. "
                    "If the URL requires login or has expired, open it in your browser, save the page (Ctrl+S / Cmd+S), and upload or paste the HTML below."
                )
            html_text = resp.text
    except httpx.RequestError as exc:
        raise ValueError(
            f"Could not reach Digialm CDN ({str(exc)}). "
            "Please save the response sheet page in your browser and upload/paste the HTML below."
        )

    parsed_sheet = parse_tcs_response_sheet(html_text)
    if not parsed_sheet.questions:
        lower_html = html_text.lower()
        if any(tok in lower_html for tok in ("login", "password", "sign in", "session expired", "access denied")):
            raise ValueError(
                "Digialm returned a login/session-protected page instead of the response sheet. "
                "Please open the response sheet in your logged-in browser, press Ctrl+S / Cmd+S to save as HTML, and upload or paste it below."
            )
        raise ValueError(
            "Fetched page did not contain any TCS iON question panels. "
            "Verify the URL points directly to your response sheet HTML."
        )

    return parsed_sheet
