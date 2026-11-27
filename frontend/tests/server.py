"""Local browser fixture with a temporary database and approved-looking test passages."""
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory

import uvicorn


with TemporaryDirectory() as directory:
    os.environ.update(
        DATABASE_URL=f"sqlite:///{(Path(directory) / 'browser.db').as_posix()}",
        ADMIN_USERNAME="browser-tester",
        ADMIN_PASSWORD="browser-test-fixture",
        SECRET_KEY=token_urlsafe(32),
        APP_ENV="development",
        SOCRATIC_PROVIDER="templates",
        STEP_FINDER_PROVIDER="none",
        NCERT_ENABLED="1",
        NCERT_MODEL_URL="",
    )
    from app.main import app
    from app.services import ncert

    chapter = {"grade": 10, "subject": "science", "book_code": "jesc1", "chapter": 11}
    passage = {**chapter, "passage_id": "fixture-current", "heading": "Electric current", "physical_page": 8,
               "source_url": "https://ncert.nic.in/textbook/pdf/jesc111.pdf",
               "content": "Electric current measures the flow of electric charge through a conductor.",
               "score": 0.9}

    angles_chapter = {"grade": 6, "subject": "maths", "book_code": "fegp1", "chapter": 2}
    fractions_chapter = {**angles_chapter, "chapter": 7}
    angles = {**angles_chapter, "passage_id": "fixture-angles", "heading": "2.11 Types of Angles", "physical_page": 38,
              "source_url": "https://ncert.nic.in/textbook/pdf/fegp102.pdf",
              "content": "An acute angle is smaller than a right angle.", "score": 0.91}
    fractions = {**fractions_chapter, "passage_id": "fixture-fractions", "heading": "7.5 Mixed Fractions", "physical_page": 11,
                 "source_url": "https://ncert.nic.in/textbook/pdf/fegp107.pdf",
                 "content": "A mixed fraction has a whole-number part and a fractional part.", "score": 0.92}
    percentage_chapter = {"grade": 8, "subject": "maths", "book_code": "hegp2", "chapter": 8}
    percentage = {**percentage_chapter, "passage_id": "fixture-percentage", "heading": "1.2 Percentage of Some Quantity",
                  "physical_page": 6, "source_url": "https://ncert.nic.in/textbook/pdf/hegp201.pdf",
                  "content": "To find a percentage of a quantity, express the percentage as a fraction and multiply it by the quantity.",
                  "score": 0.93}

    def catalogue(grade, subject):
        if (grade, subject) == (6, "maths"):
            return [{**angles_chapter, "title": "Lines and Angles", "topics": [angles["heading"]]},
                    {**fractions_chapter, "title": "Fractions", "topics": [fractions["heading"]]}]
        if (grade, subject) == (8, "maths"):
            return [{**percentage_chapter, "title": "Comparing Quantities", "topics": [percentage["heading"]]}]
        return [{**chapter, "title": "Electricity", "topics": [passage["heading"]]}] if (grade, subject) == (10, "science") else []

    def rank(query, scope, **options):
        if scope.get("grade") == 6:
            found = fractions if "fraction" in query.lower() else angles
            return [found] if scope.get("chapter") in (None, found["chapter"]) else []
        if scope.get("grade") == 8:
            return [percentage] if scope.get("chapter") in (None, percentage["chapter"]) else []
        return [passage] if all(scope.get(key) in (None, value) for key, value in chapter.items()) else []

    ncert.catalogue = catalogue
    ncert.rank = rank
    ncert.topic_passage = lambda scope, heading: passage if scope == chapter and heading == passage["heading"] else None
    ncert.cited_passage = lambda scope, pid: next((row for row in (passage, angles, fractions, percentage) if row["passage_id"] == pid), None)
    uvicorn.run(app, host="127.0.0.1", port=8766)
