# AIOps platform — one-liners. Run on your Mac (needs docker, kind, kubectl, helm).
.DEFAULT_GOAL := help
CLUSTER ?= aiops-m2-verify
# DISPOSABLE clusters only. The protected `kind-aiops` cluster (kind name
# `aiops`) is not in this list and every target below refuses it.
DISPOSABLE_CLUSTERS ?= aiops-m2-verify aiops-validation-m1
KUBECONFIG ?= $(HOME)/.kube/aiops-m2-verify.kubeconfig
# Any cluster other than the m2-verify profile must have its own
# kubeconfig exported (the `?=` keeps an exported value):
#   export KUBECONFIG="$HOME/.kube/aiops-validation-m1.kubeconfig"
export KUBECONFIG
export DISPOSABLE_CLUSTERS
SOCK_NS := sock-shop
PY_MODULES := detection rca explain explainability prediction forecasting ingestion remediation scaling dashboard

help: ## list targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n",$$1,$$2}'

up: ## create cluster + install testbed (Sock Shop, Prometheus, Chaos Mesh, our components)
	CLUSTER=$(CLUSTER) bash cluster/bootstrap.sh

down: ## delete the whole cluster
	@case " $(DISPOSABLE_CLUSTERS) " in *" $(CLUSTER) "*) ;; *) echo "Refusing to delete protected or non-verification cluster '$(CLUSTER)'" >&2; exit 1 ;; esac
	kind delete cluster --name $(CLUSTER)

.PHONY: verify-isolated-kubeconfig
verify-isolated-kubeconfig:
	@case "$(KUBECONFIG)" in *:*) echo "Refusing merged KUBECONFIG paths; use one dedicated file" >&2; exit 1 ;; esac
	@if [ "$(KUBECONFIG)" = "$(HOME)/.kube/config" ] || { [ -e "$(KUBECONFIG)" ] && [ -e "$(HOME)/.kube/config" ] && [ "$(KUBECONFIG)" -ef "$(HOME)/.kube/config" ]; }; then echo "Refusing shared default kubeconfig; use a dedicated kubeconfig for '$(CLUSTER)'" >&2; exit 1; fi

.PHONY: deploy
deploy: verify-isolated-kubeconfig ## re-apply just our components (after code/manifest changes)
	@case " $(DISPOSABLE_CLUSTERS) " in *" $(CLUSTER) "*) ;; *) echo "Refusing deploy to protected or non-verification cluster '$(CLUSTER)'" >&2; exit 1 ;; esac; \
	context="$$(kubectl --kubeconfig "$(KUBECONFIG)" config current-context)"; expected="kind-$(CLUSTER)"; \
	if [ "$$context" != "$$expected" ]; then echo "Refusing deploy: current context is '$$context', expected '$$expected'" >&2; exit 1; fi; \
	out="$$(kubectl --kubeconfig "$(KUBECONFIG)" --context "$$expected" kustomize deploy/platform/overlays/local)" || exit $$?; \
	if [ -n "$$out" ]; then echo "$$out" | kubectl --kubeconfig "$(KUBECONFIG)" --context "$$expected" apply -f -; \
	else echo "no platform module manifests yet — nothing to deploy"; fi
	kubectl --kubeconfig "$(KUBECONFIG)" --context "kind-$(CLUSTER)" apply -f deploy/platform/scaler-rbac.yaml

platform-image: ## build platform and dashboard images and load them into kind
	CLUSTER=$(CLUSTER) bash cluster/platform-image.sh

load: verify-isolated-kubeconfig ## run a k6 load Job against Sock Shop (REGIME=stationary|diurnal|spike|bursty)
	@case " $(DISPOSABLE_CLUSTERS) " in *" $(CLUSTER) "*) ;; *) echo "Refusing load Job on protected or non-verification cluster '$(CLUSTER)'" >&2; exit 1 ;; esac; \
	REGIME=$${REGIME:-stationary}; \
	python3 -m experiment.load --manifests "$$REGIME" | kubectl --kubeconfig "$(KUBECONFIG)" --context "kind-$(CLUSTER)" apply -f -

chaos: ## list chaos experiments (render: python3 -m experiment.faults --render <name>)
	@python3 -m experiment.faults --list

security-test: ## run the SEC-001 Chaos Mesh namespace-scope guard (offline)
	python3 cluster/chaos_scope_offline_test.py

selftest: ## run every module's offline self-check (no cluster needed)
	@for m in $(PY_MODULES); do \
		echo "== aiops.$$m =="; python3 -m aiops.$$m --selftest || exit 1; done
	@echo "== aiops.core.store =="; python3 -m aiops.core.store --selftest || exit 1
	@echo "== aiops.core.fixtures =="; python3 -m aiops.core.fixtures --selftest || exit 1
	@echo "== aiops.core.prom =="; python3 -m aiops.core.prom --selftest || exit 1
	@echo "== aiops.ingest_csv =="; python3 -m aiops.ingest_csv --selftest || exit 1
	@echo "== experiment.schema (offline) =="; python3 experiment/schema_offline_test.py || exit 1
	@echo "== cluster.chaos_scope (SEC-001) =="; python3 cluster/chaos_scope_offline_test.py || exit 1
	@echo "== experiment.load =="; python3 -m experiment.load --selftest || exit 1
	@echo "== experiment.faults =="; python3 -m experiment.faults --selftest || exit 1
	@echo "== experiment.runner =="; python3 -m experiment.runner --selftest || exit 1
	@echo "== experiment.analysis =="; python3 -m experiment.analysis --selftest || exit 1
	@echo "== experiment.audit (QA-003) =="; python3 experiment/audit.py || exit 1
	@echo "== experiment.metric_gate (QA-004) =="; python3 experiment/metric_gate.py || exit 1

schema-test: ## apply schema + prove the append-only audit guard (needs a reachable Postgres)
	psql "$${TIMESCALE_DSN:-postgresql://aiops:aiops@localhost:5432/aiops}" -v ON_ERROR_STOP=1 \
		-f experiment/schema.sql -f experiment/schema_test.sql

ps: verify-isolated-kubeconfig ## what's running
	kubectl --kubeconfig "$(KUBECONFIG)" --context "kind-$(CLUSTER)" get pods -A | grep -E 'sock-shop|monitoring|chaos-mesh|aiops' || true
