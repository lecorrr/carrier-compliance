"""Comparing company names and policy numbers written by different people."""

import re

_NOT_ALPHANUMERIC = re.compile(r"[^A-Z0-9]+")
_DBA = re.compile(r"\b(?:D\s*/?\s*B\s*/?\s*A|DOING BUSINESS AS)\b[\s:.]*", re.IGNORECASE)

_ABBREVIATIONS = {
    "ASSN": "ASSOCIATION",
    "CAS": "CASUALTY",
    "CO": "COMPANY",
    "CORP": "CORPORATION",
    "GRP": "GROUP",
    "INC": "INCORPORATED",
    "INS": "INSURANCE",
    "LOG": "LOGISTICS",
    "LTD": "LIMITED",
    "MUT": "MUTUAL",
    "NATL": "NATIONAL",
    "SVC": "SERVICES",
    "SVCS": "SERVICES",
    "TRANS": "TRANSPORT",
    "TRK": "TRUCKING",
}
_LEGAL_FORMS = {"COMPANY", "CORPORATION", "INCORPORATED", "LIMITED", "LLC", "LLP", "LP", "PLLC"}


def normalise_company(name: str) -> str:
    """The name without case, punctuation, legal form and common abbreviations.

    A name that is nothing but a legal form keeps it, so two such names stay different."""
    text = re.sub(r"\bL\s*\.?\s*L\s*\.?\s*C\b", "LLC", name.upper()).replace("&", " AND ")
    words = [_ABBREVIATIONS.get(word, word) for word in _NOT_ALPHANUMERIC.split(text) if word]
    if words and words[0] == "THE":
        words = words[1:]
    significant = [word for word in words if word not in _LEGAL_FORMS]
    return " ".join(significant or words)


def same_company(left: str, right: str) -> bool:
    """True when any part of one name ("legal name DBA trade name") equals a part of the other."""
    return bool(_parts(left) & _parts(right))


def _parts(name: str) -> set[str]:
    return {part for part in map(normalise_company, _DBA.split(name)) if part}


def normalise_policy_number(number: str) -> str:
    return _NOT_ALPHANUMERIC.sub("", number.upper())
