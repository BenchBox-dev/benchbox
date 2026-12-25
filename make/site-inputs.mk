export SITE_INPUTS_OUT ?= site-inputs
.PHONY: site-inputs
site-inputs:
	@uv run -- python scripts/site_inputs.py build --out "$${SITE_INPUTS_OUT:-}" \
		$(if $(SITE_INPUTS_PROFILE),--profile "$${SITE_INPUTS_PROFILE:-}") \
		$(if $(SITE_INPUTS_CORE_SHA),--core-sha "$${SITE_INPUTS_CORE_SHA:-}") \
		$(if $(SITE_INPUTS_PARENT_SHA),--parent-core-sha "$${SITE_INPUTS_PARENT_SHA:-}") \
		$(if $(SITE_INPUTS_PARENT_SOURCE),--parent-source "$${SITE_INPUTS_PARENT_SOURCE:-}") \
		$(if $(SITE_INPUTS_CERTIFIED_BY),--certified-by "$${SITE_INPUTS_CERTIFIED_BY:-}")
	@uv run -- python scripts/site_inputs.py verify "$${SITE_INPUTS_OUT:-}"

export SITE_INPUTS_CANDIDATE ?= candidate6
SITE_INPUTS_CANDIDATE_OUT ?= site-inputs-$(SITE_INPUTS_CANDIDATE)
.PHONY: site-inputs-candidate
site-inputs-candidate: export SITE_INPUTS_CANDIDATE_PATH = $(SITE_INPUTS_CANDIDATE_OUT)
site-inputs-candidate:
	@case "$${SITE_INPUTS_CANDIDATE:-}" in candidate5|candidate6) ;; *) echo "SITE_INPUTS_CANDIDATE must be candidate5 or candidate6" >&2; exit 2;; esac
	@uv run -- python scripts/site_inputs.py build --out "$$SITE_INPUTS_CANDIDATE_PATH" --profile "$${SITE_INPUTS_CANDIDATE:-}" \
		$(if $(SITE_INPUTS_CORE_SHA),--core-sha "$${SITE_INPUTS_CORE_SHA:-}") \
		$(if $(SITE_INPUTS_PARENT_SHA),--parent-core-sha "$${SITE_INPUTS_PARENT_SHA:-}")
	@uv run -- python scripts/site_inputs.py verify "$$SITE_INPUTS_CANDIDATE_PATH"
