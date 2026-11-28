"""Billing as a kernel plugin (docs/kernel-refactor/billing-plugin.md).

The kernel no longer imports this package. What it called directly is
registered here and reached through ``agent.extensions``:

- ``CreditMeter`` (the model meter): ``UsageMeter.start`` admits and opens the
  meter of every model call, at the place ``agent.llm`` used to call it; the
  kernel settles it with ``UsageMeter.finish``. The price step for compaction
  is ``billing.pricing.long_context_cutoff``.

``BILLING_MODE`` (off, shadow, enforce) is still read per call by
``billing.service``, so the plugin is registered in every mode. Every name is
looked up when it is called, so ``billing.service.UsageMeter.start`` stays
the place tests replace.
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


class BillingPlugin:
    name = "billing"

    def register(self, registry) -> None:
        registry.set_model_meter(CreditMeter())
