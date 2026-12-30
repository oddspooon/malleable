"""What the words of a request fix: the names it gives to columns, and the order it lists them in. No model call.

asked() says whether the request gives a name. unmet() says what a finished view leaves out of the names and the order asked for.
Words that only describe a column ("the average price") are not a name.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from .schema import Schema

QUOTE = "[\"'`\u201c\u201d\u2018\u2019]"
QUOTED = r"\"[^\"]+\"|\u201c[^\u201d]+\u201d|`[^`]+`|(?<!\w)['\u2018][^'\u2019]+['\u2019](?!\w)"
CALLED = r"(?:called|named|titled|entitled|labell?ed|headed)"
HEADINGS = r"(?:(?:column|table)\s+)?(?:headings|headers|titles)|column\s+(?:names|labels)"
CUES = [
    rf"\b{CALLED}\s+(?:it\s+|them\s+|as\s+)?",
    r"\b(?:call|name|label|title)\s+(?:it|them|this|that|column\s+\d+|(?:the|this|that|each)\s(?:(?!\band\b)[^.,;!?]){1,60}?)\s+(?:as\s+)?",
    r"\brenam(?:e|ed|ing)\b(?:[^.;!?]|\.(?=\S))*?\b(?:to|as|into)\s+(?:be\s+)?",
    r"\bas\s+",
    r"\b(?:name|header|heading|title|label|alias)\b[^.;!?]{0,60}?\b(?:to|be|is|as)\s+",
    r"\b(?:with|under|by)\s+the\s+(?:name|header|heading|title|label)\s+",
    r"\b(?:use\s+)?(?:the|an)\s+alias\s+(?:of\s+)?",
    r"\bcolumn\s+\d+\s*(?::|=|should\s+be\b)\s*",
]
NEGATED = re.compile(r"(?:\bnot|n[o'\u2019]t|\bnever|\bwithout)\s+(?:be\s+|to\s+)?$", re.I)
AWAY = re.compile(r"\b(?:not|never|without|instead\s+of|rather\s+than|drop|remove|rename|replace)\b[^.,;]*$|n['\u2019]t\b[^.,;]*$", re.I)

TEXT = r"(?:[^.!;\s]|\.(?=\S)|(?<!\?)[^\S\n]|(?<=\?)[^\S\n](?!(?-i:[A-Z])))"  # to the end of the sentence; "Paid? as" goes on, "Paid? Sort" does not
ITEMS = rf"(?P<items>{TEXT}+)"
NAMED_LISTS = [re.compile(p, re.I) for p in (
    rf"(?P<cue>\b(?:name|call|title|label)\s+(?:(?:the|these|those|its|my|all)\s+)*(?:\w+\s+)?(?:columns|headings|headers)\b\s*(?:as\s+)?:?)\s*{ITEMS}",
    rf"(?P<cue>\b(?:{HEADINGS})\b[^:.;\n]{{0,40}}:)\s*{ITEMS}",
    rf"(?P<cue>\b(?:{HEADINGS})\s+(?:should\s+(?:be|read|say)|must\s+be|are|to\s+be))\s+{ITEMS}",
    rf"(?P<cue>\bcolumns\s+{CALLED})\s+{ITEMS}",
    rf"(?P<cue>\b(?:use|using|with|want|need|have|put))\s+(?P<items>{TEXT}+?)\s+as\s+(?:(?:the|my|its|your|exact)\s+)*"
    rf"(?:{HEADINGS}|names)\b",
)]
LOOSE_LISTS = [re.compile(p, re.I) for p in (
    rf"(?P<cue>\bcolumns\s*(?::|(?:should|must)\s+be\b|are\b))\s*{ITEMS}",
    rf"(?P<cue>\b(?:show|list|display|return|include|give\s+me))\s+{ITEMS}",
)]
SHOWN = re.compile(rf"\b(?:show|list|display|return|include|give\s+(?:me|us)|put|see|with)\b:?\s+{ITEMS}", re.I)
SORTING = re.compile(r"\b(?:sort|order|rank|group)(?:ed|ing)?\s+by\b|\b(?:sorted|ordered|ranked|where|whose|which|that|so)\b", re.I)
NOT_A_NAME = re.compile(r"(?:in\s+(?:that|this|the\s+same)\s+order|(?:sort|order|show|keep|include|leave|drop|only|by|as|then|with|for|using|please)\b.*)$",
                        re.I)
TAIL = re.compile(r"\s+(?:that|which|where|with|for|holding|showing|so|from|sorted|ordered|using|then|instead|based|in\s+that\s+order)\b.*$")
NOTE = re.compile(r"\s*\([^()]*\s[^()]*\)\s*$")
PIECE = re.compile(r"(?:\"[^\"]*\"|\u201c[^\u201d]*\u201d|`[^`]*`|\([^()]*\)|[^,|])+")


def plain(name: str) -> str:
    """A name without case, spaces and punctuation. Names made only of punctuation stay as they are."""
    return "".join(c for c in name.casefold() if c.isalnum()) or name.strip()


def spaced(name: str) -> str:
    return re.sub(r"[\s_]+", " ", name).strip().casefold()


def slug(text: str) -> str:
    text = re.sub(r"^\s*-(?=[\d.])", "minus ", text.lower())
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_") or "empty"


def spoken(schema: Schema) -> dict[str, str]:
    """What people may call each column: its name and its synonyms, without spaces and capitals -> its name."""
    said = {plain(s): c.name for c in schema.columns.values() for s in c.synonyms}
    return said | {plain(n): n for n in (*schema.fixed, *schema.columns)}


@dataclass(frozen=True)
class Headings:
    """Names a request lists. An item is the name as written, then shorter readings of it without a trailing note."""
    cue: str
    items: tuple[tuple[str, ...], ...]
    named: bool  # the request calls them names or headings; otherwise they only look like headings


def unquoted(text: str) -> str:
    text = text.strip()
    return text[1:-1].strip() if len(text) > 2 and re.fullmatch(QUOTED, text) else text


def readings(item: str) -> tuple[str, ...]:
    short = NOTE.sub("", item)
    return tuple(dict.fromkeys(unquoted(r) for r in (item, short, TAIL.sub("", short)) if r.strip()))


def splits(text: str) -> Iterator[list[str]]:
    """A list in words, cut into its items. "A, B and C" is three; it is also tried as two, for a name such as Terms and conditions."""
    parts = [p.strip() for p in PIECE.findall(text) if p.strip()]
    parts = parts[:next((i for i, p in enumerate(parts) if NOT_A_NAME.match(re.sub(r"^and\s+", "", p, flags=re.I))), len(parts))]
    if not parts:
        return
    *first, last = parts
    if re.match(r"(?:and|&)\s", last, re.I):
        yield [*first, re.sub(r"^(?:and|&)\s+", "", last, flags=re.I)]
        return
    halves = re.match(rf"((?:{QUOTED}|.)+?)\s+(?:and|&)\s+(.+)$", last, re.I)
    if halves:
        yield [*first, halves[1], halves[2]]
        if (late := re.match(r"(.+)\s+(?:and|&)\s+(.+)$", last, re.I)) and late[1] != halves[1]:
            yield [*first, late[1], late[2]]
    yield parts


def one_line(request: str) -> str:
    """A bulleted or numbered list as a list in one sentence."""
    text = re.sub(r"\n\s*(?:[-*\u2022]|\d+[.)])\s+", ", ", request)
    return re.sub(r":\s*,\s*", ": ", text)


def heading_lists(request: str) -> list[Headings]:
    text, found = one_line(request), []
    for patterns, named in ((NAMED_LISTS, True), (LOOSE_LISTS, False)):
        for pattern in patterns:
            for m in pattern.finditer(text):
                if NEGATED.search(text[:m.start()]):
                    continue
                for parts in splits(m["items"]):
                    items = tuple(readings(p) for p in parts)
                    if len(items) < 2 or any(len(i[-1].split()) > 6 for i in items):
                        continue
                    if not named and not m["cue"].lower().startswith("columns") and not all(i[0][0].isupper() or i[0][0].isdigit() for i in items):
                        continue
                    found.append(Headings(" ".join(m["cue"].split()), items, named))
    return found


def heading(label: str, request: str, named_only: bool = False) -> tuple[str, str] | None:
    """The listed heading a label stands for, as the user wrote it, and the words that introduced the list."""
    lists = [h for h in heading_lists(request) if h.named or not named_only]
    for same in (str.strip, spaced, plain):
        for h in lists:
            for item in h.items:
                for reading in item:
                    if same(reading) == same(label):
                        return reading, f"{h.cue} \u2026 {reading}"
    return None


def asked(label: str, request: str) -> tuple[str, str] | None:
    """The name as the user wrote it and the words that asked for it, or None when the request does not give this name."""
    if found := heading(label, request):
        return found
    tokens = re.findall(r"[^\W_]+", label)
    as_given = r"[\s_-]+".join(map(re.escape, re.split(r"[\s_]+", label.strip())))
    loose = r"[\s_-]+".join(map(re.escape, tokens)) + r"(?:\s*\([^()\s]{1,12}\))?" if tokens else as_given
    if not re.search(r"[^\w\s-]", label):
        as_given = loose
    name = rf"(?:(?P<open>{QUOTE})(?P<quoted>{as_given}|{loose}[^\w\"\u201d]*?){QUOTE}|(?P<name>{as_given}|{loose})(?<=\S)(?![\w-]))"
    column = rf"\bcolumns?\s+(?={QUOTE}|\w+_\w)"
    for pattern in [*(cue + name for cue in CUES), column + name, rf"\b(?:an?|another|new|extra|separate|additional)\s+{name}\s+column\b",
                    rf"(?<![\w-]){name}\s+as\s+(?:the|its|an)\s+(?:alias|name)\b"]:
        for m in re.finditer(pattern, request, re.I):
            if NEGATED.search(request[:m.start()]):
                continue
            return m["quoted"] or written(m["name"]), " ".join(m[0].split())
    if len(tokens) > 1:
        for m in re.finditer(rf"(?<![\w-]){'_'.join(map(re.escape, tokens))}(?![\w-])", request, re.I):
            if not AWAY.search(request[:m.start()]):
                return m[0], m[0]
    return None


def written(typed: str) -> str:
    """An unquoted name of several small words becomes one word. Capitals or signs mean it was typed as a heading."""
    return slug(typed) if re.fullmatch(r"[a-z0-9]+(?:[\s-]+[a-z0-9]+)+", typed) else typed


SINGLE = [re.compile(p, re.I) for p in (
    rf"\bcolumn\s+(?:to\s+be\s+)?{CALLED}\s+(?P<name>{QUOTED}|\w+)",
    rf"\brename\b[^.;!?\n]{{1,60}}?\bto\s+(?P<name>{QUOTED}|\w+(?=\s*(?:[.,;!?]|$|and\b)))",
    rf"\badd\s+(?:an?|another)\s+(?P<name>{QUOTED}|\w+_\w+)\s+column\b",
)]
VAGUE = {"something", "anything", "whatever", "it", "that", "the", "a"}


def dropped_names(request: str, shown: Sequence[str]) -> list[str]:
    """The names a request gives that no column has. shown are the names of the columns."""
    names, problems = [plain(n) for n in shown], []
    for wanted, places in _headings(request, names):
        missing = [w for w, p in zip(wanted, places, strict=True) if p is None]
        if missing:
            problems.append(f"the request names the columns {', '.join(wanted)}. No column is named {' or '.join(missing)}: "
                            'put each name, as written, in the "name" of its column')
    for pattern in SINGLE:
        for m in pattern.finditer(request):
            name = unquoted(m["name"])
            if not NEGATED.search(request[:m.start()]) and name.lower() not in VAGUE and not any(n.startswith(plain(name)) for n in names):
                problems.append(f'the request gives the name {name}. Put it in the "name" of the column it is for')
    return problems


def _headings(request: str, names: list[str]) -> Iterator[tuple[list[str], list[int | None]]]:
    """Each list of headings in the request, read the way that fits names best, and the place of each heading among names."""
    def place(item: tuple[str, ...]) -> int | None:
        return next((names.index(plain(r)) for r in item if plain(r) in names), None)

    by_cue: dict[str, list[Headings]] = {}
    for h in heading_lists(request):
        if h.named:
            by_cue.setdefault(h.cue, []).append(h)
    for options in by_cue.values():
        places = [[place(item) for item in h.items] for h in options]
        best = min(range(len(options)), key=lambda i: places[i].count(None))
        yield [item[-1] for item in options[best].items], places[best]


def unmet(request: str, shown: Sequence[str], sources: Sequence[str | None], said: Mapping[str, str]) -> list[str]:
    """What the request fixes and the view does not keep. shown are the names of its columns, sources the store's column each one shows, and
    said comes from spoken()."""
    problems = dropped_names(request, shown)
    for wanted, places in _headings(request, [plain(n) for n in shown]):
        if None not in places and places != sorted(p for p in places if p is not None):
            problems.append(f"the request lists the columns in this order: {', '.join(wanted)}. Keep that order")
    return [*problems, *out_of_order(request, sources, said)]


def out_of_order(request: str, sources: Sequence[str | None], said: Mapping[str, str]) -> list[str]:
    for m in SHOWN.finditer(one_line(request)):
        text = SORTING.split(m["items"])[0]
        for parts in splits(text):
            meant = [said.get(plain(re.sub(r"^(?:the|its|their|each|a)\s+", "", p.strip(), flags=re.I))) for p in parts]
            listed = [f for f in dict.fromkeys(meant) if f and list(sources).count(f) == 1]
            if listed != sorted(listed, key=list(sources).index):
                return [f"the request lists {', then '.join(listed)}. Put those columns in that order"]
    return []
