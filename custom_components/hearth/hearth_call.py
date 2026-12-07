"""The one way Hearth calls a Home Assistant service (D74).

Every call carries a Context whose `parent_id` is set and whose `user_id` is not. Home Assistant treats a context with a
parent as an automation's doing, so an integration that watches the thermostat (ha-chauffage, for one) can tell Hearth's
writes from a person's. Hearth itself still recognises its own writes by its write log, and still judges a change a
person's only when its context carries a user (D47), so nothing in override detection reads this context.
"""

from __future__ import annotations

from typing import Any, Final

from homeassistant.core import Context, HomeAssistant, ServiceResponse
from homeassistant.util.ulid import ulid_now

# One root id per process. Each call gets its own child context (fresh id) pointing at it.
PARENT_CONTEXT_ID: Final[str] = ulid_now()


def hearth_context() -> Context:
    """A context for one Hearth write: a new id, a parent, and no user."""
    return Context(parent_id=PARENT_CONTEXT_ID)


async def async_call_service(
    hass: HomeAssistant,
    domain: str,
    service: str,
    service_data: dict[str, Any] | None = None,
    *,
    blocking: bool = True,
    return_response: bool = False,
) -> ServiceResponse:
    """hass.services.async_call with Hearth's parent context. Every service call in the integration goes through here."""
    return await hass.services.async_call(
        domain,
        service,
        service_data,
        blocking=blocking,
        context=hearth_context(),
        return_response=return_response,
    )
