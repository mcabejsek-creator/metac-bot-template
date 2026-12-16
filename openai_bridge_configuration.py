"""Explicit, dormant configuration for the bounded December OpenAI bridge.

No fallback is selected automatically. An available key, an exhausted donation,
or a successful idle run never authorizes switching the funding source.
"""

import json
import os
from datetime import datetime, timezone


SPONSORED_SOURCE = "metaculus_sponsored_openrouter"
BRIDGE_SOURCE = "openai_credit_bridge"
APPROVAL = "APPROVE_OPENAI_BRIDGE_10_USD_20261214"
MODEL_ID = "openai/gpt-4.1"
MODEL_VERSION = "vrchcab-gpt41-v3-openai-bridge-v1"
REPOSITORY = "mcabejsek-creator/metac-bot-template"
WORKFLOW_REF = REPOSITORY + "/.github/workflows/run_bot_automatic.yaml@refs/heads/main"


class OpenAIBridgeConfigurationError(RuntimeError):
    pass


def configure_automatic_bridge(bot, *, environ=None):
    """Construct three guarded role objects without network or journal I/O."""
    env = os.environ if environ is None else environ
    source = env.get("VRCHCAB_AUTOMATIC_FUNDING_SOURCE", SPONSORED_SOURCE)
    if source in ("", SPONSORED_SOURCE):
        return False
    if source != BRIDGE_SOURCE:
        raise OpenAIBridgeConfigurationError("Unknown automatic funding source")
    if env.get("VRCHCAB_OPENAI_BRIDGE_APPROVAL") != APPROVAL:
        raise OpenAIBridgeConfigurationError("The bounded OpenAI funding bridge is not approved")
    if env.get("METACULUS_PUBLICATION_BACKEND") != "github":
        raise OpenAIBridgeConfigurationError("The OpenAI bridge requires the existing durable GitHub journal")
    if env.get("GITHUB_ACTIONS") == "true" and (
        env.get("GITHUB_REPOSITORY") != REPOSITORY
        or env.get("GITHUB_REF") != "refs/heads/main"
        or env.get("GITHUB_RUN_ATTEMPT") != "1"
        or env.get("GITHUB_WORKFLOW_REF") != WORKFLOW_REF
        or env.get("GITHUB_EVENT_NAME") not in {"push", "schedule", "workflow_dispatch"}
    ):
        raise OpenAIBridgeConfigurationError("The OpenAI bridge requires the first authorized main workflow attempt")

    from github_publication import configured_store
    from openai_bridge_budget import GitHubBridgeStorage, OpenAIBridgeBudget
    from openai_bridge_model import OpenAiBridgeClient, OpenAiBridgeModel

    # A dedicated secret and explicit organization/project are required. The
    # expired shadow key and a general OPENAI_API_KEY are never consulted.
    budget = OpenAIBridgeBudget(GitHubBridgeStorage(configured_store()))
    bridge = OpenAiBridgeClient(
        budget,
        env.get("VRCHCAB_OPENAI_BRIDGE_KEY", ""),
        env.get("VRCHCAB_OPENAI_BRIDGE_ORG_ID", ""),
        env.get("VRCHCAB_OPENAI_BRIDGE_PROJECT_ID", ""),
    )
    bot._openai_bridge = bridge
    for role in ("default", "parser", "summarizer"):
        bot._llms[role] = OpenAiBridgeModel(bridge, role=role)
    return True


def prepare_openai_bridge(bridge):
    """Only an approved route, after both inventories, may create its sidecar.

This never creates or resets the publication journal. A registered missing
sidecar remains a hard error. Initialization is idempotent for intact state.
"""
    from decimal import Decimal
    from fixed_search_research import PHASES
    from openai_bridge_budget import (
        ENDS_AT, MIN_PRIMARY_REQUEST_RESERVE_USD,
        OpenAIBridgeBudgetExhausted, OpenAIBridgeExpired,
    )

    if datetime.now(timezone.utc) >= ENDS_AT:
        raise OpenAIBridgeExpired("OpenAI credit bridge authorization expired")
    bridge.budget.storage.initialize_once()
    status = bridge.budget.preflight()
    # Each phase needs both planning and synthesis. Avoid paying for another
    # plan when even the minimal four calls cannot fit the remaining allowance.
    # This is only an early stop. Every POST still needs its own full reservation.
    if Decimal(status["remaining_usd"]) < len(PHASES) * 2 * MIN_PRIMARY_REQUEST_RESERVE_USD:
        raise OpenAIBridgeBudgetExhausted("Insufficient allowance to start both research phases")
    return status


def record_openai_bridge_pause(error, *, environ=None):
    """Expose a known cap/expiry pause; other failures keep their failure status."""
    from openai_bridge_budget import (
        BRIDGE_ID, ENDS_AT, TOTAL_BUDGET_USD,
        OpenAIBridgeBudgetExhausted, OpenAIBridgeExpired,
    )

    if isinstance(error, OpenAIBridgeExpired):
        reason = "authorization_expired"
    elif isinstance(error, OpenAIBridgeBudgetExhausted):
        reason = "reservation_limit_reached"
    else:
        raise OpenAIBridgeConfigurationError("Only a verified bridge cap or expiry may pause funding")
    result = {
        "status": "funding_paused", "reason": reason,
        "funding_source": BRIDGE_SOURCE, "bridge_id": BRIDGE_ID,
        "lifetime_reservation_limit_usd": str(TOTAL_BUDGET_USD),
        "ends_at_utc": ENDS_AT.isoformat().replace("+00:00", "Z"),
        "verified_forecasts": 0,
        "provider_balance_verified": False,
    }
    env = os.environ if environ is None else environ
    if env.get("GITHUB_ACTIONS") == "true":
        output_path = env.get("GITHUB_OUTPUT")
        if not output_path:
            raise OpenAIBridgeConfigurationError("OpenAI funding pause output unavailable")
        with open(output_path, "a", encoding="utf-8") as output:
            output.write("run_status=funding_paused\nfunding_status=paused\nverified_forecasts=0\n")
        summary_path = env.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as summary:
                summary.write("## Forecasting paused: bounded OpenAI funding\n\n"
                              "Reason: " + reason + ".\n\n"
                              "Lifetime conservative reservation limit: USD "
                              + str(TOTAL_BUDGET_USD) + ". No automatic reset or provider fallback.\n\n"
                              "This is an application allowance, not a live grant-balance check.\n")
        print("::warning title=Forecast funding paused::The bounded OpenAI funding allowance is unavailable; no successor requested.")
    print("AUTOMATIC_RUN_STATUS " + json.dumps(result, sort_keys=True))
    return result
