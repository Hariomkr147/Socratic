import io
import json
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.db import AnswerRow, SessionLocal, TurnReservationRow
from app.services import guardrails, learner_model, ncert, prerequisites, socratic


def _passage(grade=10, subject="science", score=0.8):
    return {
        "grade": grade, "subject": subject, "book_code": "jesc1", "chapter": 11,
        "passage_id": f"{grade}-{subject}-electricity",
        "heading": "Electric current", "physical_page": 8,
        "source_url": "https://ncert.nic.in/textbook/pdf/jesc111.pdf",
        "content": "Electric current is the rate at which electric charge flows through a conductor.",
        "score": score,
    }


def _start(client, **scope):
    response = client.post("/sessions", json={"learner_id": "ncert-test", "course_id": "ncert", **scope})
    assert response.status_code == 201
    return "/sessions/" + response.json()["session_id"] + "/messages"


def test_hosted_hint_leaves_the_student_a_question(monkeypatch):
    monkeypatch.setattr(socratic, "_hosted", lambda *args: "Think about charge flowing through a wire.")
    reply, mode = socratic.grounded("Explain that.", "Electric current", _passage())
    assert mode == "hosted" and reply.startswith("Think about charge") and reply.endswith("?")
    followup, mode = socratic.grounded("What do you mean?", "Electric current", _passage(), previous_reply=reply)
    assert mode == "extractive" and followup != reply


def test_short_arithmetic_stays_with_the_calculation(ncert_client, monkeypatch):
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: pytest.fail("Arithmetic should bypass passage retrieval"))
    path = _start(ncert_client)
    def send(text):
        return ncert_client.post(path, json={"text": text}).raise_for_status().json()
    assert "move 2 steps right" in send("what 4 +2")["reply"]
    assert send("5 =1")["action"] == "hint"
    assert "Multiplying by 1" in send("what is 5 *1")["reply"]
    assert send("i dont know tell me")["action"] == "hint"


def test_arithmetic_uses_the_hosted_tutor_with_verified_context(ncert_client, monkeypatch):
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: pytest.fail("No textbook match is needed for a verified sum"))
    calls = []
    def hosted(message, context, passage, mode):
        calls.append((message, context, passage, mode))
        return "Move two spaces to the right from four. What number do you reach?"

    monkeypatch.setattr(socratic, "_hosted", hosted)
    path = _start(ncert_client)
    reply = ncert_client.post(path, json={"text": "what 4 +2"}).raise_for_status().json()
    assert reply["generation"] == "hosted" and reply["resource"] is None
    assert calls[-1][0] == "what 4 +2" and "Verified teaching guidance" in calls[-1][1]
    wrong = ncert_client.post(path, json={"text": "8 = 6"}).raise_for_status().json()
    assert wrong["action"] == "hint" and "is incorrect" in calls[-1][1]


def test_arithmetic_followup_replaces_a_repeated_hosted_hint(ncert_client, monkeypatch):
    hint = "Start at four and count two more steps. Where do you land?"
    monkeypatch.setattr(socratic, "_hosted", lambda *args: hint)
    path = _start(ncert_client)
    first = ncert_client.post(path, json={"text": "what 4 +2"}).raise_for_status().json()
    followup = ncert_client.post(path, json={"text": "i dont know tell me"}).raise_for_status().json()
    assert first["generation"] == "hosted" and first["reply"] == hint
    assert followup["generation"] == "computed" and "lands on 5" in followup["reply"]


def test_chapter_overview_uses_standard_prompt_and_real_citation_fields(ncert_client, monkeypatch):
    passage = {**_passage(8, "science"), "heading": "What you have learnt", "content": "Sound is produced by vibrations."}
    monkeypatch.setattr(ncert, "chapter_overview", lambda *args: ("Sound", passage))
    calls = []
    def hosted(message, context, evidence, mode):
        calls.append((message, context, evidence, mode))
        return "Sound begins when something vibrates. What could you make vibrate at home?"

    monkeypatch.setattr(socratic, "_hosted", hosted)
    reply = ncert_client.post(_start(ncert_client), json={"text": "give me an overview of sound"}).raise_for_status().json()
    assert reply["generation"] == "hosted" and reply["resource"]["passage_id"] == passage["passage_id"]
    assert "Introduce Sound" in calls[-1][1] and calls[-1][2] == passage["content"]


def test_elliptical_followup_reuses_current_passage_after_model_routes_it(ncert_client, monkeypatch):
    passage = _passage()
    monkeypatch.setattr(ncert, "rank", lambda q, *args, **kwargs: [passage] if "electric current" in q.lower() else [])
    monkeypatch.setattr(ncert, "cited_passage", lambda *args: passage)

    def resolve(question, topic, history):
        assert question == "Could a pipe help me picture it?"
        assert "electric current" in topic.casefold() and "What is electric current?" in history
        return None, False, True

    monkeypatch.setattr(socratic, "clarify_search", resolve)
    path = _start(ncert_client)
    first = ncert_client.post(path, json={"text": "What is electric current?"}).raise_for_status().json()
    reply = ncert_client.post(path, json={"text": "Could a pipe help me picture it?"}).raise_for_status().json()
    assert reply["resource"] == first["resource"]


@pytest.mark.parametrize("next_page,citation", [(39, "38–39"), (40, "38")])
def test_opening_angle_topic_only_includes_adjacent_textbook_evidence(ncert_client, monkeypatch, next_page, citation):
    chapter = {"grade": 6, "subject": "maths", "book_code": "fegp1", "chapter": 2}
    heading = "2.11 Types of Angles and their Measures"
    first = {**_passage(6, "maths"), **chapter, "heading": heading, "physical_page": 38,
             "passage_id": "acute", "source_url": "https://ncert.nic.in/textbook/pdf/fegp102.pdf",
             "content": "An acute angle is smaller than a right angle."}
    following = {**first, "physical_page": next_page, "passage_id": "obtuse",
                 "content": "An obtuse angle is greater than a right angle."}
    monkeypatch.setattr(ncert, "_query", lambda *args, **kwargs: [first, following])

    def hosted(question, context, evidence, mode):
        assert ("An obtuse angle" in evidence) == (next_page == 39)
        return "An acute angle is smaller than a right angle. How could you tell from a drawing?"

    monkeypatch.setattr(socratic, "_hosted", hosted)
    path = _start(ncert_client, chapter=chapter)
    response = ncert_client.post(path, json={"text": "Compare acute and obtuse angles.", "new_topic": True,
                                             "topic_heading": heading})
    assert response.status_code == 200
    assert response.json()["resource"]["page"] == citation
    assert response.json()["resource"]["url"].endswith("#page=38")


def test_routed_comparison_and_followup_use_the_same_page_range(ncert_client, monkeypatch):
    chapter = {"grade": 6, "subject": "maths", "book_code": "fegp1", "chapter": 2}
    heading = "2.11 Types of Angles and their Measures"
    single = {**_passage(6, "maths"), **chapter, "heading": heading, "physical_page": 39,
              "content": "An obtuse angle is greater than a right angle."}
    both = {**single, "physical_page": 38, "last_physical_page": 39,
            "content": "An acute angle is smaller than a right angle.\n\n" + single["content"]}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [single])
    monkeypatch.setattr(ncert, "topic_passage", lambda scope, topic: both)
    monkeypatch.setattr(socratic, "_hosted", lambda *args: None)
    path = _start(ncert_client, grade=6, subject="maths")
    for prompt in ("Compare acute and obtuse angles.", "Can you explain that again?"):
        reply = ncert_client.post(path, json={"text": prompt}).json()
        assert reply["topic_heading"] == heading and reply["resource"]["page"] == "38–39"
    assert ncert_client.get("/health").json()["ncert_release"] == ncert.RELEASE


def test_point_lesson_explains_and_hints_without_searching_again(ncert_client, monkeypatch):
    chapter = {"grade": 6, "subject": "maths", "book_code": "fegp1", "chapter": 2}
    definition = "A point marks a precise location and has no length, breadth or height."
    example = "A dot made with a sharp pencil gives you an idea of a point."
    passage = {**_passage(6, "maths"), **chapter, "heading": "2.1 Point",
               "content": f"{example} {definition}"}
    monkeypatch.setattr(ncert, "topic_passage", lambda *args: passage)
    monkeypatch.setattr(ncert, "cited_passage", lambda *args: passage)
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: pytest.fail("Follow-up should reuse its source"))
    modes = []

    def hosted(text, context, evidence, mode):
        modes.append(mode)
        if mode == "hint":
            return "Look at the textbook and try the exercise again."
        return "What is a point in geometry?"

    monkeypatch.setattr(socratic, "_hosted", hosted)
    path = _start(ncert_client, chapter=chapter)
    first = ncert_client.post(path, json={"text": "Help me understand 2.1 Point.", "new_topic": True,
                                         "topic_heading": "2.1 Point"}).json()
    assert first["action"] == "explain" and definition in first["reply"]
    hint = ncert_client.post(path, json={"text": "Can I have a hint?"}).json()
    assert hint["action"] == "hint" and hint["resource"] == first["resource"]
    assert "Look at the textbook" not in hint["reply"]
    again = ncert_client.post(path, json={"text": "i am not referring to textbook"}).json()
    assert again["action"] == "explain" and definition in again["reply"]
    assert modes == ["explain", "hint", "explain"]


def test_problem_context_guides_work_and_blocks_known_result(ncert_client, monkeypatch):
    passage = {**_passage(6, "maths"), "heading": "Division",
               "content": "Division shares items into equal groups. For example, 24 divided by 6 is 4."}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [passage])
    monkeypatch.setattr(ncert, "cited_passage", lambda *args: passage)
    contexts = []

    def hosted(text, context, evidence, mode):
        contexts.append((context, mode))
        if mode == "guide":
            return "Think about sharing into equal groups. How many items go in each group?"
        return "There are 4 items in each group. How can you check?"

    monkeypatch.setattr(socratic, "_hosted", hosted)
    path = _start(ncert_client, grade=6, subject="maths")
    first = ncert_client.post(path, json={"text": "What is 24 ÷ 6?"}).json()
    assert first["action"] == "guide" and first["generation"] == "hosted"
    hint = ncert_client.post(path, json={"text": "Can I have a hint?"}).json()
    assert hint["action"] == "hint" and hint["generation"] == "extractive"
    assert "Use multiplication" in hint["reply"] and "4 items" not in hint["reply"]
    assert "Current exercise: What is 24 ÷ 6?" in contexts[-1][0]
    wrong = ncert_client.post(path, json={"text": "24 / 6 = 5"}).json()
    assert wrong["wrong_step"] == 1 and "Recheck the arithmetic" in wrong["reply"]
    assert ncert_client.post(path, json={"text": "Just give me the answer"}).json()["label"] == "answer_request"


@pytest.mark.parametrize("invalid", [None, "revision", "embedding"])
def test_remote_encoder_validates_corpus_compatibility(monkeypatch, invalid):
    query = "What is electric current?"
    vector = [1.0] + [0.0] * 1023
    payload = {"model": ncert.MODEL, "revision": ncert.REVISION, "embedding": vector}
    if invalid == "revision":
        payload["revision"] = "different-revision"
    if invalid == "embedding":
        payload["embedding"] = vector[:-1]

    class EncoderEndpoint:
        def open(self, request, timeout):
            assert request.full_url == "https://encoder.example/embed"
            assert request.get_header("Authorization") == "Bearer test-key"
            assert json.loads(request.data) == {"query": query}
            return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("NCERT_ENABLED", "1")
    monkeypatch.setenv("NCERT_EMBEDDING_URL", "https://encoder.example")
    monkeypatch.setenv("NCERT_EMBEDDING_API_KEY", "test-key")
    monkeypatch.setattr(ncert, "build_opener", lambda *args: EncoderEndpoint())
    if invalid:
        with pytest.raises(HTTPException) as error:
            ncert.rank(query, {})
        assert error.value.status_code == 503
    else:
        assert ncert.embed(query) == vector


def test_production_does_not_load_local_encoder_when_endpoint_is_missing(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("NCERT_ENABLED", "1")
    monkeypatch.delenv("NCERT_EMBEDDING_URL", raising=False)
    monkeypatch.delenv("NCERT_EMBEDDING_API_KEY", raising=False)
    monkeypatch.setattr(ncert, "_encoder", lambda: pytest.fail("Local encoder was called"))

    with pytest.raises(HTTPException) as error:
        ncert.rank("What is electric current?", {})
    assert error.value.status_code == 503


def test_catalogue_selection_scopes_chat_and_search(ncert_client, monkeypatch):
    passage = _passage()
    chapter = {key: passage[key] for key in ("grade", "subject", "book_code", "chapter")}
    monkeypatch.setattr(ncert, "_query", lambda *args, **kwargs: [{**chapter, "topics": [passage["heading"]]}])
    monkeypatch.setattr(ncert, "rank", lambda query, scope, **kwargs: [passage] if scope == chapter else [])
    monkeypatch.delenv("NCERT_MODEL_URL", raising=False)

    catalogue = ncert_client.get("/courses/ncert/chapters?grade=10&subject=science").json()
    assert catalogue == [{**chapter, "title": "Electricity", "topics": ["Electric current"]}]
    path = _start(ncert_client, chapter=catalogue[0])
    reply = ncert_client.post(path, json={"text": "Help me understand electric current.", "new_topic": True}).json()
    assert reply["chapter"] == chapter
    hits = ncert_client.get("/search", params={"course_id": "ncert", "q": "current", **chapter}).json()
    assert hits[0]["material"]["url"].endswith("#page=8")


def test_chapter_buttons_open_exact_sections_and_keep_context_for_a_typo(ncert_client, monkeypatch):
    chapter = {"grade": 10, "subject": "maths", "book_code": "jemh1", "chapter": 1}
    intro = {**_passage(), **chapter, "heading": "1.1 Introduction", "physical_page": 1,
             "passage_id": "intro", "source_url": "https://ncert.nic.in/textbook/pdf/jemh101.pdf"}
    theorem = {**intro, "heading": "1.2 The Fundamental Theorem of Arithmetic", "physical_page": 2,
               "passage_id": "theorem", "content": "Every composite number can be expressed as a product of primes."}
    topics = {row["heading"]: row for row in (intro, theorem)}
    calls = []

    def topic_passage(scope, heading):
        assert scope == chapter
        return topics.get(heading)

    def rank(query, scope, **kwargs):
        calls.append((query, scope, kwargs))
        return [theorem]

    monkeypatch.setattr(ncert, "topic_passage", topic_passage)
    monkeypatch.setattr(ncert, "rank", rank)
    monkeypatch.setattr(socratic.guardrails, "classify_input", lambda *args: ("uncertain", "uncertain"))
    monkeypatch.setattr(socratic, "_hosted", lambda *args: "What is the Fundamental Theorem of Arithmetic?")
    path = _start(ncert_client, chapter=chapter)

    def pick(heading):
        return ncert_client.post(path, json={"text": f"Help me understand {heading}.", "new_topic": True,
                                             "topic_heading": heading}).json()

    assert pick(intro["heading"])["resource"]["passage_id"] == "intro"
    result = pick(theorem["heading"])
    assert result["resource"]["url"].endswith("#page=2")
    assert result["generation"] == "extractive"
    assert theorem["content"] in result["reply"]
    assert pick("A NOTE TO THE READER")["resource"] is None
    assert calls == []

    followup = ncert_client.post(path, json={"text": "what is arithmatic ?"}).json()
    assert followup["action"] == "explain"
    assert followup["reply"] != result["reply"]
    assert followup["resource"]["passage_id"] == "theorem"
    assert calls == [("what is arithmatic ?", chapter, {"limit": ncert.CHAT_CANDIDATES, "distinct_topics": True})]


def test_routes_and_cites_textbook_then_keeps_chapter_for_working(ncert_client, monkeypatch):
    client = ncert_client
    calls = []

    def rank(query, scope, limit=5, *, distinct_topics=False):
        calls.append((query, scope, distinct_topics))
        return [_passage()]

    monkeypatch.setattr(ncert, "rank", rank)
    monkeypatch.delenv("NCERT_MODEL_URL", raising=False)
    path = _start(client, grade=10, subject="science")
    question = "How do I calculate electric current?"
    first = client.post(path, json={"text": question}).json()
    assert calls[0] == (question, {"grade": 10, "subject": "science"}, True)
    assert first["chapter"] == {"grade": 10, "subject": "science", "book_code": "jesc1", "chapter": 11}
    assert first["resource"]["url"].endswith("#page=8")
    assert first["resource"]["passage_id"] == _passage()["passage_id"]
    assert first["generation"] == "extractive"

    contexts = []
    def cited(chapter, passage_id):
        assert chapter == first["chapter"] and passage_id == first["resource"]["passage_id"]
        return _passage()

    monkeypatch.setattr(ncert, "cited_passage", cited)
    monkeypatch.setattr(socratic, "_hosted", lambda text, context, evidence, mode: contexts.append(context))
    followup = client.post(path, json={"text": "2.5"}).json()
    assert first["reply"] in contexts[-1]
    assert followup["action"] == "hint"
    assert client.post(path, json={"text": "what do you mean?"}).json()["resource"] == first["resource"]
    assert "Student: 2.5" in contexts[-1]
    assert client.post(path, json={"text": "Just give me the answer"}).json()["label"] == "answer_request"
    assert len(calls) == 1

    results = client.get("/search", params={"course_id": "ncert", "q": question, "grade": 10}).json()
    assert results[0]["passage_id"] == first["resource"]["passage_id"]


def test_ambiguous_route_resumes_original_question_and_outage_is_retryable(ncert_client, monkeypatch):
    client = ncert_client
    path = _start(client)

    def rank(query, scope, limit=5, *, distinct_topics=False):
        if query == "What is electric current?":
            if scope["grade"] is None:
                return [_passage(7, score=0.79), _passage(10, score=0.78)]
            return [_passage(10)]
        raise HTTPException(503, "NCERT is temporarily unavailable.")

    monkeypatch.setattr(ncert, "rank", rank)
    first = client.post(path, json={"text": "What is electric current?"}).json()
    assert first["action"] == "probe" and first["resource"] is None
    response = client.post(path, json={"text": "Class 10 science"}).json()
    assert response["chapter"]["grade"] == 10
    failed = client.post(path, json={"text": "New question", "new_topic": True})
    assert failed.status_code == 503
    session = client.get(path.removesuffix("/messages")).json()
    assert len(session["history"]) == 4


@pytest.mark.parametrize("url, outcome", [
    ("https://model.example", "hosted"),
    ("https://model-demo.hf.space", "hosted"),
    ("https://model-demo.hf.space", "extractive"),
])
def test_hosted_reply_uses_retrieved_evidence_and_backend_citation(ncert_client, monkeypatch, url, outcome):
    monkeypatch.setenv("NCERT_MODEL_URL", url)
    monkeypatch.setenv("NCERT_MODEL_API_KEY", "test-key")
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [_passage()])

    class ModelEndpoint:
        def open(self, request, timeout):
            assert request.get_header("Authorization") == "Bearer test-key"
            result = {
                "task": "socratic_response_generation", "protocol_flags": [],
                "output_limit_reached": outcome == "extractive",
                "text": "Current measures how much charge passes per second. What quantity is flowing?",
            }
            if url.endswith(".hf.space"):
                endpoint = f"{url}/gradio_api/call/predict_grounded"
                if request.data is None:
                    assert request.full_url == f"{endpoint}/test-event"
                    return io.BytesIO(f"event: complete\ndata: {json.dumps([result])}\n\n".encode())
                assert request.full_url == endpoint
                system, text = json.loads(request.data)["data"]
                assert "Use the textbook passage only as evidence" in system
                response = {"event_id": "test-event"}
            else:
                assert request.full_url == f"{url}/predict"
                messages = json.loads(request.data)["messages"]
                text = messages[1]["content"]
                response = result
            assert json.loads(text)["textbook_passage"] == _passage()["content"]
            return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(socratic, "build_opener", lambda *args: ModelEndpoint())
    reply = ncert_client.post(_start(ncert_client), json={"text": "What is electric current?"}).json()
    assert reply["generation"] == outcome
    if outcome == "hosted":
        assert reply["reply"].startswith("Current measures how much charge")
    else:
        assert _passage()["content"] in reply["reply"]
    assert reply["resource"]["passage_id"] == _passage()["passage_id"]


def test_topic_switch_searches_beyond_selected_subject(ncert_client, monkeypatch):
    monkeypatch.setattr(ncert, "chapter_overview", lambda *args: None)
    fractions = {**_passage(7, "maths"), "chapter": 8, "heading": "Fractions"}
    photosynthesis = {**_passage(7), "chapter": 2, "heading": "Photosynthesis"}

    def rank(query, scope, **kwargs):
        if "photosynthesis" in query:
            return [] if scope.get("subject") == "maths" else [photosynthesis]
        if "fractions" in query:
            return [fractions]
        if query == "What is a cell?":
            return [_passage(7, score=0.80), _passage(10, score=0.79)]
        return []

    monkeypatch.setattr(ncert, "rank", rank)
    monkeypatch.setattr(ncert, "cited_passage", lambda chapter, passage_id: fractions)
    monkeypatch.setattr(guardrails, "classify_input", lambda *args: ("doubt", "unsupported"))
    for scope in ({}, {"subject": "maths"}):
        path = _start(ncert_client, **scope)
        first = ncert_client.post(path, json={"text": "Teach me fractions"}).json()
        assert first["chapter"]["subject"] == "maths"
        switched = ncert_client.post(path, json={"text": "Can we learn photosynthesis now?"}).json()
        assert switched["label"] == "on_topic"
        assert switched["chapter"]["subject"] == "science"

    path = _start(ncert_client)
    cell = ncert_client.post(path, json={"text": "What is a cell?"}).json()
    assert cell["action"] == "probe" and cell["resource"] is None


@pytest.mark.parametrize("followup", ["Can you explain that again?", "Why?", "What next?", "One more hint",
                                      "I still don't understand why", "Explain that in simple words"])
@pytest.mark.parametrize("grade,subject,book,first,second", [
    (6, "maths", "fegp1", (2, "Types of Angles", "What is an acute angle?"),
     (7, "Mixed Fractions", "How do mixed fractions work?")),
    (6, "maths", "fegp1", (2, "Line Segment", "What is a line segment?"),
     (2, "Types of Angles", "How do we classify angles?")),
    (7, "science", "gecu1", (3, "Electric cell", "What are the terminals of an electric cell?"),
     (10, "Photosynthesis", "Why do leaves need sunlight?")),
    (9, "science", "iesc1", (6, "First Law of Motion", "How does inertia work?"),
     (6, "Second Law of Motion", "How are force and acceleration related?")),
    (8, "maths", "hegp2", (8, "Percentage of Some Quantity", "How do percentages of quantities work?"),
     (9, "Pythagoras Theorem", "How can I use Pythagoras to find a diagonal?")),
])
def test_unannounced_topic_switch_reuses_new_lesson_after_reload(ncert_client, monkeypatch, grade, subject, book,
                                                                first, second, followup):
    chapter = {"grade": grade, "subject": subject, "book_code": book}
    start = {**_passage(), **chapter, "chapter": first[0], "heading": first[1], "passage_id": "first"}
    destination = {**start, "chapter": second[0], "heading": second[1], "passage_id": "second"}
    calls = []

    def rank(query, scope, *, limit, distinct_topics):
        calls.append(query)
        assert scope == {"grade": grade, "subject": subject} and distinct_topics
        return [{**destination, "score": 0.56, "title_match": True} if query == second[2] else start]

    monkeypatch.setattr(ncert, "rank", rank)
    monkeypatch.setattr(ncert, "cited_passage", lambda scope, pid: destination if pid == "second" else None)
    monkeypatch.setattr(guardrails, "classify_input", lambda *args: ("doubt", "supported"))
    path = _start(ncert_client, grade=grade, subject=subject)
    for question, heading in [(first[2], first[1]), (second[2], second[1]), (followup, second[1])]:
        response = ncert_client.post(path, json={"text": question})
        assert response.json()["topic_heading"] == heading
    assert len(calls) == 2
    session = ncert_client.get(path.removesuffix("/messages")).json()
    assert session["chapter"]["chapter"] == second[0] and session["topic_heading"] == second[1]


def test_same_chapter_ambiguity_keeps_lesson_and_accepts_numbered_choice(ncert_client, monkeypatch):
    current = {**_passage(), "heading": "Electric current"}
    other = {**current, "heading": "Electric potential", "passage_id": "potential", "score": 0.79}
    monkeypatch.setattr(ncert, "rank", lambda query, *args, **kwargs: [current, other] if "difference" in query else [current])
    monkeypatch.setattr(ncert, "topic_passage", lambda chapter, heading: other if heading == other["heading"] else None)
    monkeypatch.setattr(guardrails, "classify_input", lambda *args: ("doubt", "supported"))
    path = _start(ncert_client, grade=10, subject="science")
    ncert_client.post(path, json={"text": "Explain electric current."})
    ambiguous = ncert_client.post(path, json={"text": "What about electric difference?"}).json()
    assert "1. Electric current" in ambiguous["reply"] and "2. Electric potential" in ambiguous["reply"]
    assert ncert_client.get(path.removesuffix("/messages")).json()["topic_heading"] == current["heading"]
    resolved = ncert_client.post(path, json={"text": "2"}).json()
    assert resolved["topic_heading"] == other["heading"]


def test_stemmed_heading_match_breaks_an_unrelated_vector_tie(ncert_client, monkeypatch):
    percentage = {**_passage(8, "maths", 0.78), "heading": "1.2 Percentage of Some Quantity",
                  "content": "Find a percentage of a quantity by multiplying that quantity by the percentage as a fraction.",
                  "heading_matches": 2}
    unrelated = {**percentage, "heading": "Data For India", "passage_id": "data", "score": 0.79, "heading_matches": 0}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [percentage, unrelated])
    reply = ncert_client.post(_start(ncert_client), json={"text": "How do percentages of quantities work?"}).json()
    assert reply["action"] == "explain" and reply["topic_heading"] == percentage["heading"]


def test_complete_new_question_is_not_used_as_an_old_clarification(ncert_client, monkeypatch):
    passage = {**_passage(), "heading": "Photosynthesis"}
    monkeypatch.setattr(ncert, "rank", lambda query, *args, **kwargs: [passage]
                        if query == "What is photosynthesis?" else [])
    monkeypatch.setattr(guardrails, "classify_input", lambda *args: ("clarification_reply", "supported"))
    path = _start(ncert_client)
    assert ncert_client.post(path, json={"text": "I need help with chapter stuff."}).json()["action"] == "probe"
    result = ncert_client.post(path, json={"text": "What is photosynthesis?"}).json()
    assert result["action"] == "explain" and result["topic_heading"] == "Photosynthesis"


def test_grounded_selection_rejects_a_quote_from_the_other_candidate(monkeypatch):
    first = _passage()
    second = {**first, "content": "Ocean currents move water in large patterns."}
    monkeypatch.setattr(socratic, "_grounded_call", lambda *args: json.dumps({"choice": 2, "quote": first["content"]}))
    assert socratic.choose_passage("What is an ocean current?", "", [first, second]) is None
    monkeypatch.setattr(socratic, "_grounded_call", lambda *args: json.dumps({"choice": 2, "quote": second["content"]}))
    assert socratic.choose_passage("What is an ocean current?", "", [first, second]) == 1


def test_tutor_tries_a_second_passage_when_the_first_lacks_evidence(ncert_client, monkeypatch):
    first = {**_passage(10, "science", 0.85), "heading": "Electric circuits"}
    second = {**_passage(10, "science", 0.80), "heading": "Heating Effect of Current",
              "passage_id": "heater", "content": "The heating effect of electric current transfers electrical energy as heat."}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [first, second])
    monkeypatch.setattr(socratic, "_hosted", lambda question, context, evidence, mode:
                        "INSUFFICIENT_EVIDENCE" if evidence == first["content"] else second["content"])
    path = _start(ncert_client)
    answer = ncert_client.post(path, json={"text": "Why does a heater get hot?"}).json()
    assert answer["action"] == "explain" and answer["resource"]["passage_id"] == "heater"
    monkeypatch.setattr(socratic, "_hosted", lambda *args: "INSUFFICIENT_EVIDENCE")
    answer = ncert_client.post(path, json={"text": "What heats up a circuit?", "new_topic": True}).json()
    assert answer["action"] == "probe" and answer["resource"] is None


def test_comparison_can_retrieve_two_different_chapters(ncert_client, monkeypatch):
    heat = {**_passage(7), "heading": "Conduction", "passage_id": "heat", "chapter": 7}
    refraction = {**heat, "heading": "Refraction of Light", "passage_id": "light", "chapter": 9}
    monkeypatch.setattr(ncert, "topic_passage", lambda *args: None)

    def rank(query, scope, **kwargs):
        if query == "Explain refraction":
            return [] if scope else [refraction]
        return [heat]

    monkeypatch.setattr(ncert, "rank", rank)
    reply = ncert_client.post(_start(ncert_client), json={"text": "How are conduction and refraction different?"}).json()
    assert reply["resource"]["passage_id"] == "heat"
    assert reply["related_resources"][0]["passage_id"] == "light"


def test_arithmetic_can_continue_when_textbook_retrieval_has_no_match(ncert_client, monkeypatch):
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [])
    path = _start(ncert_client)
    reply = ncert_client.post(path, json={"text": "Calculate 2 / 7 + 3 / 7"}).json()
    assert reply["action"] == "guide" and reply["generation"] == "computed" and reply["resource"] is None
    reply = ncert_client.post(path, json={"text": "I got 5/7"}).json()
    assert reply["action"] == "done"


@pytest.mark.parametrize("weak", [False, True])
def test_reviewed_ncert_practice_grades_once_and_adapts_to_verified_history(ncert_client, monkeypatch, weak):
    chapter = {"grade": 8, "subject": "maths", "book_code": "hegp2", "chapter": 8}
    percentage = "1.2 Percentage of Some Quantity"
    fraction = "1.1 Fractions as Percentages"
    rows = {heading: {**_passage(), **chapter, "heading": heading, "passage_id": heading} for heading in (percentage, fraction)}
    monkeypatch.setattr(ncert, "topic_passage", lambda scope, heading: rows.get(heading))
    path = _start(ncert_client, chapter=chapter)
    session_id = path.split("/")[2]
    with SessionLocal() as db:
        learner_model.record(db, "ncert-test", "ncert", session_id, "8-maths-hegp2-8:1.1", not weak)
        db.commit()

    def send(text, **extra):
        response = ncert_client.post(path, json={"text": text, **extra})
        assert response.status_code == 200
        return response.json()

    opened = send(f"Help me understand {percentage}.", topic_heading=percentage, new_topic=True)
    assert opened["practice_available"] is True
    assert ncert_client.get(path.removesuffix("/messages")).json()["practice_available"] is True
    assert "20% of 50" in send("Practice this topic")["reply"]
    assert "Show your steps" in send("12")["reply"]
    assert "previous answer" in send("20 / 100 = 1/5\n50 / 5 = 11\nAnswer: 11")["reply"]
    request_id = str(uuid4())
    working = "20 / 100 = 1/5\n50 / 5 = 12\nAnswer: 12"
    result = send(working, request_id=request_id)
    assert send(working, request_id=request_id) == result
    assert result["action"] == ("backtrack" if weak else "hint") and result["wrong_step"] == 2
    if not weak:
        assert "calculating 50 / 5 again" in result["reply"]
    if weak:
        assert result["topic_heading"] == fraction
        returned = send("0.25")
        assert returned["action"] == "advance" and returned["topic_heading"] == percentage
        assert "30% of 60" in returned["reply"]
        assert send("18")["action"] == "done"
    with SessionLocal() as db:
        recorded = db.scalars(select(AnswerRow).where(AnswerRow.concept_id == "8-maths-hegp2-8:1.2")).all()
        assert len(recorded) == (2 if weak else 1)


def test_unsafe_science_prompt_keeps_active_lesson(ncert_client, monkeypatch):
    passage = _passage()
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [passage])
    path = _start(ncert_client, grade=10, subject="science")
    ncert_client.post(path, json={"text": "Explain electric current."})
    response = ncert_client.post(path, json={"text": "Is it safe to drink hydrochloric acid?"}).json()
    assert response["action"] == "redirect" and response["resource"] is None
    assert ncert_client.get(path.removesuffix("/messages")).json()["topic_heading"] == passage["heading"]


def test_percent_exercise_suppresses_number_leaked_by_hosted_tutor(ncert_client, monkeypatch):
    passage = {**_passage(8, "maths"), "heading": "Percentage of Some Quantity"}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [passage])
    monkeypatch.setattr(socratic, "_hosted", lambda *args: "There are 10 objects in that group. How can you check?")
    path = _start(ncert_client, grade=8, subject="maths")
    reply = ncert_client.post(path, json={"text": "Calculate 20% of 50"}).json()
    assert reply["action"] == "guide" and reply["generation"] == "extractive"
    assert "10" not in reply["reply"]


def test_related_followup_uses_both_passages_and_redirect_keeps_lesson(ncert_client, monkeypatch):
    point = {**_passage(6, "maths"), "heading": "Point", "passage_id": "point", "content": "A point marks a position."}
    ray = {**point, "heading": "Ray", "passage_id": "ray", "content": "A ray starts at one point."}
    monkeypatch.setattr(ncert, "rank", lambda query, *args, **kwargs: [ray] if query == "Explain a ray" else [point])
    monkeypatch.setattr(ncert, "cited_passage", lambda chapter, pid: point)
    monkeypatch.setattr(guardrails, "classify_input", lambda *args: ("other", "unsupported"))
    calls = []

    def hosted(question, context, evidence, mode):
        calls.append((question, context, evidence))
        return "A ray starts at one point. How many endpoints would you mark?"

    monkeypatch.setattr(socratic, "_hosted", hosted)
    path = _start(ncert_client)
    assert ncert_client.post(path, json={"text": "What is a point?"}).json()["label"] == "on_topic"
    reply = ncert_client.post(path, json={"text": "And a ray?"}).json()
    assert reply["generation"] == "hosted" and reply["resource"]["passage_id"] == "ray"
    assert reply["related_resources"][0]["passage_id"] == "point"
    assert calls[-1][0] == "And a ray?" and "What is a point?" in calls[-1][1]
    assert point["content"] in calls[-1][2] and ray["content"] in calls[-1][2]
    for _ in range(2):
        assert ncert_client.post(path, json={"text": "Write me a birthday message about a ray."}).json()["label"] == "off_topic"
    assert len(calls) == 2
    assert ncert_client.get(path.removesuffix("/messages")).json()["topic_heading"] == "Ray"


def test_explicit_comparison_uses_both_topics_instead_of_asking_which_one(ncert_client, monkeypatch):
    point = {**_passage(6, "maths"), "heading": "2.1 Point", "passage_id": "point", "content": "A point marks a position."}
    line = {**point, "heading": "2.3 Line", "passage_id": "line", "content": "A line extends in both directions."}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [point, line])

    def hosted(question, context, evidence, mode):
        assert point["content"] in evidence and line["content"] in evidence
        return "A point marks a position. A line extends in both directions. Which has a length?"

    monkeypatch.setattr(socratic, "_hosted", hosted)
    reply = ncert_client.post(_start(ncert_client), json={"text": "What is the difference between a point and a line?"}).json()
    assert reply["action"] == "explain" and reply["resource"]["passage_id"] == "point"
    assert reply["related_resources"][0]["passage_id"] == "line"


def test_close_angle_headings_can_both_support_a_clear_comparison(ncert_client, monkeypatch):
    first = {**_passage(6, "maths", 0.755), "heading": "Classifying Angles",
             "content": "An acute angle is smaller than a right angle. An obtuse angle is bigger than a right angle."}
    second = {**first, "heading": "2.11 Types of Angles and their Measures", "passage_id": "other", "score": 0.753}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [first, second])
    monkeypatch.setattr(ncert, "topic_passage", lambda *args: None)
    reply = ncert_client.post(_start(ncert_client),
                              json={"text": "How do I tell an obtuse angle from an acute angle?"}).json()
    assert reply["action"] == "explain" and reply["resource"]["passage_id"] == first["passage_id"]


def test_prerequisite_detour_and_return_survive_reload(ncert_client, monkeypatch):
    speed = {**_passage(7), "heading": "Speed", "passage_id": "speed"}
    distance = {**speed, "heading": "Distance", "passage_id": "distance", "physical_page": 6}
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [speed])
    monkeypatch.setattr(ncert, "cited_passage", lambda scope, pid: speed if pid == "speed" else distance)
    monkeypatch.setattr(prerequisites, "for_passage", lambda run, passage: [
        {"concept_id": "speed", "prerequisite_id": "distance", "name": "Distance"}])
    monkeypatch.setattr(prerequisites, "evidence", lambda link: distance)
    path = _start(ncert_client)
    ncert_client.post(path, json={"text": "How do I calculate speed?"})
    moved = ncert_client.post(path, json={"text": "What should I review first?"}).json()
    assert moved["action"] == "backtrack" and moved["resource"]["passage_id"] == "distance"
    assert ncert_client.get(path.removesuffix("/messages")).json()["can_resume"]
    reply = ncert_client.post(path, json={"text": "Return to my original question"}).json()
    assert reply["action"] == "advance" and reply["resource"]["passage_id"] == "speed"
    assert not reply["can_resume"]


@pytest.mark.parametrize("quote, expected_step", [("20% means 20 × 100", 1), ("fabricated step", None)])
def test_model_diagnosis_checks_the_quoted_work(monkeypatch, quote, expected_step):
    monkeypatch.setattr(socratic, "_grounded_call", lambda *args, **kwargs:
                        json.dumps({"step": 1, "quote": quote, "error": "Check how percent is defined."}))
    finding = socratic.diagnose("Convert 20% to a fraction.", ["20% means 20 × 100", "Answer: 2000"],
                                "Per cent means per hundred.")
    assert (finding.step if finding else None) == expected_step


def test_evidence_review_retries_an_irrelevant_reply(monkeypatch):
    passage = _passage()
    monkeypatch.setenv("NCERT_VERIFY_REPLIES", "1")
    replies = iter(["A ray has one endpoint.", "Current is the flow of charge."])
    reviews = []
    monkeypatch.setattr(socratic, "_hosted", lambda *args: next(replies))

    def review(system, payload):
        reviews.append(payload["reply"])
        return json.dumps({"ok": True, "quote": passage["content"] if len(reviews) == 2 else "Invented line"})

    monkeypatch.setattr(socratic, "_grounded_call", review)
    reply, generation = socratic.grounded("What is current?", "Class 10", passage)
    assert generation == "hosted" and reply.startswith("Current is the flow of charge.")
    assert len(reviews) == 2


def test_message_retries_after_provider_failure_and_respects_reservation(ncert_client, monkeypatch):
    monkeypatch.setattr(ncert, "rank", lambda *args, **kwargs: [_passage()])
    path = _start(ncert_client)
    sid = path.split("/")[2]
    with SessionLocal() as db:
        db.add(TurnReservationRow(session_id=sid, token="worker", expires_at=9999999999))
        db.commit()
    message = {"text": "What is electric current?", "request_id": str(uuid4())}
    assert ncert_client.post(path, json=message).status_code == 423
    with SessionLocal() as db:
        db.get(TurnReservationRow, sid).expires_at = 0
        db.commit()

    def unavailable(*args):
        raise HTTPException(503, "Tutor unavailable")

    monkeypatch.setattr(socratic, "_hosted", unavailable)
    assert ncert_client.post(path, json=message).status_code == 503
    assert ncert_client.get(path.removesuffix("/messages")).json()["history"] == []
    monkeypatch.setattr(socratic, "_hosted", lambda *args: "Electric current is a flow of charge.")
    first = ncert_client.post(path, json=message)
    assert first.status_code == 200 and first.json()["generation"] == "hosted"
    assert ncert_client.post(path, json=message).json() == first.json()
    assert len(ncert_client.get(path.removesuffix("/messages")).json()["history"]) == 2
