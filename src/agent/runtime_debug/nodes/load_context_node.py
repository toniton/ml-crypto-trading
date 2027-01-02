from __future__ import annotations

from typing import Any

from src.agent.router.nodes.extract_references import ExtractReferencesNode
from src.agent.runtime_debug.models import RuntimeErrorEvent, RuntimeIncident
from src.agent.runtime_debug.state import RuntimeDebugState
from src.agent.runtime_debug.tools import RuntimeDebugToolbox


class LoadContextNode:
    def __init__(self, toolbox: RuntimeDebugToolbox):
        self._toolbox = toolbox

    def __call__(self, state: RuntimeDebugState) -> dict[str, Any]:
        incident_id = state.get("incident_id")
        error_event = state.get("error_event")
        incident = state.get("incident")

        if incident_id and not incident:
            incident = self._toolbox.get_incident(incident_id)

        if incident and not error_event:
            events = self._toolbox.get_error_events(str(incident.id), limit=10)
            if events:
                matched = next(
                    (
                        e for e in events
                        if incident.asset and e.asset and e.asset.upper() == incident.asset.upper()
                    ),
                    None,
                )
                error_event = matched or events[0]

        if not error_event and not incident:
            order_id = self._resolve_order_id(state)
            if order_id:
                events = self._toolbox.get_error_events_by_order_id(order_id, limit=1)
                if isinstance(events, list) and events and isinstance(events[0], RuntimeErrorEvent):
                    error_event = events[0]
                    if error_event.incident_id:
                        candidate_inc = self._toolbox.get_incident(str(error_event.incident_id))
                        if isinstance(candidate_inc, RuntimeIncident):
                            incident = candidate_inc

        context: dict[str, Any] = {}
        if incident:
            context["incident_id"] = str(incident.id)
            context["asset"] = (error_event.asset if error_event and error_event.asset else incident.asset)
            context["exchange"] = incident.exchange
            context["occurrences"] = incident.occurrence_count

        if error_event and error_event.asset:
            last_commit = self._toolbox.get_last_successful_order_commit(error_event.asset)
            if last_commit:
                context["last_successful_commit"] = last_commit

        health_snapshot = self._toolbox.get_trading_health_snapshot()
        if health_snapshot:
            context["trading_health"] = health_snapshot

        machine_snapshot = self._toolbox.get_machine_snapshot()
        if machine_snapshot:
            context["machine"] = machine_snapshot

        return {
            "incident": incident,
            "error_event": error_event,
            "context": context,
            "investigation_attempts": state.get("investigation_attempts", 0) + 1,
        }

    @staticmethod
    def _resolve_order_id(state: RuntimeDebugState) -> str | None:
        request = state.get("request")
        if request and request.references and request.references.order_id:
            return request.references.order_id
        user_prompt = state.get("user_prompt", "")
        if not user_prompt:
            return None
        return ExtractReferencesNode.extract(user_prompt).order_id
