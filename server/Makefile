# scanme — local dev shortcuts. Run from server/.
# Quickstart:  make dev   (bring the whole stack up)  ->  make seed  ->  make ios
.DEFAULT_GOAL := help
.PHONY: help dev up down reset seed demo-seed demo-teammates otp logs test test-web docs-check audit eval marketo-live marketo-live-probe enrichment-live deploy-check ios ps

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | \
	  awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-8s\033[0m %s\n", $$1, $$2}'

dev: ## Build + start the whole stack (api, worker, marketo-worker, db, redis, s3) and wait until healthy
	@test -f .env || { echo "!! server/.env is missing — copy .env.example and set ANTHROPIC_API_KEY"; exit 1; }
	@grep -q '^ANTHROPIC_API_KEY=.\+' .env || echo "!! WARNING: ANTHROPIC_API_KEY looks empty in server/.env — real badge OCR will be disabled (leads route to manual review)."
	docker compose up --build --wait --remove-orphans
	@echo ""
	@echo "  API      -> http://localhost:8000   (Swagger: http://localhost:8000/docs)"
	@echo "  S3       -> http://localhost:9001/rustfs/console/ (RustFS; minioadmin / minioadmin)"
	@echo "  Next     -> 'make seed' to create a demo event, then 'make ios' to open the app."
	@echo "  OTP      -> sign-in codes print to the api log; run 'make otp' to read the latest."

up: ## Start the stack without rebuilding
	docker compose up -d --wait

# --remove-orphans also stops the Dex container that `make test` starts.
down: ## Stop the stack (keep data)
	docker compose down --remove-orphans

reset: ## Stop the stack AND wipe all data (db + uploaded images)
	docker compose down -v --remove-orphans

ps: ## Show container status
	docker compose ps

seed: ## Create a demo owner user + event with custom fields (idempotent)
	docker compose run --rm --no-deps api uv run python -m app.seed

demo-seed: ## Fictional teammates + demo event + a backlog of leads (dev/test only; ARGS=--fresh)
	docker compose run --rm --no-deps api uv run python -m app.demo seed $(ARGS)

demo-teammates: ## Fictional teammates capture live until Ctrl-C (ARGS="--duration 60 --interval 20")
	docker compose run --rm --no-deps api uv run python -m app.demo teammates $(ARGS)

otp: ## Print the newest sign-in code from the api log (older codes are not shown)
	@line=$$(docker compose logs api 2>&1 | grep -a 'console-email' | tail -1); \
	if [ -z "$$line" ]; then echo "no sign-in code in the api log. Is the stack running (make dev)? Request a code from the portal or the app, then retry."; exit 1; fi; \
	echo "$$line" | sed -E 's/^.*\| ([0-9-]+ [0-9:]+),[0-9]+ .*OTP for ([^ ]+) -> ([0-9]+)$$/Newest code: \3 (sent to \2 at \1 UTC; codes expire after 10 minutes by default)/'

logs: ## Tail the api + worker + marketo-worker logs
	docker compose logs -f api worker marketo-worker

# The test container runs in Dex's network namespace (docker/dex/compose.test.yaml), so the OIDC
# interop tests reach Dex at localhost:5556, as on the CI runner.
TEST_COMPOSE := docker compose -f docker-compose.yml -f docker/dex/compose.test.yaml

test: ## Run ruff + pytest the way CI does, with db, redis, and Dex (OIDC interop tests) up
	$(TEST_COMPOSE) up -d --wait db redis dex
	$(TEST_COMPOSE) run --rm --no-deps api sh -c "uv run ruff check app tests tools eval && uv run pytest --cov=app --cov-report=term-missing:skip-covered"

docs-check: ## Check local documentation links, images, and heading fragments (no external requests)
	docker compose run --rm --no-deps -v "$(CURDIR)/..:/repo:ro" api uv run python -m tools.docs_links /repo

test-web: ## Run the Playwright browser scenarios in Docker (Chromium image) against the scanme_test DB
	docker compose up -d --wait db
	docker compose --profile test run --rm --build browser-tests

audit: ## Audit the frozen production dependency graph (no credentials required)
	docker compose run --rm --no-deps api sh -c "uv export --frozen --no-hashes --no-emit-project --no-dev -o /tmp/scanme-requirements.txt > /dev/null && uv tool run pip-audit==2.10.1 --disable-pip --no-deps -r /tmp/scanme-requirements.txt"

eval: ## Run the extraction eval against the labeled corpus (uses ANTHROPIC_API_KEY from the stack)
	docker compose run --rm --no-deps api uv run python eval/run_eval.py

marketo-live: ## Read-only live Marketo contract check (exports MARKETO_* privately; never run by CI)
	docker compose run --rm --no-deps -e MARKETO_BASE_URL -e MARKETO_CLIENT_ID -e MARKETO_CLIENT_SECRET -e MARKETO_FIELD_CONFERENCE_NOTES -e MARKETO_FIELD_LIST_UPLOAD_OPT_IN -e MARKETO_SMOKE_PROGRAM_ID -e MARKETO_SMOKE_STATUS api uv run python eval/marketo_live_readonly.py

marketo-live-probe: ## Read-only live probe of Marketo programs, folders, channel, fields (exports MARKETO_*; at most 25 calls; never run by CI)
	docker compose run --rm --no-deps -e MARKETO_BASE_URL -e MARKETO_CLIENT_ID -e MARKETO_CLIENT_SECRET -e MARKETO_FIELD_CONFERENCE_NOTES -e MARKETO_FIELD_LIST_UPLOAD_OPT_IN -e MARKETO_PROBE_CHANNEL -e MARKETO_PROBE_FOLDER_ID api uv run python eval/marketo_live_readonly.py --probe

enrichment-live: ## Live enrichment check on one test badge (exports ENRICHMENT_LIVE_*, SUMBLE_API_KEY, ANTHROPIC_API_KEY; paid; never run by CI)
	docker compose run --rm --no-deps -e ENRICHMENT_LIVE_FIRST_NAME -e ENRICHMENT_LIVE_LAST_NAME -e ENRICHMENT_LIVE_COMPANY -e SUMBLE_API_KEY -e ANTHROPIC_API_KEY -e SUMBLE_BASE_URL -e ENRICHMENT_MODEL_ID api uv run python eval/enrichment_live.py

# .env.example leaves the secrets empty, so the check fills them with placeholders here. It checks
# compose.yaml alone (external storage) and with the storage overlay.
deploy-check: ## Check ../deploy/compose.yaml alone and with compose.storage.yaml (no real deploy/.env needed)
	JWT_SECRET=deploy-check POSTGRES_PASSWORD=deploy-check SCANME_APP_DB_PASSWORD=deploy-check \
	  S3_ACCESS_KEY_ID=deploy-check S3_SECRET_ACCESS_KEY=deploy-check \
	  docker compose --env-file ../deploy/.env.example -f ../deploy/compose.yaml config -q
	JWT_SECRET=deploy-check POSTGRES_PASSWORD=deploy-check SCANME_APP_DB_PASSWORD=deploy-check \
	  S3_ACCESS_KEY_ID=deploy-check S3_SECRET_ACCESS_KEY=deploy-check \
	  docker compose --env-file ../deploy/.env.example -f ../deploy/compose.yaml -f ../deploy/compose.storage.yaml config -q
	@echo "deploy/ compose files are valid"

ios: ## Regenerate the Xcode project and open it (build/run the app in the Simulator from Xcode)
	cd ../ios && xcodegen generate && open Scanme.xcodeproj
