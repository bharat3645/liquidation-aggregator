.PHONY: install install-full init demo serve worker test clean

install:            ## light core dependencies (runs the full pipeline w/ fallbacks)
	pip install -r requirements.txt

install-full:       ## optional heavy backends: PaddleOCR, BGE-m3, Playwright
	pip install -r requirements-full.txt
	python -m playwright install chromium || true

init:               ## create DB, register sources, seed reference prices
	python manage.py init

demo:               ## init + crawl bundled sample sources
	python manage.py seed-demo

serve:              ## dashboard + API on http://127.0.0.1:8077
	python manage.py serve

worker:             ## run the crawl+process loop forever
	python manage.py worker

test:               ## run the test suite (stdlib unittest, no extra deps)
	python -m unittest discover -s tests -v

clean:              ## remove the database + downloaded documents
	python manage.py reset --yes || true
	rm -rf data/documents
