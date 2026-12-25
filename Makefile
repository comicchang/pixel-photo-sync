.PHONY: help check test test-hygiene lint-js docs-check

PYTHON ?= python3
NODE ?= node

help: ## Show available offline development and verification targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

check: test test-hygiene lint-js ## Run all offline unit tests, guardrails, doc links & JS syntax checks
	@echo "[OK] All offline checks passed."

test: ## Run core offline unit test suite (auto-stubs PyExifTool if not installed locally)
	@$(PYTHON) -c 'import importlib.util, sys, types, unittest; \
has_et = importlib.util.find_spec("exiftool") is not None; \
(None if has_et else (lambda m: (setattr(m, "ExifToolHelper", object), sys.modules.__setitem__("exiftool", m)))(types.ModuleType("exiftool"))); \
suite = unittest.defaultTestLoader.discover("tests", pattern="test_cloud_sync.py"); \
res = unittest.TextTestRunner(verbosity=1).run(suite); \
sys.exit(0 if res.wasSuccessful() else 1)'

test-hygiene: ## Run sanitization, binary allowlist, SVG XML & Markdown link guardrails
	@$(PYTHON) -m unittest discover -s tests -p "test_repo_hygiene.py" -v

lint-js: ## Verify JavaScript syntax of Userscript and console tools
	@if command -v $(NODE) >/dev/null 2>&1; then \
		$(NODE) --check tools/pixel-photo-sync.user.js && \
		$(NODE) --check tools/console/export_cloud_inventory.js && \
		$(NODE) --check tools/console/apply_cloud_cleanup.js && \
		echo "[OK] JavaScript syntax verified (3 files)."; \
	else \
		echo "[SKIP] node not found; install Node.js to run JS syntax checks."; \
	fi

docs-check: ## Alias to run Markdown relative-link and SVG XML validation
	@$(PYTHON) -m unittest tests.test_repo_hygiene.RepoHygieneGuardrailTests.test_markdown_relative_links_and_images_resolve tests.test_repo_hygiene.RepoHygieneGuardrailTests.test_svg_assets_are_well_formed_xml -v
