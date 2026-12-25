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

from app.config import settings
from app.core.extraction import get_extraction_provider, valid_email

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


def _field_gate(got: dict) -> bool:
    """Threshold-independent needs_review reasons: a required field missing/invalid."""
    return (not valid_email(got.get("email"))) or not got.get("last_name") or not got.get("company")


def _needs_review_at(threshold: float, gate: bool, terminal: bool, conf: float) -> bool:
    return gate or terminal or conf < threshold


def main() -> int:
    provider = get_extraction_provider()
    print(f"provider={settings.extraction_provider} model={settings.extraction_model_id} "
          f"threshold={THRESHOLD}")
    if provider is None:
        print(
            "No extraction provider configured "
            "(set EXTRACTION_PROVIDER=claude + ANTHROPIC_API_KEY)."
        )
        return 2

    images = sorted(IMAGES.glob("*.jpg")) + sorted((HERE / "real").glob("*.jpg"))
    field_ok = field_total = img_pass = 0
    rows = []  # (stem, fields_correct, bad, raw_conf, gate, terminal, expect_nr)
    skipped = []
    for path in images:
        gt = GROUND_TRUTH.get(path.stem)
        if gt is None:
            skipped.append(path.stem)  # image present without a ground-truth label
            continue
        truth = gt["ground_truth"]
        result = provider.extract(path.read_bytes())
        got = result.contact()
        if not valid_email(got.get("email")):  # extractor drops invalid emails to null
            got["email"] = None
        per_field = {f: _match(f, got.get(f), truth.get(f)) for f in FIELDS}
        fields_correct = all(per_field.values())
        field_ok += sum(per_field.values())
        field_total += len(FIELDS)
        if fields_correct:
            img_pass += 1
        # Store RAW confidence for decisions/sweep (prod uses raw); round only for display.
        rows.append((
            path.stem, fields_correct, [f for f, ok in per_field.items() if not ok],
            result.overall_confidence, _field_gate(got),
            result.refused or bool(result.error), gt["expect_needs_review"],
        ))
    if skipped:
        names = ", ".join(skipped)
        print(f"  (skipped {len(skipped)} image(s) with no ground-truth label: {names})")

    n = len(rows)
    print("\n  image                              fields  review  conf  mismatches")
    print("  " + "-" * 74)
    nr_pass = 0
    for stem, fok, bad, conf, gate, terminal, expect_nr in rows:
        nr_ok = _needs_review_at(THRESHOLD, gate, terminal, conf) == expect_nr
        nr_pass += nr_ok
        print(f"  {stem:<34} {'OK ' if fok else 'XX ':<6} {'OK ' if nr_ok else 'XX ':<6} "
              f"{round(conf, 2):<5} {','.join(bad)}")
    print(f"\n  images fully correct: {img_pass}/{n}   needs_review correct (@{THRESHOLD}): "
          f"{nr_pass}/{n}   per-field: {field_ok}/{field_total} "
          f"({100 * field_ok // max(field_total, 1)}%)")

    # Calibration: sweep the confidence threshold and report needs_review accuracy. Extraction
    # ran once above; this is a pure recompute, so it costs no extra Claude calls.
    print("\n  needs_review accuracy by confidence threshold:")
    best = []
    for i in range(10, 20):  # 0.50 .. 0.95
        t = i / 20
        acc = sum(_needs_review_at(t, g, term, c) == e for _, _, _, c, g, term, e in rows)
        mark = " *" if acc == n else ""
        print(f"    threshold {t:.2f} -> {acc}/{n}{mark}")
        if acc == n:
            best.append(t)
    if best:
        # Recommend the midpoint of the all-correct range for margin against drift.
        rec = round((best[0] + best[-1]) / 2, 2)
        print(f"\n  recommended threshold: {rec}  (all-correct range {best[0]:.2f}–{best[-1]:.2f})")
    else:
        print("\n  no threshold separates the corpus cleanly — inspect the table above.")

    # Targets (pre-calibration): >=90% images fully correct, needs_review correct on all.
    return 0 if (img_pass >= 0.9 * n and nr_pass == n) else 1


if __name__ == "__main__":
    sys.exit(main())
