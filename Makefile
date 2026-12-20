.PHONY: help lambda-package lambda-clean clean

PYTHON ?= python3
DIST_ZIP ?= dist/filterpod-lambda.zip

help:
	@echo "Targets:"
	@echo "  make lambda-package   Build Lambda deployment zip (dist/filterpod-lambda.zip)"
	@echo "  make lambda-clean     Remove Lambda build artifacts"
	@echo "  make clean            Alias for lambda-clean"

lambda-package:
	PYTHON=$(PYTHON) ./scripts/build-lambda-package.sh

lambda-clean:
	rm -rf build dist package.zip

clean: lambda-clean
