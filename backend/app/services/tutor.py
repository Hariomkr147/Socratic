"""One tutoring turn: guardrails -> learner model -> controller -> Socratic model -> guardrails."""
import re
from difflib import get_close_matches

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import SessionRow, TurnRow
from ..schemas import Action, Concept, InputLabel, Question, Resource, TutorReply
from . import controller, course_store, guardrails, learner_model, misconception, ncert, prerequisites, retrieval, socratic, step_finder

ASK_FOR_WORKING = "Show your steps, one per line, so I can see where it went wrong."
ASK_FOR_CLARIFICATION = "Are you answering the current question, asking for help, or starting a new topic?"
_HELP_INTENTS = {"doubt", "hint_request", "explanation_request"}
_ANSWER_PREFIX = re.compile(r"^(?:my answer is|the answer is|answer:|i (?:think (?:it is|it's)|got|make it))\s*", re.I)
_CALCULATION_START = re.compile(r"^\s*(?:step\s+\d+\s*[:.)-]\s*)?[\d(=+\-]", re.I)
_TOPIC_WORDS_TO_IGNORE = {"about", "does", "explain", "help", "mean", "please", "that", "this", "understand", "what", "with"}
_REFERENTIAL = re.compile(
    r"(?:why|how so|what next|what do you mean|(?:(?:can|could) you )?(?:explain (?:that|this|it)"
    r"(?: problem)?(?: again| in simple words| step by step)?|"
    r"explain (?:in simple words|without the (?:text)?book)|"
    r"(?:give me )?(?:an? |another |one more )?(?:hint|example))|"
    r"(?:can|could|may) i (?:have|get) (?:an?|another) (?:hint|example)|"
    r"i (?:(?:still )?don['’]t (?:understand(?: why)?|have the (?:text)?book)|am stuck|"
    r"(?:am not|['’]m not) referring to (?:the )?(?:text)?book))[.!? ]*",
    re.I,
)
_HINT = re.compile(r"\b(?:hint|clue)\b", re.I)
_COMPARE = re.compile(r"\b(?:compare|different(?: from)?|difference between|versus|vs\.?|tell .+? from)\b", re.I)
_COMPARISON_TERMS = re.compile(
    r"(?:compare|difference between|tell)\s+(.+?)\s+(?:and|with|versus|from)\s+(.+?)[?.!]*$", re.I)
_COMPARISON_QUESTION = re.compile(
    r"^how (?:are|is) (.+?) and (.+?) (?:different|alike)[?.!]*$", re.I)
_NUMBERED_WORK = re.compile(r"^\s*(?:step\s+\d+[:.)-]|\d+[.)]\s+)", re.I | re.M)
_RELATED = re.compile(r"^(?:and|what about|how about)\s+(.+?)[?.!]*$", re.I)
_COURTESY = re.compile(r"(?:hi|hello|hey|thank(?:s| you)|ok(?:ay)?|got it)[!. ]*", re.I)
_UNRELATED_TASK = re.compile(
    r"^(?:please )?(?:(?:write|draft) (?:me )?(?:an? )?(?:birthday (?:message|card|wish)|love letter)"
    r"|(?:tell|give) me (?:a )?joke|(?:recommend|suggest) (?:me )?(?:a )?(?:movie|restaurant)"
    r"|who won (?:yesterday's|today's|last night's) (?:match|game))\b", re.I)
_PREREQUISITE = re.compile(r"(?:what should i (?:learn|know|review) first|(?:show|review|teach) (?:me )?(?:a |the )?prerequisite)[?.! ]*", re.I)
_RESUME = re.compile(r"(?:return|go back|take me back) to (?:my|the) (?:original |previous )?(?:question|topic|exercise)[?.! ]*", re.I)
_PRACTICE_REQUEST = re.compile(r"(?:can i )?(?:practice|practise) this topic[.!? ]*", re.I)
_PERCENT_TOPIC = "1.2 Percentage of Some Quantity"
_FRACTION_TOPIC = "1.1 Fractions as Percentages"
_NCERT_PRACTICE_CHAPTER = {"grade": 8, "subject": "maths", "book_code": "hegp2", "chapter": 8}
_NCERT_CHECKS = {
    _PERCENT_TOPIC: Question(id="ncert-percent-check", text="What is 20% of 50?", answer="10",
                             hint="Rewrite the percentage as a fraction out of 100 first."),
    _FRACTION_TOPIC: Question(id="ncert-fraction-check", text="What fraction of a whole does 25% represent?",
                              answer="1/4", hint="Write 25 out of 100 and simplify the fraction."),
}
_NCERT_RETURN_CHECK = Question(id="ncert-percent-return", text="What is 30% of 60?", answer="18",
                               hint="Find one tenth of 60 first, then use it to find three tenths.")
_PROBLEM = re.compile(
    r"^(?:(?:please |help me )?(?:solve|calculate|simplify|evaluate|find|prove|work out|determine)\b|"
    r"how (?:do|should|would|can) (?:i|we|you)\b|(?:what is\s+)?[-+]?\d[^?\n]*(?:[+*/×÷−%-]|\bx\b))",
    re.I,
)
_EXPLAIN = re.compile(
    r"^(?:(?:can|could) you )?(?:how (?:do|does|can|is)|what (?:is|are|does|do you mean)|"
    r"why|define|explain|teach me|help me understand)\b",
    re.I,
)
_WORD_PROBLEM_QUESTION = re.compile(
    r"\b(?:how (?:much|many)|how (?:can|do|should) (?:i|we) (?:calculate|work (?:it|this) out|find|solve))\b[^?]*\?\s*$", re.I)
_PLAIN_CALCULATION = re.compile(
    r"(?:(?:what(?: is)?|calculate|evaluate|work out|solve|simplify)\s+)?"
    r"([-+]?\d[\d .()+*/×÷xX−-]*[+*/×÷xX−-][\d .()+*/×÷xX−-]+?)[?.]?\s*",
    re.I,
)
_STUCK = re.compile(r"i (?:don['’]?t|do not) know(?:[, ]+(?:just )?tell me)?[.!? ]*", re.I)
_PERCENT_CALCULATION = re.compile(
    r"(?:(?:what is|calculate|find|work out)\s+)?([0-9]+(?:\.\d+)?)\s*%\s+of\s+([0-9]+(?:\.\d+)?)[?.]?",
    re.I,
)


def _norm(text: str) -> str:
    return text.strip().lower().replace(" ", "").rstrip(".")


def same_answer(attempt: str, answer: str) -> bool:
    """Same text, or the same number written differently (0.5 and 1/2)."""
    if _norm(attempt) == _norm(answer):
        return True
    return (guardrails.numeric_answer(attempt) and guardrails.numeric_answer(answer)
            and misconception.to_value(attempt) == misconception.to_value(answer))


def _assessment_attempt(text: str, question: Question) -> tuple[str, list[str] | None] | None:
    if guardrails.asks_for_help(text):
        return None
    # shortcut: infer numeric answers and recognize explicit text answers, add answer types when packs declare them.
    prefix = _ANSWER_PREFIX.match(text)
    attempt = (text[prefix.end():] if prefix else text).rstrip("?").strip()
    working = step_finder.split_working(attempt) if _CALCULATION_START.match(attempt) else None
    if working and step_finder.has_arithmetic(working):
        attempt = step_finder.final_answer(working)
    else:
        working = None
    if guardrails.numeric_answer(question.answer):
        return (attempt, working) if guardrails.numeric_answer(attempt) else None
    return (attempt, working) if attempt and (prefix or same_answer(attempt, question.answer)) else None


def _next_question(concept: Concept, seen: list[str]) -> Question | None:
    """Easiest question not yet asked this session; once all are used, the one asked longest ago."""
    if not concept.questions:
        return None
    unseen = [q for q in concept.questions if q.id not in seen]
    if unseen:
        return min(unseen, key=lambda q: q.difficulty)  # min keeps file order on ties
    by_id = {q.id: q for q in concept.questions}
    return next(by_id[i] for i in seen if i in by_id)


def _resource(concept: Concept) -> Resource | None:
    if not concept.materials:
        return None
    m = concept.materials[0]
    return Resource(source=m.source, page=m.page, url=m.url)


def _finish(db: Session, session: SessionRow, learner_text: str, reply: TutorReply) -> TutorReply:
    db.add_all([TurnRow(session_id=session.id, role="learner", text=learner_text),
                TurnRow(session_id=session.id, role="tutor", text=reply.reply)])
    return reply


def _respond(db: Session, session: SessionRow, text: str, reply: str, action: Action = Action.PROBE,
             label: InputLabel = InputLabel.ON_TOPIC) -> TutorReply:
    return _finish(db, session, text, TutorReply(
        reply=reply, action=action, label=label, concept_id=session.current_concept))


def _recent_dialogue(db: Session, session: SessionRow) -> str:
    turns = db.scalars(select(TurnRow).where(TurnRow.session_id == session.id)
                       .order_by(TurnRow.id.desc()).limit(4)).all()
    return "\n".join(
        f"{'Student' if turn.role == 'learner' else 'Tutor'}: {turn.text[:360] if turn is turns[0] else turn.text[:120]}"
        for turn in reversed(turns)
    )


def _arithmetic_reply(db: Session, session: SessionRow, text: str, expression: str,
                      hint: str, action: Action, *, correct: bool | None = None) -> TutorReply:
    context = f"Current arithmetic exercise: {expression}. Verified teaching guidance: {hint}"
    if correct is True:
        context += " The learner's attempt was checked and is correct. Acknowledge it without repeating the result."
    elif correct is False:
        context += " The learner's attempt was checked and is incorrect. Acknowledge the error and show one useful next step."
    elif action == Action.HINT:
        context += " The learner needs help with this exercise. Adapt the hint instead of repeating it verbatim."
    context += "\n" + _recent_dialogue(db, session)
    state = session.pending or {}
    reply, generation = socratic.grounded(
        text, context, None, mode="guide" if action == Action.GUIDE else "review",
        problem=expression, calculation=expression, verified_fallback=hint,
        previous_reply=state.get("arithmetic_last_reply", "") if action == Action.HINT else "",
    )
    session.pending = {**state, "arithmetic_last_reply": reply if action != Action.DONE else None}
    return _finish(db, session, text, TutorReply(
        reply=reply, action=action, label=InputLabel.ON_TOPIC,
        concept_id=session.current_concept, generation=generation))


def _arithmetic_hints(left: int, operator: str, right: int) -> tuple[str, str]:
    if operator in ("+", "-"):
        movement = right if operator == "+" else -right
        direction = "right" if movement >= 0 else "left"
        first = f"Start at {left} on a number line and move {abs(movement)} steps {direction}. Where do you land?"
        if abs(movement) > 1:
            next_number = left + (1 if movement > 0 else -1)
            second = f"The first step {direction} from {left} lands on {next_number}. Keep moving {direction} for the remaining steps. Where do you land?"
        else:
            second = "Mark the starting number first. Does the operation tell you to move, or to stay where you are?"
        return first, second
    if left == 1 or right == 1:
        return ("Multiplying by 1 keeps the other number the same. Which number is being multiplied by 1?",
                "Picture a single group. The total is just the number of objects in that one group. How big is the group?")
    if left < 0 or right < 0:
        return ("First work with the sizes of the numbers. How many of the original factors are negative?",
                "Two factors with the same sign give a positive product. What happens when the signs differ?")
    return (f"Think of {right} groups of {left}. How many items are there altogether?",
            f"Write down {left} once for each group. Which operation combines the groups?")


def _start_calculation(db: Session, session: SessionRow, text: str, expression: str,
                       hint: str, next_hint: str) -> TutorReply:
    session.pending = {**(session.pending or {}), "arithmetic_expression": expression,
                       "arithmetic_hint": hint, "arithmetic_next_hint": next_hint}
    return _arithmetic_reply(db, session, text, expression, hint, Action.GUIDE)


def _mentions_topic(text: str, heading: str) -> bool:
    words = set(re.findall(r"[a-z]{4,}", text.casefold())) - _TOPIC_WORDS_TO_IGNORE
    heading_words = set(re.findall(r"[a-z]{4,}", heading.casefold()))
    return any(word in heading_words or (len(word) >= 5 and get_close_matches(word, heading_words, n=1, cutoff=0.88))
               for word in words)


def _comparison_sources(query: str, ranked: list[dict], scope: dict, *,
                        lookup_missing: bool) -> tuple[dict, dict] | None:
    comparison = _COMPARISON_TERMS.search(query) or _COMPARISON_QUESTION.fullmatch(query)
    if not comparison:
        return None

    def normalize(title: str) -> str:
        return re.sub(r"^(?:a|an|the)\s+", "", ncert.topic_title(title).casefold())

    results = []
    for term in map(normalize, comparison.groups()):
        # A heading may say “Reflection of Light” even if the learner asks about “reflection”.
        pattern = re.compile(rf"\b{re.escape(term)}\b")
        def anchored(rows: list[dict]) -> dict | None:
            return next((row for row in rows if ncert.clears_routing_floor(row)
                         and pattern.search(normalize(row["heading"]))), None)

        match = next((row for row in ranked if normalize(row["heading"]) == term
                      and ncert.clears_routing_floor(row)), None)
        if not match and not lookup_missing:
            return None
        if not match:
            match = anchored(ncert.rank(f"Explain {term}", scope, limit=2, distinct_topics=True))
        if not match and scope:
            match = anchored(ncert.rank(f"Explain {term}", {}, limit=2, distinct_topics=True))
        if not match:
            return None
        results.append(match)
    if results[0]["passage_id"] != results[1]["passage_id"]:
        return results[0], results[1]
    return None


def _expanded_passage(passage: dict) -> dict:
    opening = ncert.topic_passage(ncert.chapter_of(passage).model_dump(), passage["heading"])
    if (opening and opening.get("last_physical_page") and passage["source_url"] == opening["source_url"]
            and opening["physical_page"] <= passage["physical_page"] <= opening["last_physical_page"]):
        return opening
    return passage


def _comparison_passage(query: str, ranked: list[dict]) -> dict | None:
    comparison = _COMPARISON_TERMS.search(query) or _COMPARISON_QUESTION.fullmatch(query)
    if not comparison:
        return None
    terms = [re.sub(r"^(?:a|an|the)\s+", "", term.casefold()) for term in comparison.groups()]
    patterns = [rf"\b{re.escape(term.removesuffix('s') if term.endswith('s') and not term.endswith('ss') else term)}s?\b"
                for term in terms]
    for row in ranked:
        if not ncert.clears_routing_floor(row):
            continue
        passage = _expanded_passage(row)
        evidence = ncert.passage_text(passage).casefold()
        if all(re.search(pattern, evidence) for pattern in patterns):
            return passage
    return None


def _ncert_reply(db: Session, session: SessionRow, text: str, passage: dict, context: str, *,
                 mode: socratic.TeachingMode, followup: bool = False, problem: str = "",
                 supporting: dict | None = None, action: Action | None = None,
                 return_to: dict | None = None, alternative: dict | None = None) -> TutorReply:
    state = session.pending or {}
    selected = ncert.chapter_of(passage)
    chapter = selected.model_dump()
    concept = ncert.concept_id(passage)
    model_context = f"Class {selected.grade} {selected.subject}. Topic: {ncert.topic_title(passage['heading'])}."
    if problem:
        model_context += f"\nCurrent exercise: {problem[:320]}"
    elif context:
        model_context += f"\nLearning goal: {context[:170]}"
    model_context += "\n" + _recent_dialogue(db, session)
    working = step_finder.split_working(text) if mode == "review" else None
    finding = socratic.diagnose(problem, working, ncert.passage_text(passage)) if working and problem else None
    slip = finding.step if finding and finding.source == "arithmetic" else None
    arithmetic = _PLAIN_CALCULATION.fullmatch(problem)
    percent = _PERCENT_CALCULATION.fullmatch(problem)
    calculation = arithmetic[1] if arithmetic else (f"({percent[1]} / 100) * {percent[2]}" if percent else "")
    verified_attempt = None
    if followup and mode == "review" and calculation:
        expected = step_finder.arithmetic_value(calculation.replace("−", "-"))
        answer = step_finder.final_answer(working) if working else _ANSWER_PREFIX.sub("", text).strip()
        actual = misconception.to_value(answer)
        if expected is not None and actual is not None:
            correct = actual == expected
            run = state.get("graph_run") or prerequisites.run_id()
            links = prerequisites.for_passage(run, passage)
            if links and not state.get("recorded_attempt"):
                verified_attempt = (f"graph:{run}:{links[0]['concept_id']}", correct)
            state = {**state, "recorded_attempt": True}
            session.pending = state
            if not correct and finding and not state.get("return_to"):
                detour = _ncert_prerequisite(db, session, text, passage, links, only_weak=True)
                if detour:
                    if verified_attempt:
                        learner_model.record(db, session.learner_id, session.course_id, session.id, *verified_attempt)
                    return detour.model_copy(update={"wrong_step": finding.step})
            if not correct and working is None:
                if verified_attempt:
                    learner_model.record(db, session.learner_id, session.course_id, session.id, *verified_attempt)
                return _finish(db, session, text, TutorReply(reply=ASK_FOR_WORKING, action=Action.HINT,
                    label=InputLabel.ON_TOPIC, concept_id=concept, chapter=selected,
                    topic_heading=passage["heading"], resource=ncert.resource(passage)))
    if slip:
        model_context += f"\nVerified arithmetic slip in step {slip}. Address this step only."
    elif finding:
        model_context += f"\nPossible error at step {finding.step}: {finding.error[:160]}"
    evidence = passage
    if supporting:
        half = ncert.EVIDENCE_LIMIT // 2 - 24
        evidence = {**passage, "content": ncert.passage_text(passage)[:half]
                    + "\n\nRelated passage:\n" + ncert.passage_text(supporting)[:half],
                    "related_heading": supporting["heading"]}
    try:
        reply, generation = socratic.grounded(
            text, model_context, evidence, mode=mode, problem=problem, calculation=calculation,
            previous_reply=state.get("last_reply", "") if followup else "",
        )
    except socratic.InsufficientEvidence:
        if alternative and mode == "explain":
            return _ncert_reply(db, session, text, alternative, context, mode=mode, action=action, return_to=return_to)
        session.pending = state
        return _respond(db, session, text,
                        "I found related NCERT material but need more to answer this part. Can you name the concept or share the exact exercise?")
    if slip:
        lead = f"Recheck the arithmetic in step {slip}."
        reply = (f"{lead} {reply}" if generation == "hosted"
                 else f"{lead} Evaluate both sides separately. Do they have the same value?")
    session.current_concept = concept
    if not followup:
        session.target_concept = concept
    heading = state.get("chapter_heading") if followup else None
    heading = heading or passage["heading"]
    session.pending = {**(state if followup else {}), "scope": state.get("scope", {}), "chapter": chapter, "question": context,
                       "graph_run": state.get("graph_run") or prerequisites.run_id(),
                       "chapter_heading": heading, "passage_id": passage["passage_id"],
                       "last_physical_page": passage.get("last_physical_page"),
                       "related_passage_id": supporting["passage_id"] if supporting else None,
                       "last_message": text, "last_reply": reply, "problem": problem,
                       "clarify_query": None, "clarify_topics": []}
    if return_to:
        session.pending = {**session.pending, "return_to": return_to}
    if verified_attempt:
        learner_model.record(db, session.learner_id, session.course_id, session.id, *verified_attempt)
    return _finish(db, session, text, TutorReply(
        reply=reply, action=action or {"explain": Action.EXPLAIN, "hint": Action.HINT,
                             "guide": Action.GUIDE, "review": Action.HINT}[mode], label=InputLabel.ON_TOPIC,
        concept_id=concept, level=selected.grade, chapter=selected, topic_heading=heading,
        resource=ncert.resource(passage), practice_available=ncert_practice_available(chapter, heading),
        generation=generation, wrong_step=finding.step if finding else None,
        related_resources=[ncert.resource(supporting)] if supporting else []))


def _ncert_prerequisite(db: Session, session: SessionRow, text: str, passage: dict, links: list[dict], *,
                        only_weak: bool) -> TutorReply | None:
    state = session.pending or {}
    run = state.get("graph_run") or prerequisites.run_id()
    candidates = []
    for link in links:
        concept = f"graph:{run}:{link['prerequisite_id']}"
        attempts, correct = learner_model.stats(db, session.learner_id, session.course_id, concept)
        readiness = (correct + 1) / (attempts + 2)
        if not only_weak or (attempts and readiness < controller.WEAK):
            candidates.append((readiness, link))
    for _, link in sorted(candidates, key=lambda candidate: candidate[0]):
        source = prerequisites.evidence(link)
        if source and source["passage_id"] != passage["passage_id"]:
            original = {**state, "chapter": ncert.chapter_of(passage).model_dump(), "passage_id": passage["passage_id"]}
            return _ncert_reply(db, session, text, source, f"Review {link['name']} before returning to the original question.",
                                mode="explain", action=Action.BACKTRACK, return_to=original)
    return None


def _ncert_check_id(heading: str) -> str:
    return f"8-maths-hegp2-8:{heading.split()[0]}"


def ncert_practice_available(chapter: dict | None, heading: str | None) -> bool:
    return chapter == _NCERT_PRACTICE_CHAPTER and heading in _NCERT_CHECKS


def _ncert_practice(db: Session, session: SessionRow, text: str, new_topic: bool) -> TutorReply | None:
    state = session.pending or {}
    heading = state.get("chapter_heading")
    if new_topic or not ncert_practice_available(state.get("chapter"), heading):
        return None
    practice = state.get("practice")
    if _PRACTICE_REQUEST.fullmatch(text):
        if practice is not None and not practice.get("graded"):
            active = _NCERT_RETURN_CHECK if practice.get("return_check") else _NCERT_CHECKS[heading]
            return _respond(db, session, text, active.text, Action.ASK)
        flow = {key: (practice or {}).get(key, False) for key in ("return_to_percent", "return_check")}
        session.pending = {**state, "practice": flow}
        return _respond(db, session, text, (_NCERT_RETURN_CHECK if flow["return_check"] else _NCERT_CHECKS[heading]).text,
                        Action.ASK)
    if practice is None:
        return None
    question = _NCERT_RETURN_CHECK if practice.get("return_check") else _NCERT_CHECKS[heading]
    if guardrails.asks_for_help(text) and (not _EXPLAIN.match(text) or _REFERENTIAL.fullmatch(text)):
        return _respond(db, session, text, question.hint, Action.HINT)
    attempt = _assessment_attempt(text, question)
    if attempt is None:
        return None
    answer, working = attempt
    if practice.get("graded"):
        if practice.get("correct") is not False:
            return _respond(db, session, text, "That check is complete. Type ‘Practice this topic’ for another check.")
        if working is None:
            return _respond(db, session, text, ASK_FOR_WORKING, Action.HINT)
        if not same_answer(answer, practice["answer"]):
            return _respond(db, session, text, "Show the steps for your previous answer, or type ‘Practice this topic’ to try again.")
    correct = same_answer(answer, question.answer)
    if not practice.get("graded"):
        learner_model.record(db, session.learner_id, session.course_id, session.id, _ncert_check_id(heading), correct)
    session.pending = {**state, "practice": {**practice, "graded": True, "correct": correct, "answer": answer}}

    finding = step_finder.find(question.text, question.answer, working, question.hint) if working and not correct else None
    if not correct and working is None:
        return _respond(db, session, text, f"That answer needs another look. {ASK_FOR_WORKING}", Action.HINT)

    destination = None
    action = Action.HINT
    if heading == _PERCENT_TOPIC and not correct:
        prerequisite = _ncert_check_id(_FRACTION_TOPIC)
        attempts, _ = learner_model.stats(db, session.learner_id, session.course_id, prerequisite)
        if attempts and learner_model.readiness(db, session.learner_id, session.course_id, prerequisite) < controller.WEAK:
            destination, action = _FRACTION_TOPIC, Action.BACKTRACK
    elif heading == _FRACTION_TOPIC and correct and practice.get("return_to_percent"):
        destination, action = _PERCENT_TOPIC, Action.ADVANCE
    if destination:
        passage = ncert.topic_passage(_NCERT_PRACTICE_CHAPTER, destination)
        if passage:
            backtrack = action == Action.BACKTRACK
            next_question = _NCERT_CHECKS[_FRACTION_TOPIC] if backtrack else _NCERT_RETURN_CHECK
            explanation = ("Let's review fractions first. A percentage expresses a fraction with denominator 100."
                           if backtrack else "That fraction is correct. Now apply the same idea to the original topic.")
            reply = f"{explanation}\n\n{next_question.text}"
            session.pending = {**state, "chapter_heading": destination, "passage_id": passage["passage_id"],
                               "question": next_question.text, "problem": next_question.text,
                               "last_message": text, "last_reply": reply, "clarify_query": None, "clarify_topics": [],
                               "practice": {"return_to_percent": backtrack, "return_check": not backtrack}}
            return _finish(db, session, text, TutorReply(reply=reply, action=action, label=InputLabel.ON_TOPIC,
                concept_id=session.current_concept, chapter=ncert.chapter_of(passage), topic_heading=destination,
                resource=ncert.resource(passage), wrong_step=finding.step if finding else None))

    if correct:
        return _respond(db, session, text, "That is correct. How would you explain your method?", Action.DONE)
    if finding and finding.source == "arithmetic":
        expression, _, _ = finding.line.partition("=")
        feedback = f"Recheck step {finding.step}. Try calculating {expression.strip()} again. What value should go on the right?"
    elif finding:
        feedback = f"Recheck step {finding.step}. {finding.error or question.hint}"
    else:
        feedback = f"Let's check your reasoning. {question.hint}"
    return _finish(db, session, text, TutorReply(reply=feedback, action=Action.HINT, label=InputLabel.ON_TOPIC,
        concept_id=session.current_concept, wrong_step=finding.step if finding else None))


def _handle_ncert(db: Session, session: SessionRow, text: str, new_topic: bool,
                  intent: str, scope_label: str, topic_heading: str | None = None) -> TutorReply:
    state = session.pending or {}
    scope = state.get("scope", {})
    arithmetic = step_finder.simple_operation(text)
    if arithmetic:
        expression, left, operator, right = arithmetic
        hint, next_hint = _arithmetic_hints(left, operator, right)
        return _start_calculation(db, session, text, expression, hint, next_hint)
    if state.get("arithmetic_expression") and not new_topic:
        left, equals, right = _ANSWER_PREFIX.sub("", text).rstrip("?.!").partition("=")
        attempt = misconception.to_value((right if equals else left).strip())
        expected = step_finder.arithmetic_value(state["arithmetic_expression"])
        if attempt is not None and expected is not None:
            valid_equality = not equals or step_finder.arithmetic_value(left) == expected
            if valid_equality and attempt == expected:
                session.pending = {**state, "arithmetic_expression": None, "arithmetic_hint": None,
                                   "arithmetic_next_hint": None}
                return _arithmetic_reply(db, session, text, state["arithmetic_expression"],
                                         "That’s right. How did you work it out?", Action.DONE, correct=True)
            return _arithmetic_reply(db, session, text, state["arithmetic_expression"],
                                     f"Try that step again. {state['arithmetic_hint']}", Action.HINT, correct=False)
        if _STUCK.fullmatch(text) or _REFERENTIAL.fullmatch(text):
            return _arithmetic_reply(db, session, text, state["arithmetic_expression"],
                                     state.get("arithmetic_next_hint") or state["arithmetic_hint"], Action.HINT)
    if topic_heading is not None:
        passage = ncert.topic_passage(state.get("chapter") or scope, topic_heading)
        if passage is None:
            return _respond(db, session, text, "Choose a lesson topic from this chapter or ask a question about it.")
        return _ncert_reply(db, session, text, passage, ncert.topic_title(passage["heading"]), mode="explain")

    if _UNRELATED_TASK.match(text):
        return _respond(db, session, text, "Send me a maths or science question when you’re ready.",
                        Action.REDIRECT, InputLabel.OFF_TOPIC)
    if _COURTESY.fullmatch(text):
        return _respond(db, session, text, "What would you like to work on next?")

    overview = ncert.chapter_overview(text, scope)
    if overview:
        title, passage = overview
        goal = f"Introduce {title}. Explain the core idea first, define unfamiliar terms, and give one simple textbook-based example."
        return _ncert_reply(db, session, text, passage, goal, mode="explain")

    resume = state.get("return_to")
    returning = bool(resume and _RESUME.fullmatch(text))
    if (resume and not new_topic and not returning and intent == "answer_attempt"
            and not text.endswith("?") and state.get("passage_id") and "?" in state.get("last_reply", "")):
        source = ncert.cited_passage(state["chapter"], state["passage_id"])
        if source:
            returning = socratic.passed_prerequisite(state["last_reply"], text, ncert.passage_text(source))
    if resume and returning:
        passage = ncert.cited_passage(resume["chapter"], resume["passage_id"])
        if passage:
            session.pending = resume
            problem = resume.get("problem", "")
            reply = _ncert_reply(db, session, text, passage, resume["question"], mode="guide" if problem else "explain",
                                 followup=True, problem=problem, action=Action.ADVANCE)
            session.target_concept = session.current_concept
            return reply

    chapter = None if new_topic else state.get("chapter")
    previous = state.get("question", "")
    if chapter and state.get("passage_id") and _PREREQUISITE.fullmatch(text) and not resume:
        passage = ncert.cited_passage(chapter, state["passage_id"])
        if passage:
            links = prerequisites.for_passage(state.get("graph_run") or prerequisites.run_id(), passage)
            detour = _ncert_prerequisite(db, session, text, passage, links, only_weak=False)
            if detour:
                return detour
        return _respond(db, session, text, "Which part of this topic would you like to review first?")
    legacy_title = (ncert.topic_title(previous.removeprefix("Help me understand ").removesuffix("."))
                    if previous.startswith("Help me understand ") else "")
    active_heading = legacy_title or state.get("chapter_heading") or ""
    numeric = guardrails.numeric_answer(text)
    refers_back = bool(_REFERENTIAL.fullmatch(text) or _STUCK.fullmatch(text))
    written_work = bool(
        (_CALCULATION_START.match(text) and step_finder.has_arithmetic(text.splitlines()[:step_finder.MAX_LINES]))
        or (state.get("problem") and len(_NUMBERED_WORK.findall(text)) >= 2)
    )
    asks_for_distinction = bool(re.match(r"how (?:do|can) (?:i|we) tell\b", text, re.I) and _COMPARISON_TERMS.search(text))
    exercise = not (refers_back or written_work or asks_for_distinction) and bool(
        _PROBLEM.match(text) or (re.search(r"\d", text) and _WORD_PROBLEM_QUESTION.search(text)))
    review = not exercise and bool(numeric or _ANSWER_PREFIX.match(text) or written_work
                                   or (intent == "answer_attempt" and not _EXPLAIN.match(text) and not text.endswith("?")))
    mentions_topic = _mentions_topic(text, active_heading)
    followup = bool(chapter and (refers_back or (review and (numeric or written_work or scope_label != "unsupported"))))
    related = _RELATED.fullmatch(text)
    clarification = re.fullmatch(
        r"(?i)(?:(?:class|grade)\s+([6-9]|10)(?:\s+(maths|science))?|(maths|science))[.!]?", text)
    filters, query = scope, text
    unresolved = state.get("clarify_query") or (previous if state.get("clarify") else "")
    choices = state.get("clarify_topics", [])
    if unresolved and choices and not new_topic:
        selected = next((choice for index, choice in enumerate(choices, 1)
                         if _norm(text.rstrip("?.!")) in (str(index), choice["heading"].split()[0].rstrip("."), _norm(choice["heading"]),
                                                        _norm(ncert.topic_title(choice["heading"])))), None)
        if selected:
            passage = ncert.topic_passage(selected["chapter"], selected["heading"])
            if passage:
                return _ncert_reply(db, session, text, passage, unresolved, mode="explain")
            return _respond(db, session, text, "That topic is unavailable. You can choose another lesson or retry.")
    if clarification and unresolved and not new_topic:
        grade, subject, subject_only = clarification.groups()
        requested = {"grade": int(grade) if grade else None, "subject": (subject or subject_only or "").lower() or None}
        filters = {**{"grade": scope.get("grade"), "subject": scope.get("subject")},
                   **{key: value for key, value in requested.items() if value}}
        query, followup = unresolved, False
    elif (unresolved and intent == "clarification_reply" and not new_topic
          and not (_EXPLAIN.match(text) or _PROBLEM.match(text))):
        query, followup = f"{unresolved}\nClarification: {text}", False
    elif not new_topic and not followup:
        if numeric or clarification:
            return _respond(db, session, text, "Which textbook topic or question are you working on?")

    problem = ""
    if followup:
        problem = state.get("problem", previous if _PROBLEM.match(previous) else "")
    if exercise or (query != text and _PROBLEM.match(query)):
        problem = query
    mode: socratic.TeachingMode = "explain"
    if followup and review:
        mode = "review"
    elif _HINT.search(query) or (refers_back and intent in {"doubt", "hint_request"} and not _EXPLAIN.match(query)):
        mode = "hint"
    elif problem:
        if _EXPLAIN.match(query) and not exercise and not refers_back:
            problem = ""
        else:
            mode = "guide"
    if followup and (refers_back or review):
        passage_id = state.get("passage_id")
        passage = (ncert.topic_passage(chapter, state["chapter_heading"])
                   if state.get("last_physical_page") and state.get("chapter_heading") else None)
        if not passage and passage_id:
            passage = ncert.cited_passage(chapter, passage_id)
        if not passage and state.get("chapter_heading"):
            passage = ncert.topic_passage(chapter, state["chapter_heading"])
        if passage:
            supporting = (ncert.cited_passage({}, state["related_passage_id"])
                          if state.get("related_passage_id") else None)
            return _ncert_reply(db, session, text, passage, previous, mode=mode, followup=True, problem=problem,
                                supporting=supporting)
    if related and chapter and query == text:
        query = f"Explain {related[1]}"
        filters = chapter
    if followup:
        passages = ncert.rank(f"{legacy_title or previous}\n{query}", chapter, limit=1)
    else:
        passages = ncert.rank(query, filters, limit=ncert.CHAT_CANDIDATES, distinct_topics=True)
        if not clarification and any(filters.values()):
            preferred = passages[0] if passages else None
            weak = (not preferred or not ncert.clears_routing_floor(preferred)
                    or (not preferred.get("title_match") and preferred["score"] < ncert.MIN_SCORE + 0.05
                        and preferred.get("heading_matches", 0) < 2))
            if weak:
                broader = ncert.rank(query, {}, limit=ncert.CHAT_CANDIDATES, distinct_topics=True)
                if broader and (not preferred or not ncert.clears_routing_floor(preferred)
                                or broader[0].get("title_match")
                                or broader[0]["score"] >= preferred["score"] + ncert.TOPIC_MARGIN):
                    passages = broader

    has_match = bool(passages and ncert.clears_routing_floor(passages[0]))
    is_comparison = bool(_COMPARISON_TERMS.search(query) or _COMPARISON_QUESTION.fullmatch(query))
    resolved_tie = False
    if has_match and not is_comparison and not followup and ncert.ambiguous(passages):
        shortlist = [row for row in passages if ncert.clears_routing_floor(row)
                     and abs(row["score"] - passages[0]["score"]) <= 3 * ncert.TOPIC_MARGIN]
        choice = socratic.choose_passage(query, _recent_dialogue(db, session), shortlist)
        if choice is not None:
            chosen = shortlist[choice]
            passages.remove(chosen)
            passages.insert(0, chosen)
            resolved_tie = True
    if not has_match or (not is_comparison and not resolved_tie and chapter and ncert.ambiguous(passages)):
        if not has_match and chapter and mentions_topic and state.get("passage_id"):
            passage = ncert.cited_passage(chapter, state["passage_id"])
            if passage:
                return _ncert_reply(db, session, text, passage, previous, mode=mode, followup=True, problem=problem)
        if not followup and not choices and not clarification:
            history = _recent_dialogue(db, session)
            if has_match:
                history += "\nPossible textbook topics: " + ", ".join(row["heading"] for row in passages)[:240]
            rewritten, unrelated, reuse_active = socratic.clarify_search(query, active_heading, history)
            if reuse_active and chapter and state.get("passage_id"):
                passage = ncert.cited_passage(chapter, state["passage_id"])
                if passage:
                    supporting = (ncert.cited_passage({}, state["related_passage_id"])
                                  if state.get("related_passage_id") else None)
                    return _ncert_reply(db, session, text, passage, previous, mode=mode,
                                        followup=True, problem=state.get("problem", ""), supporting=supporting)
            if unrelated and scope_label == "unsupported" and not (_EXPLAIN.match(text) or related):
                return _respond(db, session, text, "Send me a maths or science question when you’re ready.",
                                Action.REDIRECT, InputLabel.OFF_TOPIC)
            if rewritten and rewritten.rstrip("?.!").casefold() != query.rstrip("?.!").casefold():
                with_search = ncert.rank(rewritten, {}, limit=ncert.CHAT_CANDIDATES, distinct_topics=True)
                if (with_search and ncert.clears_routing_floor(with_search[0])
                        and (not has_match or not ncert.ambiguous(with_search))):
                    passages = with_search
    if not passages or not ncert.clears_routing_floor(passages[0]):
        arithmetic = _PLAIN_CALCULATION.fullmatch(text)
        percent = _PERCENT_CALCULATION.fullmatch(text)
        calculation = arithmetic[1] if arithmetic else (f"({percent[1]} / 100) * {percent[2]}" if percent else "")
        if calculation and step_finder.arithmetic_value(calculation.replace("−", "-")) is not None:
            hint = ("Rewrite the percentage as a fraction out of 100. Which quantity will you multiply it by?"
                    if percent else "Look at the order of operations. Which part of this expression should you work out first?")
            return _start_calculation(db, session, text, calculation, hint,
                                      "Show the first intermediate step. Then check what operation you still need to do.")
        if not followup:
            session.pending = {**state, "clarify_query": query, "clarify_topics": []}
        if followup:
            message = "Which part of the current textbook topic are you working on?"
        else:
            message = "I couldn't find a matching NCERT passage. What class, subject or textbook topic is this about?"
        return _respond(db, session, text, message)

    best = passages[0]
    if mode == "explain" and is_comparison:
        comparison_scope = ncert.chapter_of(best).model_dump()
        comparison = _comparison_sources(query, passages, comparison_scope, lookup_missing=False)
        if not comparison:
            covering = _comparison_passage(query, passages[:2])
            if covering:
                return _ncert_reply(db, session, text, covering, query, mode=mode, problem=problem)
            comparison = _comparison_sources(query, passages, comparison_scope, lookup_missing=True)
        if comparison:
            passage, supporting = comparison
            return _ncert_reply(db, session, text, passage, query, mode=mode, problem=problem, supporting=supporting)
    if not resolved_tie and ncert.ambiguous(passages):
        other = passages[1]
        clarification_prompt = None
        if best["grade"] != other["grade"] or best["subject"] != other["subject"]:
            clarification_prompt = (f"This could be Class {best['grade']} {best['subject']} or Class {other['grade']} "
                                    f"{other['subject']}. Which class and subject are you studying?")
        elif (best["book_code"], best["chapter"], best["heading"]) != (other["book_code"], other["chapter"], other["heading"]):
            clarification_prompt = f"Which topic did you mean? 1. {best['heading']}  2. {other['heading']}"
        if clarification_prompt:
            same_subject = best["grade"] == other["grade"] and best["subject"] == other["subject"]
            session.pending = {**state, "clarify_query": query, "clarify_topics": [
                {"chapter": ncert.chapter_of(row).model_dump(), "heading": row["heading"]}
                for row in passages[:2] if same_subject]}
            return _respond(db, session, text, clarification_prompt)

    if _COMPARE.search(query):
        best = _expanded_passage(best)
    same_topic = chapter == ncert.chapter_of(best).model_dump() and state.get("chapter_heading") == best["heading"]
    context = previous if followup and not exercise else query
    supporting = None
    if chapter and related and not same_topic and state.get("passage_id"):
        supporting = ncert.cited_passage(chapter, state["passage_id"])
    paused = (state.get("return_to") or state
              if related and chapter and not same_topic and state.get("problem") else None)
    alternative = next((row for row in passages[1:] if ncert.clears_routing_floor(row)), None)
    return _ncert_reply(db, session, text, best, context, mode=mode, followup=followup or same_topic,
                        problem=problem, supporting=supporting, return_to=paused, alternative=alternative)


def handle_message(db: Session, session: SessionRow, text: str, new_topic: bool = False,
                   selected_concept: str | None = None, *, topic_heading: str | None = None) -> TutorReply:
    text = text.strip()
    if guardrails.requests_answer(text):
        return _respond(db, session, text, socratic.REDIRECT_ANSWER, Action.REDIRECT, InputLabel.ANSWER_REQUEST)
    is_ncert = session.course_id == ncert.COURSE_ID
    if is_ncert and topic_heading and text == f"Help me understand {topic_heading}."[:2000]:
        return _handle_ncert(db, session, text, True, "topic_switch", "supported", topic_heading)
    asked = Question(**session.pending) if session.pending and not is_ncert else None
    intent, scope = guardrails.classify_input(db, session, text, asked)
    explicit_switch = (new_topic or selected_concept is not None or (is_ncert and topic_heading is not None)
                       or guardrails.requests_topic_switch(text))
    assessment = _assessment_attempt(text, asked) if asked and not explicit_switch else None
    active = (session.pending or {}).get("chapter") if is_ncert else asked
    if assessment or (is_ncert and active and guardrails.numeric_answer(text) and not explicit_switch):
        intent, scope = "answer_attempt", "supported"
    elif active and scope != "unsupported" and guardrails.asks_for_help(text) and not explicit_switch:
        intent, scope = "hint_request", "supported"
    state = session.pending or {}
    state_problem = state.get("problem") or state.get("practice")
    if intent in {"answer_request", "bypass_attempt"} and (not is_ncert or (state_problem and not _EXPLAIN.match(text))):
        return _respond(db, session, text, socratic.REDIRECT_ANSWER, Action.REDIRECT, InputLabel.ANSWER_REQUEST)
    switch = explicit_switch or (intent == "topic_switch" and not (
        is_ncert and active and (_REFERENTIAL.fullmatch(text) or _RELATED.fullmatch(text))))
    if is_ncert:
        if guardrails.unsafe_science_request(text):
            return _respond(db, session, text, "Avoid testing substances on yourself. Use the textbook's observations and follow your teacher's lab safety instructions.",
                            Action.REDIRECT, InputLabel.OFF_TOPIC)
        if not (session.pending or {}).get("clarify_topics"):
            practice = _ncert_practice(db, session, text, explicit_switch)
            if practice is not None:
                return practice
        return _handle_ncert(db, session, text, switch, intent, scope, topic_heading)

    found, finding, wrong_without_working = None, None, False
    seen = list((session.pending or {}).get("seen", []))  # question ids asked so far, kept inside `pending`
    if switch or (asked is None and scope != "unsupported" and intent != "other"):
        concept_id = (course_store.get_concept(db, session.course_id, selected_concept).id
                      if selected_concept is not None else retrieval.best_concept(db, session.course_id, text))
        if concept_id is None:
            if scope == "unsupported" or (asked is None and not switch and not guardrails.asks_for_help(text)
                                          and not guardrails.numeric_answer(text)):
                return _respond(db, session, text, socratic.REDIRECT_OFF_TOPIC, Action.REDIRECT, InputLabel.OFF_TOPIC)
            return _respond(db, session, text, "Which topic in this course would you like to work on?")
        session.target_concept = session.current_concept = concept_id
        session.stack, session.tries = [], 0
        action = Action.ASK
    elif asked is None:
        if scope == "unsupported":
            return _respond(db, session, text, socratic.REDIRECT_OFF_TOPIC, Action.REDIRECT, InputLabel.OFF_TOPIC)
        return _respond(db, session, text, "What would you like to work on?")
    elif assessment is None and intent in _HELP_INTENTS and scope != "unsupported":
        hint = asked.hint or "What is the first step you can work out?"
        if guardrails.leaks_answer(hint, asked.answer):
            hint = "Which part of the question can you work out first?"
        return _respond(db, session, text, hint, Action.HINT)
    elif assessment is None:
        if scope == "unsupported" and intent != "uncertain":
            return _respond(db, session, text, socratic.REDIRECT_OFF_TOPIC, Action.REDIRECT, InputLabel.OFF_TOPIC)
        reply = "What would you like to work on next?" if intent == "other" else ASK_FOR_CLARIFICATION
        return _respond(db, session, text, reply)
    else:
        attempt, working = assessment
        correct = same_answer(attempt, asked.answer)
        if not correct and working:
            finding = step_finder.find(asked.text, asked.answer, working, asked.hint)
        if finding and finding.source == "arithmetic":
            pass                                   # a slip in the sums is not a misconception
        elif finding and finding.error:
            found = finding.error                  # the model's one-sentence suggestion, unconfirmed
        elif not correct:
            found = misconception.detect(asked.text, attempt, asked.answer, session.learner_id)
        wrong_without_working = not correct and not working
        learner_model.record(db, session.learner_id, session.course_id, session.id,
                             session.current_concept, correct)
        decision = controller.decide(db, session, correct)
        action = decision.action
        session.current_concept = decision.concept_id

    concept = course_store.get_concept(db, session.course_id, session.current_concept)
    if action in (Action.HINT, Action.PROBE):
        question = Question(**session.pending)  # ask the same question again
    elif action == Action.DONE:
        question = None
    else:
        question = _next_question(concept, seen)
        if question:
            seen = [i for i in seen if i != question.id] + [question.id]  # most recent last
    session.pending = {**question.model_dump(), "seen": seen} if question else None

    reply_text = socratic.write(action, concept, question, text)
    if guardrails.leaks_answer(reply_text, question.answer if question else None):
        reply_text = f"Let's think step by step. What do you already know about {concept.name}?"
    if action in (Action.HINT, Action.PROBE):      # same question again: point at the step, or ask to see the steps
        if finding:
            quoted = f" (“{finding.line}”)" if not guardrails.leaks_answer(finding.line, question.answer) else ""
            check = " and check the arithmetic" if finding.source == "arithmetic" else ""
            reply_text = f"Look again at step {finding.step} of your working{quoted}{check}. {reply_text}"
        elif wrong_without_working:
            reply_text = f"{reply_text} {ASK_FOR_WORKING}"

    return _finish(db, session, text, TutorReply(
        reply=reply_text, action=action, label=InputLabel.ON_TOPIC,
        concept_id=concept.id, level=concept.level, resource=_resource(concept), misconception=found,
        wrong_step=finding.step if finding else None))
