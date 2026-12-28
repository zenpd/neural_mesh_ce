.PHONY: help install dev test seed-demo samples-load samples-remove compose-up compose-down packs nodes gateway mesh-stop mesh-status eval-recall live-check similarity eval-instructions

help:
	@echo "install       Create venv and install requirements"
	@echo "dev           Run FastAPI with reload (port 8000)"
	@echo "test          Run pytest"
	@echo "seed-demo     Seed local synthetic presentation accounts and requests"
	@echo "samples-load  Upload the ten sample inputs of the Context graph page (stack running)"
	@echo "samples-remove  Take the sample inputs out again, after a question. Other uploads stay"
	@echo "compose-up    Start the stand-in model, the eight nodes, the API, the gateway and the pages as containers"
	@echo "compose-down  Stop local stack"
	@echo "packs         Rebuild the data pack, the 19 knowledge packs and their vector indexes"
	@echo "nodes         Start scripts/dev_stack.sh: stand-in model, every registered node, API, gateway and UI"
	@echo "gateway       Run the MCP context gateway for SkillForge (8100)"
	@echo "mesh-stop     Stop what scripts/dev_stack.sh started from this repository, and nothing else"
	@echo "mesh-status   Each port of the stack, who holds it, and the API health"
	@echo "eval-recall   Keyword against hybrid recall on the reworded golden questions"
	@echo "eval-instructions  Every instruction to the AI model against its test cases, with recorded answers"
	@echo "live-check    Check the wiring of the running API, gateway and nodes"
	@echo "similarity    Compute the SIMILAR_TO links of the similarity layer"

install:
	python -m venv .venv && . .venv/bin/activate && pip install -r requirements.lock

dev:
	uvicorn api.main:app --reload --host 127.0.0.1 --port 8000

test:
	pytest -q

seed-demo:
	python -m scripts.seed_demo_accounts

samples-load:
	python -m scripts.sample_inputs load

samples-remove:
	python -m scripts.sample_inputs remove

compose-up:
	docker compose up -d --build

compose-down:
	docker compose down

packs:
	cd neuralmesh_kb_pack && python kbgen.py

# every node of config/nodes.yaml, with the stand-in model, the API, the gateway and the UI (scripts/dev_stack.sh)
nodes:
	bash scripts/dev_stack.sh start

gateway:
	python -m mcp_gateway.server

mesh-stop:
	bash scripts/dev_stack.sh stop

mesh-status:
	bash scripts/dev_stack.sh status

eval-recall:
	python -m evaluations.reworded_recall

live-check:
	python -m evaluations.live_wiring_check

eval-instructions:
	python -m evaluations.instructions

eval-golden:
	python -m evaluations.golden_answers

eval-time:
	python -m evaluations.answer_time

similarity:
	python -m scripts.similarity_job
