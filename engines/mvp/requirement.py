"""Adapt engines.base.RequirementSnapshot to the dict shape the ported reference code expects.

The reference reads `requirement['acceptance_criteria']` (a list of strings,
addressed by position) and `requirement.get('id'|'title'|'description'|'source')`
from a DB-backed dict. `RequirementSnapshot.criteria` is a sequence of
`CriterionSnapshot(id, text)` instead — criterion identity is a string `id`,
not a position. `as_dict` bridges the two; `criterion_id_at` recovers the
original `CriterionSnapshot.id` for a given `criterion_index` so outcomes can
cite the real id rather than a position.
"""
import re

from engines.base import RequirementSnapshot


# A requirement whose subject is what an unauthenticated visitor can do. The
# engine signs in once per run whenever the environment carries credentials, so
# these requirements were being evaluated from a logged-in session — which
# cannot evidence them. "A shopper can complete checkout without creating an
# account" is not shown by a signed-in shopper completing checkout.
ANONYMOUS_SUBJECT = re.compile(
    r"\bwithout (creating |registering |having |signing in|signing up|logging in|an account|a user account)"
    r"|\b(guest|anonymous|unauthenticated|not (signed|logged) in|without an account)\b"
    r"|\bno account (is )?(required|needed)\b"
    r"|\bwithout (a |an )?(account|login|sign[- ]?in|registration)\b"
    # "The checkout process does not require any account details" — the phrasing
    # an acceptance criterion actually used, which the clauses above all missed.
    r"|\bnot require[sd]? (any |an? )?(account|login|sign[- ]?in|registration|user)"
    r"|\bno (account|login|sign[- ]?in|registration) (details|information|data)\b",
    re.I,
)


def requires_anonymous_session(requirement: dict) -> bool:
    """Must this requirement be evaluated as a visitor who is not signed in?

    Inferred from the requirement rather than configured: the job envelope has
    no per-requirement channel, and widening it is a decision this engine does
    not get to make on its own. The text is the only statement of intent
    available, and it is the same text the planner and discovery already read.
    """
    documented = " ".join(
        str(requirement.get(key, "")) for key in ("title", "description", "source")
    )
    documented += " " + " ".join(requirement.get("acceptance_criteria", []) or [])
    return bool(ANONYMOUS_SUBJECT.search(documented))


def as_dict(requirement: RequirementSnapshot) -> dict:
    return {
        "id": requirement.id,
        "title": requirement.title,
        "description": requirement.description,
        "acceptance_criteria": [criterion.text for criterion in requirement.criteria],
        "source": "",
    }


def criterion_id_at(requirement: RequirementSnapshot, criterion_index: int) -> str:
    return requirement.criteria[criterion_index].id
