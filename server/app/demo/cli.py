"""Command line for the demo kit: `python -m app.demo seed|teammates` (see server/Makefile)."""

import argparse
import asyncio
import os
import random
import sys

import httpx

from app.config import settings
from app.demo.api import DemoAPI, DemoError

# The api service as the other compose containers see it.
API_URL = os.environ.get("DEMO_API_URL", "http://api:8000")


def refusal() -> str | None:
    """Why the demo must not run here, or None. Checked before any database or API call."""
    if settings.environment not in ("development", "test"):
        return (
            f"ENVIRONMENT is {settings.environment!r}; the demo kit writes fictional leads and "
            "runs only in development or test"
        )
    if settings.marketo_provider == "live":
        return (
            "MARKETO_PROVIDER is 'live'; fictional demo leads must never reach a real Marketo "
            "instance (use stub or disabled)"
        )
    return None


def _share(value: str) -> float:
    share = float(value)
    if not 0 <= share <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return share


def _interval(value: str) -> float:
    seconds = float(value)
    if not seconds >= 1:
        raise argparse.ArgumentTypeError("must be at least 1 second")
    return seconds


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.demo", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    seed = sub.add_parser("seed", help="teammates, the demo event, and a backlog of leads")
    seed.add_argument(
        "--fresh", action="store_true", help="archive the current demo event and start a new one"
    )
    sim = sub.add_parser("teammates", help="teammates capture live until Ctrl-C")
    sim.add_argument("--duration", type=float, help="stop after this many seconds")
    sim.add_argument("--interval", type=_interval, default=20.0, help="seconds between actions")
    sim.add_argument(
        "--photo-share", type=_share, default=0.7, help="share of captures that are badge photos"
    )
    sim.add_argument(
        "--no-email-share",
        type=_share,
        default=0.2,
        help="share of badge photos whose badge prints no email",
    )
    sim.add_argument("--seed", type=int, help="random seed, to replay the same run")
    return p


async def _main(args: argparse.Namespace) -> None:
    from app.demo.seed import seed_demo
    from app.demo.simulator import Simulator, run

    async with httpx.AsyncClient(base_url=API_URL, timeout=30) as client:
        api = DemoAPI(client)
        if args.command == "seed":
            result = await seed_demo(api, fresh=args.fresh)
            print(f"demo-seed: done. Event {result.event_id}; sign in as any teammate or "
                  "demo@scanme.app with Developer sign-in.")
            return
        sim = await Simulator.connect(
            api,
            rng=random.Random(args.seed),
            photo_share=args.photo_share,
            no_email_share=args.no_email_share,
        )
        await run(sim, interval=args.interval, duration=args.duration)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    reason = refusal()
    if reason is not None:
        print(f"demo: refused: {reason}", file=sys.stderr)
        return 2
    try:
        asyncio.run(_main(args))
    except KeyboardInterrupt:
        return 0
    except (DemoError, httpx.HTTPError) as exc:
        print(f"demo: {exc}", file=sys.stderr)
        return 1
    return 0
