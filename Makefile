PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,$(if $(wildcard ../.venv/bin/python),../.venv/bin/python,python3))
.PHONY: all test sanitize integration test-l1 benchmark
all:
	$(PYTHON) scripts/build.py
test: all
	build/release/l0_tests
sanitize:
	$(PYTHON) scripts/build.py --sanitize
	build/sanitize/l0_tests
integration: all
	$(PYTHON) tests/integration.py

test-l1: test
	$(PYTHON) tests/test_l1.py
benchmark: all
	$(PYTHON) scripts/beir_benchmark.py --download --tune

.PHONY: web test-web
web:
	$(PYTHON) web/server.py
test-web:
	$(PYTHON) tests/test_web.py

.PHONY: fineweb-sources verify-fineweb-preview
fineweb-sources:
	$(PYTHON) scripts/download_fineweb_2014.py --workers 8
verify-fineweb-preview:
	$(PYTHON) scripts/verify_fineweb_preview.py

.PHONY: test-dev-candidates msmarco-dev
msmarco-dev:
	$(PYTHON) scripts/msmarco_dev.py --workers 4
test-dev-candidates:
	$(PYTHON) scripts/build_dev_candidates.py
	$(PYTHON) tests/test_dev_candidates.py

.PHONY: grid-search test-grid-search
grid-search:
	$(PYTHON) scripts/grid_search_l1.py --ms-train-queries 256 --ms-validation-queries 128
	$(PYTHON) scripts/select_grid_validation.py
test-grid-search:
	$(PYTHON) scripts/build_grid_candidates.py
	$(PYTHON) tests/test_grid_search.py

.PHONY: experiment-grid-configuration
experiment-grid-configuration:
	$(PYTHON) scripts/evaluate_grid_configuration.py --workers 6
	$(PYTHON) scripts/l1_latency.py --model models/grid-nfcorpus.weights --summary benchmarks/grid-configuration-eval/summary.json --output benchmarks/grid-configuration-eval/latency.json --resume
	$(PYTHON) scripts/evaluate_selected_msmarco.py
	$(PYTHON) scripts/verify_grid_configuration.py
	$(PYTHON) scripts/report_grid_configuration.py
