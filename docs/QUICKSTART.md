# Quickstart

This guide runs scanme on your Mac and scans a badge in the iOS Simulator.

## Requirements

- Docker, running.
- Xcode 26 or later, with an iOS 26 Simulator. The tests use the iPhone 17 Pro.
- XcodeGen: `brew install xcodegen`. The repository does not contain the `.xcodeproj` file. XcodeGen
  creates it.
- Optional: an Anthropic API key. Without a key, photo leads go to **Needs review**
  instead of being read by AI.

For command-line `xcodebuild` or `swift` runs, set
`export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer`.

On Xcode 27, the iPhone 17 Pro Simulators exist only on iOS 26.x runtimes, and more than one can
share the name. Select a Simulator by its ID. To list the IDs, run `xcrun simctl list devices available`.

## 1. Start the backend

```sh
cd server
cp .env.example .env     # optional: set ANTHROPIC_API_KEY
make dev                 # builds and starts everything, then waits until it is healthy
make seed                # creates the owner demo@scanme.app and a demo event
```

`make dev` starts the API, two workers, Postgres, Redis, and RustFS (local S3 storage). It runs
the database migrations. It then prints these addresses:

- API: <http://localhost:8000>. The Swagger docs are at `/docs`.
- RustFS console: <http://localhost:9001/rustfs/console/>. The login is `minioadmin` / `minioadmin`.

Local storage used MinIO until December 2026. Its images can no longer be pulled. If you ran
the stack before, the old `scanme_minio_data` volume is not used anymore, and its test photos
do not carry over. The old MinIO containers keep the volume in use. To remove it, run
`docker compose down --remove-orphans` and then `docker volume rm scanme_minio_data` from
`server/`.

## 2. Run the app

```sh
make ios      # generates the Xcode project and opens it
```

In Xcode, select an iPhone Simulator and press Run (⌘R). The app connects to
`http://localhost:8000`, which is the Docker stack.

## 3. Sign in

Enter `demo@scanme.app` and tap **Developer sign-in (no code)**. The local stack shows this
button because it sets `AUTH_DEV_BYPASS=true`. Anyone who can reach port 8000 can use it, so run
the local stack only on a trusted network. To remove the button, set `AUTH_DEV_BYPASS=false` in
`server/.env` and run `make dev` again.

Email codes also work. Tap **Send code** in the app, then run `make otp` to print the code
from the API log. The local stack does not send real email. If the app says "wait before
requesting another", wait about 60 seconds.

You are now the owner, and the demo event is on the **Events** screen.

## 4. Scan a badge

The Simulator has no camera. Use the photo library instead. It runs the same pipeline.

1. Drag a badge image (JPEG or PNG) onto the Simulator window. The Simulator saves it to Photos.
   You can use a fictional badge from `server/eval/images/`.
2. In the app, open the event and tap **Scan a badge**. Tap the photo button at the bottom left.
   Pick the image.
3. At the bottom, the recent-capture chip changes from **Extracting…** to the name and company.
   Tap the chip to review the lead. Tap the flame to mark it as a hot lead. Tap **Done** when you
   finish.

To test the QR path, drag `docs/samples_qr_badge.png` into the Simulator and import it the same
way. The app reads the vCard on the device. It saves a full lead at once, with no upload.
An opaque badge ID cannot be decoded, so the app uses the photo path for it.

On a physical iPhone, use the camera shutter. The app has no live-camera QR scanner: you can
only import QR images from the photo library. A physical phone cannot reach `localhost`, so use
an HTTPS test backend with HTTPS storage. See [Self-hosting](self-hosting.md).

Before an event, sign in and open the event while online. This caches its questions. Captures save
offline, but uploads, AI reading, and team updates need a connection. Keep the app open until its
queue is empty.

## 5. See the results

- **View leads** shows the team's leads and the sync and extraction state of each one.
- **Stats and leaderboard** show your rank and the leads over time.
- **Export** is for owners and admins. It downloads a Marketo-shaped CSV or a JSON file.
  You can also call the API:

  ```sh
  curl -H "Authorization: Bearer <token>" \
    "http://localhost:8000/v1/events/<event-id>/export?format=csv"
  ```

  To get a token for scripts, call the dev sign-in endpoint:

  ```sh
  curl -s -X POST localhost:8000/v1/auth/dev -H 'content-type: application/json' \
    -d '{"email":"demo@scanme.app"}'
  ```

Open <http://localhost:8000/admin> in a browser to see the management portal. Sign in with an
email code (`make otp`).

## Demo data

The demo kit fills the local stack with a realistic booth day. All people, companies, and
badges are fictional. Their emails use the reserved `.example` domain, so no message can arrive.
Both commands refuse to run unless `ENVIRONMENT` is `development` or `test`.
They also refuse to run when `MARKETO_PROVIDER` is `live`.

```sh
make demo-seed                    # five teammates, the event "Acme Cloud at HarborConf 2026", about 40 leads
make demo-seed ARGS=--fresh       # archive the demo event and start a new one for today
make demo-teammates               # teammates capture a lead every ~20 seconds until Ctrl-C
make demo-teammates ARGS="--duration 60 --interval 20 --photo-share 0.7 --no-email-share 0.2"
```

- `make demo-seed` is safe to run again. If the demo event exists, it adds nothing. The
  `--fresh` option archives the old event. It never deletes it.
- `make demo-teammates` sends most captures as badge photos. The worker reads each photo with
  Claude, so this needs `ANTHROPIC_API_KEY`. The other captures are manual entries.
- The kit has 12 badge images, and each one is used once per event. After that, all captures are
  manual. At the default speed, the badges run out after about 7 minutes. Run
  `make demo-seed ARGS=--fresh` just before a live demo.
- Stop `make demo-teammates` before you use `--fresh`. Otherwise it keeps capturing into the
  archived event.
- Sign in as `demo@scanme.app` or as a teammate, for example `riley.booth@booth-crew.example`.

The badge images are in `server/app/demo/badges/`. `server/app/demo/generate_badges.py` creates them again.

## Useful commands

Run these from `server/`.

| Command | What it does |
|---|---|
| `make` | Lists all targets. |
| `make otp` | Prints the newest sign-in code from the API log. |
| `make logs` | Follows the API and worker logs. |
| `make test` | Runs ruff and pytest, as CI does. |
| `make eval` | Scores real Claude extraction on the labeled badge images. It uses your API key. |
| `make down` | Stops the stack and keeps the data. |
| `make reset` | Stops the stack and deletes the database and uploaded images. |

## If extraction is stuck

A photo lead shows **Extracting…** until the worker finishes. This usually takes seconds. If it
stays, run `make logs` and read the `worker` lines. Without an API key, the lead goes to
**Needs review**. scanme keeps the photo, and the worker reads it later after you set a key.

For more, see [Self-hosting](self-hosting.md), [Architecture](architecture.md), and the [API reference](api.md).
