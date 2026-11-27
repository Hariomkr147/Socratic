from datetime import timezone
from time import monotonic, time
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import CourseRow, SessionRow, TurnDetailRow, TurnReservationRow, TurnRow, get_db
from ..schemas import MessageIn, SessionCreate, SessionInfo, TutorReply, Turn
from ..security import current_user, limit_messages
from ..services import course_store, ncert, tutor

router = APIRouter(prefix="/sessions", tags=["sessions"])


def _get(db: Session, session_id: str, *, for_update: bool = False) -> SessionRow:
    s = db.get(SessionRow, session_id, with_for_update=True if for_update else None, populate_existing=for_update)
    if s is None:
        raise HTTPException(404, f"session '{session_id}' not found")
    return s


def _info(db: Session, s: SessionRow) -> SessionInfo:
    turns = db.execute(select(TurnRow, TurnDetailRow.reply, TurnDetailRow.request_id)
                       .outerjoin(TurnDetailRow, TurnDetailRow.turn_id == TurnRow.id)
                       .where(TurnRow.session_id == s.id).order_by(TurnRow.id))
    state = (s.pending or {}) if s.course_id == ncert.COURSE_ID else {}
    return SessionInfo(session_id=s.id, learner_id=s.learner_id, course_id=s.course_id,
                       target_concept=s.target_concept, current_concept=s.current_concept,
                       chapter=state.get("chapter"), topic_heading=state.get("chapter_heading"),
                       can_resume=bool(state.get("return_to")),
                       practice_available=tutor.ncert_practice_available(state.get("chapter"), state.get("chapter_heading")),
                       history=[Turn(role=t.role, text=t.text, detail=detail, request_id=request_id)
                                for t, detail, request_id in turns])


@router.post("", response_model=SessionInfo, status_code=201)
def create_session(body: SessionCreate, db: Session = Depends(get_db), user: str = Depends(current_user)):
    course_store.get_pack(db, body.course_id)  # 404 if the course does not exist
    pending = None
    if body.course_id == ncert.COURSE_ID:
        if not ncert.configured():
            raise HTTPException(503, "NCERT retrieval is not configured.")
        pending = {"scope": (body.chapter.model_dump() if body.chapter
                             else {"grade": body.grade, "subject": body.subject})}
    s = SessionRow(id=uuid4().hex, learner_id=body.learner_id or user, course_id=body.course_id,
                   stack=[], tries=0, pending=pending)
    db.add(s)
    db.commit()
    return _info(db, s)


@router.get("")
def previous_chats(before: int | None = Query(None, gt=0), db: Session = Depends(get_db),
                   user: str = Depends(current_user)):
    turns = (select(TurnRow.session_id, func.min(TurnRow.id).label("first"), func.max(TurnRow.id).label("last"),
                    func.max(TurnRow.created_at).label("updated"))
             .join(SessionRow, SessionRow.id == TurnRow.session_id)
             .where(SessionRow.learner_id == user, TurnRow.role == "learner")
             .group_by(TurnRow.session_id).subquery())
    query = (select(SessionRow, CourseRow.title, TurnRow.text, turns.c.last, turns.c.updated)
             .select_from(SessionRow)
             .join(turns, turns.c.session_id == SessionRow.id)
             .join(TurnRow, TurnRow.id == turns.c.first)
             .join(CourseRow, CourseRow.id == SessionRow.course_id))
    if before is not None:
        query = query.where(turns.c.last < before)
    rows = db.execute(query.order_by(turns.c.last.desc()).limit(21)).all()
    return {"items": [{"session_id": s.id, "course_id": s.course_id, "course_title": title,
                       "title": first[:160], "updated_at": updated.replace(tzinfo=timezone.utc),
                       "scope": (s.pending or {}).get("scope", {})}
                      for s, title, first, last, updated in rows[:20]],
            "next": rows[19].last if len(rows) > 20 else None}


@router.get("/{session_id}", response_model=SessionInfo)
def get_session(session_id: str, db: Session = Depends(get_db)):
    return _info(db, _get(db, session_id))


@router.post("/{session_id}/messages", response_model=TutorReply)
def send_message(session_id: str, body: MessageIn, db: Session = Depends(get_db), user: str = Depends(current_user)):
    session = _get(db, session_id)
    is_ncert = session.course_id == ncert.COURSE_ID
    if not is_ncert:
        session = _get(db, session_id, for_update=True)
    request_id = str(body.request_id or uuid4())
    message = body.model_dump(exclude={"request_id"})
    if body.topic_heading is None:
        message.pop("topic_heading")  # keep request IDs replayable for turns saved before the field existed
    existing = db.get(TurnDetailRow, (session_id, request_id))
    if existing:
        return _replay(existing, message)
    limit_messages(user)
    if not is_ncert:
        return _complete(db, session, body, request_id, message)
    token = _reserve(db, session_id)
    try:
        # Reload after reservation in case a preceding turn committed while we were reserving.
        db.refresh(session)
        existing = db.get(TurnDetailRow, (session_id, request_id))
        if existing:
            return _replay(existing, message)
        with ncert.turn_budget():
            started = monotonic()
            reply = _complete(db, session, body, request_id, message, token)
            ncert.log.info("NCERT turn action=%s generation=%s passage=%s elapsed_ms=%d",
                           reply.action, reply.generation, reply.resource.passage_id if reply.resource else None,
                           round((monotonic() - started) * 1000))
            return reply
    finally:
        db.rollback()
        if db.execute(_release(session_id, token)).rowcount:
            db.commit()


def _busy():
    return HTTPException(423, "Another message is still being processed. Retry this message shortly.",
                         headers={"Retry-After": "2"})


def _reserve(db: Session, session_id: str) -> str:
    token = uuid4().hex
    expires = time() + 100
    db.add(TurnReservationRow(session_id=session_id, token=token, expires_at=expires))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        claimed = db.execute(update(TurnReservationRow).where(
            TurnReservationRow.session_id == session_id, TurnReservationRow.expires_at <= time(),
        ).values(token=token, expires_at=expires))
        if claimed.rowcount != 1:
            raise _busy()
        db.commit()
    return token


def _release(session_id: str, token: str):
    return delete(TurnReservationRow).where(
        TurnReservationRow.session_id == session_id, TurnReservationRow.token == token)


def _complete(db: Session, session: SessionRow, body: MessageIn, request_id: str,
              message: dict, token: str | None = None) -> TutorReply:
    session_id = session.id
    reply = tutor.handle_message(db, session, body.text, body.new_topic, body.concept_id, topic_heading=body.topic_heading)
    if token:
        reply = reply.model_copy(update={"can_resume": bool((session.pending or {}).get("return_to"))})
    try:
        if token:
            with db.no_autoflush:
                if db.execute(_release(session_id, token)).rowcount != 1:
                    raise _busy()
        db.flush()
        turn_id = db.scalars(select(TurnRow.id).where(TurnRow.session_id == session_id)
                             .order_by(TurnRow.id.desc()).limit(1)).one()
        db.add(TurnDetailRow(session_id=session_id, request_id=request_id, turn_id=turn_id,
                             message=message, reply=reply.model_dump(mode="json")))
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(TurnDetailRow, (session_id, request_id))
        if existing is None:
            raise
        return TutorReply.model_validate(_replay(existing, message))
    return reply


def _replay(existing: TurnDetailRow, message: dict) -> dict:
    if existing.message != message:
        raise HTTPException(409, "This request ID was already used for a different message.")
    return existing.reply
