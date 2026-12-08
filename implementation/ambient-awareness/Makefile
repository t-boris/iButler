PYTHON ?= python3
BUILD_COMMIT ?=

.PHONY: test build verify
test:
	PYTHONDONTWRITEBYTECODE=1 $(PYTHON) -m unittest discover -s tests -v

build:
	mkdir -p build
	swiftc -warnings-as-errors butler_ambient/native/screenshot.swift -o build/butler-screen
	swiftc -warnings-as-errors butler_ambient/native/launcher.swift -o build/ButlerAwareness
	swiftc -warnings-as-errors butler_ambient/native/panel.swift -o build/butler-panel
	swiftc -warnings-as-errors butler_ambient/native/audio.swift -o build/butler-audio
	swiftc -warnings-as-errors butler_ambient/native/system-audio.swift -o build/butler-system-audio
	swiftc -warnings-as-errors butler_ambient/native/camera.swift -o build/butler-camera
	swiftc -warnings-as-errors butler_ambient/native/owner-auth.swift -o build/butler-owner-auth
	@if [ -n "$(strip $(BUILD_COMMIT))" ]; then \
		BUTLER_BUILD_COMMIT="$(strip $(BUILD_COMMIT))" $(PYTHON) build_app.py; \
	else \
		$(PYTHON) build_app.py; \
	fi
	@set -eu; \
	commit="$(strip $(BUILD_COMMIT))"; \
	if [ -n "$$commit" ]; then \
		trap 'rm -f butler_ambient/_release.json build/lib/butler_ambient/_release.json' EXIT; \
		$(PYTHON) -c 'import datetime as dt, json, pathlib, re, sys; q = chr(34); init = pathlib.Path("butler_ambient/__init__.py").read_text(encoding="utf-8"); m = re.search(rf"^__version__\s*=\s*{q}([^{q}]+){q}", init, re.MULTILINE); payload = {"commit": sys.argv[1].strip(), "built_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "version": m.group(1) if m else None}; pathlib.Path("butler_ambient/_release.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")' "$$commit"; \
	elif [ ! -f butler_ambient/_release.json ]; then \
		rm -f build/lib/butler_ambient/_release.json; \
	fi; \
	$(PYTHON) -m pip wheel --no-deps --no-build-isolation --wheel-dir build/wheels .

verify:
	$(PYTHON) verify.py
