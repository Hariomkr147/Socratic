"""Resolve prerequisites from the reviewed Supabase learning graph."""
import logging
import os

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import ncert

log = logging.getLogger(__name__)
# Reviewed snapshot for the current NCERT corpus. Existing chats pin the snapshot they use.
DEFAULT_RUN = "a0716faaa4d372850af91b6e09d0f5107254e427a2ee3bb40e82a4a794ab4870"
_RUN = """
    SELECT run_id FROM learning_graph.graph_runs
    WHERE run_id = :run_id AND metadata->'source_scope'->>'release' = :release
"""
_LINKS = text("""
    WITH targets AS (
        SELECT n.concept_id, lower(n.name) = lower(:heading) AS title_match
        FROM learning_graph.graph_nodes n JOIN (""" + _RUN + """) r USING (run_id)
        WHERE n.evidence @> jsonb_build_array(jsonb_build_object('source_id', CAST(:passage AS text)))
    ), best AS (
        SELECT concept_id FROM targets
        WHERE title_match OR NOT EXISTS (SELECT 1 FROM targets WHERE title_match)
    )
    SELECT e.concept_id, p.concept_id AS prerequisite_id, p.name, p.evidence
    FROM best
    JOIN learning_graph.prerequisite_edges e USING (concept_id)
    JOIN learning_graph.graph_nodes p ON (p.run_id, p.concept_id) = (e.run_id, e.prerequisite_id)
    WHERE e.run_id = :run_id AND e.review_status = 'approved' AND (SELECT count(*) FROM best) = 1
    ORDER BY e.confidence DESC, p.concept_id LIMIT 4
""")


def run_id() -> str:
    return os.getenv("NCERT_GRAPH_RUN_ID", DEFAULT_RUN).strip()


def rows(statement, **params) -> list[dict]:
    with ncert.engine.begin() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        timeout = max(1, int(ncert.time_left(3) * 1000))
        conn.execute(text("SELECT set_config('statement_timeout', :timeout, true)"), {"timeout": f"{timeout}ms"})
        return [dict(row) for row in conn.execute(statement, {"release": ncert.RELEASE, **params}).mappings()]


def ready() -> bool:
    return bool(run_id() and rows(text(_RUN + """
        AND EXISTS (SELECT 1 FROM learning_graph.prerequisite_edges e
                    WHERE e.run_id = :run_id AND e.review_status = 'approved')
    """), run_id=run_id()))


def for_passage(run: str | None, passage: dict) -> list[dict]:
    if not run or ncert.engine.dialect.name != "postgresql":
        return []
    try:
        return rows(_LINKS, run_id=run, passage=passage["passage_id"], heading=ncert.topic_title(passage["heading"]))
    except (SQLAlchemyError, OSError) as error:
        log.warning("NCERT prerequisite graph unavailable (%s)", type(error).__name__)
        return []


def evidence(link: dict) -> dict | None:
    for source in link["evidence"][:3]:
        if not isinstance(source, dict) or not source.get("source_id"):
            continue
        try:
            passage = ncert.cited_passage({}, source["source_id"])
        except HTTPException:
            return None
        if passage:
            return passage
    return None
