"""Real HTTP/upload/worker acceptance check using the committed synthetic badge corpus.

Requires an explicitly disposable test deployment and owner/member access tokens. Creates
one clearly named event, invokes paid extraction, and leaves synthetic leads for native UI
review. Never point this at a production tenant. See eval/README.md for invocation.
"""

import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent


def main() -> None:
    if os.environ.get("SCANME_E2E_CONFIRM") != "synthetic-data-only":
        raise SystemExit("Set SCANME_E2E_CONFIRM=synthetic-data-only for a TEST deployment.")
    base = os.environ["SCANME_E2E_URL"].rstrip("/")
    owner = os.environ["SCANME_E2E_OWNER_TOKEN"]
    member = os.environ["SCANME_E2E_MEMBER_TOKEN"]
    labels = json.loads((HERE / "ground_truth.json").read_text())
    with httpx.Client(base_url=base, timeout=60) as client:
        def request(method, path, *, token=owner, expected=200, **kwargs):
            headers = {"Authorization": "Bearer " + token, **kwargs.pop("headers", {})}
            response = client.request(method, path, headers=headers, **kwargs)
            assert response.status_code == expected, f"{method} {path}: {response.status_code}"
            assert response.headers.get("cache-control") == "no-store", path
            return response

        request("GET", "/v1/me", token="invalid", expected=401)
        owner_id = request("GET", "/v1/me").json()["id"]
        assert request("GET", "/v1/me", token=member).json()["role"] == "member"
        captured = datetime.now(UTC)
        stamp = captured.isoformat()
        event = request("POST", "/v1/events", expected=201, json={
            "name": "QA · Synthetic badge acceptance · " + stamp[:16],
            "timezone": "America/Los_Angeles", "starts_at": stamp[:10],
            "location": "Synthetic test data — not real attendees",
            "description": "Fictional badges for original-photo review.",
            "campaign_name": "QA calendar/photo acceptance",
        }).json()
        event_path = "/v1/events/" + event["id"]
        assert event["starts_at"] == stamp[:10] and event["ends_at"] is None
        request("PATCH", event_path,
                json={"ends_at": (captured.date() + timedelta(days=1)).isoformat()})
        cleared = request("PATCH", event_path, json={"ends_at": None}).json()
        assert cleared["ends_at"] is None and cleared["campaign_name"] == event["campaign_name"]
        print("Created synthetic QA event:", event["id"], flush=True)
        request("PATCH", event_path, token=member, expected=403, json={"name": "Denied"})
        request("GET", event_path + "/export", token=member, expected=403)

        def ingest(body, token=owner):
            body = {"client_uuid": str(uuid.uuid4()), "captured_at": stamp, **body}
            headers = {"Idempotency-Key": body["client_uuid"]}
            result = request("POST", event_path + "/leads", token=token, expected=201,
                             json=body, headers=headers).json()
            replay = request("POST", event_path + "/leads", token=token, expected=201, json=body,
                             headers=headers).json()
            assert replay["id"] == result["id"], "Capture replay created another lead"
            return result

        manual = ingest({"first_name": "Test", "last_name": "Attendee",
                         "email": "smoke@example.com", "company": "Synthetic Company",
                         "job_title": "=1+1",
                         "notes": "=HYPERLINK(\"https://example.com\")"})
        manual_path = "/v1/leads/" + manual["id"]
        edited = request("PATCH", manual_path, token=member,
                         json={"notes": "Shared follow-up", "company": None}).json()
        assert edited["company"] is None and edited["updated_by"] != owner_id
        assert request("GET", manual_path).json()["notes"] == "Shared follow-up"
        request("PATCH", manual_path, token=member, json={"company": "Synthetic Company",
                    "notes": "=HYPERLINK(\"https://example.com\")", "needs_review": False})

        def photo(stem, *, duplicate=False):
            upload = request("POST", "/v1/uploads", json={}).json()
            image = (HERE / "images" / (stem + ".jpg")).read_bytes()
            # The storage request must NOT carry the application's bearer token.
            uploaded = httpx.put(upload["upload_url"], content=image,
                                headers={"Content-Type": "image/jpeg"}, timeout=60)
            assert uploaded.is_success, "Presigned image upload failed"
            public_url = upload["upload_url"].split("?", 1)[0]
            assert httpx.get(public_url, timeout=30).status_code in (403, 404)
            lead = ingest({"source_type": "photo", "image_object_key": upload["object_key"],
                           "notes": "Repeated badge with its own notes" if duplicate else None})
            lead_path = "/v1/leads/" + lead["id"]
            if duplicate:
                request("PATCH", lead_path, token=member, json={"company": None})
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                poll = request("GET", lead_path + "/extraction").json()
                if poll["job_state"] in ("done", "refused", "failed"):
                    break
                time.sleep(2)
            else:
                raise AssertionError("Extraction did not finish within 180 seconds: " + stem)
            assert poll["job_state"] in ("done", "refused"), stem + ": extraction failed"
            lead = request("GET", lead_path).json()
            assert lead["has_capture_image"], "Original photo was detached after extraction"
            request("GET", lead_path + "/image", token="invalid", expected=401)
            original = request("GET", lead_path + "/image", token=member)
            assert original.content == image, "Team photo review did not return the original bytes"
            assert original.headers["x-content-type-options"] == "nosniff"
            if duplicate:
                assert lead["dedup_state"] == "duplicate", "Repeat photo was not deduplicated"
                assert lead["company"] is None, "Extraction overwrote an explicit human clear"
                assert lead["notes"] == "Repeated badge with its own notes"
            else:
                assert lead["needs_review"] == labels[stem]["expect_needs_review"], stem
                expected_email = labels[stem]["ground_truth"]["email"]
                assert lead["email"] == expected_email, stem + ": email differed from label"
            print("PASS upload → extraction → team read:", stem,
                  "(duplicate)" if duplicate else "", flush=True)
            return lead

        with ThreadPoolExecutor(max_workers=3) as pool:
            photos = list(pool.map(photo, sorted(labels)))
        duplicate = photo("img01_clean_card_full", duplicate=True)
        stats = request("GET", event_path + "/stats").json()
        assert stats["total_leads"] == len(photos) + 1, "Duplicates inflated event totals"
        request("GET", event_path + "/leaderboard")
        exported = request("GET", event_path + "/export?format=json").json()
        assert exported["campaign_name"] == event["campaign_name"]
        assert exported["event_description"] == event["description"]
        assert exported["count"] == len(photos) + 1
        assert duplicate["id"] not in {lead["server_lead_id"] for lead in exported["leads"]}
        csv = request("GET", event_path + "/export?format=csv").text
        assert "'=1+1" in csv, "CSV formula was not neutralized"

        request("DELETE", manual_path, expected=204)
        request("GET", manual_path, expected=404)
        duplicate_path = "/v1/leads/" + duplicate["id"]
        request("DELETE", duplicate_path, expected=204)
        request("GET", duplicate_path + "/image", expected=404)
        print("PASS roles, capture replay, shared edits, explicit clears, duplicate totals, "
              "CSV/JSON metadata, date-only events, retained private originals and lead deletion",
              flush=True)
        print("Synthetic event retained for native review:", event["id"], flush=True)


if __name__ == "__main__":
    main()
