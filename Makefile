.DEFAULT_GOAL := help

PY ?= python3
CONFIG ?= baseline
CONCURRENCY ?= 4
DC = docker compose --profile local
RUN = $(DC) exec -T agent python -m nimbus.client
TEST_DC = PORT=18085 docker compose -p nimbusdesk-contract -f compose.yaml -f compose.test.yaml

.PHONY: help up weights seed health demo mock-up test eval load release down clean

help: ## Показать команды проекта
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-10s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

# Запуск и подготовка данных
.env:
	$(PY) tools/env.py

up: .env ## Собрать и запустить основной стенд (CONFIG=candidate или baseline)
	CONFIG=$(CONFIG) $(DC) up -d --build --wait

weights: ## Загрузить модели в локальный контейнер Ollama
	$(DC) exec -T ollama ollama pull qwen2.5:3b
	$(DC) exec -T ollama ollama pull bge-m3:567m

seed: ## Проиндексировать документы
	$(DC) exec -T agent python -m nimbus.seed

health: ## Проверить сервисы, индекс и доступность моделей
	$(RUN) health

demo: ## Выполнить примеры запросов
	$(RUN) demo

# Проверки и эксперимент
mock-up: .env ## Поднять отдельный тестовый стенд с имитатором моделей
	CONFIG=$(CONFIG) $(TEST_DC) up -d --build --wait db domain agent

test: mock-up ## Проверить данные, сценарии и обработку ошибок
	$(PY) tools/validate_data.py
	$(TEST_DC) exec -T agent python -m nimbus.client test
	$(TEST_DC) exec -T agent python -m tests.policy_checks

eval: up ## Оценить активную конфигурацию на контрольных сценариях
	$(DC) exec -T agent python -m nimbus.evaluate eval --config $(CONFIG)

load: up ## Измерить нагрузку (CONCURRENCY=1, 4 или 8)
	$(DC) exec -T agent python -m nimbus.evaluate load --config $(CONFIG) --concurrency $(CONCURRENCY)

release: test ## Запустить тесты и проверить готовность основного стенда
	$(RUN) health --require-ready

# Остановка
down: ## Остановить основной стенд с сохранением томов
	$(DC) down

clean: ## Удалить контейнеры и тома обоих стендов, включая базы
	$(DC) down --volumes
	$(TEST_DC) down --volumes

.PHONY: restart-check
restart-check: ## Перезапустить агента и проверить историю и память
	$(PY) -m tools.restart_check

.PHONY: env release-check rebuild-memory
env: .env ## Подготовить локальные ключи
release-check: test ## Запустить проверки без настоящей модели
rebuild-memory: ## Восстановить индекс активной памяти
	$(RUN) rebuild-memory
