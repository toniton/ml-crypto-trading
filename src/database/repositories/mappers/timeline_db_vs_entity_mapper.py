from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from src.core.severity import Severity
from src.database.dao.timeline_item_dao import TimelineItemDao
from src.events.decision_models import ArtifactRef, EntityRef
from src.timeline.timeline_models import TimelineCategory, TimelineItem
from src.trading.helpers.format_helper import FormatHelper


def _to_aware_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class TimelineDBVSEntityMapper:
    @staticmethod
    def map_to_db(entity: TimelineItem) -> TimelineItemDao:
        parsed_dt = FormatHelper.parse_iso_datetime(entity.timestamp)
        primary_entity_type = entity.primary_entity.type if entity.primary_entity else None
        primary_entity_id = entity.primary_entity.id if entity.primary_entity else None
        entities_data = (
            FormatHelper.to_json_compatible([e.to_dict() for e in entity.entities])
            if entity.entities
            else None
        )
        artifacts_data = (
            FormatHelper.to_json_compatible([a.to_dict() for a in entity.artifacts])
            if entity.artifacts
            else None
        )
        metadata_data = FormatHelper.to_json_compatible(entity.metadata or {})
        if entity.title_key or entity.summary_key or entity.message_params:
            metadata_data = dict(metadata_data) if isinstance(metadata_data, dict) else {}
            metadata_data["_i18n"] = FormatHelper.to_json_compatible(
                {
                    "title_key": entity.title_key,
                    "summary_key": entity.summary_key,
                    "message_params": entity.message_params,
                }
            )
        category_val = entity.category.value if isinstance(entity.category, TimelineCategory) else entity.category

        return TimelineItemDao(
            id=entity.timeline_id,
            timestamp=parsed_dt,
            category=category_val,
            severity=entity.severity,
            title=entity.title,
            summary=entity.summary,
            correlation_id=entity.correlation_id,
            causation_id=entity.causation_id,
            actor_type=entity.actor_type,
            actor_id=entity.actor_id,
            primary_entity_type=primary_entity_type,
            primary_entity_id=primary_entity_id,
            entities=entities_data,
            artifacts=artifacts_data,
            metadata_=metadata_data,
        )

    @staticmethod
    def _extract_i18n(
        raw_metadata: object,
    ) -> tuple[dict, Optional[str], Optional[str], dict]:
        if not isinstance(raw_metadata, dict):
            return {}, None, None, {}
        metadata_dict = dict(raw_metadata)
        i18n_block = metadata_dict.pop("_i18n", None)
        if not isinstance(i18n_block, dict):
            return metadata_dict, None, None, {}
        raw_title_key = i18n_block.get("title_key")
        raw_summary_key = i18n_block.get("summary_key")
        raw_params = i18n_block.get("message_params")
        title_key = str(raw_title_key) if isinstance(raw_title_key, str) else None
        summary_key = (
            str(raw_summary_key) if isinstance(raw_summary_key, str) else None
        )
        message_params = dict(raw_params) if isinstance(raw_params, dict) else {}
        return metadata_dict, title_key, summary_key, message_params

    @staticmethod
    def map_to_entity(dao: TimelineItemDao) -> TimelineItem:
        dt = _to_aware_utc(dao.timestamp)
        iso_timestamp = dt.isoformat() if dt else datetime.now(timezone.utc).isoformat()

        primary_entity = None
        if dao.primary_entity_type and dao.primary_entity_id:
            primary_entity = EntityRef(type=dao.primary_entity_type, id=dao.primary_entity_id)

        entities: list[EntityRef] = []
        if dao.entities and isinstance(dao.entities, list):
            entities = [
                EntityRef(type=item["type"], id=item["id"])
                for item in dao.entities
                if isinstance(item, dict) and "type" in item and "id" in item
            ]

        artifacts: list[ArtifactRef] = []
        if dao.artifacts and isinstance(dao.artifacts, list):
            artifacts = [
                ArtifactRef(type=item["type"], id=item["id"])
                for item in dao.artifacts
                if isinstance(item, dict) and "type" in item and "id" in item
            ]

        category_enum = TimelineCategory.SYSTEM
        if dao.category:
            try:
                category_enum = TimelineCategory(dao.category)
            except ValueError:
                category_enum = TimelineCategory.SYSTEM

        metadata_dict, title_key, summary_key, message_params = (
            TimelineDBVSEntityMapper._extract_i18n(dao.metadata_)
        )

        return TimelineItem(
            timeline_id=dao.id,
            timestamp=iso_timestamp,
            category=category_enum,
            severity=Severity.from_value(dao.severity, Severity.INFO),
            title=dao.title or "",
            summary=dao.summary or "",
            title_key=title_key,
            summary_key=summary_key,
            message_params=message_params,
            correlation_id=dao.correlation_id,
            causation_id=dao.causation_id,
            actor_type=dao.actor_type or "SYSTEM",
            actor_id=dao.actor_id,
            primary_entity=primary_entity,
            entities=entities,
            artifacts=artifacts,
            metadata=metadata_dict,
        )
