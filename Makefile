.PHONY: help install test compile check-up up demo demo-fixture real-check down clean-cgroups

PYTHON ?= python3
PIP ?= $(PYTHON) -m pip

help: ## 显示可用目标
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'

install: ## 安装运行与测试依赖
	$(PIP) install -r requirements-dev.txt

compile: ## 语法编译检查
	$(PYTHON) -m compileall -q app demo scripts tests

test: compile ## 运行 pytest 测试套件
	$(PYTHON) -m pytest tests/ -q

up: ## Docker Compose 构建并启动诊断服务（后台）
	docker compose up --build -d cgroup-doctor
	@echo "打开 http://localhost:8000/docs"

demo: ## 运行 Docker 样例演示（仅祖先组限流 + 同名组重建）
	docker compose --profile demo run --rm demo-lab

demo-fixture: ## 无 Docker 的样例逻辑端到端自测（临时假 cgroup + 真实 uvicorn）
	$(PYTHON) scripts/fixture_selftest.py

real-check: ## 对已启动的本地服务做真实 cgroup 采样自检（含真实烧负载）
	$(PYTHON) scripts/real_sampling_check.py --require-throttle

down: ## 停止 Compose 服务
	docker compose down

clean-cgroups: ## 清理裸机演示遗留的 cgdoctor-demo-* cgroup（需 root）
	sudo bash scripts/cleanup_demo_cgroups.sh
