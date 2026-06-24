"""Extraction eval: score the configured ExtractionProvider against the labeled image corpus.

Calls the provider directly on each image's bytes (no HTTP/upload — that plumbing is covered by
the pytest suite), compares the structured result + derived needs_review against ground truth,
and prints a per-image + aggregate report. Meaningful with the real Claude provider:

  # from server/ (Docker keeps the host clean):
  docker compose run --rm --no-deps \
    -e EXTRACTION_PROVIDER=claude -e ANTHROPIC_API_KEY=sk-ant-... \
    api uv run python eval/run_eval.py

With EXTRACTION_PROVIDER=stub it only proves the harness runs (the stub returns canned data).
Add real badge images to server/eval/real/ (gitignored) with matching ground_truth entries to
extend the corpus.
"""

import json
import re
import sys
from pathlib import Path

# Make `app` importable however this script is invoked (server/ on the path).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings  # noqa: E402
from app.core.extraction import get_extraction_provider, review_reasons, valid_email  # noqa: E402

HERE = Path(__file__).resolve().parent
IMAGES = HERE / "images"
GROUND_TRUTH = json.loads((HERE / "ground_truth.json").read_text())
# Optional local (gitignored) real-image corpus + its labels — drop your own badge photos in
# server/eval/real/ with a matching real/ground_truth.json to validate against real images.
_real_gt = HERE / "real" / "ground_truth.json"
if _real_gt.exists():
    GROUND_TRUTH.update(json.loads(_real_gt.read_text()))
THRESHOLD = settings.extraction_confidence_threshold


def _norm(s: str | None) -> str | None:
    return re.sub(r"\s+", " ", s).strip().casefold() if s else None


def _digits(s: str | None) -> str | None:
    return re.sub(r"\D", "", s) if s else None


def _tokens(s: str | None) -> set[str]:
    return set(re.findall(r"\w+", s.casefold())) if s else set()


def _token_f1(a: str | None, b: str | None) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    if inter == 0:
        return 0.0
    prec, rec = inter / len(ta), inter / len(tb)
    return 2 * prec * rec / (prec + rec)


def _match(field: str, got, want) -> bool:
    if want is None:
        return got is None or (isinstance(got, str) and got.strip() == "")
    if got is None:
        return False
    if field == "email":
        return got.strip().lower() == want.strip().lower()
    if field == "phone":
        return _digits(got) == _digits(want)
    if field == "company":
        return _norm(got) == _norm(want) or _token_f1(got, want) >= 0.90
    return _norm(got) == _norm(want)  # names/title/country: normalized, accent-sensitive


FIELDS = ["email", "first_name", "last_name", "company", "job_title", "country", "phone"]


def main() -> int:
    provider = get_extraction_provider()
    print(f"provider={settings.extraction_provider} model={settings.extraction_model_id} "
          f"threshold={THRESHOLD}")
    if provider is None:
        print("No extraction provider configured (set EXTRACTION_PROVIDER=claude + ANTHROPIC_API_KEY).")
        return 2

    images = sorted(IMAGES.glob("*.jpg")) + sorted((HERE / "real").glob("*.jpg"))
    field_ok = field_total = 0
    img_pass = nr_pass = 0
    rows = []
    for path in images:
        gt = GROUND_TRUTH.get(path.stem)
        if gt is None:
            continue
        truth = gt["ground_truth"]
        result = provider.extract(path.read_bytes())
        got = result.contact()
        # The extractor drops invalid emails to null before persisting; mirror that here.
        if not valid_email(got.get("email")):
            got["email"] = None
        per_field = {f: _match(f, got.get(f), truth.get(f)) for f in FIELDS}
        fields_correct = all(per_field.values())
        field_ok += sum(per_field.values())
        field_total += len(FIELDS)

        reasons = review_reasons(
            email=got.get("email"), last_name=got.get("last_name"), company=got.get("company"),
            overall_confidence=result.overall_confidence, threshold=THRESHOLD,
        )
        got_needs_review = bool(reasons) or result.refused or bool(result.error)
        nr_ok = got_needs_review == gt["expect_needs_review"]
        if fields_correct:
            img_pass += 1
        if nr_ok:
            nr_pass += 1
        bad = [f for f, ok in per_field.items() if not ok]
        rows.append((path.stem, fields_correct, nr_ok, bad, round(result.overall_confidence, 2)))

    print("\n  image                              fields  review  conf  mismatches")
    print("  " + "-" * 74)
    for stem, fok, nrok, bad, conf in rows:
        print(f"  {stem:<34} {'OK ' if fok else 'XX ':<6} {'OK ' if nrok else 'XX ':<6} "
              f"{conf:<5} {','.join(bad)}")
    n = len(rows)
    print(f"\n  images fully correct: {img_pass}/{n}   needs_review correct: {nr_pass}/{n}   "
          f"per-field: {field_ok}/{field_total} ({100 * field_ok // max(field_total, 1)}%)")
    # Targets (pre-calibration): >=90% images fully correct, needs_review correct on all.
    return 0 if (img_pass >= 0.9 * n and nr_pass == n) else 1


if __name__ == "__main__":
    sys.exit(main())
