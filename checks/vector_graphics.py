"""Charts and diagrams drawn with vector shapes (CHK-NONTEXT, WCAG 1.1.1, human_review).

The tag/image inspector in pdf_checks.py looks at Figure tags and embedded images. A bar
chart drawn with filled rectangles and text labels has no image, so three cases were
missed (found by Team 3's cross-tests, mix-09/-11/-13):

- ``untagged_vector_graphic``: in a tagged PDF, filled shapes and their labels are drawn
  outside any marked content, so assistive technology skips them entirely.
- ``vector_graphic_marked_artifact``: a group of filled shapes with labels and numbers is
  marked as an /Artifact (decoration), so its data is hidden from assistive technology.
- ``figure_alt_mismatch``: a Figure's alt text gives numbers that do not appear in the
  figure's own labels, so the description may not match what is drawn.

All three are ``needs_review``: decorative shapes, or an alt text that rounds or sums the
values, are acceptable, and only a person can tell. Form XObjects are not followed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pikepdf

from checks.base import CheckContext, Issue
from checks.marked_content import MAX_OPERATORS, element_text
from checks.structure_tree import is_tagged, iter_elements

CHECK_ID = "CHK-NONTEXT"
MIN_SHAPES = 2  # at least two filled shapes: one rectangle is usually a background or rule
FILL_OPERATORS = {"f", "F", "f*", "B", "B*", "b", "b*"}
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
WORD = re.compile(r"[A-Za-z]{2,}")


@dataclass
class _Group:
    shapes: int = 0
    text: list[str] = field(default_factory=list)

    @property
    def joined(self) -> str:
        return " ".join(" ".join(self.text).split())

    def looks_like_chart(self) -> bool:
        text = self.joined
        return self.shapes >= MIN_SHAPES and bool(WORD.search(text)) and bool(NUMBER.search(text))


def _decode(obj: object) -> str:
    if isinstance(obj, pikepdf.String):
        return bytes(obj).decode("latin-1", "replace")
    if isinstance(obj, pikepdf.Array):
        return "".join(_decode(x) for x in obj if isinstance(x, pikepdf.String))
    return ""


def _page_groups(page: pikepdf.Page) -> tuple[_Group, list[_Group]]:
    """Shapes and text drawn outside marked content, and in each top-level /Artifact."""
    untagged, artifacts = _Group(), list[_Group]()
    stack: list[str] = []  # "artifact", "tagged" or "other" per open marked-content sequence
    try:
        instructions = pikepdf.parse_content_stream(page)
    except Exception:
        return untagged, artifacts
    for count, instruction in enumerate(instructions):
        if count >= MAX_OPERATORS:
            break
        op = str(instruction.operator)
        operands = list(instruction.operands)
        if op in ("BDC", "BMC"):
            tag = str(operands[0]) if operands else ""
            kind = "artifact" if tag == "/Artifact" else "tagged" if op == "BDC" else "other"
            if kind == "artifact" and "artifact" not in stack:
                artifacts.append(_Group())
            stack.append(kind)
            continue
        if op == "EMC":
            if stack:
                stack.pop()
            continue
        is_fill = op in FILL_OPERATORS
        is_text = op in ("Tj", "TJ", "'", '"') and bool(operands)
        if not (is_fill or is_text):
            continue
        if "artifact" in stack:
            target = artifacts[-1]
        elif not stack:
            target = untagged
        else:
            continue  # tagged content belongs to a structure element
        if is_fill:
            target.shapes += 1
        else:
            target.text.append(_decode(operands[-1]))
    return untagged, artifacts


def _shape_issues(ctx: CheckContext) -> list[Issue]:
    issues: list[Issue] = []
    for number, page in enumerate(ctx.pdf.pages, start=1):
        untagged, artifacts = _page_groups(page)
        if untagged.looks_like_chart():
            issues.append(Issue(
                CHECK_ID, "untagged_vector_graphic",
                f"Page {number} draws {untagged.shapes} filled shapes with labels "
                f'("{untagged.joined[:80]}") outside any tag, so screen readers skip them. '
                "It looks like a chart or diagram.",
                evaluation_result="needs_review", page=number,
                object_ref=f"page {number} untagged content",
                suggestion="Tag the graphic as a Figure with alt text that gives its "
                           "information, or mark it as an artifact if it is decorative.",
                sources=["pikepdf"]))
        chart = next((g for g in artifacts if g.looks_like_chart()), None)
        if chart is not None:
            issues.append(Issue(
                CHECK_ID, "vector_graphic_marked_artifact",
                f"Page {number} marks {chart.shapes} filled shapes with labels and numbers "
                f'("{chart.joined[:80]}") as an artifact (decoration), so screen readers '
                "skip their information.",
                evaluation_result="needs_review", page=number,
                object_ref=f"page {number} artifact",
                suggestion="If the graphic carries information, tag it as a Figure with alt "
                           "text instead of marking it as an artifact.",
                sources=["pikepdf"]))
    return issues


def _alt_mismatch_issues(ctx: CheckContext) -> list[Issue]:
    issues: list[Issue] = []
    for elem in iter_elements(ctx):
        if elem.tag != "/Figure":
            continue
        alt = str(elem.obj.get("/Alt", "")).strip()
        drawn = element_text(ctx, elem)
        if not alt or drawn is None:
            continue
        drawn_numbers = set(NUMBER.findall(drawn.text))
        missing = [n for n in NUMBER.findall(alt) if n not in drawn_numbers]
        if not drawn_numbers or not missing:
            continue
        issues.append(Issue(
            CHECK_ID, "figure_alt_mismatch",
            f'The alt text "{alt[:120]}" gives {", ".join(missing[:5])}, which the figure\'s '
            f'own labels ("{drawn.text[:80]}") do not show. The description may not match '
            "the figure.",
            evaluation_result="needs_review", page=elem.page, object_ref=elem.ref,
            suggestion="Check the alt text against the figure and correct any values that "
                       "differ.",
            sources=["pikepdf"]))
    return issues


def vector_graphic_issues(ctx: CheckContext) -> list[Issue]:
    """Only for tagged PDFs: in an untagged PDF everything is untagged, and CHK-STRUCTURE
    already reports the missing structure."""
    if not is_tagged(ctx):
        return []
    return _shape_issues(ctx) + _alt_mismatch_issues(ctx)
