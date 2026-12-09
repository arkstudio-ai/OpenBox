.PHONY: dev build sandbox-image backend frontend clean up down help deps migrate start stop restart deploy retire-legacy-worker check-kernel check-kernel-pg

BACKEND_ENTRYPOINT := uv run python scripts/backend_entrypoint.py
DEV_COMPOSE := docker compose --project-directory . -f deploy/local/compose.yml
FRONTEND_DIR := frontend-v2
FRONTEND_PORT := 3000
# Kernel guards (see backend/AGENTS.md). A git worktree without its own backend/.venv
# can reuse an existing environment instead of letting uv create one:
#   make check-kernel KERNEL_PYTEST="/path/to/OpenBox/backend/.venv/bin/python -m pytest"
KERNEL_PYTEST ?= uv run --extra test pytest
KERNEL_GUARD_TESTS := tests/unit/test_kernel_import_direction.py tests/unit/test_kernel_structure.py tests/unit/test_kernel_execution_space.py tests/unit/test_kernel_turn_sql_budget.py tests/unit/test_model_adapter_wire.py tests/unit/test_kernel_process_death.py tests/integration/test_video_restart_recovery_e2e.py tests/replay
# Offline and independent of backend/.env: litellm loads .env in its DEV mode.
KERNEL_GUARD_ENV := TRAJECTORY_RECORDING_ENABLED=false LITELLM_MODE=PRODUCTION LITELLM_LOCAL_MODEL_COST_MAP=True
# The PostgreSQL paths of run fences and row-lock races, which skip on SQLite: make check-kernel-pg
# runs them on a throwaway PostgreSQL 16 container published on 127.0.0.1:KERNEL_PG_PORT.
KERNEL_PG_PORT ?= 55432
KERNEL_PG_IMAGE ?= postgres:16-alpine
KERNEL_PG_URL := postgresql+asyncpg://openbox:openbox@127.0.0.1:$(KERNEL_PG_PORT)
KERNEL_PG_TESTS := tests/unit/test_run_fencing_writes.py tests/unit/test_run_lease_facts.py tests/unit/test_video_question_quote.py tests/unit/test_interaction_lock_contention.py tests/unit/test_assistant_hold_sites.py tests/unit/test_assistant_read_cursor_acceptance.py tests/unit/test_assistant_runtime_snapshot.py tests/unit/test_assistant_knowledge.py tests/unit/test_assistant_monitor_snapshot.py tests/unit/test_assistant_scheduling.py tests/unit/test_assistant_authority_queries.py tests/unit/test_assistant_api.py tests/unit/test_assistant_events.py tests/unit/test_assistant_session_observation.py tests/unit/test_assistant_outbox_acceptance.py tests/unit/test_assistant_unread.py

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-15s\033[0m %s\n", $$1, $$2}'

sandbox-image: ## Build sandbox container image
	docker build -t openbox-sandbox:latest ./container

backend: retire-legacy-worker ## Start backend dev server (foreground, with reload)
	cd backend && $(BACKEND_ENTRYPOINT) --reload --host 0.0.0.0 --port 8080

frontend: ## Start frontend dev server (foreground)
	cd $(FRONTEND_DIR) && npm run dev -- --host 0.0.0.0 --port $(FRONTEND_PORT)

dev: retire-legacy-worker ## Start backend + V2 frontend for development (foreground)
	@echo "Applying database migrations..."
	cd backend && $(BACKEND_ENTRYPOINT) --migrate-only
	@echo "Starting backend..."
	cd backend && $(BACKEND_ENTRYPOINT) --skip-migrate --reload --host 0.0.0.0 --port 8080 &
	@echo "Starting frontend..."
	cd $(FRONTEND_DIR) && npm run dev -- --host 0.0.0.0 --port $(FRONTEND_PORT)

start: retire-legacy-worker ## Start backend + V2 frontend (background)
	@echo "=== Stopping old processes ==="
	@-pkill -f "uvicorn main:app" 2>/dev/null || true
	@-pkill -f "vite" 2>/dev/null || true
	@sleep 1
	@-kill -9 $$(lsof -ti :8080) 2>/dev/null || true
	@-kill -9 $$(lsof -ti :$(FRONTEND_PORT)) 2>/dev/null || true
	@sleep 1
	@echo "=== Installing dependencies ==="
	cd backend && uv sync
	cd $(FRONTEND_DIR) && npm install --silent
	@echo "=== Applying database migrations ==="
	cd backend && $(BACKEND_ENTRYPOINT) --migrate-only
	@echo "=== Starting backend (port 8080) ==="
	cd backend && nohup $(BACKEND_ENTRYPOINT) --skip-migrate --host 0.0.0.0 --port 8080 > /tmp/openbox-backend.log 2>&1 &
	@echo "=== Starting frontend (port $(FRONTEND_PORT)) ==="
	cd $(FRONTEND_DIR) && nohup npm run dev -- --host 0.0.0.0 --port $(FRONTEND_PORT) > /tmp/openbox-frontend.log 2>&1 &
	@sleep 5
	@echo "=== Health Check ==="
	@curl -s -o /dev/null -w "Backend:  HTTP %{http_code}\n" http://localhost:8080/health 2>/dev/null || echo "Backend:  not ready"
	@curl -s -o /dev/null -w "Frontend: HTTP %{http_code}\n" http://localhost:$(FRONTEND_PORT)/ 2>/dev/null || echo "Frontend: not ready"
	@echo "=== Logs ==="
	@echo "  tail -f /tmp/openbox-backend.log"
	@echo "  tail -f /tmp/openbox-frontend.log"

stop: ## Stop backend + V2 frontend
	@echo "=== Stopping backend & frontend ==="
	@-pkill -f "uvicorn main:app" 2>/dev/null || true
	@-pkill -f "vite" 2>/dev/null || true
	@sleep 1
	@-kill -9 $$(lsof -ti :8080) 2>/dev/null || true
	@-kill -9 $$(lsof -ti :$(FRONTEND_PORT)) 2>/dev/null || true
	@echo "=== All stopped ==="

restart: stop start ## Restart backend + V2 frontend

deploy: ## Pull latest code and restart backend + V2 frontend
	git pull
	$(MAKE) start

build: sandbox-image ## Build all Docker images
	docker compose build

up: retire-legacy-worker sandbox-image ## Start all services with docker-compose
	docker compose up -d --remove-orphans

down: ## Stop all services (docker-compose)
	docker compose down --remove-orphans

clean: ## Remove all sandbox containers and stop services
	docker ps -a --filter "name=openbox-sandbox-" -q | xargs -r docker rm -f
	docker compose down --volumes --remove-orphans 2>/dev/null || true

clean-containers: ## Force remove ALL sandbox containers (Docker + DB)
	cd backend && DATABASE_URL=$${DATABASE_URL:-postgresql+asyncpg://openbox:openbox@localhost:5432/openbox} uv run python scripts/cleanup_containers.py

install: ## Install all dependencies
	cd backend && uv sync --extra test
	cd $(FRONTEND_DIR) && npm install

deps: ## Start dev dependencies (PG + Redis + Azurite)
	$(DEV_COMPOSE) up -d

deps-down: ## Stop dev dependencies
	$(DEV_COMPOSE) down

migrate: retire-legacy-worker ## Run database migrations
	cd backend && $(BACKEND_ENTRYPOINT) --migrate-only

retire-legacy-worker: ## Remove this checkout's obsolete SkillJob Compose worker before DB migration
	@containers=$$(docker ps -aq \
		--filter "label=com.docker.compose.project.working_dir=$(CURDIR)" \
		--filter "label=com.docker.compose.service=backend-worker" 2>/dev/null); \
	if [ -n "$$containers" ]; then \
		echo "Removing retired SkillJob worker container(s) before migration..."; \
		docker rm -f $$containers; \
	fi

test: ## Run backend tests
	cd backend && uv run pytest tests/ -v

check-kernel: ## Run the kernel guards: import direction, per-turn SQL budget, loop replay
	cd backend && $(KERNEL_GUARD_ENV) $(KERNEL_PYTEST) $(KERNEL_GUARD_TESTS) -q -p no:cacheprovider

# The tests take their databases from OBX_QUESTION_TEST_DATABASE_URL (a schema per test) and
# ASSISTANT_TEST_DATABASE_URL (emptied per test); both refuse anything but a local database
# with these name prefixes. The container runs with --rm and is stopped however the run ends.
check-kernel-pg: ## Run the PostgreSQL-only fence and row-lock tests on a throwaway PostgreSQL 16 (docker)
	@name=openbox-kernel-pg-$$$$; \
	docker run -d --rm --name $$name -e POSTGRES_USER=openbox -e POSTGRES_PASSWORD=openbox \
		-e POSTGRES_DB=openbox_questions_kernel -p 127.0.0.1:$(KERNEL_PG_PORT):5432 $(KERNEL_PG_IMAGE) >/dev/null || exit 1; \
	trap "docker stop $$name >/dev/null 2>&1" EXIT; \
	for i in $$(seq 1 60); do docker exec $$name pg_isready -h 127.0.0.1 -U openbox >/dev/null 2>&1 && break; sleep 1; done; \
	docker exec $$name createdb -h 127.0.0.1 -U openbox openbox_assistant_test_kernel || exit 1; \
	cd backend && $(KERNEL_GUARD_ENV) OBX_QUESTION_TEST_DATABASE_URL=$(KERNEL_PG_URL)/openbox_questions_kernel \
		ASSISTANT_TEST_DATABASE_URL=$(KERNEL_PG_URL)/openbox_assistant_test_kernel \
		$(KERNEL_PYTEST) $(KERNEL_PG_TESTS) -q -rs -p no:cacheprovider

test-isolation: ## Run multi-user isolation tests
	cd backend && uv run pytest tests/integration/test_isolation.py -v
