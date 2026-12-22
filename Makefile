.DEFAULT_GOAL := help
.PHONY: help env install format check test contract services up down broker smoke drill evaluate bundle preflight secrets deploy

-include .env
POSTGRES_PORT ?= 55440
TEST_DATABASE_ADMIN_URL ?= postgresql://postgres:$(POSTGRES_PASSWORD)@127.0.0.1:$(POSTGRES_PORT)/postgres
TEST_AWS_ENDPOINT_URL ?= http://localhost:4566
export POSTGRES_PASSWORD POSTGRES_PORT TEST_DATABASE_ADMIN_URL TEST_AWS_ENDPOINT_URL
# A global PYTHONPATH, such as the one a sourced ROS 2 setup sets, would put its packages ahead
# of the virtual environment's.
unexport PYTHONPATH

help:
	@echo "env       write .env with a generated database password"
	@echo "install   install dependencies from uv.lock and package-lock.json"
	@echo "up        run the whole system here: PostgreSQL, the AWS emulator, the real CDK stacks"
	@echo "broker    add a brokerage: make broker NAME='Acme Freight' EMAIL=you@example.com"
	@echo "smoke     play through the product on the running stack"
	@echo "drill     break the running stack in eight ways and watch it recover"
	@echo "down      stop everything (the database is kept)"
	@echo "evaluate  measure how well the real model reads certificates (needs an OpenAI key)"
	@echo "check     everything CI runs: format, lint, import rules, types, tests, coverage"
	@echo "contract  check the federal client against the real portal (free, no key)"
	@echo "services  only what the tests need: PostgreSQL and the emulator"
	@echo "format    format and auto-fix lint findings"
	@echo "bundle    build the Lambda bundle for AWS"
	@echo "preflight ask AWS whether this account can run the stacks (changes nothing)"
	@echo "secrets   store what is missing of the secrets on AWS, REPLACE=<name> for a new one"
	@echo "deploy    bundle and deploy to AWS, migrations included (the pipeline runs this)"

env:
	@test ! -e .env || { echo ".env exists; move it away to generate a new one"; exit 1; }
	@sed "s|^POSTGRES_PASSWORD=$$|POSTGRES_PASSWORD=$$(openssl rand -hex 24)|" .env.example > .env
	@chmod 600 .env
	@echo "Wrote .env with a new database password."

install:
	uv sync --locked
	npm ci

services:
	docker compose up --detach --wait
	uv run python -m scripts.local services

up:
	docker compose up --detach --wait
	uv run python -m scripts.local up

down:
	uv run python -m scripts.local down
	docker compose down

broker:
	uv run python -m scripts.add_broker --stage $(or $(STAGE),local) --name "$(NAME)" --email "$(EMAIL)"

smoke:
	uv run python -m scripts.smoke --stage local

drill:
	uv run python -m scripts.drill

evaluate:
	uv run python -m scripts.evaluate

format:
	uv run ruff format .
	uv run ruff check --fix .

check:
	uv run ruff format --check .
	uv run ruff check .
	uv run lint-imports
	uv run mypy
	uv run coverage run -m pytest
	uv run coverage report

test:
	uv run pytest

contract:
	uv run pytest -m live

bundle:
	uv run python -m scripts.build_lambda --arch arm64

preflight:
	uv run python -m scripts.preflight

secrets:
	uv run python -m scripts.put_secrets $(if $(REPLACE),--replace $(REPLACE))

deploy: bundle
	uv run python -m scripts.deploy --stage prod
