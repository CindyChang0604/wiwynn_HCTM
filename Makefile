.PHONY: up down logs ps test lint fmt psql reset

up:          ## Build and start every service
	docker compose up -d --build

down:        ## Stop every service (keeps data)
	docker compose down

reset:       ## Stop every service and delete the database volume
	docker compose down -v

logs:        ## Follow logs of all services
	docker compose logs -f --tail=100

ps:          ## Show service status
	docker compose ps

test:        ## Run all tests against a real PostgreSQL (one command, QA-03)
	./scripts/test.sh

lint:        ## Lint the backend
	docker compose -f docker-compose.test.yml run --rm --no-deps tests ruff check .

fmt:         ## Format the backend
	docker compose -f docker-compose.test.yml run --rm --no-deps tests ruff format .

psql:        ## Open a psql shell on the running database
	docker compose exec postgres psql -U hctm -d hctm
