.PHONY: help test lint clean

PYTHON ?= python3

help:
	@echo "make test    run the test suite (rsync, rrsync and restic for the two-sided tests)"
	@echo "make lint    run ruff"
	@echo "make clean   remove caches"

test:
	$(PYTHON) -m unittest discover -s tests -t . -b

lint:
	$(PYTHON) -m ruff check .

clean:
	find . -name __pycache__ -prune -exec rm -rf {} +
