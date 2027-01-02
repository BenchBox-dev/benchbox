from __future__ import annotations

import hashlib
import json

import pytest

import benchbox.validation.bundle as bundle_validation
from benchbox.validation.bundle import (
    BUNDLE_BENCHBOX_BUILD_KEY,
    BUNDLE_RUN_TIMESTAMP_KEY,
    BUNDLE_SHA256_KEY,
    DEVELOPMENT_RUNS_REPEATABLE_WITH,
    MANDATORY_VENDOR_PLATFORMS,
    PUBLISHED_BEFORE_VENDOR_RULES,
    REPEATABLE_VERSION_KEY,
    VENDOR_STATUS_EVIDENCE_BACKED,
    VENDOR_STATUS_INCOMPLETE,
    VENDOR_STATUS_NOT_APPLICABLE,
    VENDOR_STATUS_PRE_POLICY,
    bundle_benchbox_build,
    bundle_vendor_publication_status,
    evaluate_vendor_conditions,
    vendor_platform_key,
    vendor_publication_status,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

NOTICE = {"sent_on": "2026-11-01", "reference": "ticket-123"}
COMPLETE = {"plan_tier": "paid", "vendor_notice": NOTICE, "self_run": True, BUNDLE_BENCHBOX_BUILD_KEY: "release"}
POST_CUTOFF = "2026-11-18T00:00:00+00:00"
PRE_CUTOFF = "2026-09-19T21:11:34.793439"
PUBLISHED = {BUNDLE_SHA256_KEY: min(PUBLISHED_BEFORE_VENDOR_RULES)}


def complete(platform: str, **extra):
    return {"platform": platform, **COMPLETE, **extra}


class TestPlatformKey:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Snowflake", "snowflake"),
            ("ClickHouse Cloud", "clickhouse-cloud"),
            ("clickhouse_cloud", "clickhouse-cloud"),
        ],
    )
    def test_normalizes(self, raw, expected):
        assert vendor_platform_key(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Databricks DataFrame", "databricks"),
            ("databricks-df", "databricks"),
            ("Athena Spark", "athena"),
            ("athena-spark", "athena"),
            ("Amazon Redshift", "redshift"),
            ("Google BigQuery", "bigquery"),
            ("Snowflake Snowpark", "snowflake"),
            ("Starburst Galaxy", "starburst"),
        ],
    )
    def test_matches_variant_names(self, raw, expected):
        assert vendor_platform_key(raw) == expected

    def test_local_clickhouse_is_not_cloud(self):
        assert vendor_platform_key("clickhouse-local") == "clickhouse-local"


class TestTierAndPreview:
    @pytest.mark.parametrize("tier", ["free", "trial"])
    def test_free_or_trial_refused_without_permission(self, tier):
        errors, _ = evaluate_vendor_conditions(complete("databricks", plan_tier=tier))
        assert any("written permission" in e and tier in e for e in errors)

    def test_free_with_permission_accepted(self):
        errors, _ = evaluate_vendor_conditions(
            complete("databricks", plan_tier="free", vendor_permission="email 2026-10-30")
        )
        assert errors == []

    def test_free_trial_funding_treated_as_trial_tier(self):
        errors, _ = evaluate_vendor_conditions({"platform": "duckdb", "funding": "free-trial", "plan_tier": "paid"})
        assert any("written permission" in e and "trial" in e for e in errors)

    def test_free_trial_funding_with_permission_accepted(self):
        errors, _ = evaluate_vendor_conditions(
            {"platform": "duckdb", "funding": "free-trial", "vendor_permission": "email 2026-10-30"}
        )
        assert errors == []

    def test_preview_feature_refused_without_permission(self):
        errors, _ = evaluate_vendor_conditions(complete("snowflake", preview_features=["x"]))
        assert any("preview features (x)" in e for e in errors)

    def test_databricks_preview_refused_without_permission(self):
        errors, _ = evaluate_vendor_conditions(complete("databricks", preview_features=["serverless gpu"]))
        assert len(errors) == 1
        assert "Beta" in errors[0] and "serverless gpu" in errors[0]

    def test_databricks_preview_refused_with_permission(self):
        errors, _ = evaluate_vendor_conditions(
            complete("databricks", preview_features=["serverless gpu"], vendor_permission="email 2026-10-30")
        )
        assert len(errors) == 1
        assert "does not lift the exclusion" in errors[0]

    def test_databricks_variant_preview_refused_with_permission(self):
        errors, _ = evaluate_vendor_conditions(
            complete("Databricks DataFrame", preview_features=["x"], vendor_permission="email 2026-10-30")
        )
        assert any("Beta" in e for e in errors)

    def test_other_vendor_preview_still_accepted_with_permission(self):
        errors, _ = evaluate_vendor_conditions(
            complete("snowflake", preview_features=["x"], vendor_permission="approval 2026-11-01")
        )
        assert errors == []

    def test_paid_without_preview_accepted(self):
        errors, warnings = evaluate_vendor_conditions(complete("snowflake"))
        assert errors == []
        assert warnings == []

    def test_unknown_tier_rejected(self):
        errors, _ = evaluate_vendor_conditions({"platform": "duckdb", "plan_tier": "gold"})
        assert any("plan_tier" in e for e in errors)

    def test_bad_preview_features_rejected(self):
        errors, _ = evaluate_vendor_conditions({"platform": "duckdb", "preview_features": "x"})
        assert any("preview_features" in e for e in errors)

    def test_undeclared_tier_warns_on_tiered_platform(self):
        _, warnings = evaluate_vendor_conditions({"platform": "motherduck", "vendor_notice": NOTICE})
        assert any("plan_tier" in w for w in warnings)

    def test_local_platform_needs_nothing(self):
        assert evaluate_vendor_conditions({"platform": "duckdb"}) == ([], [])


class TestVendorNotice:
    @pytest.mark.parametrize("platform", ["redshift", "athena", "clickhouse-cloud", "motherduck"])
    def test_missing_notice_warns_on_non_mandatory_platform(self, platform):
        errors, warnings = evaluate_vendor_conditions({"platform": platform, "plan_tier": "paid"})
        assert all("not settled" in e for e in errors)
        assert any("vendor_notice" in w for w in warnings)

    @pytest.mark.parametrize(
        "notice",
        [
            {"sent_on": "yesterday", "reference": "r"},
            {"sent_on": "2026-11-01"},
            {"sent_on": None, "reference": "r"},
            "sent",
        ],
    )
    @pytest.mark.parametrize("platform", ["snowflake", "bigquery", "databricks"])
    def test_malformed_notice_rejected(self, platform, notice):
        errors, _ = evaluate_vendor_conditions(complete(platform, vendor_notice=notice))
        assert any("vendor_notice" in e for e in errors)

    def test_valid_notice_clears_warning(self):
        _, warnings = evaluate_vendor_conditions({"platform": "redshift", "plan_tier": "paid", "vendor_notice": NOTICE})
        assert warnings == []


class TestBigQuerySelfRun:
    def test_self_run_false_rejected(self):
        errors, _ = evaluate_vendor_conditions(complete("bigquery", self_run=False))
        assert len(errors) == 1
        assert "self_run is false" in errors[0]

    def test_self_run_true_accepted(self):
        assert evaluate_vendor_conditions(complete("bigquery")) == ([], [])

    @pytest.mark.parametrize("field", ["self_run", "released_build"])
    def test_flag_fields_must_be_boolean(self, field):
        errors, _ = evaluate_vendor_conditions(complete("duckdb", **{field: "yes"}))
        assert any(f"{field} must be a boolean" in e for e in errors)


class TestUnsettledVendors:
    @pytest.mark.parametrize(
        "platform", ["Amazon Redshift", "Athena Spark", "ClickHouse Cloud", "MotherDuck", "Starburst"]
    )
    def test_refused_even_with_every_declaration(self, platform):
        errors, _ = evaluate_vendor_conditions(complete(platform, vendor_permission="email 2026-11-01"))
        assert len(errors) == 1
        assert "cannot be published yet" in errors[0] and "not settled" in errors[0]

    def test_bundle_provenance_check_does_not_repeat_the_refusal(self):
        errors, _ = evaluate_vendor_conditions(complete("redshift"), require_mandatory_fields=False)
        assert errors == []

    @pytest.mark.parametrize("platform", ["clickhouse-local", "clickhouse-server", "trino"])
    def test_self_run_engines_are_not_vendors(self, platform):
        assert evaluate_vendor_conditions({"platform": platform}) == ([], [])


class TestMandatoryFieldsAfterCutoff:
    @pytest.mark.parametrize("platform", sorted(MANDATORY_VENDOR_PLATFORMS))
    @pytest.mark.parametrize("missing", ["plan_tier", "self_run"])
    def test_missing_field_refused(self, platform, missing):
        manifest = complete(platform, submitted_at=POST_CUTOFF)
        del manifest[missing]
        errors, _ = evaluate_vendor_conditions(manifest)
        assert len(errors) == 1
        assert missing in errors[0]
        assert "whatever the date of the run" in errors[0]
        assert vendor_publication_status(manifest) == VENDOR_STATUS_INCOMPLETE

    @pytest.mark.parametrize("platform", sorted(MANDATORY_VENDOR_PLATFORMS))
    def test_all_fields_missing_refused_with_one_message(self, platform):
        manifest = {"platform": platform, "submitted_at": POST_CUTOFF, BUNDLE_BENCHBOX_BUILD_KEY: "release"}
        errors, _ = evaluate_vendor_conditions(manifest)
        assert len(errors) == 1
        assert all(field in errors[0] for field in ("plan_tier", "self_run"))
        assert ("vendor_notice" in errors[0]) == (platform == "snowflake")

    @pytest.mark.parametrize("platform", sorted(MANDATORY_VENDOR_PLATFORMS))
    @pytest.mark.parametrize("build", ["development", None])
    def test_unreleased_build_refused(self, platform, build):
        errors, _ = evaluate_vendor_conditions(
            complete(platform, submitted_at=POST_CUTOFF, **{BUNDLE_BENCHBOX_BUILD_KEY: build})
        )
        assert len(errors) == 1
        assert "released BenchBox version" in errors[0]

    @pytest.mark.parametrize(
        ("bundle", "accepted"),
        [
            ({"result_schema_version": "2.14"}, True),
            ({"result_schema_version": "2.16"}, True),
            ({"result_schema_version": "2.17"}, False),
            ({"result_schema_version": "2.17", "execution": {"benchbox_build": "development"}}, False),
            ({"result_schema_version": "2.17", "execution": {"benchbox_build": "release"}}, True),
        ],
        ids=["predates-recording", "last-version-without-field", "field-removed", "development", "release"],
    )
    def test_released_build_declaration_counts_only_for_results_that_could_not_record_it(self, bundle, accepted):
        manifest = complete("bigquery", submitted_at=POST_CUTOFF, released_build=True)
        manifest[BUNDLE_BENCHBOX_BUILD_KEY] = bundle_benchbox_build(bundle)
        assert (evaluate_vendor_conditions(manifest)[0] == []) == accepted

    def test_listed_development_run_is_accepted_with_its_checked_release(self):
        digest, version = next(iter(DEVELOPMENT_RUNS_REPEATABLE_WITH.items()))
        listed = {BUNDLE_BENCHBOX_BUILD_KEY: "development", BUNDLE_SHA256_KEY: digest}
        errors, warnings = evaluate_vendor_conditions(
            complete("bigquery", **listed, **{REPEATABLE_VERSION_KEY: version})
        )
        assert errors == []
        assert any("development build" in warning and version in warning for warning in warnings)

    @pytest.mark.parametrize(
        ("digest", "declared"),
        [
            (next(iter(DEVELOPMENT_RUNS_REPEATABLE_WITH)), None),
            (next(iter(DEVELOPMENT_RUNS_REPEATABLE_WITH)), "0.6.0"),
            ("0" * 64, "0.6.1"),
        ],
    )
    def test_development_run_is_refused_without_its_listing_and_release(self, digest, declared):
        manifest = complete("bigquery", **{BUNDLE_BENCHBOX_BUILD_KEY: "development", BUNDLE_SHA256_KEY: digest})
        if declared is not None:
            manifest[REPEATABLE_VERSION_KEY] = declared
        errors, _ = evaluate_vendor_conditions(manifest)
        assert any("must come from a released BenchBox version" in error for error in errors)

    def test_build_not_checked_on_other_platforms_or_pre_policy_results(self):
        assert evaluate_vendor_conditions({"platform": "duckdb", BUNDLE_BENCHBOX_BUILD_KEY: "development"})[0] == []
        earlier = {"platform": "snowflake", **PUBLISHED}
        assert evaluate_vendor_conditions(earlier)[0] == []
        with_evidence = {**COMPLETE, **earlier, BUNDLE_BENCHBOX_BUILD_KEY: None}
        assert vendor_publication_status(with_evidence) == VENDOR_STATUS_EVIDENCE_BACKED
        assert evaluate_vendor_conditions(with_evidence)[0] == []

    def test_missing_notice_refused_on_snowflake(self):
        manifest = complete("snowflake", submitted_at=POST_CUTOFF)
        del manifest["vendor_notice"]
        errors, _ = evaluate_vendor_conditions(manifest)
        assert len(errors) == 1
        assert "vendor_notice" in errors[0]
        assert vendor_publication_status(manifest) == VENDOR_STATUS_INCOMPLETE

    @pytest.mark.parametrize("platform", ["BigQuery", "Databricks", "databricks-df"])
    def test_notice_optional_where_terms_do_not_ask_for_one(self, platform):
        manifest = complete(platform, submitted_at=POST_CUTOFF)
        del manifest["vendor_notice"]
        assert evaluate_vendor_conditions(manifest) == ([], [])
        assert vendor_publication_status(manifest) == VENDOR_STATUS_EVIDENCE_BACKED

    def test_unspecified_tier_counts_as_missing(self):
        errors, _ = evaluate_vendor_conditions(complete("snowflake", plan_tier="unspecified", submitted_at=POST_CUTOFF))
        assert any("plan_tier" in e for e in errors)

    def test_self_run_false_refused_on_snowflake(self):
        errors, _ = evaluate_vendor_conditions(complete("snowflake", self_run=False, submitted_at=POST_CUTOFF))
        assert any("self_run" in e for e in errors)

    @pytest.mark.parametrize("platform", sorted(MANDATORY_VENDOR_PLATFORMS))
    def test_complete_post_cutoff_accepted(self, platform):
        manifest = complete(platform, submitted_at=POST_CUTOFF)
        assert evaluate_vendor_conditions(manifest) == ([], [])
        assert vendor_publication_status(manifest) == VENDOR_STATUS_EVIDENCE_BACKED

    def test_undated_manifest_is_never_exempt(self):
        errors, _ = evaluate_vendor_conditions({"platform": "bigquery"})
        assert errors
        assert vendor_publication_status({"platform": "bigquery"}) == VENDOR_STATUS_INCOMPLETE

    @pytest.mark.parametrize("platform", sorted(MANDATORY_VENDOR_PLATFORMS))
    @pytest.mark.parametrize("submitted_at", ["2026-11-17T10:00:00+00:00", POST_CUTOFF, "last tuesday", None])
    @pytest.mark.parametrize("source", ["internal", "community", None])
    def test_old_dates_never_exempt_an_unpublished_result(self, platform, submitted_at, source):
        manifest = {"platform": platform, BUNDLE_RUN_TIMESTAMP_KEY: PRE_CUTOFF}
        manifest |= {k: v for k, v in {"submitted_at": submitted_at, "result_source": source}.items() if v}
        errors, _ = evaluate_vendor_conditions(manifest)
        assert any("plan_tier" in error for error in errors)
        assert vendor_publication_status(manifest) == VENDOR_STATUS_INCOMPLETE

    def test_complete_unpublished_result_with_an_old_date_still_needs_a_released_build(self):
        manifest = complete("snowflake", result_source="internal", **{BUNDLE_RUN_TIMESTAMP_KEY: PRE_CUTOFF})
        del manifest[BUNDLE_BENCHBOX_BUILD_KEY]
        assert any("--released-build" in error for error in evaluate_vendor_conditions(manifest)[0])

    def test_other_platforms_not_affected(self):
        manifest = {"platform": "duckdb", "submitted_at": POST_CUTOFF}
        assert evaluate_vendor_conditions(manifest) == ([], [])
        assert vendor_publication_status(manifest) == VENDOR_STATUS_NOT_APPLICABLE


class TestPrePolicyLabel:
    @pytest.mark.parametrize("platform", sorted(MANDATORY_VENDOR_PLATFORMS))
    def test_published_result_labelled_not_refused(self, platform):
        manifest = {"platform": platform, **PUBLISHED}
        errors, warnings = evaluate_vendor_conditions(manifest)
        assert errors == []
        assert len(warnings) == 1
        assert VENDOR_STATUS_PRE_POLICY in warnings[0]
        assert "published before vendor-condition checks" in warnings[0]
        assert vendor_publication_status(manifest) == VENDOR_STATUS_PRE_POLICY

    def test_only_the_exact_published_file_is_exempt(self, tmp_path, monkeypatch):
        bundle_path = tmp_path / "result.json"
        content = json.dumps({"platform": {"name": "Snowflake"}, "run": {"timestamp": PRE_CUTOFF}})
        bundle_path.write_text(content, encoding="utf-8")
        digest = hashlib.sha256(content.encode()).hexdigest()
        monkeypatch.setattr(bundle_validation, "PUBLISHED_BEFORE_VENDOR_RULES", frozenset({digest}))
        assert bundle_vendor_publication_status({}, bundle_path) == VENDOR_STATUS_PRE_POLICY

        bundle_path.write_text(content + "\n", encoding="utf-8")
        claimed = {BUNDLE_SHA256_KEY: digest, "bundle_hash": digest, "result_source": "internal"}
        assert bundle_vendor_publication_status(claimed, bundle_path) == VENDOR_STATUS_INCOMPLETE

    @pytest.mark.parametrize("tier", [["paid"], {"tier": "paid"}])
    @pytest.mark.parametrize("platform", sorted(MANDATORY_VENDOR_PLATFORMS))
    def test_unhashable_plan_tier_is_reported_not_raised(self, platform, tier):
        manifest = {"platform": platform, "submitted_at": POST_CUTOFF, "plan_tier": tier}
        errors, _ = evaluate_vendor_conditions(manifest)
        assert any("Invalid manifest plan_tier" in e for e in errors)
        assert vendor_publication_status(manifest) == VENDOR_STATUS_INCOMPLETE

    def test_published_result_with_fields_is_evidence_backed(self):
        manifest = complete("snowflake", **PUBLISHED)
        assert evaluate_vendor_conditions(manifest) == ([], [])
        assert vendor_publication_status(manifest) == VENDOR_STATUS_EVIDENCE_BACKED

    def test_earlier_publication_does_not_excuse_free_tier_or_preview(self):
        manifest = {
            "platform": "databricks",
            "plan_tier": "free",
            **PUBLISHED,
            "preview_features": ["x"],
            "vendor_permission": "email",
        }
        errors, _ = evaluate_vendor_conditions(manifest)
        assert any("Beta" in e for e in errors)
