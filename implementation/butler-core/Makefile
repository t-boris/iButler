PYTHON ?= python3
BUILD_COMMIT ?=

.PHONY: test build verify
test:
	PYTHONDONTWRITEBYTECODE=1 $(PYTHON) -m unittest discover -s tests -v

build:
	mkdir -p build
	swiftc -warnings-as-errors native/launcher.swift -o build/ButlerCore
	@set -eu; \
	commit="$(strip $(BUILD_COMMIT))"; \
	if [ -n "$$commit" ]; then \
		trap 'rm -f butler_core/_release.json build/lib/butler_core/_release.json' EXIT; \
		$(PYTHON) -c 'import datetime as dt, json, pathlib, re, sys; q = chr(34); init = pathlib.Path("butler_core/__init__.py").read_text(encoding="utf-8"); m = re.search(rf"^__version__\s*=\s*{q}([^{q}]+){q}", init, re.MULTILINE); payload = {"commit": sys.argv[1].strip(), "built_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "version": m.group(1) if m else None}; pathlib.Path("butler_core/_release.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")' "$$commit"; \
	elif [ ! -f butler_core/_release.json ]; then \
		rm -f build/lib/butler_core/_release.json; \
	fi; \
	$(PYTHON) -m pip wheel --no-deps --no-build-isolation --wheel-dir build/wheels .

verify:
	$(PYTHON) verify.py
