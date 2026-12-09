"""Billing as a kernel plugin (4bb0d546:docs/kernel-refactor/billing-plugin.md).

The kernel no longer imports this package. What it called directly is
registered here and reached through ``agent.extensions``:

- ``CreditMeter`` (the model meter): ``UsageMeter.start`` admits and opens the
  meter of every model call, at the place ``agent.model.llm`` used to call it; the
  kernel settles it with ``UsageMeter.finish``. The price step for compaction
  is ``billing.pricing.long_context_cutoff``.
- ``PartnerChatRouter`` (the chat router): API-key conversations and the
  sessions they start resolve each step's model through
  ``billing.partner.PartnerRoute`` instead of the product chat route.
- ``PlanConfirmationGate`` (an answer gate): the confirming answer of a priced
  plan card is checked against the balance and the credit cap before anything
  applies it, and the plan is stamped confirmed in the transaction that
  accepts it (``billing.plan_quote``).

Its lifecycle: ``startup`` checks the deployment's currency and plans before
any scheduler or worker starts (startup stops on a bad one);
``start_background`` loads the operator's pricing rules before the first
request and keeps them fresh until ``stop_background``.

``BILLING_MODE`` (off, shadow, enforce) is still read per call by
``billing.service``, so the plugin is registered in every mode. Every name is
looked up when it is called, so ``billing.service.UsageMeter.start`` and the
``billing.plan_quote`` functions stay the places tests replace.
"""
from __future__ import annotations


class CreditMeter:
    name = "billing.usage_meter"

    async def start(self, *, model_id, session_id, user_id, message_id, kind):
        from billing.service import UsageMeter
        return await UsageMeter.start(model_id=model_id, session_id=session_id,
                                      user_id=user_id, message_id=message_id, kind=kind)

    def long_context_cutoff(self, model_id):
        from billing.pricing import long_context_cutoff
        return long_context_cutoff(model_id)


class PlanConfirmationGate:
    name = "billing.plan_quote"

    async def check(self, session_id, questions, answers):
        from billing.plan_quote import gate_answer
        await gate_answer(session_id, questions, answers)

    def accepted_locked(self, session, questions, answers):
        from billing.plan_quote import mark_confirmed
        mark_confirmed(session, questions, answers)


class CompletionReward:
    async def record_locked(self, db, session, part: dict) -> None:
        from billing.completion_reward import enqueue_reward, record_delivery

        if session.light_entry and await record_delivery(db, session, part):
            enqueue_reward(db, session.workspace_id)


class PartnerChatRouter:
    """API-key conversations, and the Task and scheduled sessions they start, keep the partner route.

    Their steps call the deployment's partner chat model
    (``billing.partner.resolve_partner_turn``) and choose their reasoning;
    every other conversation stays on the product route.
    """

    name = "billing.partner_chat"

    async def route(self, session):
        from billing import partner
        from core.config import get_config

        if session is None or not await partner.follows_partner_route(session):
            return None
        return partner.PartnerRoute.open(session, get_config())


class StaleVoiceCalls:
    """Every voice call is billed once, even one whose worker died mid-call (``voice.calls.finish_stale``)."""

    name = "billing.voice_calls"

    async def recover(self) -> int:
        from voice.calls import finish_stale
        return await finish_stale()


class BillingPlugin:
    name = "billing"
    background_services = frozenset({"pricing"})

    def register(self, registry) -> None:
        from billing.image_charges import ImageChargeRecovery
        registry.add_recovery_hook(ImageChargeRecovery())
        registry.add_recovery_hook(StaleVoiceCalls())
        registry.set_model_meter(CreditMeter())
        registry.set_file_delivery(CompletionReward())
        registry.add_answer_gate(PlanConfirmationGate())
        registry.set_chat_router(PartnerChatRouter())

    async def startup(self, app) -> None:
        from billing.denomination import check_deployment_denomination
        from billing.plans import check_deployment_plans
        check_deployment_denomination()
        check_deployment_plans()

    async def start_background(self, app) -> None:
        # Load once so the first quote already sees the operator's rules, then
        # keep the process-local cache within REFRESH_SECONDS of the database.
        from billing import rules
        try:
            await rules.start()
        except Exception as e:
            from core.log import create_logger
            create_logger("billing.plugin").warning(
                f"Pricing rules unavailable at startup (base rates.json applies): {e}")

    def stop_background(self, app) -> dict:
        from billing import rules
        return {"pricing": rules.stop()}
