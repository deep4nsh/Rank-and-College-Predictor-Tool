import pytest
from backend.app.services.response_sheet_parser import (
    extract_paper_code_from_subject,
    parse_tcs_response_sheet,
)

SAMPLE_TCS_ION_HTML = """
<!DOCTYPE html>
<html>
<head><title>GATE 2025 Response Sheet</title></head>
<body>
  <table>
    <tr><td>Participant ID</td><td>CS25S38099881</td></tr>
    <tr><td>Participant Name</td><td>Aakash Gupta</td></tr>
    <tr><td>Test Center Name</td><td>iON Digital Zone iDZ New Delhi</td></tr>
    <tr><td>Test Date</td><td>08/02/2025</td></tr>
    <tr><td>Test Time</td><td>09:30 AM - 12:30 PM</td></tr>
    <tr><td>Subject</td><td>CS Computer Science and Information Technology</td></tr>
  </table>

  <!-- Question 1: MCQ Single Choice Attempted -->
  <div class="question-pnl">
    <table class="menu-tbl">
      <tr><td>Question Type :</td><td>MCQ</td></tr>
      <tr><td>Question ID :</td><td>823251501</td></tr>
      <tr><td>Option 1 ID :</td><td>8232511201</td></tr>
      <tr><td>Option 2 ID :</td><td>8232511202</td></tr>
      <tr><td>Option 3 ID :</td><td>8232511203</td></tr>
      <tr><td>Option 4 ID :</td><td>8232511204</td></tr>
      <tr><td>Status :</td><td>Answered</td></tr>
      <tr><td>Chosen Option :</td><td>2</td></tr>
    </table>
  </div>

  <!-- Question 2: MSQ Multiple Choice Attempted -->
  <div class="question-pnl">
    <table class="menu-tbl">
      <tr><td>Question Type :</td><td>MSQ</td></tr>
      <tr><td>Question ID :</td><td>823251502</td></tr>
      <tr><td>Option 1 ID :</td><td>8232511205</td></tr>
      <tr><td>Option 2 ID :</td><td>8232511206</td></tr>
      <tr><td>Option 3 ID :</td><td>8232511207</td></tr>
      <tr><td>Option 4 ID :</td><td>8232511208</td></tr>
      <tr><td>Status :</td><td>Answered</td></tr>
      <tr><td>Chosen Option :</td><td>1, 3</td></tr>
    </table>
  </div>

  <!-- Question 3: NAT Numerical Value Attempted -->
  <div class="question-pnl">
    <table class="menu-tbl">
      <tr><td>Question Type :</td><td>NAT</td></tr>
      <tr><td>Question ID :</td><td>823251503</td></tr>
      <tr><td>Status :</td><td>Answered</td></tr>
      <tr><td>Given Answer :</td><td>24.5</td></tr>
    </table>
  </div>

  <!-- Question 4: Skipped Question -->
  <div class="question-pnl">
    <table class="menu-tbl">
      <tr><td>Question Type :</td><td>MCQ</td></tr>
      <tr><td>Question ID :</td><td>823251504</td></tr>
      <tr><td>Status :</td><td>Not Answered</td></tr>
      <tr><td>Chosen Option :</td><td>--</td></tr>
    </table>
  </div>
</body>
</html>
"""


def test_subject_to_paper_code_extraction():
    assert extract_paper_code_from_subject("CS Computer Science and Information Technology") == "CS"
    assert extract_paper_code_from_subject("Data Science and Artificial Intelligence") == "DA"
    assert extract_paper_code_from_subject("Mechanical Engineering") == "ME"
    assert extract_paper_code_from_subject("Civil Engineering") == "CE"
    assert extract_paper_code_from_subject("Electrical Engineering") == "EE"
    assert extract_paper_code_from_subject("Electronics and Communication Engineering") == "EC"
    assert extract_paper_code_from_subject("Environmental Science and Engineering", "ES26S13046162") == "ES"
    assert extract_paper_code_from_subject("PI Production and Industrial Engineering") == "PI"


def test_tcs_response_sheet_header_parsing():
    parsed = parse_tcs_response_sheet(SAMPLE_TCS_ION_HTML)
    assert parsed.candidate_name == "Aakash Gupta"
    assert parsed.roll_number == "CS25S38099881"
    assert parsed.paper_code == "CS"
    assert parsed.test_date == "08/02/2025"
    assert parsed.total_questions == 4
    assert parsed.attempted_count == 3
    assert parsed.skipped_count == 1


def test_tcs_response_sheet_questions_parsing():
    parsed = parse_tcs_response_sheet(SAMPLE_TCS_ION_HTML)
    q1 = parsed.questions[0]
    assert q1.question_id == "823251501"
    assert q1.question_type == "MCQ"
    assert q1.status == "ATTEMPTED"
    assert q1.chosen_options == ["B"]  # Option 2 mapped to B

    q2 = parsed.questions[1]
    assert q2.question_id == "823251502"
    assert q2.question_type == "MSQ"
    assert q2.status == "ATTEMPTED"
    assert q2.chosen_options == ["A", "C"]  # Options 1, 3 mapped to A, C

    q3 = parsed.questions[2]
    assert q3.question_id == "823251503"
    assert q3.question_type == "NAT"
    assert q3.status == "ATTEMPTED"
    assert q3.given_answer == "24.5"

    q4 = parsed.questions[3]
    assert q4.question_id == "823251504"
    assert q4.status == "SKIPPED"
    assert q4.chosen_options is None


def test_real_question_row_tbl_nat_and_session2_and_deshuffle():
    """
    Verifies real TCS iON GATE response sheet structure where:
    - Test Time is 2:30 PM - 5:30 PM -> Session 2
    - NAT Given Answer is inside questionRowTbl instead of menu-tbl
    - Question text and shuffled option texts match canonical GATE 2026 CS_S2 questions
    """
    from backend.app.core.sample_questions import get_sample_paper
    from backend.app.services.response_sheet_parser import match_parsed_questions_to_canonical

    cs2 = get_sample_paper("CS", 2)
    q1_real = cs2["questions"][0]  # Expedite, Hasten, Hurry... correct: A (Accelerate)
    correct_opt_text = q1_real["options"][q1_real["correct_options"][0]]

    # Find a NAT question in CS_S2
    nat_real = next(q for q in cs2["questions"] if q["question_type"] == "NAT")
    nat_val = str(nat_real["nat_min"])

    real_style_html = f"""
    <html><body>
      <table class="main-info-tbl">
        <tr><td>Participant ID</td><td>CS26S29001122</td></tr>
        <tr><td>Participant Name</td><td>Priya Verma</td></tr>
        <tr><td>Test Date</td><td>08/02/2026</td></tr>
        <tr><td>Test Time</td><td>2:30 PM - 5:30 PM</td></tr>
        <tr><td>Subject</td><td>CS2 Computer Science and Information Technology</td></tr>
      </table>

      <div class="section-lbl">Section : General Aptitude</div>
      <div class="question-pnl">
        <table class="questionRowTbl">
          <tr><td>Q.1 {q1_real["question_text"]}</td></tr>
          <tr><td class="wrngAns">1. {q1_real["options"]["D"]}</td></tr>
          <tr><td class="wrngAns">2. {q1_real["options"]["B"]}</td></tr>
          <tr><td class="rightAns">3. {correct_opt_text}</td></tr>
          <tr><td class="wrngAns">4. {q1_real["options"]["C"]}</td></tr>
        </table>
        <table class="menu-tbl">
          <tr><td>Question Type :</td><td>MCQ</td></tr>
          <tr><td>Question ID :</td><td>991100001</td></tr>
          <tr><td>Status :</td><td>Answered</td></tr>
          <tr><td>Chosen Option :</td><td>3</td></tr>
        </table>
      </div>

      <div class="section-lbl">Section : Computer Science and Information Technology</div>
      <div class="question-pnl">
        <table class="questionRowTbl">
          <tr><td>Q.{nat_real["question_number"] - 10} {nat_real["question_text"]}</td></tr>
          <tr><td class="bold">Given Answer :</td><td class="bold">{nat_val}</td></tr>
        </table>
        <table class="menu-tbl">
          <tr><td>Question Type :</td><td>NAT</td></tr>
          <tr><td>Question ID :</td><td>991100002</td></tr>
          <tr><td>Status :</td><td>Answered</td></tr>
        </table>
      </div>
    </body></html>
    """

    parsed = parse_tcs_response_sheet(real_style_html)
    assert parsed.paper_code == "CS"
    assert parsed.session_id == 2
    assert parsed.attempted_count == 2
    assert parsed.questions[1].question_type == "NAT"
    assert parsed.questions[1].given_answer == nat_val

    mapped = match_parsed_questions_to_canonical(parsed, cs2["questions"])
    assert q1_real["question_id"] in mapped
    # Option 3 in shuffled sheet ("Accelerate") must de-shuffle back to canonical "A"
    assert mapped[q1_real["question_id"]]["marked_options"] == q1_real["correct_options"]
    assert nat_real["question_id"] in mapped
    assert mapped[nat_real["question_id"]]["nat_value"] == nat_val


def test_orphan_td_chosen_option_and_image_encoded_gate2026_deshuffle():
    """
    Verifies real GATE 2026 TCS iON HTML quirks:
    - Missing <tr> wrappers around <td>Chosen Option :</td><td>A</td> and <td>Given Answer :</td><td>6</td>
    - Image-encoded canonical question IDs (ga3q8q.png, cs1q19q.png, cs1q62qv1.png)
    - Image-encoded shuffled options (A -> ga3q8b.png, MSQ C,D -> cs1q19b.png, cs1q19d.png)
    """
    from backend.app.core.sample_questions import get_sample_paper
    from backend.app.services.response_sheet_parser import match_parsed_questions_to_canonical

    cs1 = get_sample_paper("CS", 1)
    html = """
    <html><body>
      <table>
        <tr><td>Candidate ID</td><td>CS26S31521031</td></tr>
        <tr><td>Candidate Name</td><td>PANKAJ KUMAR KUSHWHA</td></tr>
        <tr><td>Test Date</td><td>08/02/2026</td></tr>
        <tr><td>Test Time</td><td>9:30 AM - 12:30 PM</td></tr>
        <tr><td>Subject</td><td>CS 1 Computer Science and Information Technology</td></tr>
      </table>

      <div class="section-lbl">Section : General Aptitude</div>
      <div class="question-pnl">
        <table class="questionRowTbl">
          <tr><td>Q.1</td><td><img name="585_228482_0_28993009_ga3q8q.png" src="/adcimages/ga3q8q.png"/></td></tr>
          <tr><td>Options</td><td>A. <img name="585_228482_0_28993009_ga3q8b.png" src="/adcimages/ga3q8b.png"/></td></tr>
          <tr><td></td><td>B. <img name="585_228482_0_28993009_ga3q8a.png" src="/adcimages/ga3q8a.png"/></td></tr>
          <tr><td></td><td>C. <img name="585_228482_0_28993009_ga3q8c.png" src="/adcimages/ga3q8c.png"/></td></tr>
          <tr><td></td><td>D. <img name="585_228482_0_28993009_ga3q8d.png" src="/adcimages/ga3q8d.png"/></td></tr>
        </table>
        <table class="menu-tbl">
          <tr><td>Question Type :</td><td>MCQ</td></tr>
          <tr><td>Question ID :</td><td>99848211144</td></tr>
          <tr><td>Status :</td><td>Answered</td></tr>
          <td>Chosen Option :</td><td>A</td>
        </table>
      </div>

      <div class="section-lbl">Section : CS 1 Computer Science and Information Technology</div>
      <div class="question-pnl">
        <table class="questionRowTbl">
          <tr><td>Q.1</td><td><img name="585_228482_0_28993009_cs1q19q.png" src="/adcimages/cs1q19q.png"/></td></tr>
          <tr><td>Options</td><td>A. <img name="585_228482_0_28993009_cs1q19c.png" src="/adcimages/cs1q19c.png"/></td></tr>
          <tr><td></td><td>B. <img name="585_228482_0_28993009_cs1q19a.png" src="/adcimages/cs1q19a.png"/></td></tr>
          <tr><td></td><td>C. <img name="585_228482_0_28993009_cs1q19b.png" src="/adcimages/cs1q19b.png"/></td></tr>
          <tr><td></td><td>D. <img name="585_228482_0_28993009_cs1q19d.png" src="/adcimages/cs1q19d.png"/></td></tr>
        </table>
        <table class="menu-tbl">
          <tr><td>Question Type :</td><td>MSQ</td></tr>
          <tr><td>Question ID :</td><td>99848211155</td></tr>
          <tr><td>Status :</td><td>Answered</td></tr>
          <td>Chosen Option :</td><td>C,D</td>
        </table>
      </div>

      <div class="question-pnl">
        <table class="questionRowTbl">
          <tr><td>Q.59</td><td><img name="585_228482_0_28993009_cs1q62qv1.png" src="/adcimages/cs1q62qv1.png"/></td></tr>
          <td>Given Answer :</td><td>7</td>
        </table>
        <table class="menu-tbl">
          <tr><td>Question Type :</td><td>NAT</td></tr>
          <tr><td>Question ID :</td><td>99848211199</td></tr>
          <tr><td>Status :</td><td>Answered</td></tr>
        </table>
      </div>
    </body></html>
    """

    parsed = parse_tcs_response_sheet(html)
    assert parsed.candidate_name == "PANKAJ KUMAR KUSHWHA"
    assert parsed.paper_code == "CS"
    assert parsed.session_id == 1
    assert parsed.attempted_count == 3
    assert parsed.questions[0].chosen_options == ["A"]
    assert parsed.questions[0].canonical_qnum_hint == 8
    assert parsed.questions[0].option_canonical_map == {"A": "B", "B": "A", "C": "C", "D": "D"}
    assert parsed.questions[1].chosen_options == ["C", "D"]
    assert parsed.questions[1].canonical_qnum_hint == 19
    assert parsed.questions[2].given_answer == "7"
    assert parsed.questions[2].canonical_qnum_hint == 62

    mapped = match_parsed_questions_to_canonical(parsed, cs1["questions"])
    assert mapped["CS-S1-Q8"]["marked_options"] == ["B"]
    assert mapped["CS-S1-Q19"]["marked_options"] == ["B", "D"]
    assert mapped["CS-S1-Q62"]["nat_value"] == "7"


def test_single_session_afternoon_and_digialm_qid_priority():
    from backend.app.core.sample_questions import get_sample_paper
    from backend.app.services.response_sheet_parser import (
        infer_session_id,
        match_parsed_questions_to_canonical,
    )

    # Single-session papers held in the afternoon must remain Session 1
    assert infer_session_id("2:30 PM - 5:30 PM", paper_code="ME") == 1
    assert infer_session_id("2:30 PM - 5:30 PM", paper_code="DA") == 1
    assert infer_session_id("2:30 PM - 5:30 PM", paper_code="CH") == 1
    # Multi-session papers held in the afternoon map to Session 2
    assert infer_session_id("2:30 PM - 5:30 PM", paper_code="CS") == 2
    assert infer_session_id("2:30 PM - 5:30 PM", paper_code="CE") == 2

    # Exact Digialm Question ID (2284828044 -> IN-S1-Q21) must override misleading filename (inq1cq.png)
    in1 = get_sample_paper("IN", 1)
    html = """
    <html><body>
      <table>
        <tr><td>Candidate ID</td><td>IN26S61234567</td></tr>
        <tr><td>Candidate Name</td><td>TEST CANDIDATE</td></tr>
        <tr><td>Test Time</td><td>2:30 PM - 5:30 PM</td></tr>
        <tr><td>Subject</td><td>IN Instrumentation Engineering</td></tr>
      </table>
      <div class="section-lbl">Section : IN Instrumentation Engineering</div>
      <div class="question-pnl">
        <table class="questionRowTbl">
          <tr><td>Q.11</td><td><img name="585_228482_0_28993009_inq1cq.png" src="/adcimages/inq1cq.png"/></td></tr>
          <tr><td>Options</td><td>A. <img name="585_228482_0_28993009_inq21d.png" src="/adcimages/inq21d.png"/></td></tr>
          <tr><td></td><td>B. <img name="585_228482_0_28993009_inq21a.png" src="/adcimages/inq21a.png"/></td></tr>
          <tr><td></td><td>C. <img name="585_228482_0_28993009_inq21b.png" src="/adcimages/inq21b.png"/></td></tr>
          <tr><td></td><td>D. <img name="585_228482_0_28993009_inq21c.png" src="/adcimages/inq21c.png"/></td></tr>
        </table>
        <table class="menu-tbl">
          <tr><td>Question Type :</td><td>MCQ</td></tr>
          <tr><td>Question ID :</td><td>2284828044</td></tr>
          <tr><td>Status :</td><td>Answered</td></tr>
          <td>Chosen Option :</td><td>A</td>
        </table>
      </div>
    </body></html>
    """
    parsed = parse_tcs_response_sheet(html)
    assert parsed.paper_code == "IN"
    assert parsed.session_id == 1

    mapped = match_parsed_questions_to_canonical(parsed, in1["questions"])
    assert "IN-S1-Q21" in mapped
    assert mapped["IN-S1-Q21"]["marked_options"] == ["D"]
