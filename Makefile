.PHONY: up down logs ps test test-frontend lint fmt psql reset loadtest loadtest-a loadtest-b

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

test-frontend: ## Front-end unit tests (seat stream protocol, seat map layout); needs Node 18+
	node --test proxy/tests/*.test.mjs

loadtest:    ## Load-test scenarios A and B + consistency checks (stack must be up; ~6 min)
	./loadtest/run.sh all

loadtest-a:  ## Scenario A: 10,000 seats, 3,000 buyers, 60 s (LT-01)
	./loadtest/run.sh a

loadtest-b:  ## Scenario B: 2,000 live connections (LT-02)
	./loadtest/run.sh b

lint:        ## Lint the backend
	docker compose -f docker-compose.test.yml run --rm --no-deps tests ruff check .

fmt:         ## Format the backend
	docker compose -f docker-compose.test.yml run --rm --no-deps tests ruff format .

psql:        ## Open a psql shell on the running database
	docker compose exec postgres psql -U hctm -d hctm
