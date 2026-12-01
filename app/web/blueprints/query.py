"""The natural-language query console — the graded Dynamic SQL demonstration.

The page renders `sql` and `parameters` as SEPARATE blocks (docs/07 §4). That
separation is simultaneously the educational feature the synopsis promised and
the visible proof of parameterisation: a reader can see an injection payload
sitting in the parameter list, as a string, and absent from the query text.

Every query runs on the read-only `ric_reader` connection (migration 004), which
cannot write anything and cannot read a single user record.
"""

from __future__ import annotations

import logging

from flask import Blueprint, render_template, request

from app.nlq.builder import UnbuildableQuery
from app.nlq.executor import UnsafeQueryRefused, run

logger = logging.getLogger(__name__)

query = Blueprint("query", __name__)

# Shown on the page so a first-time visitor has something to click. The last one
# is an injection payload on purpose — demonstrating that it is handled is more
# convincing than asserting that it would be.
EXAMPLES = [
    "how many retracted papers",
    "retractions by reason",
    "retractions by nature",
    "retracted papers in 2023",
    "retractions for paper mill",
    "reinstated papers",
    "retractions by publisher",
    "'; DROP TABLE paper; --",
]


@query.route("/query", methods=["GET", "POST"])
def console():
    question = (request.form.get("question") or request.args.get("q") or "").strip()

    payload = None
    error = None

    if question:
        try:
            payload = run(question, limit=25)
        except UnbuildableQuery as exc:
            # Not an error condition: the parser declined to guess. docs/16
            # Phase 6 requires unrecognised input be reported rather than
            # silently turned into an unfiltered query.
            error = str(exc)
        except UnsafeQueryRefused as exc:
            # Reaching this means the builder regressed, not that the user did
            # something clever. Log it loudly.
            logger.error("structural tripwire fired for %r: %s", question, exc)
            error = "That query was refused by an internal safety check."
        except Exception as exc:
            logger.exception("query console failed for %r", question)
            error = f"The query could not be run: {type(exc).__name__}"

    return render_template(
        "query.html",
        question=question,
        payload=payload,
        error=error,
        examples=EXAMPLES,
    )
