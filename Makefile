.PHONY: lint test run

lint:
	.venv/bin/ruff check .

test:
	.venv/bin/pytest tests/ -q

run:
	.venv/bin/midi-router
