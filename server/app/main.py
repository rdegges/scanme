import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import auth, events, health, leads, teams, uploads
from app.config import settings

# In dev, surface app logs (incl. the console-email OTP) at INFO. Production wires
# its own structured logging and never logs OTP codes.
if not settings.is_production:
    logging.basicConfig(level=logging.INFO)

app = FastAPI(
    title="scanme",
    version="0.1.0",
    description="Open-source, multi-tenant event lead-capture API.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# /health is unversioned (infra); everything else is mounted under /v1.
app.include_router(health.router)
for r in (auth.router, teams.router, events.router, leads.router, uploads.router):
    app.include_router(r, prefix="/v1")
