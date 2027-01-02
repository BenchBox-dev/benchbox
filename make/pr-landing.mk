ifndef shell_quote
LITERAL_VALUE_GOALS := pr-arm pr-arm-auto-merge pr-arm-remote pr-conflict-scan pr-landing-ready pr-landing-remote \
	pr-landing-start pr-landing-withdraw pr-open pr-ready pr-refresh pr-rerun pr-status trunk-revert trunk-status
include $(dir $(lastword $(value MAKEFILE_LIST)))command-line-values.mk
endif

export PR_FANOUT_JOBS ?= 4
export PR_REVIEW_BASE ?= develop
export PR_REVIEW_PR_LIMIT ?= 1000
export PR_REVIEW_MAX_COMMENTS ?= 0
export PR_REVIEW_EXECUTOR_SANDBOX ?= workspace-write
export PR_REVIEW_EXECUTOR_APPROVAL ?= never
export PR_STATUS_LIMIT ?= 20
export PR_STATUS_ALL_OPEN_LIMIT ?= 1000
export DEV_LOOP_METRICS_DAYS ?= 30

.PHONY: agent-write-preflight
agent-write-preflight:
	@sh scripts/agent_write_preflight.sh

.PHONY: cloud-bootstrap
cloud-bootstrap:
	@sh scripts/cloud_bootstrap.sh

.PHONY: cloud-gateway
cloud-gateway:
	@sh scripts/cloud_gateway.sh "$${ACTION:-up}"

.PHONY: cloud-verify
cloud-verify:
	@sh scripts/cloud_verify.sh "$${LEVEL:-tests}"

.PHONY: cloud-handoff
cloud-handoff:
	@case "$${ACTION:-start}" in \
		start) uv run -- python scripts/cloud_handoff.py start $(if $(DRY_RUN),--dry-run) $(if $(PROVIDER),--provider "$${PROVIDER:-}") $(if $(MODEL),--model "$${MODEL:-}") $(if $(EFFORT),--effort "$${EFFORT:-}") ;; \
		wait) uv run -- python scripts/cloud_handoff.py wait --sha "$${SHA:-}" $(if $(TIMEOUT),--timeout-minutes "$${TIMEOUT:-}") ;; \
		recover) uv run -- python scripts/cloud_handoff.py recover --sha "$${SHA:-}" ;; \
		*) echo "cloud-handoff: ACTION must be start, wait or recover" >&2; exit 2 ;; \
	esac

PR_LANDING_DRY_RUN_SKIP = dry_run=; word_index=0; set -f; \
	for flag_word in $$MAKEFLAGS; do \
		case "$$flag_word" in --) break ;; -*) ;; *=*) break ;; esac; \
		word_index=$$((word_index + 1)); \
		case "$$flag_word" in \
			--dry-run|--just-print|--recon) dry_run=1 ;; \
			--*) ;; \
			-*[!bBdeikLnpqrRsStw]*) ;; \
			-*[nqt]*) dry_run=1 ;; \
			*[!a-zA-Z]*|"") ;; \
			*[nqt]*) if [ "$$word_index" -eq 1 ]; then dry_run=1; fi ;; \
		esac; \
	done; \
	set +f; \
	if [ -n "$$dry_run" ]; then echo "dry-run (-n, -q or -t): skipping $(1)"; exit 0; fi;

pr-conflict-scan: export PR_LANDING_BRANCH = $(BRANCH)
pr-preflight pr-conflict-scan: export PR_LANDING_BASE = $(BASE)
pr-arm-auto-merge pr-ready trunk-revert: export PR_LANDING_PR = $(PR)

.PHONY: pr-preflight
pr-preflight:
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-preflight) set -eu; \
	if [ -n "$${BENCHBOX_TEST_SESSION_OWNER:-}" ]; then \
		echo "pr-preflight: refusing to run inside a process that holds the host lock; run 'make pr-preflight' directly, never wrap the whole pipeline" >&2; \
		exit 2; \
	fi; \
	trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; \
	exec 3> ".benchbox-preflight-receipt.$$$$"; \
	mv -f ".benchbox-preflight-receipt.$$$$" .benchbox-preflight-receipt; \
	python3 scripts/preflight_receipt.py invalidate; \
	case "$${HEAVY_ADMIT_WAIT:-}" in \
		""|[1-9]|[1-5][0-9]|60) ;; \
		*) echo "pr-preflight: HEAVY_ADMIT_WAIT must be a whole number of minutes from 1 to 60" >&2; exit 2 ;; \
	esac; \
	sh scripts/check_primary_clone_clean.sh report; \
	PREFLIGHT_BASE="$${PR_LANDING_BASE:-origin/develop}"; \
	case "$${PR_LANDING_BASE:-}" in \
		"") git fetch origin develop --quiet ;; \
		develop|release/*) git fetch origin "$${PR_LANDING_BASE:-}" --quiet; PREFLIGHT_BASE="origin/$${PR_LANDING_BASE:-}" ;; \
	esac; \
	PY_LIST=$$(mktemp); \
	TEST_LIST=$$(mktemp); \
	LINUX_LIST=$$(mktemp); \
	GUARD_LIST=$$(mktemp); \
	LINT_LIST=$$(mktemp); \
	STAGE=$$(mktemp); \
	ALLOW=$$(mktemp); \
	trap 'RC=$$?; python3 scripts/preflight_receipt.py finalize --stage "$$STAGE" --exit-status "$$RC" --checkout-fd 3 --allowlist "$$ALLOW" || true; rm -f "$$PY_LIST" "$$TEST_LIST" "$$LINUX_LIST" "$$GUARD_LIST" "$$LINT_LIST" "$$STAGE" "$$ALLOW"; exit "$$RC"' EXIT; \
	git show HEAD:.github/preflight-known-failures.json > "$$ALLOW" 2>/dev/null || rm -f "$$ALLOW"; \
	python3 scripts/preflight_receipt.py begin --stage "$$STAGE" --base-ref "$$PREFLIGHT_BASE"; \
	RECORD="python3 scripts/preflight_receipt.py step --stage $$STAGE --allowlist $$ALLOW"; \
	NOTE="python3 scripts/preflight_receipt.py note --stage $$STAGE"; \
	$$RECORD --name changelog-check -- $(MAKE) -s changelog-check; \
	uv run -- python _project/scripts/preflight_targets.py python --base-ref "$$PREFLIGHT_BASE" > "$$PY_LIST"; \
	uv run -- python _project/scripts/preflight_targets.py tests --base-ref "$$PREFLIGHT_BASE" > "$$TEST_LIST"; \
	uv run -- python _project/scripts/preflight_targets.py guards --base-ref "$$PREFLIGHT_BASE" > "$$GUARD_LIST"; \
	$$NOTE python_files="$$(grep -c . "$$PY_LIST" || true)"; \
	$$NOTE test_files="$$(grep -c . "$$TEST_LIST" || true)"; \
	if [ -s "$$PY_LIST" ]; then \
		echo "==> ruff (changed Python files)"; \
		$$RECORD --name ruff-check -- uv run -- ruff check --force-exclude $$(cat "$$PY_LIST"); \
		$$RECORD --name ruff-format -- uv run -- ruff format --check --force-exclude $$(cat "$$PY_LIST"); \
	else \
		echo "No Python files changed; skipping ruff."; \
	fi; \
	uv run -- python _project/scripts/preflight_targets.py lint --base-ref "$$PREFLIGHT_BASE" > "$$LINT_LIST"; \
	for STEP in $$(cat "$$LINT_LIST"); do \
		case "$$STEP" in \
			lint-imports) echo "==> lint-imports (layering contracts)"; $$RECORD --name lint-imports -- $(MAKE) -s lint-imports ;; \
			typecheck) \
				TY_FILES=$$(uv run -- python _project/scripts/preflight_targets.py typecheck-files --base-ref "$$PREFLIGHT_BASE"); \
				echo "==> ty (changed benchbox/ and tests/ files; the whole project when only deletions)"; \
				$$RECORD --name typecheck -- uv run -- python -m scripts.typecheck $$TY_FILES ;; \
			lint-markers) \
				MARKER_FILES=$$(uv run -- python _project/scripts/preflight_targets.py marker-files --base-ref "$$PREFLIGHT_BASE"); \
				echo "==> lint-markers (changed test modules)"; \
				$$RECORD --name lint-markers --ok-codes 0,5 -- uv run -- python -m pytest --collect-only -q -n 0 -p no:warnings --assert=plain -p tests.utilities.marker_manifest $$MARKER_FILES || [ "$$?" -eq 5 ] ;; \
			lint-markers-strategy) echo "==> lint-markers (tree-wide marker strategy)"; $$RECORD --name lint-markers-strategy -- uv run -- python -m pytest tests/unit/test_marker_strategy.py -q -n 0 ;; \
			added-test-usefulness) echo "==> added or modified tests (assertion-free or tautological bodies)"; $$RECORD --name added-test-usefulness -- uv run -- python scripts/check_added_test_usefulness.py --base-ref "$$PREFLIGHT_BASE" ;; \
			*) echo "pr-preflight: unknown lint step $$STEP" >&2; exit 2 ;; \
		esac; \
	done; \
	for GUARD in $$(cat "$$GUARD_LIST"); do \
		echo "==> guard: $$GUARD"; \
		case "$$GUARD" in \
			docs-reference-inventory) $$RECORD --name docs-reference-inventory -- $(MAKE) -s docs-reference-inventory-check ;; \
			project-references) $$RECORD --name project-references -- uv run -- python _project/scripts/check_project_references.py ;; \
			docs-ownership) $$RECORD --name docs-ownership -- uv run -- python scripts/check_docs_ownership.py ;; \
			*) echo "pr-preflight: unknown guard $$GUARD" >&2; exit 2 ;; \
		esac; \
	done; \
	if [ ! -s "$$TEST_LIST" ]; then \
		echo "No test files map to the changed paths; CI runs the fast lane."; \
		exit 0; \
	fi; \
	echo "==> tests for changed files: $$(python3 scripts/preflight_receipt.py tests --stage "$$STAGE" --list "$$TEST_LIST")"; \
	$$RECORD --name theseus-prefetch -- uv run -- python -m _project.scripts.theseus_prefetch; \
	STATUS=0; \
	$$RECORD --name pytest --ok-codes 0,5 -- env $$(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/-u \1/p') uv run -- python -m benchbox.utils.host_lock run --phase preflight-pytest --gate pr-preflight --admit --guard $${HEAVY_ADMIT_WAIT:+--admit-wait-minutes "$$HEAVY_ADMIT_WAIT"} -- python -m pytest -q -n 0 -rs --tb=short --ff $$(cat "$$TEST_LIST") || STATUS=$$?; \
	if [ "$$STATUS" -eq 5 ]; then echo "Mapped tests are all deselected by the default markers."; STATUS=0; fi; \
	if [ "$$STATUS" -eq 0 ]; then \
		uv run -- python _project/scripts/preflight_targets.py linux --base-ref "$$PREFLIGHT_BASE" > "$$LINUX_LIST"; \
		$$NOTE linux_files="$$(grep -c . "$$LINUX_LIST" || true)"; \
		if [ -s "$$LINUX_LIST" ]; then \
			echo "==> Linux run (change touches platform-branching code or platform skips)"; \
			$$RECORD --name linux-pytest -- bash scripts/linux_preflight_pytest.sh "$$LINUX_LIST" || STATUS=$$?; \
		fi; \
	fi; \
	exit "$$STATUS"

.PHONY: pr-preflight-fast-tests
pr-preflight-fast-tests:
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-preflight-fast-tests) set -eu; \
	if [ -n "$(PATH_DECISION)" ] || [ -n "$(PATH_LISTS)" ]; then \
		[ -n "$(PATH_DECISION)" ] && [ -f "$(PATH_DECISION)" ] || { echo "PATH_DECISION is required" >&2; exit 2; }; \
		[ -n "$(PATH_LISTS)" ] && [ -d "$(PATH_LISTS)" ] || { echo "PATH_LISTS is required" >&2; exit 2; }; \
		DECISION="$(PATH_DECISION)"; \
		LISTS="$(PATH_LISTS)"; \
	else \
		DECISION=$$(mktemp); \
		LISTS=$$(mktemp -d); \
		trap 'rm -f "$$DECISION"; rm -rf "$$LISTS"' EXIT; \
		git fetch origin develop --quiet; \
		uv run -- python scripts/path_filter_decision.py --base-ref origin/develop --json-out "$$DECISION" --lists-dir "$$LISTS" >/dev/null; \
	fi; \
	$(MAKE) -s pr-content-guard PATH_LISTS="$$LISTS"; \
	if uv run -- python scripts/path_filter_decision.py --json-in "$$DECISION" --check needs-code-ci >/dev/null; then \
		echo "==> fast tests (CI marker selection; coverage remains CI-only)"; \
		uv run -- python -m pytest -m "fast and not (slow or stress or resource_heavy or live_integration)" --tb=short --timeout=120 -q; \
	else \
		echo "No code changes detected; skipping fast tests."; \
	fi
pr-preflight-fast-tests: override PATH_DECISION := $(call shell_escape,$(value PATH_DECISION))
pr-preflight-fast-tests: override PATH_LISTS := $(call shell_escape,$(value PATH_LISTS))

LANDING_REPO = $(call shell_quote,$(or $(REPO),BenchBox-dev/benchbox))
LANDING_BRANCH = $(if $(BRANCH),$(call shell_quote,$(BRANCH)),"$$(git branch --show-current)")
LANDING_REQUIRE_PR = case $(call shell_quote,$(PR)) in ""|*[!0-9]*) echo "PR is required and must be a number" >&2; exit 2 ;; esac

pr-landing-start:
	uv run -- python scripts/pr_landing.py --repo $(LANDING_REPO) \
		--worktree . --branch $(LANDING_BRANCH) \
		$(if $(WORKTREE_ID),--worktree-id $(call shell_quote,$(WORKTREE_ID)),) start

pr-landing-withdraw:
	@$(LANDING_REQUIRE_PR); \
	uv run -- python scripts/pr_landing.py --repo $(LANDING_REPO) \
		--worktree . --branch $(LANDING_BRANCH) \
		$(if $(WORKTREE_ID),--worktree-id $(call shell_quote,$(WORKTREE_ID)),) \
		$(if $(PR_NODE_ID),--pr-node-id $(call shell_quote,$(PR_NODE_ID)),) withdraw --pr $(call shell_quote,$(PR)) \
		$(if $(HEAD),--expected-head $(call shell_quote,$(HEAD)),)

pr-landing-ready:
	@set -eu; \
	$(LANDING_REQUIRE_PR); \
	[ -n $(call shell_quote,$(HEAD)) ] || { echo "HEAD is required" >&2; exit 2; }; \
	[ -n $(call shell_quote,$(EVIDENCE)) ] || { echo "EVIDENCE is required" >&2; exit 2; }; \
	$(if $(ARM),uv run -- python scripts/trunk_revert.py arm-gate --pr $(call shell_quote,$(PR)) --repo $(LANDING_REPO); ,)\
	uv run -- python scripts/pr_landing.py --repo $(LANDING_REPO) \
		--worktree . --branch $(LANDING_BRANCH) \
		$(if $(WORKTREE_ID),--worktree-id $(call shell_quote,$(WORKTREE_ID)),) \
		$(if $(PR_NODE_ID),--pr-node-id $(call shell_quote,$(PR_NODE_ID)),) ready --pr $(call shell_quote,$(PR)) \
		--expected-head $(call shell_quote,$(HEAD)) --evidence-json $(call shell_quote,$(EVIDENCE)) \
		$(if $(ARM),--arm,) $(if $(BATCH),--require-batch,)

pr-followup-resume:
	@[ -n "$${KEY:-}" ] || { echo "KEY is required" >&2; exit 2; }; \
	uv run -- python scripts/pr_landing.py --worktree . followup-resume --key "$${KEY:-}"

.PHONY: pr-content-guard
pr-content-guard:
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-content-guard) set -eu; \
	[ -n "$${PATH_LISTS:-}" ] || { echo "PATH_LISTS is required"; exit 2; }; \
	EXISTING=$$(mktemp); \
	trap 'rm -f "$$EXISTING"' EXIT; \
	$(MAKE) artifact-hygiene; \
	if [ -s "$${PATH_LISTS:-}/yaml.txt" ]; then \
		: > "$$EXISTING"; \
		while IFS= read -r path; do \
			if [ -e "$$path" ]; then printf '%s\n' "$$path" >> "$$EXISTING"; else echo "Skipping deleted YAML path: $$path"; fi; \
		done < "$${PATH_LISTS:-}/yaml.txt"; \
		if [ -s "$$EXISTING" ]; then uv run -- pre-commit run check-yaml --files $$(cat "$$EXISTING"); else echo "No existing YAML content paths to lint."; fi; \
	else \
		echo "No YAML content paths changed."; \
	fi; \
	if [ -s "$${PATH_LISTS:-}/markdown.txt" ]; then \
		: > "$$EXISTING"; \
		while IFS= read -r path; do \
			if [ -e "$$path" ]; then printf '%s\n' "$$path" >> "$$EXISTING"; else echo "Skipping deleted markdown path: $$path"; fi; \
		done < "$${PATH_LISTS:-}/markdown.txt"; \
		if [ -s "$$EXISTING" ]; then uv run -- pre-commit run markdownlint --files $$(cat "$$EXISTING"); else echo "No existing markdown content paths to lint."; fi; \
	else \
		echo "No markdown content paths changed."; \
	fi; \
	if [ -s "$${PATH_LISTS:-}/docs.txt" ]; then \
		$(MAKE) docs-validate; \
	else \
		echo "No docs paths changed."; \
	fi

PR_OPEN_TITLE_IGNORED := $(if $(value PR_OPEN_TITLE),$(if $(value TITLE),,1))
PR_OPEN_BODY_IGNORED := $(if $(value PR_BODY_FILE),,$(firstword $(foreach name,BODY_FILE BODY PR_BODY PR_OPEN_BODY_FILE,$(if $(value $(name)),$(name)))))

.PHONY: pr-open
pr-open: override TITLE := $(value TITLE)
pr-open: export PR_OPEN_TITLE := $(TITLE)
pr-open: override PR_BODY_FILE := $(value PR_BODY_FILE)
pr-open: export PR_OPEN_BODY_FILE := $(PR_BODY_FILE)
pr-open: override DRAFT := $(value DRAFT)
pr-open: export PR_OPEN_DRAFT := $(DRAFT)
pr-open: override PARENT := $(value PARENT)
pr-open: export PR_OPEN_PARENT := $(PARENT)
pr-open: override BASE := $(value BASE)
pr-open: export PR_OPEN_BASE := $(BASE)
pr-open: override REBUTTALS_FILE := $(value REBUTTALS_FILE)
pr-open: export PR_OPEN_REBUTTALS := $(REBUTTALS_FILE)
pr-open: override ADJUDICATE := $(value ADJUDICATE)
pr-open: export PR_OPEN_ADJUDICATE := $(ADJUDICATE)
pr-open: override CREATE_ONLY := $(value CREATE_ONLY)
pr-open: export PR_OPEN_CREATE_ONLY := $(CREATE_ONLY)
pr-open:
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-open) set -eu; \
	ROLE=$$(git config --worktree --get benchbox.batch.role 2>/dev/null || true); \
	if [ "$$ROLE" = member ]; then \
		echo "Refusing: this is a batch member worktree. Members never open pull requests; the leader lands the member with batch-land and opens the final PR." >&2; \
		exit 1; \
	fi; \
	case "$$PR_OPEN_DRAFT" in \
		""|0) ;; \
		1) if [ "$${READY:-}" = 1 ] || [ -n "$${EVIDENCE:-}" ]; then \
			echo "DRAFT=1 cannot be combined with READY=1 or EVIDENCE." >&2; exit 2; \
		fi ;; \
		*) echo "DRAFT must be 0 or 1." >&2; exit 2 ;; \
	esac; \
	case "$$PR_OPEN_CREATE_ONLY" in \
		""|0|1) ;; \
		*) echo "CREATE_ONLY must be 0 or 1." >&2; exit 2 ;; \
	esac; \
	if [ -n "$(PR_OPEN_TITLE_IGNORED)" ]; then \
		echo "Refusing: PR_OPEN_TITLE is set in the environment but pr-open reads TITLE and would ignore it; pass TITLE=<title> instead." >&2; \
		exit 2; \
	fi; \
	if [ -n "$(PR_OPEN_BODY_IGNORED)" ]; then \
		echo "Refusing: $(PR_OPEN_BODY_IGNORED) is set but pr-open reads PR_BODY_FILE and would ignore it; pass PR_BODY_FILE=<path> instead." >&2; \
		exit 2; \
	fi; \
	$(MAKE) -s agent-write-preflight; \
	CURRENT=$$(git branch --show-current); \
	case "$$CURRENT" in \
		develop|main|release) echo "Refusing to open PR from $$CURRENT — switch to a feature branch."; exit 1 ;; \
	esac; \
	BASE_BRANCH=$$(uv run -- python scripts/pr_base.py "$$PR_OPEN_BASE") || { echo "Refusing to open PR: BASE must be develop or a release/X.Y.x maintenance line." >&2; exit 2; }; \
	BASE_REMOTE="origin/$$BASE_BRANCH"; \
	if [ "$$BASE_BRANCH" != develop ] && [ -n "$${EVIDENCE:-}" ]; then \
		echo "Refusing to open PR: the readiness evidence transaction arms only pull requests into develop; open the PR into $$BASE_BRANCH without EVIDENCE and arm it with make pr-arm BASE=$$BASE_BRANCH." >&2; \
		exit 2; \
	fi; \
	if [ -n "$$PR_OPEN_BODY_FILE" ] && [ ! -f "$$PR_OPEN_BODY_FILE" ]; then \
		echo "PR_BODY_FILE does not exist: $$PR_OPEN_BODY_FILE" >&2; \
		exit 1; \
	fi; \
	REPOSITORY="$${REPO:-BenchBox-dev/benchbox}"; \
	case "$$REPOSITORY" in \
		*/*/*|/*|*/|"") echo "REPO must be a GitHub owner/name identity" >&2; exit 2 ;; \
		*/*) ;; \
		*) echo "REPO must be a GitHub owner/name identity" >&2; exit 2 ;; \
	esac; \
	ORIGIN_URL=$$(git remote get-url --push origin) || { echo "Could not resolve the origin remote" >&2; exit 1; }; \
	case "$$ORIGIN_URL" in \
		git@github.com:*) ORIGIN_REPOSITORY="$${ORIGIN_URL#git@github.com:}" ;; \
		ssh://git@github.com/*) ORIGIN_REPOSITORY="$${ORIGIN_URL#ssh://git@github.com/}" ;; \
		https://github.com/*) ORIGIN_REPOSITORY="$${ORIGIN_URL#https://github.com/}" ;; \
		*) echo "origin remote is not a supported GitHub URL or SSH form" >&2; exit 1 ;; \
	esac; \
	ORIGIN_REPOSITORY="$${ORIGIN_REPOSITORY%.git}"; \
	ORIGIN_REPOSITORY="$${ORIGIN_REPOSITORY%/}"; \
	ORIGIN_OWNER="$${ORIGIN_REPOSITORY%%/*}"; \
	case "$$ORIGIN_REPOSITORY" in \
		*/*/*|/*|*/|"") echo "origin remote is not a GitHub owner/name identity" >&2; exit 1 ;; \
		*/*) ;; \
		*) echo "origin remote is not a GitHub owner/name identity" >&2; exit 1 ;; \
	esac; \
	HEAD_SPEC="$$CURRENT"; \
	ORIGIN_REPOSITORY_KEY=$$(printf '%s' "$$ORIGIN_REPOSITORY" | tr 'A-Z' 'a-z'); \
	TARGET_REPOSITORY_KEY=$$(printf '%s' "$$REPOSITORY" | tr 'A-Z' 'a-z'); \
	if [ "$$ORIGIN_REPOSITORY_KEY" != "$$TARGET_REPOSITORY_KEY" ]; then \
		HEAD_SPEC="$$ORIGIN_OWNER:$$CURRENT"; \
	fi; \
	git fetch origin "$$BASE_BRANCH" --quiet; \
	STACK_BASE="$$BASE_REMOTE"; \
	PARENT_ARGS=; \
	if [ -n "$$PR_OPEN_PARENT" ]; then \
		uv run -- python scripts/pr_open_rest.py --repo "$$REPOSITORY" --head-owner "$$ORIGIN_OWNER" --branch "$$CURRENT" \
			--head-spec "$$HEAD_SPEC" --base "$$BASE_BRANCH" --parent "$$PR_OPEN_PARENT" --verify-parent || { echo "Refusing to open PR: PARENT is not a valid stack parent." >&2; exit 1; }; \
		git fetch origin "+refs/heads/$$PR_OPEN_PARENT:refs/remotes/origin/$$PR_OPEN_PARENT" --quiet || { echo "Refusing to open PR: cannot fetch the parent branch $$PR_OPEN_PARENT." >&2; exit 1; }; \
		STACK_BASE="origin/$$PR_OPEN_PARENT"; \
		PARENT_ARGS="--parent $$PR_OPEN_PARENT"; \
		git merge-base --is-ancestor "$$STACK_BASE" HEAD || { echo "Refusing to open PR: HEAD does not contain $$STACK_BASE. Rebase onto the parent first." >&2; exit 1; }; \
	elif ! git merge-base --is-ancestor "$$BASE_REMOTE" HEAD; then \
		AMENDED=$$(git log --format='%h %s' "$$BASE_REMOTE"..HEAD | grep -E '\(#[0-9]+\)$$' | sed -n 1p || true); \
		if ! git merge-tree --write-tree "$$BASE_REMOTE" HEAD >/dev/null 2>&1; then \
			if [ -n "$$AMENDED" ]; then \
				echo "Refusing to open PR: HEAD conflicts with $$BASE_REMOTE, and the branch carries a $$BASE_BRANCH squash commit that is not on $$BASE_REMOTE ($$AMENDED). It was most likely rewritten by git commit --amend, for example after a hook rejected a commit. Find the original commit with git reflog, restore the branch from it, and commit the fix as a new commit; or recreate the branch from $$BASE_REMOTE and re-apply only your own commits." >&2; \
			else \
				echo "Refusing to open PR: HEAD conflicts with $$BASE_REMOTE. Resolve the conflict first; no refresh merge is attempted." >&2; \
			fi; \
			exit 1; \
		fi; \
	fi; \
	CL_TITLE="$$PR_OPEN_TITLE"; \
	if [ -z "$$CL_TITLE" ]; then CL_TITLE=$$(git log --reverse --format=%s "$$STACK_BASE"..HEAD | sed -n 1p); fi; \
	CL_DIR=$$(mktemp -d); \
	git diff --name-only --diff-filter=ACDMRT "$$STACK_BASE"...HEAD > "$$CL_DIR/changed.txt"; \
	git diff --name-only --diff-filter=A "$$STACK_BASE"...HEAD > "$$CL_DIR/added.txt"; \
	uv run -- python scripts/changelog_fragments.py required --title "$$CL_TITLE" --changed-files-from "$$CL_DIR/changed.txt" --added-files-from "$$CL_DIR/added.txt" --release-base-sha "$$(git rev-parse "$$BASE_REMOTE")" || { rm -rf "$$CL_DIR"; echo "Refusing to open PR: add a changelog fragment (make changelog-entry) or fix the title." >&2; exit 1; }; \
	rm -rf "$$CL_DIR"; \
	REVIEWED=$$(git rev-parse HEAD); \
	ALLOW_FILE=$$(mktemp); \
	trap 'rm -f "$$ALLOW_FILE"' EXIT; \
	git show "$$REVIEWED:.github/preflight-known-failures.json" > "$$ALLOW_FILE" 2>/dev/null || rm -f "$$ALLOW_FILE"; \
	python3 scripts/preflight_receipt.py verify --head "$$REVIEWED" --allowlist "$$ALLOW_FILE" --base-ref "$$STACK_BASE" || { echo "Refusing to open PR: no passing preflight receipt matches the tree being pushed. Nothing was pushed." >&2; exit 1; }; \
	TRUNK_MODE=$$(uv run -- python scripts/trunk_revert.py gate --branch "$$CURRENT" --repo "$$REPOSITORY"); \
	DRAFT_FLAG=; \
	if [ "$$TRUNK_MODE" = "draft" ] || [ -n "$$PR_OPEN_PARENT" ] || [ "$$PR_OPEN_DRAFT" = 1 ]; then DRAFT_FLAG=--draft; fi; \
	RECORD_FILE=$$(mktemp); \
	UNAVAILABLE_FILE=$$(mktemp); \
	trap 'rm -f "$$RECORD_FILE" "$$UNAVAILABLE_FILE" "$$ALLOW_FILE"' EXIT; \
	if [ "$${BENCHBOX_CODEX_VPN:-}" = 1 ]; then $(MAKE) -s cloud-gateway ACTION=up; fi; \
	LOCAL_STATUS=0; \
	python3 scripts/local_review.py --policy .github/review.yml --base-ref "$$STACK_BASE" --trusted-ref "$$BASE_REMOTE" --head "$$REVIEWED" --rebuttals "$$PR_OPEN_REBUTTALS" --adjudicate "$$PR_OPEN_ADJUDICATE" --record-out "$$RECORD_FILE" --unavailable-out "$$UNAVAILABLE_FILE" || LOCAL_STATUS=$$?; \
	UNAVAILABLE_CAUSE=; \
	if [ "$$LOCAL_STATUS" != 0 ]; then \
		if [ "$$LOCAL_STATUS" = 2 ]; then UNAVAILABLE_CAUSE=$$(sed -n 's/^availability: //p' "$$UNAVAILABLE_FILE" | sed -n 1p); fi; \
		if [ -z "$$UNAVAILABLE_CAUSE" ]; then echo "Refusing to open PR: the local review did not clear this head. Nothing was pushed." >&2; exit 1; fi; \
		LOOKUP_GUIDANCE=$$(uv run -- python scripts/gh_transient.py "$$UNAVAILABLE_CAUSE" || true); \
		if [ -n "$$LOOKUP_GUIDANCE" ]; then echo "Refusing to open PR: the local review could not look up the pull request. $$LOOKUP_GUIDANCE" >&2; exit 1; fi; \
		echo "The local review is unavailable ($$UNAVAILABLE_CAUSE); opening as a draft. The hosted review decides." >&2; \
		DRAFT_FLAG=--draft; \
	fi; \
	$(MAKE) -s pr-conflict-scan BRANCH="$$CURRENT" REPO="$$REPOSITORY" BASE="$$BASE_BRANCH" || true; \
	CREATE_ONLY_FLAG=; \
	if [ "$$PR_OPEN_CREATE_ONLY" = 1 ]; then \
		CREATE_ONLY_FLAG=--create-only; \
		uv run -- python scripts/pr_open_rest.py --repo "$$REPOSITORY" --head-owner "$$ORIGIN_OWNER" --branch "$$CURRENT" \
			--head-spec "$$HEAD_SPEC" --check-create-only || { echo "Refusing to open PR: CREATE_ONLY=1 did not clear this branch. Nothing was pushed." >&2; exit 1; }; \
	fi; \
	git push origin "$$REVIEWED:refs/heads/$$CURRENT" || { echo "Push failed for $$CURRENT — aborting before opening a PR (remote branch may be stale)." >&2; exit 1; }; \
	git branch --set-upstream-to="origin/$$CURRENT" "$$CURRENT" >/dev/null 2>&1 || true; \
	PUBLISHED=$$(uv run -- python scripts/pr_open_rest.py --repo "$$REPOSITORY" --head-owner "$$ORIGIN_OWNER" \
		--branch "$$CURRENT" --head-spec "$$HEAD_SPEC" --base "$$BASE_BRANCH" --title "$$PR_OPEN_TITLE" --body-file "$$PR_OPEN_BODY_FILE" --record-file "$$RECORD_FILE" $${UNAVAILABLE_CAUSE:+--local-review-unavailable "$$UNAVAILABLE_CAUSE"} $$DRAFT_FLAG $$CREATE_ONLY_FLAG $$PARENT_ARGS); \
	PR_STATUS="$${PUBLISHED%% *}"; \
	PR_NUMBER="$${PUBLISHED#* }"; \
	URL="$${PR_NUMBER#* }"; \
	PR_NUMBER="$${PR_NUMBER%% *}"; \
	REUSED_PR=0; \
	if [ "$$PR_STATUS" = "reused" ]; then \
		REUSED_PR=1; \
		echo "Reusing existing PR: $$URL"; \
	fi; \
	echo "$$URL" && \
	if [ -n "$$UNAVAILABLE_CAUSE" ]; then \
		echo "The local review was unavailable ($$UNAVAILABLE_CAUSE), so this PR is not armed and the hosted review-verdict decides. Mark it ready and arm it only after review-gate passes for this head."; \
	elif [ "$$TRUNK_MODE" = "draft" ] && [ "$$REUSED_PR" != "1" ]; then \
		echo "Opened as a draft because develop is red: mark it ready and arm it only after the owner authorizes this head (see docs/agent/merge-authority.md), or after develop is green."; \
	elif [ "$$PR_OPEN_DRAFT" = 1 ]; then \
		if [ "$$REUSED_PR" = 1 ]; then echo "DRAFT=1 only affects new pull requests. The existing PR's draft state is unchanged."; \
		else echo "Opened as a draft. Auto-merge is off."; fi; \
	elif [ "$${READY:-}" != "1" ]; then \
		echo "Next: make pr-arm once the review fixes are pushed; auto-merge merges it when the required checks pass."; \
	elif [ -n "$${EVIDENCE:-}" ]; then \
		if [ "$$REUSED_PR" != "1" ]; then \
			echo "READY=1 with EVIDENCE applies to a reused PR, so this new PR is not armed."; \
			echo "Arm it after review with make pr-arm, or with the evidence transaction: make pr-ready REPO=\"$$REPOSITORY\" URL=\"$$URL\" HEAD=\"$$REVIEWED\" EVIDENCE=\"<readiness-evidence.json>\""; \
		else \
			$(MAKE) -s pr-ready REPO="$$REPOSITORY" URL="$$URL" HEAD="$$REVIEWED" EVIDENCE="$${EVIDENCE:-}" $(if $(BATCH),BATCH=1,); \
		fi; \
	else \
		$(MAKE) -s pr-arm PR="$$PR_NUMBER" REPO="$$REPOSITORY" HEAD="$$REVIEWED" BASE="$$BASE_BRANCH" $(if $(BATCH),BATCH=1,); \
	fi

.PHONY: pr-arm-auto-merge
pr-arm-auto-merge:
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-arm-auto-merge) set -eu; \
	[ -n "$${EVIDENCE:-}" ] || { echo "EVIDENCE is required; use pr-landing-ready with exact readiness evidence" >&2; exit 2; }; \
	REPOSITORY="$${REPO:-BenchBox-dev/benchbox}"; \
	CURRENT=$$(git branch --show-current); \
	PR_NUMBER="$${PR_LANDING_PR:-}"; \
	if [ -n "$${URL:-}" ]; then \
		if [ -n "$$PR_NUMBER" ]; then echo "PR and URL are mutually exclusive" >&2; exit 2; fi; \
		PR_NUMBER=$$(gh pr view --repo "$$REPOSITORY" "$${URL:-}" --json number --jq '.number') || { echo "Could not resolve URL to a PR in $$REPOSITORY" >&2; exit 1; }; \
	fi; \
	case "$$PR_NUMBER" in *[!0-9]*) echo "PR must resolve to a positive number" >&2; exit 2 ;; esac; \
	if [ -n "$$PR_NUMBER" ] && [ "$$PR_NUMBER" -le 0 ]; then echo "PR must resolve to a positive number" >&2; exit 2; fi; \
	[ -n "$$PR_NUMBER" ] || { echo "PR or URL is required" >&2; exit 2; }; \
	EXPECTED_HEAD="$${HEAD:-}"; \
	if [ -z "$$EXPECTED_HEAD" ]; then EXPECTED_HEAD=$$(git rev-parse HEAD); fi; \
	$(MAKE) -s pr-landing-ready REPO="$$REPOSITORY" PR="$$PR_NUMBER" HEAD="$$EXPECTED_HEAD" \
		EVIDENCE="$${EVIDENCE:-}" $(if $(BATCH),BATCH=1,) ARM=1

PR_ARM_PR_SET := $(if $(filter undefined,$(origin PR)),,1)
PR_ARM_HEAD_SET := $(if $(filter undefined,$(origin HEAD)),,1)
PR_ARM_REPO_SET := $(if $(filter undefined,$(origin REPO)),,1)
PR_ARM_WAIT_SET := $(if $(filter undefined,$(origin WAIT)),,1)

.PHONY: pr-rerun
pr-rerun: override PR := $(value PR)
pr-rerun: override REPO := $(value REPO)
pr-rerun: export PR_RERUN_PR := $(PR)
pr-rerun: export PR_RERUN_REPO := $(or $(REPO),BenchBox-dev/benchbox)
pr-rerun:
	@uv run -- python scripts/pr_rerun.py

.PHONY: pr-arm
pr-arm: override PR := $(value PR)
pr-arm: override HEAD := $(value HEAD)
pr-arm: override REPO := $(value REPO)
pr-arm: override WAIT := $(value WAIT)
pr-arm: override BASE := $(value BASE)
pr-arm: export PR_ARM_PR := $(PR)
pr-arm: export PR_ARM_PR_SET := $(PR_ARM_PR_SET)
pr-arm: export PR_ARM_HEAD := $(HEAD)
pr-arm: export PR_ARM_HEAD_SET := $(PR_ARM_HEAD_SET)
pr-arm: export PR_ARM_REPO := $(REPO)
pr-arm: export PR_ARM_REPO_SET := $(PR_ARM_REPO_SET)
pr-arm: export PR_ARM_WAIT := $(WAIT)
pr-arm: export PR_ARM_WAIT_SET := $(PR_ARM_WAIT_SET)
pr-arm: export PR_ARM_REQUIRE_BATCH := $(if $(BATCH),1,0)
pr-arm: export PR_ARM_BASE := $(BASE)
pr-arm:
	@set -eu; \
	if [ -n "$${PR_ARM_PR:-}" ]; then \
		uv run -- python scripts/trunk_revert.py arm-gate --pr "$$PR_ARM_PR" --repo "$${PR_ARM_REPO:-BenchBox-dev/benchbox}"; \
	else \
		uv run -- python scripts/trunk_revert.py arm-gate --branch "$$(git branch --show-current)" --repo "$${PR_ARM_REPO:-BenchBox-dev/benchbox}"; \
	fi; \
	uv run -- python scripts/pr_arm.py

REMOTE_CLOSEOUT_TARGETS := pr-arm-remote pr-landing-remote
REMOTE_CLOSEOUT_VARIABLES := PR HEAD REPO BRANCH ITEM RECORD BUILDER_HEAD OWNER_EXPLAINED MODEL REVIEWER DRY_RUN RESUME ACTION
.PHONY: $(REMOTE_CLOSEOUT_TARGETS)
$(foreach name,$(REMOTE_CLOSEOUT_VARIABLES),$(eval $(REMOTE_CLOSEOUT_TARGETS): override $(name) := $$(value $(name))))
$(foreach name,$(REMOTE_CLOSEOUT_VARIABLES),$(eval $(REMOTE_CLOSEOUT_TARGETS): export REMOTE_CLOSEOUT_$(name) = $$(value $(name))))
$(REMOTE_CLOSEOUT_TARGETS): export PYTHONDONTWRITEBYTECODE := 1
REMOTE_ARM_GATE = if [ -n "$${REMOTE_CLOSEOUT_PR:-}" ]; then \
		uv run --no-project -- python scripts/trunk_revert.py arm-gate --pr "$$REMOTE_CLOSEOUT_PR" --repo "$${REMOTE_CLOSEOUT_REPO:-BenchBox-dev/benchbox}"; \
	else \
		uv run --no-project -- python scripts/trunk_revert.py arm-gate --branch "$${REMOTE_CLOSEOUT_BRANCH:-$$(git branch --show-current)}" --repo "$${REMOTE_CLOSEOUT_REPO:-BenchBox-dev/benchbox}"; \
	fi
pr-arm-remote:
	@set -eu; $(REMOTE_ARM_GATE); \
	uv run --no-project -- python scripts/remote_closeout.py arm
pr-landing-remote:
	@set -eu; case "$$REMOTE_CLOSEOUT_ACTION" in \
		bind|record|manifest|withdraw) uv run --no-project -- python scripts/remote_closeout.py "$$REMOTE_CLOSEOUT_ACTION" ;; \
		review) uv run --no-project -- python scripts/remote_review.py ;; \
		ready) $(REMOTE_ARM_GATE); uv run --no-project -- python scripts/remote_closeout.py ready ;; \
		*) echo "pr-landing-remote: ACTION must be bind, record, manifest, review, withdraw or ready" >&2; exit 2 ;; \
	esac

.PHONY: trunk-revert
trunk-revert:
	@$(MAKE) -s agent-write-preflight
	@case "$${PR_LANDING_PR:-}" in ""|*[!0-9]*) echo "PR=<merged PR number> is required" >&2; exit 2 ;; esac
	@uv run -- python scripts/trunk_revert.py revert --pr "$${PR_LANDING_PR:-}" --repo "$${REPO:-BenchBox-dev/benchbox}"

.PHONY: trunk-status
trunk-status: override SHA := $(value SHA)
trunk-status: override REPO := $(value REPO)
trunk-status: override FOR := $(value FOR)
trunk-status: override WAIT := $(value WAIT)
trunk-status: export GH_WAIT_TRUNK_SHA := $(SHA)
trunk-status: export GH_WAIT_FOR := $(FOR)
trunk-status: export GH_WAIT_REPO := $(REPO)
trunk-status: export GH_WAIT_WAIT := $(WAIT)
trunk-status:
	@if [ -n "$${GH_WAIT_FOR:-}" ]; then exec uv run -- python scripts/gh_wait.py; fi; \
	uv run -- python scripts/trunk_revert.py status --repo "$${GH_WAIT_REPO:-BenchBox-dev/benchbox}"

.PHONY: pr-ready
pr-ready:
	@[ -n "$${PR_LANDING_PR:-}" ] || [ -n "$${URL:-}" ] || { echo "PR or URL is required" >&2; exit 2; }
	@[ -n "$${HEAD:-}" ] || { echo "HEAD is required" >&2; exit 2; }
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-ready) if [ -n "$${EVIDENCE:-}" ]; then \
		$(MAKE) -s pr-arm-auto-merge REPO="$${REPO:-BenchBox-dev/benchbox}" PR="$${PR_LANDING_PR:-}" URL="$${URL:-}" HEAD="$${HEAD:-}" EVIDENCE="$${EVIDENCE:-}" $(if $(BATCH),BATCH=1,); \
	elif [ -n "$${URL:-}" ]; then \
		[ -z "$${PR_LANDING_PR:-}" ] || { echo "PR and URL are mutually exclusive" >&2; exit 2; }; \
		REPOSITORY="$${REPO:-BenchBox-dev/benchbox}"; \
		PR_INFO=$$(gh pr view --repo "$$REPOSITORY" "$${URL:-}" --json number,url --jq '"\(.number) \(.url)"') || { echo "Could not resolve URL to a PR in $$REPOSITORY" >&2; exit 1; }; \
		PR_NUMBER="$${PR_INFO%% *}"; PR_URL=$$(printf '%s' "$${PR_INFO#* }" | tr 'A-Z' 'a-z'); \
		WANT=$$(printf '%s' "$$REPOSITORY" | tr 'A-Z' 'a-z'); \
		case "$$PR_URL" in "https://github.com/$$WANT/pull/"*) ;; *) echo "URL names a PR outside $$REPOSITORY; refusing to arm it" >&2; exit 2 ;; esac; \
		$(MAKE) -s pr-arm PR="$$PR_NUMBER" REPO="$$REPOSITORY" HEAD="$${HEAD:-}" $(if $(BATCH),BATCH=1,); \
	else \
		$(MAKE) -s pr-arm PR="$${PR_LANDING_PR:-}" REPO="$${REPO:-BenchBox-dev/benchbox}" HEAD="$${HEAD:-}" $(if $(BATCH),BATCH=1,); \
	fi

.PHONY: shrink-rollup
shrink-rollup:
	@git fetch origin develop --quiet
	@uv run --project _project/scripts -- python _project/scripts/shrink_rollup.py

.PHONY: pr-fanout
pr-fanout:
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-fanout) ROLE=$$(git config --worktree --get benchbox.batch.role 2>/dev/null || true); \
	if [ "$$ROLE" = member ]; then \
		echo "Refusing: this is a batch member worktree. Members never open pull requests; the leader lands the member with batch-land and opens the final PR." >&2; \
		exit 1; \
	fi; \
	MAIN_CLONE=$$(dirname "$$(realpath "$$(git rev-parse --git-common-dir)")"); \
	TMP=$$(mktemp); \
	LOGDIR=$$(mktemp -d); \
	trap 'rm -f "$$TMP"; rm -rf "$$LOGDIR"' EXIT; \
	git worktree list --porcelain | sed -n 's/^worktree //p' | while IFS= read -r wt; do \
		[ "$$(realpath "$$wt")" = "$$MAIN_CLONE" ] && { echo "(skip $$wt: main clone)"; continue; }; \
		[ "$$(git -C "$$wt" config --worktree --get benchbox.batch.role 2>/dev/null || true)" = member ] && { echo "(skip $$wt: batch member)"; continue; }; \
		BR=$$(git -C "$$wt" branch --show-current 2>/dev/null); \
		case "$$BR" in develop|main|release|"") echo "(skip $$wt: branch=$$BR)"; continue ;; esac; \
		IDX=$$(($${IDX:-0} + 1)); \
		printf '%06d|%s\0' "$$IDX" "$$wt" >> "$$TMP"; \
	done; \
	if [ ! -s "$$TMP" ]; then exit 0; fi; \
	xargs -0 -n 1 -P "$${PR_FANOUT_JOBS:-}" sh -c 'logdir="$$1"; record="$$2"; idx="$${record%%|*}"; wt="$${record#*|}"; br=$$(git -C "$$wt" branch --show-current 2>/dev/null); { echo "==> $$wt [$$br]"; ( cd "$$wt" && $(MAKE) -s pr-open ) || { echo "(failed: $$wt)"; exit 1; }; } > "$$logdir/$$idx.log" 2>&1' sh "$$LOGDIR" < "$$TMP"; \
	STATUS=$$?; \
	for log in "$$LOGDIR"/*.log; do [ -e "$$log" ] && cat "$$log"; done; \
	exit $$STATUS

.PHONY: pr-refresh
pr-refresh:
	@$(call PR_LANDING_DRY_RUN_SKIP,pr-refresh) CURRENT=$$(git branch --show-current); \
	case "$$CURRENT" in \
		develop|main|release|"") echo "Refusing to refresh $$CURRENT — switch to a feature branch worktree."; exit 1 ;; \
	esac; \
	git fetch origin develop --quiet && \
	git merge --no-edit origin/develop && \
	$(MAKE) -s pr-open

.PHONY: pr-conflict-scan
pr-conflict-scan:
	@CURRENT="$${PR_LANDING_BRANCH:-}"; \
	[ -n "$$CURRENT" ] || CURRENT=$$(git branch --show-current); \
	scoped=1; mine=$$(mktemp); trap 'rm -f "$$mine"' EXIT; \
	base=$$(git merge-base HEAD "origin/$${PR_LANDING_BASE:-develop}" 2>/dev/null) && git diff --no-renames --name-only "$$base" HEAD > "$$mine" 2>/dev/null || scoped=0; \
	gh api --method GET --paginate "repos/$${REPO:-BenchBox-dev/benchbox}/pulls?base=$${PR_LANDING_BASE:-develop}&state=open&per_page=100" \
		--jq '.[] | "\(.number) \(.head.ref)"' 2>/dev/null | \
	while read num branch; do \
		[ "$$branch" = "$$CURRENT" ] && continue; \
		git fetch origin "$$branch" --quiet 2>/dev/null || continue; \
		git rev-parse --verify --quiet "origin/$$branch^{commit}" >/dev/null || continue; \
		out=$$(git merge-tree --write-tree --name-only HEAD "origin/$$branch" 2>/dev/null); \
		[ $$? -eq 1 ] || continue; \
		files=$$(printf '%s\n' "$$out" | awk -v mine="$$mine" -v scoped="$$scoped" 'BEGIN{while ((getline line < mine) > 0) own[line]=1} NR>1 && NF==0{exit} NR>1 && (scoped==0 || ($$0 in own)){printf "%s%s", sep, $$0; sep=", "}') || \
			files=$$(printf '%s\n' "$$out" | awk 'NR>1 && NF==0{exit} NR>1{printf "%s%s", sep, $$0; sep=", "}'); \
		[ -n "$$files" ] || continue; \
		echo "  ⚠ textual conflict with PR #$$num ($$branch) in $$files — coordinate before landing"; \
	done; true

.PHONY: pr-status
pr-status: override PR := $(value PR)
pr-status: override RUN := $(value RUN)
pr-status: override REPO := $(value REPO)
pr-status: override LINES := $(value LINES)
pr-status: export CI_FAILURES_PR := $(PR)
pr-status: export CI_FAILURES_RUN := $(RUN)
pr-status: export CI_FAILURES_REPO := $(or $(REPO),BenchBox-dev/BenchBox)
pr-status: export CI_FAILURES_LINES := $(LINES)
pr-status: override FOR := $(value FOR)
pr-status: override WAIT := $(value WAIT)
pr-status: export GH_WAIT_PR := $(PR)
pr-status: export GH_WAIT_FOR := $(FOR)
pr-status: export GH_WAIT_REPO := $(REPO)
pr-status: export GH_WAIT_WAIT := $(WAIT)
pr-status:
	@if [ -n "$${GH_WAIT_FOR:-}" ]; then \
		exec uv run -- python scripts/gh_wait.py; \
	fi; \
	if [ -n "$${CI_FAILURES_PR:-}$${CI_FAILURES_RUN:-}" ]; then \
		exec uv run -- python scripts/ci_failures.py; \
	fi; \
	if [ "$${ALL_OPEN:-}" = "1" ] || [ "$${ALL_OPEN:-}" = "true" ] || [ "$${ALL_OPEN:-}" = "yes" ]; then \
		echo "All open develop PRs (bounded to $${PR_STATUS_ALL_OPEN_LIMIT:-}):"; \
		LIMIT="$${PR_STATUS_ALL_OPEN_LIMIT:-}"; \
	else \
		LIMIT="$${PR_STATUS_LIMIT:-}"; \
	fi; \
	gh pr list --base develop --state open --limit "$$LIMIT" --json number,title,headRefName,statusCheckRollup,autoMergeRequest \
		--template '{{range .}}#{{.number}} {{.title}} ({{.headRefName}}){{"\n"}}  auto-merge: {{if .autoMergeRequest}}ON{{else}}OFF{{end}}{{"\n"}}  checks: {{range .statusCheckRollup}}{{.name}}={{.conclusion}} {{end}}{{"\n\n"}}{{end}}'

.PHONY: pr-review-followups-list
pr-review-followups-list:
	@uv run --project _project/scripts -- python _project/scripts/pr_review_followups.py list \
		--base "$${PR_REVIEW_BASE:-}" \
		--limit-prs "$${PR_REVIEW_PR_LIMIT:-}" \
		--max-comments "$${PR_REVIEW_MAX_COMMENTS:-}" \
		$(if $(filter 1 true yes,$(PR_REVIEW_INCLUDE_RESOLVED)),--include-resolved) \
		$(if $(filter 1 true yes,$(PR_REVIEW_INCLUDE_POST_MERGE)),--include-post-merge) \
		$(if $(filter 1 true yes,$(PR_REVIEW_FAIL_ON_PENDING)),--fail-on-pending) \
		$(if $(PR_REVIEW_REPO),--repo "$${PR_REVIEW_REPO:-}") \
		$(if $(PR_REVIEW_SINCE),--since "$${PR_REVIEW_SINCE:-}") \
		$(if $(PR_REVIEW_UNTIL),--until "$${PR_REVIEW_UNTIL:-}")

.PHONY: pr-review-followups
pr-review-followups:
	@uv run --project _project/scripts -- python _project/scripts/pr_review_followups.py run \
		--base "$${PR_REVIEW_BASE:-}" \
		--limit-prs "$${PR_REVIEW_PR_LIMIT:-}" \
		--max-comments "$${PR_REVIEW_MAX_COMMENTS:-}" \
		--executor-sandbox "$${PR_REVIEW_EXECUTOR_SANDBOX:-}" \
		--executor-approval "$${PR_REVIEW_EXECUTOR_APPROVAL:-}" \
		$(if $(PR_REVIEW_REPO),--repo "$${PR_REVIEW_REPO:-}") \
		$(if $(PR_REVIEW_SINCE),--since "$${PR_REVIEW_SINCE:-}") \
		$(if $(PR_REVIEW_UNTIL),--until "$${PR_REVIEW_UNTIL:-}") \
		$(if $(PR_REVIEW_EXECUTOR_MODEL),--executor-model "$${PR_REVIEW_EXECUTOR_MODEL:-}") \
		$(if $(filter 1 true yes,$(PR_REVIEW_INCLUDE_POST_MERGE)),--include-post-merge) \
		$(if $(filter 0 false no,$(PR_REVIEW_REPLY)),--no-reply) \
		$(if $(filter 0 false no,$(PR_REVIEW_SUBMIT)),--no-submit) \
		$(if $(filter 1 true yes,$(PR_REVIEW_RESUME)),--resume)

.PHONY: dev-loop-metrics
dev-loop-metrics:
	uv run -- python _project/scripts/dev_loop_pr_metrics.py --comparison --days "$${DEV_LOOP_METRICS_DAYS:-}" $(DEV_LOOP_METRICS_ARGS)

CI_USAGE_OUTPUT ?= .cache/ci-usage-report/report-$(CI_USAGE_SINCE)_$(CI_USAGE_UNTIL).json

.PHONY: ci-usage-report
ci-usage-report: export CI_USAGE_REPORT_PATH = $(CI_USAGE_OUTPUT)
ci-usage-report:
	@test -n "$${CI_USAGE_SINCE:-}" -a -n "$${CI_USAGE_UNTIL:-}" || { echo "usage: make ci-usage-report CI_USAGE_SINCE=YYYY-MM-DD CI_USAGE_UNTIL=YYYY-MM-DD [CI_USAGE_OUTPUT=path] [CI_USAGE_ARGS=...]"; exit 2; }
	uv run -- python _project/scripts/dev_loop_pr_metrics.py --usage-report --since "$${CI_USAGE_SINCE:-}" --until "$${CI_USAGE_UNTIL:-}" --output "$$CI_USAGE_REPORT_PATH" $(CI_USAGE_ARGS)
