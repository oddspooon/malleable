"""Rules that settle some changes without a model.

A domain rule is a fact about your field that a definition alone does not show. Its sentence goes to the model with every change. It may
also have a check of its own, which can only say that a change is harmless. A schema names built-in rules by id ("coupon-case") and can
add sentences of its own, which only a model can apply.

telling_words() is for work without a model. It knows some words that change what a value is, such as "monthly". A word that only one of
the two definitions has makes the change a new meaning. It can split off a harmless rewording. It never merges anything.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    sentence: str
    harmless: Callable[[str, str], bool] | None = None


CASE_WORDS = r"(?:all\s+)?(?:capitals|capital\s+letters|upper-?\s?case|small\s+letters|lower-?\s?case)(?:\s+letters)?"
CODE = r"(?:the\s+)?(?:coupon|promo|promotion|discount|voucher)\s+codes?"
CODE_IN_CASE = re.compile(rf"(?P<code>{CODE}\b[^.;:!?()]*?)(?:,\s*|(?<=code)\s+|(?<=codes)\s+)(?:recorded|written|stored|saved)\s+in\s+{CASE_WORDS}"
                          r"(?:\s*\((?P<example>[^()\s]+)\))?\.?", re.I)
CONDITION = re.compile(r"\b(?:and|or|if|when|where|unless|except|only|not|no|never|without|skip|ignore|leave|case)\b", re.I)


def only_code_case(old: str, new: str) -> bool:
    """Both say "coupon code ..., recorded in capitals (SAVE20)" and nothing else, and differ only in the letter case and in how the example
    is cased. Any other form goes on to the model or a person, since a word such as "skip" can turn the letter case into a condition."""
    a, b = (CODE_IN_CASE.fullmatch(text.strip()) for text in (old, new))
    if not a or not b or CONDITION.search(a["code"]):
        return False
    said = [" ".join((m["code"][0].lower() + m["code"][1:]).split()) for m in (a, b)]
    return said[0] == said[1] and (a["example"] or "").casefold() == (b["example"] or "").casefold()


BUILT_IN = {
    "coupon-case": Rule("Coupon codes are not case-sensitive: SAVE20 and save20 are one code. A change that only alters the letter case in "
                        "which codes are written is harmless.", only_code_case),
}


def rule(text: str) -> Rule:
    return BUILT_IN.get(text) or Rule(text)


TELLING = {
    "how often": {
        "one-time": r"one-?\s?time|once|one-?off|single\s+(?:purchase|payment)",
        "monthly": r"monthly|(?:per|a|each|every)\s+month", "yearly": r"yearly|annual(?:ly)?|(?:per|a|each|every)\s+year",
        "weekly": r"weekly|(?:per|a|each|every)\s+week", "daily": r"daily|(?:per|a|each|every)\s+day"},
    "which one": {
        "lowest": r"lowest|cheapest|minimum|smallest", "highest": r"highest|maximum|largest|biggest", "average": r"average|mean",
        "median": r"median", "total": r"total|sum", "first": r"first", "newest": r"latest|newest|most\s+recent"},
    "what is included": {
        "with tax": r"(?:after|with|including|incl\.?)\s+(?:sales\s+)?(?:tax|vat)",
        "without tax": r"(?:before|without|excluding|excl\.?)\s+(?:sales\s+)?(?:tax|vat)",
        "with shipping": r"(?:after|with|including)\s+shipping", "without shipping": r"(?:before|without|excluding)\s+shipping",
        "after discount": r"after\s+(?:any\s+|the\s+)?(?:discounts?|deals?|coupons?)|sale\s+price|discounted",
        "before discount": r"before\s+(?:any\s+|the\s+)?(?:discounts?|deals?|coupons?)|list\s+price|regular\s+price"},
    "per what": {"per unit": r"per\s+(?:unit|item|piece)", "per order": r"per\s+order", "per subscriber": r"subscri(?:be|ber|bers|ption|ptions)"},
    "currency": {"dollars": r"dollars?|usd", "euros": r"euros?|eur", "pounds": r"pounds?|gbp"},
    "no or not": {"a negation": r"not|no|never|except|unless|only"},
}


def telling_words(old: str, new: str) -> str | None:
    """Why the definitions differ in what they measure, or None when no known word tells."""
    for topic, words in TELLING.items():
        before, after = ({name for name, pattern in words.items() if re.search(rf"\b(?:{pattern})\b", text, re.I)} for text in (old, new))
        if before != after:
            said = [f"{' and '.join(sorted(side)) or 'nothing'}" for side in (before, after)]
            return f"on {topic}, the definition today says {said[0]} and the proposed one says {said[1]}"
    return None
