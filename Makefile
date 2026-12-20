.PHONY: lint arch standards test check

lint:
	.venv/bin/ruff check .

arch:
	.venv/bin/python scripts/check_architecture.py

standards:
	@if [ -f ../norma/tools/norma_cli.py ]; then python3 ../norma/tools/norma_cli.py audit --target .; fi

test:
	.venv/bin/python -m pytest -q

check: lint arch standards
