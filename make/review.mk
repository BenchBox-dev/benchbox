.PHONY: review-backoff-reset
review-backoff-reset: export REVIEW_BACKOFF_PR = $(PR)
review-backoff-reset: export REVIEW_BACKOFF_REASON = $(REASON)
review-backoff-reset:
	@test -n "$$REVIEW_BACKOFF_PR" -a -n "$$HEAD" -a -n "$$REVIEW_BACKOFF_REASON" || { echo "Usage: make review-backoff-reset PR=<number> HEAD=<40-character head SHA> REASON='<why>'" >&2; exit 1; }
	python3 scripts/theseus_cli.py run -- reset-backoff --policy .github/review.yml --pr "$$REVIEW_BACKOFF_PR" --head "$$HEAD" --reason "$$REVIEW_BACKOFF_REASON"

.PHONY: omp-candidate-check
omp-candidate-check:
	@test -n "$${VERSION:-}" || { echo "Usage: make omp-candidate-check VERSION=<omp version> [PIN=<file whose omp section names the candidate>] [BINARY=<local omp binary for this platform>]" >&2; exit 1; }
	python3 scripts/theseus_cli.py run -- omp-candidate-check check --version "$$VERSION" --pin "$${PIN:-.github/review.yml}" --omp-config .github/review-omp-config.yml --fixtures tests/fixtures/review_candidates/omp_candidate $${BINARY:+--binary "$$BINARY"}

.PHONY: review-infra
review-infra:
	@case "$$ACTION" in status|setup|rotate) ;; *) echo "Usage: make review-infra ACTION=status|setup|rotate [ONLY=<names>] [APPLY=1 (setup and rotate only)]" >&2; exit 1;; esac
	@case "$$APPLY" in ''|1) ;; *) echo "APPLY must be unset (dry run) or exactly 1 (apply)" >&2; exit 1;; esac
	@if [ "$$APPLY" = 1 ] && [ "$$ACTION" = status ]; then echo "APPLY=1 applies only to ACTION=setup or ACTION=rotate; status is read-only" >&2; exit 1; fi
	python3 scripts/theseus_cli.py run -- infra "$$ACTION" --config .github/review.yml $${ONLY:+--only "$$ONLY"} $${APPLY:+--apply}
