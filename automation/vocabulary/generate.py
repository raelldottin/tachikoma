"""Check Boundroom's controlled vocabulary, write the pages built from it, and export it as SKOS (RA-ONT-001).

    uv run python -m automation.vocabulary.generate            # write the generated pages
    uv run python -m automation.vocabulary.generate --check    # CI gate: fail on drift
    uv run python -m automation.vocabulary.generate --jsonld   # print the vocabulary as SKOS JSON-LD

``terms.json`` is the single source of Boundroom's terms: every status, proof level, decision,
reason code and exit code the supervisor emits or accepts, and the core concepts they describe.
Its shape maps one to one onto SKOS: ``prefLabel``, ``altLabel``, ``definition``, ``broader`` and
``notation`` are SKOS's own, every concept is ``inScheme`` the scheme, and ``owner``,
``exitCode`` and ``queueStatus`` (a list) are Boundroom's.

A concept whose id is ``<family>/<code>`` is a member of the family concept ``<family>``: its
``notation`` is the code exactly as the supervisor emits it, and it takes its owning document from
the family. Every other concept names its own ``owner``.

The pages built from it are ``docs/reference/glossary.md``, whole, and marked regions of other
pages, between ``<!-- vocabulary:begin <region> -->`` and ``<!-- vocabulary:end <region> -->``.
It also writes ``automation/ontology/ladder.py``, whole: the proof ladder as a Python constant, which
the resolver reads. Editing a generated page or region by hand is a mistake ``--check`` exists to
catch. Nothing in the supervisor reads the vocabulary at run time; ``automation/tests/test_vocabulary.py``
checks it against the code, both ways. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
TERMS = Path(__file__).resolve().parent / "terms.json"
REPOSITORY_URL = "https://github.com/raelldottin/boundroom/blob/main/"
SKOS = "http://www.w3.org/2004/02/skos/core#"
RUN_HINT = "Run: uv run python -m automation.vocabulary.generate"

CONCEPT_KEYS = ("id", "prefLabel", "altLabel", "definition", "broader", "owner", "notation", "exitCode", "queueStatus")
REQUIRED_KEYS = ("id", "prefLabel", "definition", "broader")
# What a member of these families must carry, because a generated table shows it.
REQUIRED_BY_FAMILY: dict[str, tuple[str, ...]] = {
    "decision": ("queueStatus",),
    "evaluation-decision": ("queueStatus", "exitCode"),
    "failure-reason": ("exitCode",),
    "lane-failure-reason": ("exitCode",),
}
SCHEME_KEYS = ("id", "prefLabel", "definition", "base")
CONCEPT_ID = re.compile(r"^[a-z][a-z0-9-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)?$")
# A markdown link that isn't absolute: the only kind a definition may carry names a page, written
# relative to docs/reference/, which is where every page that renders a linked definition lives.
RELATIVE_LINK = re.compile(r"\]\((?![a-z][a-z0-9+.-]*:)([^)]*)\)")
# A | that Markdown reads as a column separator: one after an even number of backslashes.
UNESCAPED_PIPE = re.compile(r"(?:^|[^\\])(?:\\\\)*\|")
AGENT_EXIT = "agent"  # the exit code the agent command itself exited with, passed through
REGION = re.compile(
    r"<!-- vocabulary:begin (?P<name>[a-z-]+) -->\n.*?<!-- vocabulary:end (?P=name) -->",
    re.DOTALL,
)


# --- The vocabulary -------------------------------------------------------------------------


def load(path: Path = TERMS) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def family_of(concept_id: str) -> Optional[str]:
    """The family a member concept belongs to: the id before its ``/``. None for any other concept."""
    return concept_id.split("/", 1)[0] if "/" in concept_id else None


def concepts_by_id(vocabulary: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {concept["id"]: concept for concept in vocabulary["concepts"]}


def members(vocabulary: Mapping[str, Any], family: str) -> list[dict[str, Any]]:
    """The members of *family*, in the vocabulary's order."""
    return [concept for concept in vocabulary["concepts"] if family_of(concept["id"]) == family]


def codes(vocabulary: Mapping[str, Any], family: str) -> list[str]:
    """The codes of *family*'s members, as the supervisor emits them, in the vocabulary's order."""
    return [concept["notation"] for concept in members(vocabulary, family)]


def owner(by_id: Mapping[str, Mapping[str, Any]], concept: Mapping[str, Any]) -> str:
    """The document that owns *concept*: its own, or its family's."""
    family = family_of(concept["id"])
    return by_id[family]["owner"] if family else concept["owner"]


def _cell_problem(text: str) -> bool:
    """Whether *text* can't sit in one Markdown table cell or heading."""
    return "\n" in text or bool(UNESCAPED_PIPE.search(text))


def _concept_problems(concept: Mapping[str, Any], known: set[str], scheme_id: str) -> list[str]:
    name = concept.get("id") if isinstance(concept.get("id"), str) else "<a concept>"
    found = [f"{name}: unknown key {key!r}" for key in concept if key not in CONCEPT_KEYS]
    found += [f"{name}: missing {key!r}" for key in REQUIRED_KEYS if key not in concept]
    if found:
        return found
    concept_id = concept["id"]
    if not isinstance(concept_id, str) or not CONCEPT_ID.match(concept_id):
        return [f"{name}: the id must be a string matching {CONCEPT_ID.pattern}"]
    family = family_of(concept_id)
    if concept_id == scheme_id:
        found.append(f"{concept_id}: a concept can't share the scheme's id")
    for key in ("prefLabel", "definition"):
        if not isinstance(concept[key], str) or not concept[key].strip():
            found.append(f"{concept_id}: {key} must be a non-empty string")
        elif _cell_problem(concept[key]):
            found.append(f"{concept_id}: a {key} is one line, with any | escaped, so it fits a table cell")
    definition = concept["definition"] if isinstance(concept["definition"], str) else ""
    if any(target.strip().lstrip("<").startswith("#") for target in RELATIVE_LINK.findall(definition)):
        found.append(f"{concept_id}: a link in a definition names its page, since the definition appears on several pages")
    labels = concept.get("altLabel", [])
    if not isinstance(labels, list) or not all(isinstance(label, str) and label.strip() for label in labels):
        found.append(f"{concept_id}: altLabel must be a list of non-empty strings")
    elif any(_cell_problem(label) for label in labels):
        found.append(f"{concept_id}: an altLabel is one line, with any | escaped, so it fits a table cell")
    elif len(set(labels)) != len(labels) or concept["prefLabel"] in labels:
        found.append(f"{concept_id}: altLabel repeats a label")
    broader = concept["broader"]
    if not isinstance(broader, list) or not all(isinstance(item, str) for item in broader):
        return [*found, f"{concept_id}: broader must be a list of ids"]
    found += [f"{concept_id}: broader names unknown concept {item!r}" for item in broader if item not in known]
    if concept_id in broader:
        found.append(f"{concept_id}: a concept can't be broader than itself")
    if family is not None:
        if family not in known:
            found.append(f"{concept_id}: its family {family!r} isn't a concept")
        if family not in broader:
            found.append(f"{concept_id}: broader must name its family {family!r}")
        if concept.get("notation") != concept_id.split("/", 1)[1]:
            found.append(f"{concept_id}: notation must be the code after the '/', exactly")
        if "owner" in concept:
            found.append(f"{concept_id}: a member takes its owner from its family")
        found += [f"{concept_id}: a {family} needs {key!r}" for key in REQUIRED_BY_FAMILY.get(family, ()) if key not in concept]
    else:
        if not isinstance(concept.get("owner"), str) or not concept["owner"]:
            found.append(f"{concept_id}: owner must name the document that owns the concept")
        if "notation" in concept:
            found.append(f"{concept_id}: only a member of a family has a notation")
    if "queueStatus" in concept:
        statuses = concept["queueStatus"]
        if (
            not isinstance(statuses, list)
            or not statuses
            or len(set(map(str, statuses))) != len(statuses)
            or not all(isinstance(s, str) and family_of(s) == "slice-status" and s in known for s in statuses)
        ):
            found.append(f"{concept_id}: queueStatus must be a list of distinct slice-status concepts, not {statuses!r}")
    if "exitCode" in concept:
        code = concept["exitCode"]
        if code != AGENT_EXIT and (not isinstance(code, int) or isinstance(code, bool) or f"exit-code/{code}" not in known):
            found.append(f"{concept_id}: exitCode must be an exit-code concept's number or {AGENT_EXIT!r}, not {code!r}")
    return found


def _cycles(by_id: Mapping[str, Mapping[str, Any]]) -> list[str]:
    found: list[str] = []
    state: dict[str, int] = {}  # 1 while on the path, 2 once finished

    def visit(concept_id: str, path: list[str]) -> None:
        if state.get(concept_id) == 2:
            return
        if state.get(concept_id) == 1:
            found.append("broader makes a cycle: " + " -> ".join([*path[path.index(concept_id) :], concept_id]))
            return
        state[concept_id] = 1
        for item in by_id[concept_id].get("broader", []):
            if item in by_id:
                visit(item, [*path, concept_id])
        state[concept_id] = 2

    for concept_id in by_id:
        visit(concept_id, [])
    return found


def problems(vocabulary: Any) -> list[str]:
    """Every way *vocabulary* breaks the rules above. Empty when it is well formed."""
    if not isinstance(vocabulary, dict) or not isinstance(vocabulary.get("concepts"), list):
        return ["the vocabulary must be an object with a list of concepts"]
    scheme = vocabulary.get("scheme")
    if not isinstance(scheme, dict) or sorted(scheme) != sorted(SCHEME_KEYS):
        return [f"the scheme must have exactly {', '.join(SCHEME_KEYS)}"]
    found = [f"unknown top-level key {key!r}" for key in vocabulary if key not in ("$comment", "scheme", "concepts")]
    concepts = [concept for concept in vocabulary["concepts"] if isinstance(concept, dict)]
    if len(concepts) != len(vocabulary["concepts"]):
        found.append("every concept must be an object")
    ids = [concept["id"] for concept in concepts if isinstance(concept.get("id"), str)]
    found += [f"{concept_id}: the id is used twice" for concept_id in sorted({i for i in ids if ids.count(i) > 1})]
    known = set(ids)
    for concept in concepts:
        found += _concept_problems(concept, known, scheme["id"])
    if found:
        return found
    # A label names one concept among its family's members, or among the concepts that aren't members.
    labels = [(family_of(concept["id"]), concept["prefLabel"]) for concept in concepts]
    found += [
        f"{label}: the prefLabel is used twice{f' in {family}' if family else ''}"
        for family, label in sorted({pair for pair in labels if labels.count(pair) > 1}, key=str)
    ]
    return found or _cycles(concepts_by_id(vocabulary))


# --- Rendering ------------------------------------------------------------------------------


def _code(text: str) -> str:
    return f"`{text}`"


def _exit(code: Any) -> str:
    return "the agent's own" if code == AGENT_EXIT else str(code)


def queue_statuses(concept: Mapping[str, Any]) -> list[str]:
    """The slice statuses *concept* records with, as the queue spells them, in the vocabulary's order."""
    return [status.split("/", 1)[1] for status in concept.get("queueStatus", [])]


def _status(concept: Mapping[str, Any]) -> str:
    return " or ".join(_code(status) for status in queue_statuses(concept))


# Each generated table region: the family it lists, and its columns as (heading, cell).
Column = tuple[str, Callable[[Mapping[str, Any]], str]]
CODE: Column = ("Code", lambda concept: _code(concept["notation"]))
MEANING: Column = ("Meaning", lambda concept: concept["definition"])
TABLE_REGIONS: dict[str, tuple[str, tuple[Column, ...]]] = {
    "failure-reason": ("failure-reason", (("Reason code", CODE[1]), MEANING)),
    "decision": ("decision", (("Decision", CODE[1]), ("Queue status", _status), MEANING)),
    "prompt-error": ("prompt-error", (CODE, MEANING)),
    "lane-failure-reason": ("lane-failure-reason", (("Reason code", CODE[1]), MEANING)),
    "evaluation-decision": ("evaluation-decision", (("Decision", CODE[1]), ("Queue status", _status), MEANING)),
    "refusal-code": ("refusal-code", (CODE, ("Exit code", lambda c: _exit(c["exitCode"]) if "exitCode" in c else ""), MEANING)),
}
LIST_REGIONS = {"proof-level": "proof-level"}
# The pages with generated regions, and the regions each must have. A region's definitions may
# carry links only on a page in docs/reference/, where the links are written from.
PAGES: dict[str, tuple[str, ...]] = {
    "docs/reference/exit-codes.md": (
        "failure-reason",
        "decision",
        "prompt-error",
        "lane-failure-reason",
        "evaluation-decision",
        "refusal-code",
    ),
    "automation/README.md": ("proof-level",),
}
GLOSSARY = "docs/reference/glossary.md"
LINK_BASE = "docs/reference"
# The proof ladder as a Python constant, for the resolver (SPEC-015 RA-ONT-002): the supervisor
# reads the ladder from this generated module, never from terms.json at run time.
LADDER = "automation/ontology/ladder.py"


def _table(headings: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(headings) + " |", "| " + " | ".join("---" for _ in headings) + " |"]
    return lines + ["| " + " | ".join(row) + " |" for row in rows]


def render_region(vocabulary: Mapping[str, Any], region: str) -> str:
    """The body of one generated region, without its markers."""
    if region in LIST_REGIONS:
        return "\n".join(f"- {_code(c['notation'])}: {c['definition']}" for c in members(vocabulary, LIST_REGIONS[region]))
    family, columns = TABLE_REGIONS[region]
    rows = [[cell(concept) for _, cell in columns] for concept in members(vocabulary, family)]
    return "\n".join(_table([heading for heading, _ in columns], rows))


def _linked_outside_reference(vocabulary: Mapping[str, Any], region: str) -> list[str]:
    family = LIST_REGIONS.get(region) or TABLE_REGIONS[region][0]
    return [c["id"] for c in members(vocabulary, family) if RELATIVE_LINK.search(c["definition"])]


def fill(text: str, vocabulary: Mapping[str, Any], page: str) -> tuple[str, list[str]]:
    """*text* with every generated region rendered afresh, and the problems found doing it."""
    expected = PAGES.get(page, ())
    present = [match.group("name") for match in REGION.finditer(text)]
    found = [f"{page}: no {region!r} region" for region in expected if region not in present]
    found += [f"{page}: unknown region {region!r}" for region in present if region not in expected]
    found += [f"{page}: the {region!r} region appears twice" for region in sorted(set(present)) if present.count(region) > 1]
    if not page.startswith(LINK_BASE + "/"):
        for region in present:
            if region in expected:
                found += [
                    f"{page}: {cid}'s definition links relative to {LINK_BASE}/"
                    for cid in _linked_outside_reference(vocabulary, region)
                ]

    def replace(match: re.Match[str]) -> str:
        name = match.group("name")
        if name not in expected:
            return match.group(0)
        return f"<!-- vocabulary:begin {name} -->\n\n{render_region(vocabulary, name)}\n\n<!-- vocabulary:end {name} -->"

    return REGION.sub(replace, text), found


def _link(path: str, base: str = LINK_BASE) -> str:
    """A link from a page in *base* to a repository path: relative within docs/, the repository's URL outside it."""
    target, _, anchor = path.partition("#")
    href = posixpath.relpath(target, base) if target.startswith("docs/") else REPOSITORY_URL + target
    return f"[{target}]({href}{'#' + anchor if anchor else ''})"


def _label(text: str) -> str:
    return text[:1].upper() + text[1:]


def glossary(vocabulary: Mapping[str, Any]) -> str:
    """The glossary page: every concept, then each family's members."""
    by_id = concepts_by_id(vocabulary)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for concept in vocabulary["concepts"]:
        family = family_of(concept["id"])
        if family is not None:
            grouped.setdefault(family, []).append(concept)
    lines = [
        "# Glossary",
        "",
        "<!-- Generated by `uv run python -m automation.vocabulary.generate` from `automation/vocabulary/terms.json`. "
        "Don't edit by hand: CI checks it. -->",
        "",
        "Every term Boundroom's supervisor uses, emits or accepts, from its controlled vocabulary, "
        "`automation/vocabulary/terms.json` (RA-ONT-001). Each term has a stable id, a preferred label, the other labels "
        "it goes by, including names from before the rename from `repo-automation`, a definition, its broader terms and "
        "the document that owns it. Codes are written exactly as the supervisor emits them, and the exit code is the one "
        "the command exits with when it emits the code. The [exit-code reference](exit-codes.md) says what each command's "
        "codes mean.",
        "",
        "The vocabulary is shaped for [SKOS](https://www.w3.org/TR/skos-reference/): "
        "`uv run python -m automation.vocabulary.generate --jsonld` prints it as JSON-LD. "
        "`automation/tests/test_vocabulary.py` fails when the code can emit or accept a code the vocabulary doesn't "
        "define, or the vocabulary defines one nothing emits or accepts.",
        "",
        "## Concepts",
        "",
    ]
    rows = []
    for concept in vocabulary["concepts"]:
        if family_of(concept["id"]) is None:
            rows.append(
                [
                    concept["prefLabel"],
                    _code(concept["id"]),
                    ", ".join(concept.get("altLabel", [])),
                    ", ".join(by_id[item]["prefLabel"] for item in concept["broader"]),
                    concept["definition"],
                    _link(concept["owner"]),
                ]
            )
    lines += _table(["Term", "Id", "Also called", "Broader", "Definition", "Owner"], rows)
    for family in [c for c in vocabulary["concepts"] if c["id"] in grouped]:
        listed = grouped[family["id"]]
        columns: list[Column] = [CODE, ("Definition", lambda concept: concept["definition"])]
        if any("queueStatus" in concept for concept in listed):
            columns.append(("Queue status", lambda c: _status(c) if "queueStatus" in c else ""))
        if any("exitCode" in concept for concept in listed):
            columns.append(("Exit code", lambda c: _exit(c["exitCode"]) if "exitCode" in c else ""))
        if any(concept.get("altLabel") for concept in listed):
            columns.append(("Also called", lambda c: ", ".join(c.get("altLabel", []))))
        lines += [
            "",
            f"## {_label(family['prefLabel'])}",
            "",
            f"{family['definition']} Id `{family['id']}/<code>`; owner {_link(family['owner'])}.",
            "",
        ]
        lines += _table([heading for heading, _ in columns], [[cell(c) for _, cell in columns] for c in listed])
    return "\n".join(lines) + "\n"


def ladder_module(vocabulary: Mapping[str, Any]) -> str:
    """The proof ladder module: the ``proof-level`` codes, lowest first, as a tuple."""
    levels = "".join(f"    {json.dumps(code)},\n" for code in codes(vocabulary, "proof-level"))
    return (
        '"""The proof ladder, lowest rung first: the ``proof-level`` codes of ``automation/vocabulary/terms.json``.\n'
        "\n"
        "Generated by ``uv run python -m automation.vocabulary.generate``. Don't edit by hand: ``--check`` fails when\n"
        "it differs from the vocabulary. The resolver reads the ladder from here, so no supervisor path reads the\n"
        "vocabulary at run time (SPEC-015 RA-ONT-002).\n"
        '"""\n'
        "\n"
        f"PROOF_LEVELS: tuple[str, ...] = (\n{levels})\n"
    )


def outputs(vocabulary: Mapping[str, Any], root: Path = REPO_ROOT) -> tuple[dict[str, str], list[str]]:
    """Each generated page's expected content, by repository path, and the problems found building them.

    A page the repository doesn't have is left out: a consumer's sync brings ``automation/README.md``
    and ``automation/ontology/`` but not ``docs/reference/``. In Boundroom, ``test_vocabulary.py``
    requires every page.
    """
    expected = {GLOSSARY: glossary(vocabulary)} if (root / GLOSSARY).parent.is_dir() else {}
    if (root / LADDER).parent.is_dir():
        expected[LADDER] = ladder_module(vocabulary)
    found: list[str] = []
    for page in PAGES:
        path = root / page
        if not path.is_file():
            continue
        expected[page], page_problems = fill(path.read_text(encoding="utf-8"), vocabulary, page)
        found += page_problems
    return expected, found


def stale(vocabulary: Mapping[str, Any], root: Path = REPO_ROOT) -> list[str]:
    """One message per problem, or per generated page whose content differs from the vocabulary."""
    found = problems(vocabulary)
    if found:
        return found
    expected, found = outputs(vocabulary, root)
    for page, content in expected.items():
        path = root / page
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            found.append(f"{page}: {'out of date' if path.is_file() else 'missing'}")
    return found


def write(vocabulary: Mapping[str, Any], root: Path = REPO_ROOT) -> tuple[list[str], list[str]]:
    """Write every generated page. Returns the pages written and the problems that stopped it."""
    found = problems(vocabulary)
    if found:
        return [], found
    expected, found = outputs(vocabulary, root)
    if found:
        return [], found
    for page, content in expected.items():
        (root / page).write_text(content, encoding="utf-8")
    return list(expected), []


# --- SKOS -----------------------------------------------------------------------------------


def jsonld(vocabulary: Mapping[str, Any]) -> dict[str, Any]:
    """The vocabulary as a SKOS concept scheme in JSON-LD, each concept's owner resolved."""
    scheme = vocabulary["scheme"]
    context = {
        "@base": scheme["base"],
        "skos": SKOS,
        "boundroom": scheme["base"] + "property/",
        "id": "@id",
        "type": "@type",
        "prefLabel": {"@id": "skos:prefLabel", "@language": "en"},
        "altLabel": {"@id": "skos:altLabel", "@language": "en", "@container": "@set"},
        "definition": {"@id": "skos:definition", "@language": "en"},
        "notation": "skos:notation",
        "broader": {"@id": "skos:broader", "@type": "@id", "@container": "@set"},
        "inScheme": {"@id": "skos:inScheme", "@type": "@id"},
        "topConceptOf": {"@id": "skos:topConceptOf", "@type": "@id"},
        "hasTopConcept": {"@id": "skos:hasTopConcept", "@type": "@id", "@container": "@set"},
        "owner": "boundroom:owner",
        "exitCode": "boundroom:exitCode",
        "queueStatus": {"@id": "boundroom:queueStatus", "@type": "@id", "@container": "@set"},
    }
    tops = [c["id"] for c in vocabulary["concepts"] if not c["broader"]]
    by_id = concepts_by_id(vocabulary)
    graph: list[dict[str, Any]] = [
        {
            "id": scheme["id"],
            "type": "skos:ConceptScheme",
            "prefLabel": scheme["prefLabel"],
            "definition": scheme["definition"],
            "hasTopConcept": tops,
        }
    ]
    for concept in vocabulary["concepts"]:
        node: dict[str, Any] = {"id": concept["id"], "type": "skos:Concept", "inScheme": scheme["id"]}
        node.update({key: concept[key] for key in ("prefLabel", "altLabel", "definition", "notation") if key in concept})
        node["broader" if concept["broader"] else "topConceptOf"] = concept["broader"] or scheme["id"]
        node["owner"] = owner(by_id, concept)
        node.update({key: concept[key] for key in ("exitCode", "queueStatus") if key in concept})
        graph.append(node)
    return {"@context": context, "@graph": graph}


# --- Command line ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None, root: Path = REPO_ROOT, terms: Path = TERMS) -> int:
    parser = argparse.ArgumentParser(description="Check Boundroom's vocabulary and write the pages built from it.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Fail if a generated page differs, instead of writing it.")
    mode.add_argument("--jsonld", action="store_true", help="Print the vocabulary as SKOS JSON-LD.")
    args = parser.parse_args(argv)
    try:
        vocabulary = load(terms)
    except (OSError, ValueError) as error:
        print(f"Can't read {terms}: {error}", file=sys.stderr)
        return 1
    if args.jsonld:
        found = problems(vocabulary)
        if not found:
            print(json.dumps(jsonld(vocabulary), indent=2, ensure_ascii=False))
            return 0
    elif args.check:
        found = stale(vocabulary, root)
        if not found:
            print(f"Generated pages match {terms.name}.")
            return 0
    else:
        written, found = write(vocabulary, root)
        if not found:
            for page in written:
                print(f"wrote {page}")
            return 0
    print("The vocabulary or a page built from it is out of date:", file=sys.stderr)
    for message in found:
        print(f"  - {message}", file=sys.stderr)
    print(RUN_HINT, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
