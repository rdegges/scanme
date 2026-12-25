"""A stand-in for the Anthropic Messages API, for the deploy smoke only (deploy-smoke.sh).

The worker runs the real `claude` extraction provider with ANTHROPIC_BASE_URL pointed here. The
stub checks that the request is the one ClaudeExtractionProvider sends (the configured API key,
a forced record_lead tool call, and a base64 JPEG), and answers with one record_lead tool_use block.
Any other request gets a 400, so the lead fails extraction and the smoke fails. Standard library
only; it never calls the real API.
"""

import base64
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = os.environ["STUB_API_KEY"]

# deploy-smoke.sh asserts these values on the lead and in the CSV export.
LEAD = {
    "email": "grace.hopper@example.com",
    "first_name": "Grace",
    "last_name": "Hopper",
    "full_name": "Grace Hopper",
    "company": "Smoke Test Labs",
    "job_title": "Rear Admiral",
    "country": "United States",
    "phone": None,
}


def problem(body: dict) -> str | None:
    """Why this is not the request the extraction provider sends, or None."""
    if body.get("tool_choice") != {"type": "tool", "name": "record_lead"}:
        return "tool_choice is not the forced record_lead tool"
    if [t.get("name") for t in body.get("tools", [])] != ["record_lead"]:
        return "tools is not [record_lead]"
    images = [
        block
        for message in body.get("messages", [])
        for block in message.get("content", [])
        if isinstance(block, dict) and block.get("type") == "image"
    ]
    if len(images) != 1:
        return "the request has no single image block"
    source = images[0].get("source", {})
    if source.get("type") != "base64" or source.get("media_type") != "image/jpeg":
        return "the image is not a base64 JPEG"
    if not base64.b64decode(source.get("data", "")).startswith(b"\xff\xd8\xff"):
        return "the image bytes are not a JPEG"
    return None


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"type": "error", "error": {"type": "not_found_error"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            body = None
        if self.path != "/v1/messages":
            reason = f"unexpected path {self.path}"
        elif API_KEY not in (
            self.headers.get("x-api-key"),
            (self.headers.get("authorization") or "").removeprefix("Bearer "),
        ):
            # The SDK sends the key in one of these headers, depending on its version.
            reason = "the request does not carry the configured API key"
        elif not self.headers.get("anthropic-version"):
            reason = "no anthropic-version header"
        elif not isinstance(body, dict):
            reason = "the body is not a JSON object"
        else:
            reason = problem(body)
        if reason:
            print(f"anthropic-stub: 400 {reason}", flush=True)
            error = {"type": "invalid_request_error", "message": reason}
            self._send(400, {"type": "error", "error": error})
            return
        print("anthropic-stub: 200 record_lead", flush=True)
        self._send(
            200,
            {
                "id": "msg_smoke",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_smoke",
                        "name": "record_lead",
                        "input": {
                            **LEAD,
                            "per_field_confidence": {k: 0.97 for k, v in LEAD.items() if v},
                            "overall_confidence": 0.97,
                        },
                    }
                ],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    def log_message(self, format: str, *args) -> None:  # noqa: A002 — the base class name
        pass  # do_POST prints one line per request instead


ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
