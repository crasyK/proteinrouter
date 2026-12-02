export PYTHONPATH := src

.PHONY: test flow-skill flow-serve flow-catalog

test:
	python3 -m unittest discover -s tests -v

flow-skill:
	python3 -m proteinrouter.flow skill

flow-serve:
	python3 -m proteinrouter.flow serve

flow-catalog:
	python3 -m proteinrouter.flow catalog

# After `pip install -e .`, `proteinrouter` is also available as a console script.
