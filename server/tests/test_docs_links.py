"""Exercise the docs gate with small repositories; never fetch external URLs."""

import subprocess
import sys

import pytest


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "README.md").write_text("# Example\n", encoding="utf-8")
    (tmp_path / "docs/architecture.md").write_text("# Architecture\n", encoding="utf-8")
    return tmp_path


def check(repo):
    from tools.docs_links import check_repository

    return check_repository(repo)


def test_relative_links_images_and_nested_documents(repo):
    (repo / "docs/images").mkdir()
    (repo / "docs/images/booth (small).png").write_bytes(b"fictional image")
    (repo / "LICENSE").write_text("Example license", encoding="utf-8")
    (repo / "README.md").write_text(
        '[Architecture](docs/architecture.md#architecture)\n'
        '[License](LICENSE)\n'
        '![Booth](docs/images/booth%20(small).png "Preview")\n',
        encoding="utf-8",
    )
    (repo / "docs/images/README.md").write_text(
        '[Architecture](../architecture.md?view=1#architecture)\n'
        '[Root](/README.md#example)\n',
        encoding="utf-8",
    )
    # The root link should resolve against the repository, with its real heading.
    with (repo / "README.md").open("a", encoding="utf-8") as document:
        document.write("\n# Example\n")
    assert check(repo) == []


@pytest.mark.parametrize(
    "markup",
    [
        "[Missing](missing.md)",
        "![Missing](missing.png)",
        '[Missing](<missing file.md> "Title")',
        "[Missing][reference]\n\n[reference]: missing.md",
        "[Missing][]\n\n[Missing]: missing.md",
        "[Missing]\n\n[Missing]: missing.md",
        '<img src="missing.png" alt="Missing">',
        '<a href="missing.md">Missing</a>',
        "| Link |\n| --- |\n| [Missing](missing.md) |",
    ],
)
def test_reports_missing_link_or_image_with_source_location(repo, markup):
    (repo / "docs/guide.md").write_text(markup, encoding="utf-8")
    errors = check(repo)
    assert len(errors) == 1
    assert "docs/guide.md:" in errors[0]
    assert "missing" in errors[0].lower()


def test_reports_all_errors_including_nested_docs(repo):
    (repo / "README.md").write_text("[Bad](absent.md)\n", encoding="utf-8")
    (repo / "docs/nested").mkdir()
    (repo / "docs/nested/guide.md").write_text("![Bad](absent.png)\n", encoding="utf-8")
    errors = check(repo)
    assert len(errors) == 2
    assert "README.md:1" in errors[0]
    assert "docs/nested/guide.md:1" in errors[1]


def test_ignores_external_urls_comments_and_code_examples(repo):
    (repo / "README.md").write_text(
        '[External](https://example.invalid/nope#missing)\n'
        '![External](//example.invalid/nope.png)\n'
        '[Email](mailto:nobody@example.invalid)\n'
        '`[Inline example](missing.md)`\n'
        '```md\n[Example](missing.md)\n# Fake heading\n```\n'
        '~~~md\n![Example](missing.png)\n~~~\n'
        '\n    [Indented example](missing.md)\n\n'
        '<!-- [Comment](missing.md) <img src="missing.png"> -->\n',
        encoding="utf-8",
    )
    assert check(repo) == []


@pytest.mark.parametrize(
    "fragment",
    [
        "hello-world", "hello-world-1", "hello-world-1-1", "hello-world-2",
        "api-foo_bar--café", "underlined-heading", "named-anchor", "named-id",
        "caf%C3%A9", "image-alt", "linked-heading",
    ],
)
def test_heading_fragments_follow_github_names(repo, fragment):
    (repo / "docs/architecture.md").write_text(
        '# Hello world!\n\n## Hello world!\n\n## Hello world-1\n\n## Hello world!\n\n'
        '## API `foo_bar` & **Café**\n\n'
        'Underlined heading\n------------------\n\n'
        '<a name="named-anchor"></a>\n<span id="named-id"></span>\n\n'
        '## Café\n\n## ![Image alt](https://example.invalid/image.png)\n\n'
        '## [Linked heading](https://example.invalid)\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text(
        f"[Section](docs/architecture.md#{fragment})\n", encoding="utf-8"
    )
    assert check(repo) == []


@pytest.mark.parametrize("fragment", ["missing", "fake-heading", "hello-world-9"])
def test_rejects_missing_fragments_even_when_file_exists(repo, fragment):
    (repo / "docs/architecture.md").write_text(
        "# Architecture\n\n```md\n## Fake heading\n```\n", encoding="utf-8"
    )
    (repo / "README.md").write_text(
        f"[Bad](docs/architecture.md#{fragment})\n", encoding="utf-8"
    )
    errors = check(repo)
    assert len(errors) == 1
    assert "README.md:1" in errors[0] and fragment in errors[0]


def test_checks_local_fragments_and_decodes_paths_once(repo):
    (repo / "docs/100% complete.md").write_text("# Done\n", encoding="utf-8")
    (repo / "README.md").write_text(
        "# Example\n[Here](#example)\n[Done](docs/100%25%20complete.md#done)\n",
        encoding="utf-8",
    )
    assert check(repo) == []


@pytest.mark.parametrize("missing", ["README.md", "docs/architecture.md"])
def test_missing_repository_mount_fails_closed(repo, missing):
    (repo / missing).unlink()
    errors = check(repo)
    assert len(errors) == 1
    assert missing in errors[0] and "required file missing" in errors[0]


def test_rejects_links_outside_the_repository(repo, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    (repo / "README.md").write_text(f"[Outside](../{outside.name})\n", encoding="utf-8")
    errors = check(repo)
    assert len(errors) == 1 and "outside repository" in errors[0]


def test_cli_succeeds_then_fails_for_broken_document(repo):
    command = [sys.executable, "-m", "tools.docs_links", str(repo)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "external URLs" in result.stdout
    (repo / "README.md").write_text("[Bad](missing.md)\n", encoding="utf-8")
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert "README.md:1" in result.stderr


def test_cli_without_mount_exits_one(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "tools.docs_links", str(tmp_path / "unmounted")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert "required file missing" in result.stderr
    assert "README.md" in result.stderr and "docs/architecture.md" in result.stderr
