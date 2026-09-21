"""Check local links in README.md and docs/**/*.md, without network access.

Usage: python -m tools.docs_links /repo
Markdown parsing follows CommonMark with tables/strikethrough; heading anchors use
GitHub's lowercase, punctuation-removal, and duplicate-suffix conventions.
"""

import argparse
import sys
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token


@dataclass
class Document:
    links: list[tuple[int, str]] = field(default_factory=list)
    anchors: set[str] = field(default_factory=set)


class HTMLLinks(HTMLParser):
    """Read actual HTML links/images/anchors, including README screenshot tags."""

    def __init__(self, document: Document, line: int):
        super().__init__(convert_charrefs=True)
        self.document = document
        self.line = line

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        anchor = values.get("id") or (values.get("name") if tag == "a" else None)
        if anchor:
            self.document.anchors.add(anchor)
        attribute = {"a": "href", "img": "src"}.get(tag)
        if attribute and (url := values.get(attribute)):
            self.document.links.append((self.line + self.getpos()[0] - 1, url))


def _heading_text(children: list[Token]) -> str:
    return "".join(
        _heading_text(token.children or []) if token.type == "image"
        else token.content if token.type in {"text", "code_inline"}
        else " " if token.type in {"softbreak", "hardbreak"}
        else ""
        for token in children
    )


def _slug(text: str) -> str:
    return "".join(
        char for char in text.lower()
        if char in " -_" or unicodedata.category(char)[0] in "LMN"
    ).replace(" ", "-")


def _parse(path: Path) -> Document:
    document = Document()
    tokens = MarkdownIt("commonmark").enable(["table", "strikethrough"]).parse(
        path.read_text(encoding="utf-8")
    )
    heading_anchors: set[str] = set()
    for index, token in enumerate(tokens):
        line = token.map[0] + 1 if token.map else 1
        if token.type == "heading_open":
            slug = _slug(_heading_text(tokens[index + 1].children or []))
            anchor, suffix = slug, 0
            while anchor in heading_anchors:
                suffix += 1
                anchor = f"{slug}-{suffix}"
            heading_anchors.add(anchor)
            document.anchors.add(anchor)
        if token.type == "html_block":
            HTMLLinks(document, line).feed(token.content)
        for child in token.children or []:
            if child.type in {"link_open", "image"}:
                attribute = "href" if child.type == "link_open" else "src"
                document.links.append((line, child.attrGet(attribute) or ""))
            elif child.type == "html_inline":
                HTMLLinks(document, line).feed(child.content)
            elif child.type in {"softbreak", "hardbreak"}:
                line += 1
    return document


def check_repository(root: Path) -> list[str]:
    """Return every broken local destination; a missing repository is an error."""
    root = root.resolve()
    errors = [
        f"required file missing: {root / name} (is the repository mounted?)"
        for name in ("README.md", "docs/architecture.md")
        if not (root / name).is_file()
    ]
    if errors:
        return errors

    documents: dict[Path, Document] = {}

    def document(path: Path) -> Document:
        if path not in documents:
            documents[path] = _parse(path)
        return documents[path]

    sources = [root / "README.md", *sorted((root / "docs").rglob("*.md"))]
    for source in sources:
        try:
            links = document(source).links
        except (OSError, UnicodeError) as error:
            errors.append(f"{source.relative_to(root)}: cannot read document ({error})")
            continue
        for line, url in links:
            location = f"{source.relative_to(root)}:{line}"
            try:
                parts = urlsplit(url)
                if parts.scheme or parts.netloc:
                    continue  # External URLs and mailto links are deliberately not fetched.
                path = unquote(parts.path)
                target = (
                    root / path.lstrip("/") if path.startswith("/")
                    else source.parent / path if path
                    else source
                ).resolve()
                if not target.is_relative_to(root):
                    errors.append(f"{location}: outside repository: {url}")
                elif not target.exists():
                    errors.append(f"{location}: missing target: {url}")
                elif parts.fragment and target.suffix.lower() == ".md":
                    if unquote(parts.fragment) not in document(target).anchors:
                        errors.append(f"{location}: missing fragment: {url}")
            except (OSError, UnicodeError, ValueError) as error:
                errors.append(f"{location}: cannot check {url!r} ({error})")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Repository root (mounted read-only in Docker)")
    args = parser.parse_args()
    errors = check_repository(args.root)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Documentation links, images, and Markdown fragments resolve; external URLs not checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
