.PHONY: install test run listener register check

install:
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt

test:
	.venv/bin/python -m pytest -q

run:
	.venv/bin/python -m uvicorn bridge.app:app --host 127.0.0.1 --port 8723

listener:
	.venv/bin/python fcm-direct/fcm_listener.py

register:
	.venv/bin/python fcm-direct/register_with_mygate.py

check:
	.venv/bin/python -c "import bridge.app"
	.venv/bin/python fcm-direct/fcm_listener.py --check
