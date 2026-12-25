"""Start the API on the platform's assigned port without nested shell quoting."""

import os

import uvicorn

# How long an idle keep-alive connection stays open. It must be longer than the proxy's idle
# timeout, so the proxy always closes an idle connection first: a proxy that sends a request on
# a connection the api is closing at that moment answers 502, and it does not retry a POST.
# deploy/Caddyfile closes idle connections after 60 s; 75 s also outlasts the 60 s default of
# most cloud load balancers. uvicorn's own default is 5 s.
KEEP_ALIVE_SECONDS = 75

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
    )
