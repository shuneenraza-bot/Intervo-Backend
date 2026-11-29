"""The server-side interview engine. Tests use the rule-based provider (no network, no key);
Gemini is replaced by a fake that returns canned JSON."""

import pytest

from app.config import settings
from app.models import Domain, EvaluationCriterion, JobRole, QuestionTemplate, RoleSkill, ScoringRules, Skill
from app.services import ai
from app.services.ai.base import AIUnavailable, LLMProvider
from app.services.matching import js_round
from tests.conftest import candidate_payload, signup_full

SKILLS = ["React", "JavaScript", "CSS", "Python", "Communication"]
# (id, skill, type, followUp). Python has no template on purpose: it forces a generated question.
TEMPLATES = [
    ("q-react", "React", "technical", "Which hook would you use for that?"),
    ("q-js", "JavaScript", "technical", "Can you show a short example?"),
    ("q-css", "CSS", "technical", "Which breakpoints would you choose?"),
    ("q-comm", "Communication", "behavioral", "How did the other person react?"),
]
LONG_ANSWER = (
    "When I was building a project in my last semester I had to make the layout responsive. I decided to use "
    "flexbox and grid with a media query for each breakpoint, and for example I tested on mobile first. "
    "As a result the page worked well on every screen and I learned to plan the layout before writing CSS."
)


@pytest.fixture(autouse=True)
def rules_only(monkeypatch):
    monkeypatch.setattr(settings, "ai_provider", "rules")


@pytest.fixture
def library(db):
    db.add(Domain(id="web", name="Web"))
    for name in SKILLS:
        db.add(Skill(id=name.lower(), name=name, tip=f"Practise {name} every day.", aliases=[]))
    db.flush()
    db.add(JobRole(id="frontend", domain_id="web", title="Frontend Developer"))
    db.flush()
    for name, weight in [("React", 3), ("JavaScript", 3), ("CSS", 2), ("Python", 1)]:
        db.add(RoleSkill(role_id="frontend", skill_id=name.lower(), weight=weight))
    for qid, skill, qtype, follow in TEMPLATES:
        db.add(QuestionTemplate(
            id=qid, skill_id=skill.lower(), type=qtype, text=f"Tell me about {skill} in your own work.",
            keywords=["flexbox", "grid", "mobile", "breakpoint"], follow_up=follow,
        ))
    for key, weight, applies in [("technical", 2, "technical"), ("relevance", 2, "all"), ("completeness", 2, "all"),
                                 ("clarity", 1, "all"), ("communication", 1, "all"), ("star", 2, "behavioral")]:
        db.add(EvaluationCriterion(key=key, label=key, weight=weight, applies_to=applies))
    rules = db.get(ScoringRules, 1)
    rules.data = {"weakThreshold": 60, "weakMinSessions": 2, "followUpBelow": 55, "defaultQuestions": 5}
    db.commit()


@pytest.fixture
def auth(candidate):
    return {"Authorization": f"Bearer {candidate['token']}"}


@pytest.fixture
def other_auth(client):
    body = signup_full(client, candidate_payload(name="Bilal Ahmed", email="bilal@example.com"))
    return {"Authorization": f"Bearer {body['token']}"}


def start(client, auth, **body):
    res = client.post("/api/interviews", headers=auth, json={"roleId": "frontend", "mode": "text", "count": 4, **body})
    assert res.status_code == 201, res.text
    return res.json()


def answer(client, auth, interview, question, text):
    return client.post(f"/api/interviews/{interview['id']}/answers", headers=auth,
                       json={"questionId": question["id"], "answer": text})


def sync_session(client, auth, session_id, skill_scores):
    """A finished session saved through POST /sessions (the same data an interview produces)."""
    answers = [{"questionId": None, "question": f"{s}?", "skill": s, "type": "technical", "score": sc, "criteria": {}}
               for s, sc in skill_scores.items()]
    res = client.post("/api/sessions", headers=auth, json={
        "id": session_id, "roleId": "frontend", "mode": "text", "score": 50, "answers": answers})
    assert res.status_code == 201, res.text


# ---------- selection ----------

def test_a_known_weakness_is_asked_first(client, auth, library):
    sync_session(client, auth, "s1", {"CSS": 40, "React": 85})
    sync_session(client, auth, "s2", {"CSS": 45, "React": 80})
    interview = start(client, auth, count=3)
    first = interview["questions"][0]
    assert interview["status"] == "in_progress"
    assert first["skill"] == "CSS" and first["reason"] == "weakness"
    assert [q["skill"] for q in interview["questions"]][1:] != ["CSS"]
    assert any(q["type"] == "behavioral" for q in interview["questions"])  # always one behavioural question


@pytest.fixture
def hr(db, library):
    """A role that requires none of the frontend skills."""
    db.add(Skill(id="recruitment", name="Recruitment", tip="", aliases=[]))
    db.add(Skill(id="excel", name="Excel", tip="", aliases=[]))
    db.flush()
    db.add(JobRole(id="hr", domain_id="web", title="HR Associate"))
    db.flush()
    for skill_id, weight in [("recruitment", 3), ("communication", 3), ("excel", 2)]:
        db.add(RoleSkill(role_id="hr", skill_id=skill_id, weight=weight))
    db.commit()


def make_weak(client, auth, *skills):
    for session_id in ("w1", "w2"):
        sync_session(client, auth, session_id, {s: 40 for s in skills})


def test_a_weakness_the_role_does_not_require_is_not_asked(client, auth, hr):
    make_weak(client, auth, "CSS", "JavaScript")
    questions = start(client, auth, roleId="hr", count=5)["questions"]
    assert not {"CSS", "JavaScript"} & {q["skill"] for q in questions}
    assert not any(q["reason"] == "weakness" for q in questions)


def test_a_weak_shared_behavioural_skill_is_asked_first(client, auth, hr):
    make_weak(client, auth, "CSS", "Communication")
    questions = start(client, auth, roleId="hr", count=4)["questions"]
    assert (questions[0]["skill"], questions[0]["reason"]) == ("Communication", "weakness")
    assert "CSS" not in [q["skill"] for q in questions]


def test_a_shared_behavioural_weakness_is_asked_in_a_role_that_does_not_require_it(client, auth, library):
    make_weak(client, auth, "Communication")  # not a skill of the test library's frontend role
    first = start(client, auth)["questions"][0]
    assert (first["skill"], first["reason"]) == ("Communication", "weakness")


@pytest.mark.parametrize("count, expected", [(3, 1), (4, 2), (5, 2), (6, 2)])
def test_weak_skill_questions_are_capped(client, auth, library, count, expected):
    weak = {"React", "JavaScript", "CSS"}
    make_weak(client, auth, *weak)
    questions = start(client, auth, count=count)["questions"]
    assert sum(q["skill"] in weak for q in questions) == expected
    assert [q["reason"] for q in questions].count("weakness") == expected
    assert "Python" in [q["skill"] for q in questions]  # the role's other skills are still covered


@pytest.mark.parametrize("scores, count, expected", [
    # the lowest average takes the only slot, although its role weight is the lowest
    ({"React": 50, "JavaScript": 45, "CSS": 20}, 3, ["CSS"]),
    ({"React": 50, "JavaScript": 35, "CSS": 20}, 4, ["CSS", "JavaScript"]),
    # equal averages: the higher role weight wins
    ({"React": 50, "JavaScript": 30, "CSS": 30}, 3, ["JavaScript"]),
])
def test_the_weakest_skills_are_asked_first(client, auth, library, scores, count, expected):
    for session_id in ("w1", "w2"):
        sync_session(client, auth, session_id, scores)
    questions = start(client, auth, count=count)["questions"]
    assert [q["skill"] for q in questions[:len(expected)]] == expected
    assert [q["skill"] for q in questions if q["reason"] == "weakness"] == expected


def test_a_session_that_did_not_ask_a_skill_does_not_count_for_it(client, auth, library):
    sync_session(client, auth, "s1", {"CSS": 40})
    sync_session(client, auth, "s2", {"React": 85})
    css = next(s for s in client.get("/api/progress", headers=auth).json()["skills"] if s["skill"] == "CSS")
    assert css["sessions"] == 1 and css["weak"] is False


def test_cv_gaps_come_after_weaknesses_and_before_role_skills(client, auth, library):
    client.put("/api/profile", headers=auth, json={"skills": ["React", "JavaScript"], "cv": None, "shareWithEmployers": False})
    interview = start(client, auth, count=3)
    # CSS is a gap, and the lower-weighted role skill that the CV doesn't cover comes before React/JS
    assert interview["questions"][0]["skill"] == "CSS" and interview["questions"][0]["reason"] == "gap"


def test_a_skill_without_a_template_gets_a_generated_question(client, auth, library, db, monkeypatch):
    class Writer(LLMProvider):
        name = "gemini"

        def generate_json(self, prompt, schema, **context):
            if context["skill"] != "Python":
                raise AIUnavailable("only Python is written here")
            return {"skill": context["skill"], "text": f"How would you explain your use of {context['skill']} to a new teammate?",
                    "keywords": ["Function", "csv", "csv", "module", "testing"], "follow_up": "How would you test it?"}

    monkeypatch.setattr(ai, "get_provider", lambda: Writer())
    interview = start(client, auth, count=5)
    generated = next(q for q in interview["questions"] if q["skill"] == "Python")
    template = db.get(QuestionTemplate, generated["templateId"])
    assert template.source == "generated" and template.keywords == ["function", "csv", "module", "testing"]
    assert generated["question"].startswith("How would you explain")


def test_offline_stand_in_question_is_not_saved(client, auth, library, db):
    interview = start(client, auth, count=5)
    python = next(q for q in interview["questions"] if q["skill"] == "Python")
    assert python["templateId"] is None
    assert db.query(QuestionTemplate).filter_by(source="generated").count() == 0


def test_start_needs_exactly_one_of_role_or_job(client, auth, library):
    assert client.post("/api/interviews", headers=auth, json={}).status_code == 422
    assert client.post("/api/interviews", headers=auth, json={"roleId": "frontend", "jobId": "x"}).status_code == 422
    assert client.post("/api/interviews", headers=auth, json={"roleId": "nope"}).status_code == 404


# ---------- answers ----------

def test_a_short_answer_triggers_a_follow_up_and_both_answers_are_stored(client, auth, library, db):
    interview = start(client, auth)
    question = interview["questions"][0]
    res = answer(client, auth, interview, question, "I use it a lot.")
    body = res.json()
    assert res.status_code == 200 and body["needsFollowUp"] is True
    assert body["provider"] == "rules" and 1 <= len(body["tips"]) <= 3
    assert body["followUp"]["question"]
    before = body["score"]

    follow = client.post(f"/api/interviews/{interview['id']}/answers/{body['answerId']}/follow-up", headers=auth,
                         json={"answer": LONG_ANSWER})
    assert follow.status_code == 200, follow.text
    assert follow.json()["score"] > before and follow.json()["needsFollowUp"] is False

    stored = client.get(f"/api/interviews/{interview['id']}", headers=auth).json()["questions"][0]
    assert stored["answer"] == "I use it a lot."
    assert stored["followUp"] == {"question": body["followUp"]["question"], "answer": LONG_ANSWER, "before": before}
    again = client.post(f"/api/interviews/{interview['id']}/answers/{body['answerId']}/follow-up", headers=auth,
                        json={"answer": LONG_ANSWER})
    assert again.status_code == 409


def test_template_follow_up_is_used_and_a_good_answer_needs_none(client, auth, library):
    interview = start(client, auth, count=5)  # all four role skills plus a behavioural question
    by_template = {q["templateId"]: q for q in interview["questions"]}
    short = answer(client, auth, interview, by_template["q-css"], "Yes.").json()
    assert short["followUp"]["question"] == "Which breakpoints would you choose?"
    assert answer(client, auth, interview, by_template["q-js"], LONG_ANSWER).json()["needsFollowUp"] is False


def test_blank_and_repeated_answers_are_rejected(client, auth, library):
    interview = start(client, auth)
    q = interview["questions"][0]
    assert answer(client, auth, interview, q, "   ").status_code == 422
    assert answer(client, auth, interview, q, LONG_ANSWER).status_code == 200
    assert answer(client, auth, interview, q, LONG_ANSWER).status_code == 409
    assert client.post(f"/api/interviews/{interview['id']}/answers", headers=auth,
                       json={"questionId": "nope", "answer": "hello there"}).status_code == 404


# ---------- Gemini: clamping, Python scoring, privacy ----------

class FakeGemini(LLMProvider):
    name = "gemini"

    def __init__(self, evaluation):
        self.evaluation, self.prompts = evaluation, []

    def generate_json(self, prompt, schema, **context):
        self.prompts.append(prompt)
        if context["task"] == "evaluate":
            return self.evaluation
        if context["task"] == "follow_up":
            return {"question": "What would you change next time?"}
        raise AssertionError(context["task"])


def test_gemini_scores_are_clamped_and_the_overall_is_computed_in_python(client, auth, candidate, library, monkeypatch):
    fake = FakeGemini({"technical": 150, "relevance": 80, "completeness": 60, "clarity": -5, "communication": 70.5,
                       "overall": 99, "tips": ["a", "b", "c", "d"], "needs_follow_up": False})
    monkeypatch.setattr(ai, "get_provider", lambda: fake)
    interview = start(client, auth)
    q = next(q for q in interview["questions"] if q["type"] == "technical")
    body = answer(client, auth, interview, q, LONG_ANSWER).json()
    assert body["provider"] == "gemini"
    assert body["criteria"] == {"technical": 100, "relevance": 80, "completeness": 60, "clarity": 0, "communication": 71}
    assert body["score"] == js_round((100 * 2 + 80 * 2 + 60 * 2 + 0 * 1 + 71 * 1) / 8) == 69  # weights from evaluation_criteria
    assert body["tips"] == ["a", "b", "c"] and body["needsFollowUp"] is False

    prompt = fake.prompts[-1]
    assert LONG_ANSWER in prompt and "Frontend Developer" in prompt
    for private in (candidate["user"]["name"], candidate["user"]["email"], "Ayesha", "example.com"):
        assert private not in prompt


def test_gemini_flag_and_low_completeness_both_ask_for_a_follow_up(client, auth, library, monkeypatch):
    monkeypatch.setattr(ai, "get_provider", lambda: FakeGemini(
        {"technical": 90, "relevance": 90, "completeness": 90, "clarity": 90, "communication": 90, "tips": [], "needs_follow_up": True}))
    interview = start(client, auth)
    q = next(q for q in interview["questions"] if q["type"] == "technical")
    body = answer(client, auth, interview, q, LONG_ANSWER).json()
    assert body["needsFollowUp"] is True and body["tips"]  # empty tips get a default
    assert body["followUp"]["question"]


def test_invalid_gemini_output_falls_back_to_rules(client, auth, library, monkeypatch):
    monkeypatch.setattr(ai, "get_provider", lambda: FakeGemini({"relevance": "high"}))
    interview = start(client, auth)
    q = next(q for q in interview["questions"] if q["type"] == "technical")
    assert answer(client, auth, interview, q, LONG_ANSWER).json()["provider"] == "rules"


# ---------- finish & history ----------

def test_finish_computes_the_session_score(client, auth, library):
    interview = start(client, auth, count=3)
    scores = []
    for q in interview["questions"][:2]:  # the third question is skipped
        scores.append(answer(client, auth, interview, q, LONG_ANSWER).json()["score"])
    res = client.post(f"/api/interviews/{interview['id']}/finish", headers=auth)
    body = res.json()
    assert res.status_code == 200 and body["status"] == "completed"
    assert body["score"] == js_round(sum(scores) / 2) and body["summary"]["answered"] == 2
    assert len(body["questions"]) == 2 and body["summary"]["providers"] == ["rules"]

    assert client.post(f"/api/interviews/{interview['id']}/finish", headers=auth).json()["score"] == body["score"]
    assert answer(client, auth, interview, interview["questions"][2], LONG_ANSWER).status_code == 409

    history = client.get("/api/interviews", headers=auth).json()
    assert [h["id"] for h in history] == [interview["id"]] and history[0]["answeredCount"] == 2


def test_finishing_with_no_answers_is_refused(client, auth, library):
    interview = start(client, auth)
    assert client.post(f"/api/interviews/{interview['id']}/finish", headers=auth).status_code == 409


# ---------- progress ----------

def test_a_skill_below_the_threshold_in_two_sessions_is_weak(client, auth, library):
    sync_session(client, auth, "s1", {"CSS": 40, "React": 85})
    first = client.get("/api/progress", headers=auth).json()
    assert not any(s["weak"] for s in first["skills"])  # one session isn't a pattern yet

    sync_session(client, auth, "s2", {"CSS": 50, "React": 90})
    progress = client.get("/api/progress", headers=auth).json()
    css = next(s for s in progress["skills"] if s["skill"] == "CSS")
    assert css["weak"] is True and css["avg"] == 45 and css["sessions"] == 2 and css["trend"] == 10
    assert next(s for s in progress["skills"] if s["skill"] == "React")["weak"] is False
    assert progress["weaknessProfile"] == [{"skill": "CSS", "avg": 45, "sessions": 2, "trend": 10, "tip": "Practise CSS every day."}]
    assert progress["sessionsCompleted"] == 2 and len(progress["scoreTrend"]) == 2


def test_unfinished_interviews_do_not_count_as_progress(client, auth, library):
    interview = start(client, auth)
    answer(client, auth, interview, interview["questions"][0], "Short.")
    assert client.get("/api/progress", headers=auth).json()["sessionsCompleted"] == 0


# ---------- access ----------

def test_a_candidate_cannot_read_or_change_another_candidates_interview(client, auth, other_auth, library):
    interview = start(client, auth)
    url = f"/api/interviews/{interview['id']}"
    q = interview["questions"][0]
    assert client.get(url, headers=other_auth).status_code == 404
    assert client.post(f"{url}/answers", headers=other_auth, json={"questionId": q["id"], "answer": "Hello there"}).status_code == 404
    assert client.post(f"{url}/finish", headers=other_auth).status_code == 404
    assert client.get("/api/interviews", headers=other_auth).json() == []
    assert client.get(url, headers=auth).status_code == 200


def test_interview_endpoints_are_for_signed_in_candidates(client, auth, library):
    assert client.get("/api/interviews").status_code == 401
    assert client.get("/api/progress").status_code == 401


# ---------- Gemini omits a criterion: retry, then fill only the gap from rules ----------

class SequencedGemini(FakeGemini):
    """Returns the queued evaluations in order, then repeats the last one."""

    def __init__(self, *evaluations):
        super().__init__(evaluations[0])
        self.queue = list(evaluations)

    def generate_json(self, prompt, schema, **context):
        if context["task"] == "evaluate":
            self.prompts.append(prompt)
            return self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]
        return super().generate_json(prompt, schema, **context)


FULL = {"technical": 70, "relevance": 80, "completeness": 75, "clarity": 65, "communication": 60, "tips": ["a"]}
MISSING_TECH = {k: v for k, v in FULL.items() if k != "technical"}


def _technical(client, auth):
    interview = start(client, auth)
    return interview, next(q for q in interview["questions"] if q["type"] == "technical")


def test_a_missing_criterion_is_retried_with_a_stricter_prompt(client, auth, library, monkeypatch, caplog):
    fake = SequencedGemini(MISSING_TECH, FULL)
    monkeypatch.setattr(ai, "get_provider", lambda: fake)
    interview, q = _technical(client, auth)
    with caplog.at_level("WARNING"):
        body = answer(client, auth, interview, q, LONG_ANSWER).json()
    assert body["provider"] == "gemini" and body["criteria"]["technical"] == 70
    evals = [p for p in fake.prompts if "scoring one answer" in p]
    assert len(evals) == 2 and "MUST contain" not in evals[0] and "MUST contain" in evals[1]
    assert any("omitted criteria ['technical']" in r.message for r in caplog.records)
    assert LONG_ANSWER[:40] not in caplog.text  # answer text is never logged


def test_a_criterion_still_missing_after_the_retry_is_filled_from_rules_only(client, auth, library, monkeypatch, caplog):
    fake = SequencedGemini(MISSING_TECH, MISSING_TECH)
    monkeypatch.setattr(ai, "get_provider", lambda: fake)
    interview, q = _technical(client, auth)
    with caplog.at_level("WARNING"):
        body = answer(client, auth, interview, q, LONG_ANSWER).json()
    assert body["provider"] == "gemini+rules"
    c = body["criteria"]
    assert (c["relevance"], c["completeness"], c["clarity"], c["communication"]) == (80, 75, 65, 60)  # Gemini's kept
    assert isinstance(c["technical"], int) and 0 <= c["technical"] <= 100  # filled by the rules evaluator
    assert any("filling only those from the rules evaluator" in r.message for r in caplog.records)
    assert LONG_ANSWER[:40] not in caplog.text


def test_a_missing_required_criterion_is_handled_the_same_way(client, auth, library, monkeypatch):
    fake = SequencedGemini({k: v for k, v in FULL.items() if k != "clarity"})
    monkeypatch.setattr(ai, "get_provider", lambda: fake)
    interview, q = _technical(client, auth)
    body = answer(client, auth, interview, q, LONG_ANSWER).json()
    assert body["provider"] == "gemini+rules" and body["criteria"]["technical"] == 70


# ---------- the follow-up re-evaluation uses the same retry + fill-only-missing path ----------

def _ask_follow_up(client, auth, interview, q):
    first = answer(client, auth, interview, q, "Short.").json()
    assert first["needsFollowUp"] is True
    return first, lambda: client.post(f"/api/interviews/{interview['id']}/answers/{first['answerId']}/follow-up",
                                      headers=auth, json={"answer": LONG_ANSWER})


def test_follow_up_retries_a_missing_criterion_and_fills_only_the_gap(client, auth, library, monkeypatch):
    # the answer scores completeness 30 (asks a follow-up); the follow-up omits "technical" twice
    low = SequencedGemini({**FULL, "completeness": 30}, MISSING_TECH, MISSING_TECH)
    monkeypatch.setattr(ai, "get_provider", lambda: low)
    interview, q = _technical(client, auth)
    first, follow = _ask_follow_up(client, auth, interview, q)
    low.prompts.clear()
    body = follow().json()
    assert body["provider"] == "gemini+rules"
    c = body["criteria"]
    assert (c["relevance"], c["completeness"], c["clarity"], c["communication"]) == (80, 75, 65, 60)
    assert isinstance(c["technical"], int)
    assert len([p for p in low.prompts if "scoring one answer" in p]) == 2  # first try + stricter retry


def test_follow_up_survives_a_brief_gemini_failure(client, auth, library, monkeypatch):
    class Flaky(SequencedGemini):
        failures = 0

        def generate_json(self, prompt, schema, **context):
            if context["task"] == "evaluate" and self.armed and self.failures < 1:
                self.failures += 1
                raise AIUnavailable("Gemini API error 429")
            return super().generate_json(prompt, schema, **context)

    fake = Flaky({**FULL, "completeness": 30}, FULL)
    fake.armed = False
    monkeypatch.setattr(ai, "get_provider", lambda: fake)
    interview, q = _technical(client, auth)
    first, follow = _ask_follow_up(client, auth, interview, q)
    assert first["provider"] == "gemini"
    fake.armed = True
    body = follow().json()
    assert body["provider"] == "gemini" and body["criteria"]["technical"] == 70  # retried, not graded by rules
