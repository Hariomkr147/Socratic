"""Route and retrieve approved NCERT evidence in Supabase."""
import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urldefrag, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..db import engine
from ..schemas import Chapter, ChapterTopics, Material, Resource

COURSE_ID = "ncert"
COURSE_TITLE = "NCERT Classes 6–10 · Maths and Science"
RELEASE = "3371af5f8052352316dad173"
MODEL = "Qwen/Qwen3-Embedding-0.6B"
REVISION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
QUERY_PREFIX = "Instruct: Given a question, retrieve relevant passages that answer the question\nQuery: "
EMBEDDING_DIMENSION = 1024
EVIDENCE_LIMIT = 2400
# shortcut: these scores come from a small routing benchmark, recalibrate on fresh student queries.
MIN_SCORE = 0.60
TOPIC_MARGIN = 0.025
CHAT_CANDIDATES = 4
log = logging.getLogger(__name__)
_encoder_lock = Lock()
_turn = ContextVar("ncert_turn", default=None)


@contextmanager
def turn_budget():
    token = _turn.set((monotonic() + 75, {}))
    try:
        yield
    finally:
        _turn.reset(token)


def time_left(maximum: float) -> float:
    turn = _turn.get()
    remaining = min(maximum, turn[0] - monotonic()) if turn else maximum
    if remaining <= 0:
        raise TimeoutError("The tutoring turn exceeded its deadline.")
    return remaining

_ELIGIBLE = """
        FROM ncert_research.passages p
        JOIN ncert_research.releases r USING (release_id)
        WHERE p.release_id = :release
          AND r.review_status = 'approved'
          AND r.embedding_model = :model AND r.embedding_revision = :revision
          AND p.review_status = 'approved'
          AND NOT p.review_flags && ARRAY['answer_risk', 'replacement_character']
          AND btrim(p.heading) !~* '^(ans(wer)?s?|solutions?)([.:[:space:]]|$)'
          AND btrim(p.heading) !~* '^(a note to the reader|preface|foreword|table of contents|acknowledg(e)?ments)$'
          AND length(btrim(regexp_replace(p.content, :image_pattern, '', 'g'))) >= 80
          AND (CAST(:grade AS smallint) IS NULL OR p.grade = :grade)
          AND (CAST(:subject AS text) IS NULL OR p.subject = :subject)
          AND (CAST(:book_code AS text) IS NULL OR p.book_code = :book_code)
          AND (CAST(:chapter AS integer) IS NULL OR p.chapter = :chapter)
"""
_CATALOGUE = text("""
    SELECT p.grade, p.subject, p.book_code, p.chapter,
           array_agg(DISTINCT p.heading ORDER BY p.heading) AS topics
""" + _ELIGIBLE + """
    GROUP BY p.grade, p.subject, p.book_code, p.chapter
    ORDER BY p.book_code, p.chapter
""")
_PASSAGE_FIELDS = """
    p.passage_id, p.grade, p.subject, p.book_code, p.chapter, p.heading,
    p.physical_page, p.source_url, p.content
"""
_TOPIC_PASSAGE = text("SELECT DISTINCT ON (p.physical_page) " + _PASSAGE_FIELDS + _ELIGIBLE + """
    AND p.heading = :heading
    ORDER BY p.physical_page, (position(p.heading in split_part(ltrim(p.content), chr(10), 1)) > 0) DESC,
             length(p.content) DESC, p.passage_id
    LIMIT 2
""")
_BY_ID = text("SELECT " + _PASSAGE_FIELDS + _ELIGIBLE + " AND p.passage_id = :passage_id LIMIT 1")
_CHAPTER_OVERVIEW = text("SELECT " + _PASSAGE_FIELDS + _ELIGIBLE + """
    AND EXISTS (SELECT 1 FROM jsonb_to_recordset(CAST(:chapters AS jsonb)) c(book_code text, chapter integer)
                WHERE c.book_code = p.book_code AND c.chapter = p.chapter)
    AND (lower(p.heading) ~ '^(what (you|we) have (learnt|learned)|summary|key concepts|at a glance)'
         OR p.heading ~ '^[0-9]+[.][0-9]+')
    AND lower(p.heading) !~ '(introduction|exercise)'
    ORDER BY (p.grade = CAST(:preferred_grade AS smallint)) DESC NULLS LAST,
             (p.subject = CAST(:preferred_subject AS text)) DESC NULLS LAST,
             p.grade,
             (lower(p.heading) ~ '^(what (you|we) have (learnt|learned)|summary|key concepts|at a glance)') DESC,
             p.physical_page, length(p.content) DESC, p.passage_id
    LIMIT 1
""")
_TITLE = "btrim(regexp_replace(regexp_replace(lower(p.heading), '^[0-9]+([.][0-9]+)*[.]?[[:space:]]+', ''), '[^[:alnum:]]+', ' ', 'g'))"
_EXACT_TITLE = text("SELECT DISTINCT ON (p.grade,p.subject,p.book_code,p.chapter,p.heading) "
                    + _PASSAGE_FIELDS + ", 1.0 AS score, true AS title_match " + _ELIGIBLE
                    + " AND " + _TITLE + " IN (:requested_title, :title_variant) "
                    "ORDER BY p.grade,p.subject,p.book_code,p.chapter,p.heading,p.physical_page,"
                    " length(p.content) DESC,p.passage_id LIMIT :limit")
_PASSAGES = text("""
    WITH query_terms AS (
        SELECT token
        FROM unnest(tsvector_to_array(to_tsvector('english', :query_words))) AS stem(token)
        WHERE token NOT IN ('about', 'calcul', 'chapter', 'differ', 'doe', 'explain', 'find',
                            'help', 'learn', 'mean', 'some', 'tell', 'understand', 'work')
    ), eligible AS (
        SELECT """ + _PASSAGE_FIELDS + """,
               p.embedding <=> CAST(:embedding AS vector) AS distance,
               btrim(regexp_replace(regexp_replace(lower(p.heading), '^[0-9]+([.][0-9]+)+[.]?[[:space:]]+', ''),
                                    '[^[:alnum:]]+', ' ', 'g')) AS title
""" + _ELIGIBLE + """
    ), matched AS (
        SELECT *, CAST(:distinct_topics AS boolean) AND title LIKE '% %'
                  AND (title = :requested_title OR (1 - distance >= :min_score
                  AND position(' ' || title || ' ' in :query_words) > 0)) AS title_match,
                  CASE WHEN CAST(:distinct_topics AS boolean) AND 1 - distance >= :min_score THEN
                      (SELECT count(*) FROM query_terms
                       WHERE token = ANY(tsvector_to_array(to_tsvector('english', eligible.title))))
                  ELSE 0 END AS heading_matches
        FROM eligible
    ), scored AS (
        SELECT *, distance - 0.012 * least(heading_matches, 3) AS rank_distance
        FROM matched
    ), ranked AS (
        SELECT *, row_number() OVER (
            PARTITION BY grade, subject, book_code, chapter,
                         CASE WHEN CAST(:distinct_topics AS boolean) THEN heading END
            ORDER BY title_match DESC, rank_distance, distance, passage_id
        ) AS position
        FROM scored
    )
    SELECT *, 1 - distance AS score FROM ranked
    WHERE position <= :per_chapter
    ORDER BY title_match DESC, rank_distance, distance, passage_id
    LIMIT :limit
""")
_IMAGE = r"!\[[^]]*\]\([^)]*\)"
_TITLE_PROMPT = re.compile(r"^(?:please )?(?:what (?:is|are)|(?:can|could) you explain|explain|define|teach me|help me understand) (?:(?:a|an|the) )?(.+)$")
_TITLE_HOW = re.compile(r"^how (?:do|does) (?:the )?(.+) work$")
_OVERVIEW_REQUEST = re.compile(
    r"(?:(?:please )?(?:i want to (?:learn|study)|(?:let s|can we) (?:learn|study)|"
    r"teach me|tell me about|(?:(?:could|can) you )?explain|summari[zs]e|give me an overview of)"
    r"(?: about)? )(.+?)(?: chapter)?$")
# Titles follow the indexed PDFs in the corpus inventory.
_CHAPTER_TITLES = json.loads(Path(__file__).with_name("ncert_chapter_titles.json").read_text(encoding="utf-8"))


def configured() -> bool:
    # The corpus lives in the ncert_research schema of the app's own DATABASE_URL database.
    return os.getenv("NCERT_ENABLED", "").lower() in ("1", "true", "yes")


@lru_cache(maxsize=1)
def _encoder():
    import torch
    from transformers import AutoModel, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(MODEL, revision=REVISION, padding_side="left")
    model = AutoModel.from_pretrained(MODEL, revision=REVISION, use_safetensors=True).eval()
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model.to(device)
    model.config.use_cache = False
    return tokenizer, model, device


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _remote_embedding(query: str, url: str, key: str) -> list[float]:
    target = urlsplit(url)
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.password is not None or target.query or target.fragment
            or not re.fullmatch(r"[!-~]{1,512}", key)):
        raise ValueError("Configure a valid NCERT embedding HTTPS URL and API key.")

    request = Request(f"{url.rstrip('/')}/embed", data=json.dumps({"query": query}).encode(),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    with build_opener(_NoRedirect()).open(request, timeout=time_left(20)) as response:
        result = json.loads(response.read(65536))
    if not isinstance(result, dict) or result.get("model") != MODEL or result.get("revision") != REVISION:
        raise ValueError("The NCERT embedding model does not match the corpus.")
    vector = result.get("embedding")
    if (not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSION
            or any(type(value) not in (int, float) or not -1 <= value <= 1 for value in vector)
            or abs(sum(value * value for value in vector) - 1) > 0.001):
        raise ValueError("The NCERT embedding vector is invalid.")
    return vector


def embed(query: str) -> list[float]:
    url = os.getenv("NCERT_EMBEDDING_URL", "").strip()
    key = os.getenv("NCERT_EMBEDDING_API_KEY", "")
    if url or key or os.getenv("APP_ENV", "").strip().lower() == "production":
        return _remote_embedding(query, url, key)

    import torch

    with _encoder_lock:
        tokenizer, model, device = _encoder()
    inputs = tokenizer(QUERY_PREFIX + query, truncation=True, max_length=2048,
                       return_tensors="pt").to(device)
    with torch.inference_mode():
        hidden = model(**inputs).last_hidden_state[:, -1].float()
        return torch.nn.functional.normalize(hidden, dim=1)[0].tolist()


def _query(statement, scope: dict, **extra) -> list[dict]:
    if not configured():
        raise HTTPException(503, "NCERT retrieval is not configured.")
    params = {key: scope.get(key) for key in ("grade", "subject", "book_code", "chapter")}
    params.update(release=RELEASE, revision=REVISION, model=MODEL, image_pattern=_IMAGE, **extra)
    try:
        with engine.begin() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SELECT set_config('statement_timeout', :timeout, true)"),
                         {"timeout": f"{max(1, int(time_left(8) * 1000))}ms"})
            conn.execute(text("SET LOCAL search_path = pg_catalog, extensions, public"))
            return [dict(row) for row in conn.execute(statement, params).mappings()]
    except TimeoutError:
        raise HTTPException(503, "The tutoring turn took too long. Retry the message shortly.") from None
    except (SQLAlchemyError, OSError, ValueError) as error:
        log.warning("NCERT database unavailable (%s)", type(error).__name__)
        raise HTTPException(503, "The NCERT evidence database is unavailable.") from None


def catalogue(grade: int, subject: str) -> list[ChapterTopics]:
    chapters = _query(_CATALOGUE, {"grade": grade, "subject": subject})
    for chapter in chapters:
        chapter["title"] = _CHAPTER_TITLES.get(chapter["book_code"], {}).get(str(chapter["chapter"]))
    return [ChapterTopics.model_validate(chapter) for chapter in chapters]


def topic_passage(scope: dict, heading: str) -> dict | None:
    if any(scope.get(field) is None for field in ("grade", "subject", "book_code", "chapter")):
        return None
    rows = _query(_TOPIC_PASSAGE, scope, heading=heading)
    if not rows:
        return None
    first = rows[0]
    if len(rows) == 2:
        next_page = rows[1]
        if (next_page["physical_page"] == first["physical_page"] + 1
                and next_page["source_url"] == first["source_url"]
                and len(passage_text(first)) + 2 < EVIDENCE_LIMIT):
            return {**first, "content": f"{first['content']}\n\n{next_page['content']}",
                    "last_physical_page": next_page["physical_page"]}
    return first


def topic_title(heading: str) -> str:
    return re.sub(r"^\s*\d+(?:\.\d+)+\.?\s+", "", heading).strip()


def chapter_overview(question: str, scope: dict) -> tuple[str, dict] | None:
    words = re.sub(r"[^\w]+", " ", question.casefold()).strip()
    request = _OVERVIEW_REQUEST.fullmatch(words)
    if not request or engine.dialect.name != "postgresql":
        return None
    topic = request[1].removeprefix("the ")
    exact, prefix = [], []
    for book, chapters in _CHAPTER_TITLES.items():
        for number, title in chapters.items():
            title_words = re.sub(r"[^\w]+", " ", title.casefold()).strip()
            if title_words.removesuffix("s") == topic.removesuffix("s"):
                exact.append((book, int(number), title))
            elif title_words.startswith((topic + " ", topic + "s ")):
                prefix.append((book, int(number), title))
    matches = exact or prefix
    selected = [entry for entry in matches if entry[0] == scope.get("book_code")
                and entry[1] == scope.get("chapter")]
    candidates = selected or matches
    if not candidates:
        return None
    rows = _query(_CHAPTER_OVERVIEW, {},
                  chapters=json.dumps([{"book_code": book, "chapter": chapter} for book, chapter, _ in candidates]),
                  preferred_grade=scope.get("grade"), preferred_subject=scope.get("subject"))
    if rows:
        passage = rows[0]
        return _CHAPTER_TITLES[passage["book_code"]][str(passage["chapter"])], passage
    return None


def cited_passage(chapter: dict, passage_id: str) -> dict | None:
    rows = _query(_BY_ID, chapter, passage_id=passage_id)
    return rows[0] if rows else None


def clears_routing_floor(row: dict) -> bool:
    return bool(row.get("title_match") or row["score"] >= MIN_SCORE)


def ambiguous(passages: list[dict]) -> bool:
    if len(passages) < 2:
        return False
    best, other = passages[:2]
    return (clears_routing_floor(best) and clears_routing_floor(other)
            and bool(best.get("title_match")) == bool(other.get("title_match"))
            and abs(best["score"] - other["score"]) < TOPIC_MARGIN
            and best.get("heading_matches", 0) - other.get("heading_matches", 0) < 2)


def rank(query: str, scope: dict, limit: int = 5, *, distinct_topics: bool = False) -> list[dict]:
    if not configured():
        raise HTTPException(503, "NCERT retrieval is not configured.")
    words = re.sub(r"[\W_]+", " ", query.lower()).strip()
    title = _TITLE_PROMPT.fullmatch(words) or _TITLE_HOW.fullmatch(words)
    requested_title = title[1] if title else words
    variant = requested_title.removesuffix("s") if requested_title.endswith("s") else requested_title + "s"
    turn = _turn.get()
    cache = turn[1] if turn else {}
    local_title_lookup = turn and distinct_topics and title
    if local_title_lookup:
        exact = _query(_EXACT_TITLE, scope, requested_title=requested_title, title_variant=variant, limit=limit)
        if exact:
            return exact
    try:
        if query not in cache:
            cache[query] = embed(query)
        vector = cache[query]
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        log.warning("NCERT encoder unavailable (%s)", type(error).__name__)
        # An exact approved heading can still be taught during an encoder outage.
        if turn and distinct_topics:
            if local_title_lookup:
                scopes = ({},) if any(scope.values()) else ()
            else:
                scopes = (scope, {}) if any(scope.values()) else (scope,)
            for filters in scopes:
                exact = _query(_EXACT_TITLE, filters, requested_title=requested_title, title_variant=variant, limit=limit)
                if exact:
                    return exact
        raise HTTPException(503, "The NCERT question encoder is unavailable.") from None
    return _query(_PASSAGES, scope, embedding=str(vector), limit=limit,
                  distinct_topics=distinct_topics, per_chapter=1 if distinct_topics else limit,
                  min_score=MIN_SCORE, query_words=f" {words} ", requested_title=requested_title)


def chapter_of(row: dict) -> Chapter:
    return Chapter.model_validate(row)


def concept_id(row: dict) -> str:
    return f"{row['grade']}-{row['subject']}-{row['book_code']}-{row['chapter']}"


def passage_text(row: dict) -> str:
    return re.sub(_IMAGE, "", row["content"]).strip()


def resource(row: dict) -> Resource:
    url, _ = urldefrag(row["source_url"])
    if urlsplit(url).scheme == "https":
        url = f"{url}#page={row['physical_page']}"
    else:
        url = ""
    subject = "Maths" if row["subject"] == "maths" else "Science"
    page = str(row["physical_page"])
    if row.get("last_physical_page"):
        page += f"–{row['last_physical_page']}"
    return Resource(source=f"NCERT Class {row['grade']} {subject}, Chapter {row['chapter']} · {row['heading']}",
                    page=page, url=url, passage_id=row["passage_id"])


def material(row: dict) -> Material:
    citation = resource(row)
    return Material(source=citation.source, page=citation.page, url=citation.url, text=passage_text(row))
