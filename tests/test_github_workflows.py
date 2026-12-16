import subprocess
from pathlib import Path

import yaml

from .support import OfflineTestCase


class ActionsConfigurationTests(OfflineTestCase):
    def setUp(self):
        super().setUp()
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        self.workflows = {p.name: yaml.load(p.read_text(), Loader=yaml.BaseLoader) for p in root.glob("*.yaml")}
        self.publishers = ("run_bot_on_tournament.yaml", "run_bot_on_metaculus_cup.yaml", "test_bot.yaml",
                           "run_bot_automatic.yaml")

    def test_all_writers_and_initializer_use_the_same_group_and_state(self):
        names = (*self.publishers, "initialize_publication_state.yaml")
        reference = self.workflows[names[0]]
        for name in names:
            with self.subTest(workflow=name):
                workflow = self.workflows[name]
                self.assertEqual(workflow["concurrency"], reference["concurrency"])
                self.assertEqual(workflow["concurrency"]["cancel-in-progress"], "false")
                self.assertEqual(workflow["env"], reference["env"])
                self.assertEqual(workflow["env"]["METACULUS_PUBLICATION_BACKEND"], "github")
                expected_permissions = {"contents": "write"}
                if name == "run_bot_automatic.yaml":
                    expected_permissions["actions"] = "write"
                self.assertEqual(workflow["permissions"], expected_permissions)
                self.assertNotIn("github.ref", workflow["concurrency"]["group"])
                self.assertNotIn("github.run", workflow["concurrency"]["group"])

    def test_readonly_backlog_hourly_workflow_cannot_publish(self):
        workflow = self.workflows["readonly_backlog_hourly.yaml"]
        self.assertEqual(set(workflow["on"]), {"schedule"})
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "13 * * * *"}])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(workflow["concurrency"]["cancel-in-progress"], "false")
        job = workflow["jobs"]["read_only_backlog"]
        self.assertIn("github.event_name == 'schedule'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        for key in ("PERPLEXITY_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ASKNEWS_API_KEY", "GITHUB_TOKEN"):
            self.assertEqual(job["env"][key], "")
        self.assertEqual(job["steps"][0]["with"]["persist-credentials"], "false")
        real = job["steps"][-1]
        self.assertEqual(real["run"], "poetry run python -B tools/preflight_tournament_inventory_readonly.py --run-scheduled-backlog-readonly")
        self.assertEqual(real["env"]["METACULUS_TOKEN"], "${{ secrets.METACULUS_TOKEN_V2 }}")
        self.assertEqual(real["env"]["VRCHCAB_SCHEDULED_BACKLOG_APPROVAL"], "APPROVE_RECURRING_READONLY_MAX_TEN_GETS")
        self.assertNotIn("main.py", str(job))
        self.assertIn(".github/workflows/readonly_backlog_hourly.yaml", self.workflows["offline_bounded_pagination.yaml"]["on"]["pull_request"]["paths"])

    def test_forecast_triggers_and_explicit_live_commands_are_preserved(self):
        expected = {
            "run_bot_on_tournament.yaml": ({"workflow_dispatch"}, '.venv/bin/python -B main.py --mode tournament --first-live-post-id "$FIRST_LIVE_POST_ID"'),
            "test_bot.yaml": ({"workflow_dispatch"}, ".venv/bin/python -B main.py --mode test_questions"),
            "run_bot_on_metaculus_cup.yaml": ({"workflow_dispatch"}, ".venv/bin/python -B main.py --mode metaculus_cup"),
        }
        for name, (triggers, command) in expected.items():
            workflow = self.workflows[name]
            self.assertEqual(set(workflow["on"]), triggers)
            step = next(s for s in workflow["jobs"]["forecast_job"]["steps"] if s.get("name") == "Run bot")
            supervised = step["run"].strip()
            self.assertTrue(supervised.startswith(".venv/bin/python -B -m bounded_run -- "))
            self.assertEqual(supervised.split(" -- ", 1)[1], command)
            self.assertEqual(step["env"]["GITHUB_TOKEN"], "${{ github.token }}")
            self.assertEqual(step["env"]["METACULUS_TOKEN"], "${{ secrets.METACULUS_TOKEN_V2 }}")
            self.assertNotIn("${{ secrets.METACULUS_TOKEN }}", step["env"].values())
            if name == "run_bot_on_tournament.yaml":
                self.assertEqual(step["env"]["FIRST_LIVE_POST_ID"], "${{ inputs.first_live_post_id }}")
                job_gate = workflow["jobs"]["forecast_job"]["if"]
                self.assertIn("inputs.first_live_post_id != 'DO_NOT_RUN'", job_gate)
                self.assertIn("inputs.publication_approval == 'APPROVE_ONE_LIVE_PUBLICATION_RUN'", job_gate)
                self.assertIn("github.run_attempt == 1", job_gate)
            else:
                self.assertNotIn("FIRST_LIVE_POST_ID", step["env"])
        self.assertNotIn("schedule", self.workflows["run_bot_on_metaculus_cup.yaml"]["on"])

    def test_real_supervisor_cli_accepts_python_flags_without_poetry_parser(self):
        # Uses only the local interpreter, a synthetic child and no API imports.
        # Regression for the 2026-11-07 failed live launch before the bot started.
        import sys
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, "-B", "-m", "bounded_run", "--", sys.executable, "-B", "-c", "print('OFFLINE_SUPERVISOR_EXECUTED')"],
            cwd=root, capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OFFLINE_SUPERVISOR_EXECUTED", result.stdout)

    def test_automatic_publisher_has_recurring_trigger_and_fixed_research_path(self):
        workflow = self.workflows["run_bot_automatic.yaml"]
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "8,23,38,53 * * * *"}])
        self.assertIn("automatic_model.py", workflow["on"]["push"]["paths"])
        job = workflow["jobs"]["forecast_job"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        step = next(s for s in job["steps"] if s.get("name") == "Run bot")
        command = step["run"].strip()
        self.assertTrue(command.startswith(".venv/bin/python -B -m bounded_run --seconds 2700 -- "))
        self.assertEqual(command.split(" -- ", 1)[1], ".venv/bin/python -B shadow_capture.py --mode tournament --automatic-one")
        self.assertEqual(step["env"]["GITHUB_TOKEN"], "${{ github.token }}")
        self.assertEqual(step["env"]["METACULUS_TOKEN"], "${{ secrets.METACULUS_TOKEN_V2 }}")
        self.assertEqual(step["env"]["PERPLEXITY_API_KEY"], "${{ secrets.PERPLEXITY_API_KEY }}")
        self.assertEqual(step["env"]["OPENROUTER_API_KEY"], "${{ vars.VRCHCAB_AUTOMATIC_FUNDING_SOURCE != 'openai_credit_bridge' && secrets.OPENROUTER_API_KEY || '' }}")
        self.assertNotIn("PERPLEXITY_VERIFIED_AT_UTC", step["env"])
        self.assertNotIn("PERPLEXITY_MANUAL_RESEARCH_APPROVAL", step["env"])

    def test_next_automatic_pass_requires_completed_checked_bot_without_model_secrets(self):
        workflow = self.workflows["run_bot_automatic.yaml"]
        self.assertEqual(workflow["permissions"], {"contents": "write", "actions": "write"})
        job = workflow["jobs"]["forecast_job"]
        steps = job["steps"]
        checks = next(step for step in steps if step.get("id") == "offline_checks")
        bot = next(step for step in steps if step.get("id") == "bot")
        followup = steps[-1]
        self.assertEqual(checks["name"], "Offline publication regressions")
        self.assertIn("tests.test_queue_next_automatic", checks["run"])
        self.assertEqual(bot["name"], "Run bot")
        self.assertLess(steps.index(checks), steps.index(bot))
        self.assertLess(steps.index(bot), len(steps) - 1)
        self.assertEqual(followup["name"], "Queue next automatic pass")
        self.assertEqual(" ".join(followup["if"].split()), "${{ always() && !cancelled() && steps.offline_checks.outcome == 'success' "
                         "&& steps.bot.outputs.funding_status != 'paused' "
                         "&& (steps.bot.outcome == 'success' || steps.bot.outcome == 'failure') }}")
        self.assertEqual(followup["run"].strip(), "python -B tools/queue_next_automatic.py")
        self.assertEqual(followup["env"], {"GITHUB_TOKEN": "${{ github.token }}",
            "VRCHCAB_BOT_OUTCOME": "${{ steps.bot.outcome }}", "VRCHCAB_VERIFIED_FORECASTS": "${{ steps.bot.outputs.verified_forecasts || '0' }}"})
        for secret in ("METACULUS_TOKEN", "PERPLEXITY_API_KEY", "OPENROUTER_API_KEY", "VRCHCAB_OPENAI_BRIDGE_KEY"):
            self.assertNotIn(secret, workflow.get("env", {}))
            self.assertNotIn(secret, job.get("env", {}))

    def test_openai_bridge_is_dormant_and_secret_is_scoped_to_approved_bot_step(self):
        from openai_bridge_configuration import APPROVAL, BRIDGE_SOURCE, SPONSORED_SOURCE
        workflow = self.workflows["run_bot_automatic.yaml"]
        steps = workflow["jobs"]["forecast_job"]["steps"]
        bot = next(step for step in steps if step.get("id") == "bot")
        env = bot["env"]
        self.assertEqual(env["VRCHCAB_AUTOMATIC_FUNDING_SOURCE"],
                         "${{ vars.VRCHCAB_AUTOMATIC_FUNDING_SOURCE || '" + SPONSORED_SOURCE + "' }}")
        self.assertEqual(env["VRCHCAB_OPENAI_BRIDGE_APPROVAL"], "${{ vars.VRCHCAB_OPENAI_BRIDGE_APPROVAL }}")
        self.assertEqual(env["VRCHCAB_OPENAI_BRIDGE_KEY"],
                         "${{ vars.VRCHCAB_AUTOMATIC_FUNDING_SOURCE == '" + BRIDGE_SOURCE
                         + "' && vars.VRCHCAB_OPENAI_BRIDGE_APPROVAL == '" + APPROVAL
                         + "' && secrets.VRCHCAB_OPENAI_BRIDGE_KEY || '' }}")
        self.assertEqual(env["OPENAI_API_KEY"], "")
        self.assertNotIn("VRCHCAB_OPENAI_TEST_KEY", str(bot))
        self.assertNotIn("secrets.OPENAI_API_KEY", str(bot))
        for name, item in self.workflows.items():
            if name != "run_bot_automatic.yaml":
                self.assertNotIn("secrets.VRCHCAB_OPENAI_BRIDGE_KEY", str(item))
        for step in steps:
            if step is not bot:
                self.assertNotIn("secrets.VRCHCAB_OPENAI_BRIDGE_KEY", str(step))
        checks = next(step for step in steps if step.get("id") == "offline_checks")
        for suffix in ("budget", "model", "configuration"):
            self.assertIn("tests.test_openai_bridge_" + suffix, checks["run"])
            self.assertIn("openai_bridge_" + suffix + ".py", workflow["on"]["push"]["paths"])
        offline = self.workflows["shadow_offline.yaml"]
        self.assertIn("openai_bridge_*.py", offline["on"]["pull_request"]["paths"])
        self.assertIn("tests/test_openai_bridge_*.py", offline["on"]["pull_request"]["paths"])

    def test_funding_pause_is_visible_to_readonly_health_and_cannot_queue_successor(self):
        from tools.recover_automatic_startup import FUNDING_PAUSED_STEP as RECOVERY_MARKER
        from tools.review_bot_health import FUNDING_PAUSED_STEP as HEALTH_MARKER
        steps = self.workflows["run_bot_automatic.yaml"]["jobs"]["forecast_job"]["steps"]
        checks = next(step for step in steps if step.get("id") == "offline_checks")
        bot = next(step for step in steps if step.get("id") == "bot")
        marker = next(step for step in steps if step.get("id") == "funding_paused")
        self.assertIn("tests.test_sponsored_credit_guard", checks["run"])
        self.assertEqual(marker["name"], RECOVERY_MARKER)
        self.assertEqual(marker["name"], HEALTH_MARKER)
        self.assertEqual(marker["if"], "${{ steps.bot.outcome == 'success' && steps.bot.outputs.funding_status == 'paused' }}")
        self.assertEqual(marker["run"], "echo 'New forecasting paused by the configured funding policy; no successor requested.'")
        self.assertNotIn("env", marker)
        self.assertNotIn("${{", marker["run"])
        cooldown = next(s for s in steps if s.get("id") == "inventory_cooldown")
        index = next(s for s in steps if s.get("id") == "inventory_hold")
        self.assertEqual(steps.index(index), steps.index(bot) + 1)
        self.assertEqual(steps.index(cooldown), steps.index(index) + 1)
        self.assertEqual(steps.index(marker), steps.index(cooldown) + 1)
        self.assertIn("steps.bot.outputs.funding_status != 'paused'", steps[-1]["if"])

    def test_inventory_rate_limit_receipt_is_scoped_to_failed_bot_without_publication(self):
        steps = self.workflows["run_bot_automatic.yaml"]["jobs"]["forecast_job"]["steps"]
        marker = next(step for step in steps if step.get("id") == "inventory_cooldown")
        index = next(step for step in steps if step.get("id") == "inventory_hold")
        self.assertEqual(marker["name"], "Initial Metaculus inventory rate limited")
        self.assertEqual(index["name"], "Index active Metaculus Retry-After")
        condition = ("${{ failure() && !cancelled() && steps.offline_checks.outcome == 'success' && "
                     "steps.bot.outcome == 'failure' && steps.bot.outputs.inventory_retry_epoch != '' && "
                     "steps.bot.outputs.verified_forecasts == '' && steps.bot.outputs.funding_status == '' && ")
        self.assertEqual(" ".join(index["if"].split()), condition + "steps.bot.outputs.inventory_hold_days != '' }}")
        self.assertEqual(" ".join(marker["if"].split()),
                         condition + "((steps.bot.outputs.inventory_hold_days == '' && steps.inventory_hold.outcome == 'skipped') || "
                         "(steps.bot.outputs.inventory_hold_days != '' && steps.inventory_hold.outcome == 'success')) }}")
        self.assertEqual(marker["uses"], "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02")
        self.assertEqual(marker["with"], {
            "name": "vrchcab-inventory-cooldown-v1-${{ github.run_id }}-${{ github.run_attempt }}-${{ steps.bot.outputs.inventory_retry_epoch }}",
            "path": "${{ runner.temp }}/vrchcab-inventory-cooldown.txt",
            "if-no-files-found": "error", "retention-days": "90",
        })
        self.assertNotIn("continue-on-error", marker)
        self.assertNotIn("continue-on-error", index)
        self.assertEqual(index["uses"], marker["uses"])
        self.assertEqual(index["with"], dict(marker["with"], name="vrchcab-inventory-provider-hold-v1",
                                           **{"retention-days": "${{ steps.bot.outputs.inventory_hold_days }}"}))

    def test_stalled_recovery_extends_existing_recovery_without_model_credentials(self):
        workflow = self.workflows["recover_automatic_startup.yaml"]
        self.assertEqual(workflow["permissions"], {"contents": "read", "actions": "write"})
        self.assertEqual(workflow["concurrency"]["cancel-in-progress"], "false")
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "11,41 * * * *"}])
        self.assertIn("Vrchcab automatic tournament forecasts", workflow["on"]["workflow_run"]["workflows"])
        self.assertIn("Vrchcab hourly full backlog scan (GET only)", workflow["on"]["workflow_run"]["workflows"])
        self.assertIn("Review forecast quality and automatic operation", workflow["on"]["workflow_run"]["workflows"])
        self.assertIn("startup_failure", workflow["jobs"]["recover"]["if"])
        job = workflow["jobs"]["recover_stalled"]
        for gate in ("github.ref == 'refs/heads/main'", "github.run_attempt == 1",
                     "github.event.workflow_run.event == 'schedule'"):
            self.assertIn(gate, job["if"])
        self.assertEqual(job["steps"][0]["with"]["persist-credentials"], "false")
        self.assertIn("test_recover_automatic_startup.py", job["steps"][-2]["run"])
        self.assertEqual(job["steps"][-1]["run"], "python -B tools/recover_automatic_startup.py --stale")
        self.assertEqual(job["steps"][-1]["env"], {"GITHUB_TOKEN": "${{ github.token }}"})
        self.assertNotIn("secrets.", str(job))
        for path in ("tools/recover_automatic_startup.py", "tests/test_recover_automatic_startup.py",
                     ".github/workflows/recover_automatic_startup.yaml", "tests/test_github_workflows.py"):
            self.assertIn(path, self.workflows["offline_bounded_pagination.yaml"]["on"]["pull_request"]["paths"])

    def test_external_clock_is_unprivileged_and_only_main_checks_staleness(self):
        from tools.recover_automatic_startup import CLOCK_BRANCH, CLOCK_PATH
        source = self.workflows["vrchcab_clock.yaml"]
        self.assertEqual(source["on"], {"push": {"branches": [CLOCK_BRANCH],
                                                 "paths": ["vrchcab-clock.txt"]}})
        self.assertEqual(source["permissions"], {})
        self.assertEqual(set(source["jobs"]), {"signal"})
        job = source["jobs"]["signal"]
        self.assertNotIn("permissions", job)
        self.assertIn("github.actor == 'mcabejsek-creator'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        self.assertNotIn("secrets.", str(source))
        self.assertEqual(job["steps"], [{"run": "echo 'External clock received. Only main may evaluate a recovery.'"}])
        recovery = self.workflows["recover_automatic_startup.yaml"]
        wake = recovery["on"]["workflow_run"]
        self.assertIn(source["name"], wake["workflows"])
        self.assertEqual(wake["branches"], ["main", CLOCK_BRANCH])
        checks = recovery["jobs"]["recover_stalled"]
        for gate in ("github.ref == 'refs/heads/main'", "event == 'push'", "head_repository.full_name",
                     "head_branch == '" + CLOCK_BRANCH + "'", "path == '" + CLOCK_PATH + "'",
                     "actor.login == 'mcabejsek-creator'", "conclusion == 'success'"):
            self.assertIn(gate, checks["if"])
        self.assertEqual(checks["steps"][0]["with"]["ref"], "${{ github.sha }}")
        self.assertNotIn("head_sha", str(checks["steps"]))
        self.assertIn(CLOCK_PATH, self.workflows["offline_bounded_pagination.yaml"]["on"]["pull_request"]["paths"])

    def test_daily_review_fallback_only_runs_trusted_main_and_uses_its_github_token(self):
        job = self.workflows["review_bot.yaml"]["jobs"]["review_job"]
        for gate in ("github.ref == 'refs/heads/main'", "github.run_attempt == 1",
                     "head_repository.full_name == github.repository", "head_branch == 'vrchcab-clock'",
                     "actor.login == 'mcabejsek-creator'", "head_branch == 'main'",
                     "path == '.github/workflows/run_bot_automatic.yaml'"):
            self.assertIn(gate, job["if"])
        self.assertEqual(job["steps"][0]["with"], {"ref": "${{ github.sha }}", "persist-credentials": "false"})
        by_id = {step.get("id"): step for step in job["steps"]}
        self.assertEqual(by_id["plan"]["run"], "python -B -m tools.ensure_daily_review")
        self.assertEqual(by_id["plan"]["env"], {"GITHUB_TOKEN": "${{ github.token }}"})
        self.assertIn("steps.attempt.outputs.artifact-id != ''", by_id["score"]["if"])
        self.assertIn("steps.complete.outcome == 'success'", job["steps"][-1]["if"])
        self.assertIn("steps.archive.outputs.artifact-id != ''", job["steps"][-1]["if"])
        self.assertLess(job["steps"].index(by_id["attempt"]), job["steps"].index(by_id["score"]))
        complete = by_id["complete"]
        self.assertIn(".summary.inventory_complete_within_bound == true", complete["run"])

    def test_source_checkout_does_not_persist_state_write_credentials(self):
        for name in (*self.publishers, "initialize_publication_state.yaml"):
            steps = next(iter(self.workflows[name]["jobs"].values()))["steps"]
            checkout = next(step for step in steps if step.get("uses", "").partition("@")[0] == "actions/checkout")
            self.assertEqual(checkout["with"]["persist-credentials"], "false")

    def test_shadow_dispatch_requires_a_real_uploaded_verified_forecast(self):
        workflow = self.workflows["run_bot_automatic.yaml"]
        steps = workflow["jobs"]["forecast_job"]["steps"]
        upload = next(s for s in steps if s.get("id") == "shadow_input")
        dispatch = next(s for s in steps if s.get("name") == "Request isolated comparison for encrypted input")
        self.assertLess(steps.index(upload), steps.index(dispatch))
        self.assertLess(steps.index(dispatch), len(steps) - 1)
        for guard in ("steps.bot.outcome == 'success'", "steps.bot.outputs.verified_forecasts == '1'",
                      "steps.shadow_input.outcome == 'success'", "steps.shadow_input.outputs.artifact-id != ''"):
            self.assertIn(guard, dispatch["if"])
        self.assertEqual(dispatch["continue-on-error"], "true")
        self.assertEqual(dispatch["timeout-minutes"], "1")
        self.assertEqual(dispatch["run"], "python -B tools/dispatch_shadow.py")
        self.assertEqual(set(dispatch["env"]), {"GITHUB_TOKEN", "VRCHCAB_VERIFIED_FORECASTS", "VRCHCAB_SHADOW_ARTIFACT_ID"})
        self.assertIn("tests.test_shadow_dispatch", next(s for s in steps if s.get("id") == "offline_checks")["run"])
        self.assertIn("tools/dispatch_shadow.py", workflow["on"]["push"]["paths"])

    def test_expired_shadow_pilot_is_dispatch_only_with_existing_worker_and_ledger_lock(self):
        workflow = self.workflows["openai_shadow.yaml"]
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        inputs = workflow["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"source_run_id"})
        self.assertEqual(inputs["source_run_id"]["type"], "string")
        self.assertEqual(inputs["source_run_id"]["required"], "true")
        self.assertEqual(workflow["permissions"], {"contents": "write", "actions": "read"})
        self.assertEqual(workflow["concurrency"], {"group": "vrchcab-shadow-sol-20261117-${{ github.repository }}", "cancel-in-progress": "false"})
        job = workflow["jobs"]["shadow"]
        for guard in ("github.run_attempt == 1", "github.ref == 'refs/heads/main'",
                      "github.event_name == 'workflow_dispatch'"):
            self.assertIn(guard, job["if"])
        infer = next(s for s in job["steps"] if s.get("run", "").endswith("shadow_runner.py infer"))
        self.assertEqual(infer["env"], {"VRCHCAB_OPENAI_TEST_KEY": "${{ secrets.VRCHCAB_OPENAI_TEST_KEY }}"})
        self.assertEqual(infer["if"], "steps.prepare.outputs.ready == 'true'")

    def test_all_active_actions_use_verified_official_commit_pins(self):
        reviewed = {"actions/checkout": "11d5960a326750d5838078e36cf38b85af677262",
            "actions/setup-python": "a26af69be951a213d495a4c3e4e4022e16d87065",
            "actions/upload-artifact": "ea165f8d65b6e75b540449e92b4886f43607fa02",
            "snok/install-poetry": "a783c322200f0519c7926aa6faa857c4e23e9263"}
        def references(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "uses": yield item
                    else: yield from references(item)
            elif isinstance(value, list):
                for item in value: yield from references(item)
        seen = set()
        for name, workflow in self.workflows.items():
            for reference in references(workflow):
                with self.subTest(workflow=name, action=reference):
                    action, separator, revision = reference.partition("@")
                    self.assertEqual(separator, "@")
                    self.assertIn(action, reviewed)
                    self.assertRegex(revision, r"^[0-9a-f]{40}$")
                    self.assertEqual(revision, reviewed[action])
                    seen.add(action)
        self.assertEqual(seen, set(reviewed))

    def test_v3_admission_and_effect_only_edits_trigger_offline_ci(self):
        workflow = self.workflows["offline_bounded_pagination.yaml"]
        monitored = workflow["on"]["pull_request"]["paths"]
        expected = {"reserve_bind_offline.py", "create_effect_offline.py", "tests/test_reserve_bind_offline.py",
            "tests/test_create_effect_offline.py", "docs/v3_reserve_bind_offline_20261109.md",
            "docs/create_fixed_effect_offline_20261109.md", "docs/v3_integration_after_pr41_20261109.md"}
        self.assertEqual(len(monitored), len(set(monitored)), "Duplicate path filters")
        self.assertTrue(expected.issubset(set(monitored)), sorted(expected - set(monitored)))
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertNotIn("workflow_dispatch", workflow["on"])

    def test_publishing_job_budget_includes_supervisor_and_setup_margin(self):
        from runtime_limits import RuntimeLimits
        for name in self.publishers:
            minutes = int(self.workflows[name]["jobs"]["forecast_job"]["timeout-minutes"])
            if name == "run_bot_automatic.yaml":
                self.assertEqual(minutes, 60)
                self.assertGreaterEqual(minutes * 60, 2700 + 60 + 10 * 60)
            else:
                self.assertEqual(minutes, 210)
                self.assertGreaterEqual(minutes * 60, RuntimeLimits().run_seconds + 60 + 15 * 60)

    def test_offline_regressions_gate_bot_and_initialization_before_secret_step(self):
        for name in (*self.publishers, "initialize_publication_state.yaml"):
            steps = next(iter(self.workflows[name]["jobs"].values()))["steps"]
            checks = next(i for i, step in enumerate(steps) if step.get("name") == "Offline publication regressions")
            secret_step = next(i for i, step in enumerate(steps) if "METACULUS_TOKEN" in step.get("env", {}))
            self.assertLess(checks, secret_step)
            if name == "run_bot_automatic.yaml":
                self.assertTrue(steps[checks]["run"].startswith("poetry run python -B -m unittest "))
                for module in ("tests.test_automatic_one_selection", "tests.test_fixed_search_research", "tests.test_github_publication",
                               "tests.test_publication_recovery", "tests.test_queue_next_automatic"):
                    self.assertIn(module, steps[checks]["run"])
            else:
                self.assertEqual(steps[checks]["run"], "poetry run python -B -m tests.run")
            self.assertNotIn("env", steps[checks])

    def test_review_is_read_only_enabled_daily_and_bootstraps_on_main(self):
        workflow = self.workflows["review_bot.yaml"]
        self.assertEqual(workflow["permissions"], {"contents": "read", "actions": "read"})
        self.assertEqual(set(workflow["on"]), {"schedule", "push", "workflow_dispatch", "workflow_run"})
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "43 7 * * *"}])
        self.assertEqual(workflow["on"]["push"]["branches"], ["main"])
        expected_paths = {"resolved_forecast_review.py", "tests/test_resolved_forecast_review.py", "tools/review_bot_health.py",
                          "forecast_provenance.py", "forecast_provenance_store.py", "docs/forecast_provenance.json",
                          "tests/test_forecast_provenance.py", "tests/test_forecast_provenance_store.py",
                          "tools/ensure_daily_review.py", "tests/test_ensure_daily_review.py",
                          "tests/test_review_bot_health.py", ".github/workflows/review_bot.yaml"}
        self.assertEqual(set(workflow["on"]["push"]["paths"]), expected_paths)
        self.assertTrue(expected_paths.issubset(self.workflows["offline_bounded_pagination.yaml"]["on"]["pull_request"]["paths"]))
        self.assertNotIn("env", workflow)
        job = workflow["jobs"]["review_job"]
        self.assertNotEqual(job["concurrency"]["group"], self.workflows[self.publishers[0]]["concurrency"]["group"])
        self.assertEqual(job["concurrency"]["queue"], "max")
        self.assertNotIn("REVIEW_BOT_ENABLED", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        self.assertEqual(job["timeout-minutes"], "10")
        self.assertNotIn("env", job)

    def test_review_only_passes_scoped_tokens_after_offline_checks_and_keeps_failure_summary(self):
        workflow = self.workflows["review_bot.yaml"]
        steps = workflow["jobs"]["review_job"]["steps"]
        checks = next(step for step in steps if step.get("id") == "offline_checks")
        evaluation = next(step for step in steps if step.get("name") == "Review forecasts")
        health = next(step for step in steps if step.get("name") == "Review automatic operation")
        self.assertEqual(evaluation["run"], "python -B resolved_forecast_review.py --runtime-provenance --output resolved-review.json --summary resolved-review.md")
        self.assertEqual(evaluation["env"], {"METACULUS_TOKEN": "${{ secrets.METACULUS_TOKEN_V2 }}",
                                             "GITHUB_TOKEN": "${{ github.token }}"})
        self.assertEqual(health["run"], "python -B tools/review_bot_health.py --output bot-health.json --summary bot-health.md")
        self.assertEqual(health["env"], {"GITHUB_TOKEN": "${{ github.token }}"})
        self.assertEqual(health["if"], "${{ always() && !cancelled() && steps.offline_checks.outcome == 'success' && steps.plan.outputs.status == 'normal_review' }}")
        self.assertEqual(steps[0]["with"]["persist-credentials"], "false")
        self.assertLess(steps.index(checks), steps.index(evaluation))
        self.assertLess(steps.index(checks), steps.index(health))
        self.assertIn("test_resolved_forecast_review.py", checks["run"])
        self.assertIn("test_forecast_provenance.py", checks["run"])
        # This daily job uses stdlib Python; SDK integration belongs to locked CI.
        self.assertNotIn("test_forecast_provenance_store.py", checks["run"])
        self.assertIn("test_review_bot_health.py", checks["run"])
        self.assertNotIn("env", checks)
        for step in steps:
            self.assertNotIn("${{", step.get("run", ""))
            if step not in (evaluation, health) and step.get("id") != "plan":
                self.assertNotIn("env", step)
        for step in steps[-3:-1]:
            self.assertIn("always()", step["if"])
            self.assertIn("steps.offline_checks.outcome == 'success'", step["if"])

    def test_initialization_is_explicit_manual_and_does_not_run_the_bot(self):
        workflow = self.workflows["initialize_publication_state.yaml"]
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
        confirmation = workflow["on"]["workflow_dispatch"]["inputs"]["confirmation"]
        self.assertEqual(confirmation["default"], "not-confirmed")
        step = workflow["jobs"]["initialize"]["steps"][-1]
        self.assertIn('--confirm-legacy-frozen-no-retries', step["run"])
        self.assertNotIn("--confirm-prior-runs-reconciled", step["run"])
        self.assertEqual(confirmation["options"], ["not-confirmed", "legacy-frozen-no-retries"])
        self.assertIn('"$PRIOR_RUNS_ACK"', step["run"])
        self.assertNotIn('inputs.confirmation', step["run"])
        self.assertNotIn('main.py', step["run"])
        self.assertEqual(step["env"]["PRIOR_RUNS_ACK"], "${{ inputs.confirmation }}")
