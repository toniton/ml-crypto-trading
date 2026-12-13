from __future__ import annotations

import copy
from typing import Any, Optional

from pydantic import BaseModel, Field, TypeAdapter
from pydantic.alias_generators import to_camel, to_snake

from src.configuration.strategies_config import StrategiesConfig
from src.configuration.strategy_config import StrategyType
from src.configuration.trading_config import TradingConfig
from src.trading.strategies.strategy_registry import StrategyRegistry


class ConfigField(BaseModel):
    path: str = Field(description="Dot-separated path that addresses this field in the config.")
    value: Any = Field(description="Current value of the field.")
    description: str = Field(description="Plain-language explanation of the field's purpose.")
    type: str = Field(description="Semantic type: decimal, int, bool, enum, or string.")
    mutable: bool = Field(description="Whether the field may be changed without a restart.")
    constraints: list[str] = Field(
        default_factory=list,
        description="Machine-checkable constraints, e.g. '0.50 <= value <= 0.95'.",
    )
    inherited_note: Optional[str] = Field(
        default=None,
        description="Effective value inherited from predefined defaults when the raw value is unset.",
    )


TRADING_CONFIG_ADAPTER: TypeAdapter[TradingConfig] = TypeAdapter(TradingConfig)
_TRADING_CONFIG_SCHEMA_CACHE: dict[str, Any] | None = None

MUTABILITY_KEY = "mutable"


def get_trading_config_json_schema() -> dict[str, Any]:
    global _TRADING_CONFIG_SCHEMA_CACHE
    if _TRADING_CONFIG_SCHEMA_CACHE is None:
        _TRADING_CONFIG_SCHEMA_CACHE = TRADING_CONFIG_ADAPTER.json_schema(by_alias=False)
    return copy.deepcopy(_TRADING_CONFIG_SCHEMA_CACHE)


def _unwrap_optional(field_schema: dict[str, Any]) -> dict[str, Any]:
    if "anyOf" in field_schema:
        non_null_branch = None
        for branch in field_schema["anyOf"]:
            if branch.get("type") != "null":
                non_null_branch = branch
                break
        if non_null_branch is not None:
            merged_schema: dict[str, Any] = dict(non_null_branch)
            for key, value in field_schema.items():
                if key not in ("anyOf", "default") and key not in merged_schema:
                    merged_schema[key] = value
            return merged_schema
    return field_schema


def _resolve_ref(field_schema: dict[str, Any], schema_defs: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in field_schema:
        ref_name = field_schema["$ref"].split("/")[-1]
        referenced_schema = schema_defs.get(ref_name, {})
        merged_schema: dict[str, Any] = dict(referenced_schema)
        for key, value in field_schema.items():
            if key != "$ref" and key not in merged_schema:
                merged_schema[key] = value
        return merged_schema
    return field_schema


def _effective_schema(field_schema: dict[str, Any], schema_defs: dict[str, Any]) -> dict[str, Any]:
    unwrapped_schema = _unwrap_optional(field_schema)
    if "$ref" in unwrapped_schema:
        return _resolve_ref(unwrapped_schema, schema_defs)
    return unwrapped_schema


_JSON_TYPE_MAP = {
    "number": "decimal",
    "integer": "int",
    "string": "string",
    "boolean": "bool",
}


def _derive_type(field_schema: dict[str, Any], schema_defs: dict[str, Any]) -> str:
    effective_schema = _effective_schema(field_schema, schema_defs)
    if "enum" in effective_schema:
        return "enum"
    json_type = effective_schema.get("type")
    if json_type == "array":
        item_schema = _effective_schema(effective_schema.get("items", {}), schema_defs)
        return "list[enum]" if "enum" in item_schema else "list"
    return _JSON_TYPE_MAP.get(str(json_type), "string")


def _derive_constraints(field_schema: dict[str, Any], schema_defs: dict[str, Any]) -> list[str]:
    effective_schema = _effective_schema(field_schema, schema_defs)
    constraints: list[str] = []

    if "enum" in effective_schema:
        allowed_values = ", ".join(str(value) for value in effective_schema["enum"])
        constraints.append(f"value in {{{allowed_values}}}")
        return constraints

    if effective_schema.get("type") == "array":
        item_schema = _effective_schema(effective_schema.get("items", {}), schema_defs)
        if "enum" in item_schema:
            allowed_values = ", ".join(str(value) for value in item_schema["enum"])
            constraints.append(f"list of values in {{{allowed_values}}}, or null for all")
        return constraints

    if "exclusiveMinimum" in effective_schema:
        constraints.append(f"value > {effective_schema['exclusiveMinimum']}")
    elif "minimum" in effective_schema:
        constraints.append(f"value >= {effective_schema['minimum']}")

    if "exclusiveMaximum" in effective_schema:
        constraints.append(f"value < {effective_schema['exclusiveMaximum']}")
    elif "maximum" in effective_schema:
        constraints.append(f"value <= {effective_schema['maximum']}")

    if "minLength" in effective_schema:
        if effective_schema["minLength"] == 1:
            constraints.append("value is a non-empty string")
        else:
            constraints.append(f"value length >= {effective_schema['minLength']}")

    return constraints


def _has_mutability_flag(field_schema: dict[str, Any]) -> bool:
    return MUTABILITY_KEY in field_schema or MUTABILITY_KEY in _unwrap_optional(field_schema)


def _derive_mutable(field_schema: dict[str, Any]) -> bool:
    if MUTABILITY_KEY in field_schema:
        return bool(field_schema[MUTABILITY_KEY])
    unwrapped_schema = _unwrap_optional(field_schema)
    return bool(unwrapped_schema.get(MUTABILITY_KEY, False))


def find_fields_missing_mutability() -> list[str]:
    trading_config_schema = get_trading_config_json_schema()
    missing_flags: list[str] = []

    def collect_missing(owner_name: str, owner_schema: dict[str, Any]) -> None:
        for field_name, field_schema in owner_schema.get("properties", {}).items():
            if not _has_mutability_flag(field_schema):
                missing_flags.append(f"{owner_name}.{field_name}")

    collect_missing(trading_config_schema.get("title", "TradingConfig"), trading_config_schema)
    for def_name, def_schema in trading_config_schema.get("$defs", {}).items():
        if "properties" in def_schema:
            collect_missing(def_name, def_schema)

    return missing_flags


def _derive_description(field_schema: dict[str, Any], schema_defs: dict[str, Any]) -> str:
    unwrapped_schema = _unwrap_optional(field_schema)
    if "description" in unwrapped_schema:
        return str(unwrapped_schema["description"])
    if "description" in field_schema:
        return str(field_schema["description"])
    if "$ref" in unwrapped_schema:
        referenced_schema = _resolve_ref(unwrapped_schema, schema_defs)
        if "description" in referenced_schema:
            return str(referenced_schema["description"])
    return ""


class ConfigurationSchema:
    def __init__(self, strategy_registry: Optional[StrategyRegistry] = None):
        self._strategy_registry = strategy_registry
        self._registry_loaded = strategy_registry is not None

    def _get_strategy_registry(self) -> Optional[StrategyRegistry]:
        if not self._registry_loaded:
            self._registry_loaded = True
            try:
                self._strategy_registry = StrategyRegistry(StrategiesConfig().strategies)
            except (OSError, ValueError):
                self._strategy_registry = None
        return self._strategy_registry

    def _inherited_strategy_note(
            self,
            field_name: str,
            list_entry: dict,
            item_field_name: str,
            raw_value: Any,
    ) -> Optional[str]:
        if field_name != "strategies" or item_field_name != "expression" or raw_value is not None:
            return None
        if str(list_entry.get("type", "")).upper() != StrategyType.DYNAMIC.value:
            return None
        strategy_name = str(list_entry.get("name", ""))
        registry = self._get_strategy_registry()
        predefined = registry.find(strategy_name) if registry and strategy_name else None
        if predefined is not None and predefined.expression is not None:
            return f"inherited from strategies.yaml: {predefined.expression!r}"
        return None

    @staticmethod
    def asset_symbol(asset_entry: dict) -> str:
        return f"{asset_entry.get('base_ticker_symbol', '?')}_{asset_entry.get('quote_ticker_symbol', '?')}"

    @staticmethod
    def find_asset_entry(raw_config: dict, symbol: str) -> Optional[dict]:
        for asset_entry in raw_config.get("assets", []):
            if ConfigurationSchema.asset_symbol(asset_entry) == symbol:
                return asset_entry
        return None

    @staticmethod
    def strategy_key(strategy_entry: dict) -> str:
        name = strategy_entry.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
        class_name = strategy_entry.get("class_name")
        if isinstance(class_name, str) and class_name.strip():
            return class_name.strip()
        return ""

    @staticmethod
    def find_asset_strategy_entry(asset_entry: dict, strategy_name: str) -> Optional[dict]:
        strategies = asset_entry.get("strategies")
        if not isinstance(strategies, list):
            return None
        for strategy_entry in strategies:
            if isinstance(strategy_entry, dict) and ConfigurationSchema.strategy_key(strategy_entry) == strategy_name:
                return strategy_entry
        return None

    @staticmethod
    def entry_key(list_entry: dict) -> str:
        if "base_ticker_symbol" in list_entry or "quote_ticker_symbol" in list_entry:
            return ConfigurationSchema.asset_symbol(list_entry)
        return ConfigurationSchema.strategy_key(list_entry)

    @staticmethod
    def _find_list_entry(list_entries: list, key: str) -> Optional[dict]:
        for list_entry in list_entries:
            if isinstance(list_entry, dict) and ConfigurationSchema.entry_key(list_entry) == key:
                return list_entry
        return None

    @staticmethod
    def _resolve_dict_key(mapping: dict, key: str) -> Optional[str]:
        camel_key = to_camel(key)
        if camel_key != key and camel_key in mapping:
            return camel_key
        if key in mapping:
            return key
        snake_key = to_snake(key)
        if snake_key != key and to_camel(snake_key) == key and snake_key in mapping:
            return snake_key
        return None

    @staticmethod
    def resolve_catalog_path(path: str, catalog_by_path: dict[str, ConfigField]) -> Optional[str]:
        if path in catalog_by_path:
            return path
        parts = path.split(".")
        normalized_parts: list[str] = []
        changed = False
        for idx, part in enumerate(parts):
            is_asset_symbol = idx == 1 and parts[0] == "assets"
            is_strategy_key = (
                idx == 3 and len(parts) > 3 and parts[0] == "assets" and parts[2] == "strategies"
            )
            if is_asset_symbol or is_strategy_key:
                normalized_parts.append(part)
                continue
            snake = to_snake(part)
            if snake != part and to_camel(snake) == part:
                normalized_parts.append(snake)
                changed = True
            else:
                normalized_parts.append(part)
        if not changed:
            return None
        candidate = ".".join(normalized_parts)
        return candidate if candidate in catalog_by_path else None

    @staticmethod
    def _descend_path(root: dict, path_parts: list[str]) -> Any:
        current_value: Any = root
        for part in path_parts:
            if isinstance(current_value, list):
                current_value = ConfigurationSchema._find_list_entry(current_value, part)
                if current_value is None:
                    return None
                continue
            if not isinstance(current_value, dict):
                return None
            resolved_key = ConfigurationSchema._resolve_dict_key(current_value, part)
            if resolved_key is None:
                return None
            current_value = current_value[resolved_key]
        return current_value

    @staticmethod
    def get_value(raw_config: dict, path: str) -> Any:
        return ConfigurationSchema._descend_path(raw_config, path.split("."))

    @staticmethod
    def set_value(
            raw_config: dict,
            path: str,
            value: Any,
            *,
            allow_create: bool = False,
            create_missing: bool = False,
    ) -> bool:
        create = allow_create or create_missing
        path_parts = path.split(".")
        current_value: Any = raw_config
        for part in path_parts[:-1]:
            if isinstance(current_value, list):
                current_value = ConfigurationSchema._find_list_entry(current_value, part)
                if current_value is None:
                    return False
                continue
            if not isinstance(current_value, dict):
                return False
            resolved_key = ConfigurationSchema._resolve_dict_key(current_value, part)
            if resolved_key is None or current_value[resolved_key] is None:
                if not create:
                    return False
                camel_key = to_camel(part)
                if camel_key != part:
                    current_value.pop(camel_key, None)
                current_value[part] = {}
                resolved_key = part
            current_value = current_value[resolved_key]

        last_part = path_parts[-1]
        if not isinstance(current_value, dict):
            return False
        resolved_last = ConfigurationSchema._resolve_dict_key(current_value, last_part)
        if not create and resolved_last is None:
            return False
        snake_last = to_snake(last_part)
        target_key = (
            snake_last
            if snake_last != last_part and to_camel(snake_last) == last_part
            else last_part
        )
        camel_last = to_camel(target_key)
        if camel_last != target_key:
            current_value.pop(camel_last, None)
        current_value[target_key] = value
        return True

    @staticmethod
    def parse_strategy_path(path: str) -> tuple[Optional[str], Optional[str]]:
        """Parse 'assets.<SYM>.strategies' or 'assets.<SYM>.strategies.<NAME>'."""
        parts = path.split(".")
        if len(parts) == 3 and parts[0] == "assets" and parts[2] == "strategies":
            return parts[1], None
        if len(parts) == 4 and parts[0] == "assets" and parts[2] == "strategies":
            return parts[1], parts[3]
        return None, None

    @staticmethod
    def add_strategy(
            raw_config: dict, asset_symbol: str, strategy_payload: dict[str, Any]
    ) -> tuple[bool, str]:
        asset_entry = ConfigurationSchema.find_asset_entry(raw_config, asset_symbol)
        if asset_entry is None:
            return False, f"Unknown asset '{asset_symbol}'."
        strategy_name = ConfigurationSchema.strategy_key(strategy_payload)
        if not strategy_name:
            return False, "Strategy payload must include 'name' or 'class_name'."
        strategies = asset_entry.get("strategies")
        if strategies is None:
            strategies = []
            asset_entry["strategies"] = strategies
        if ConfigurationSchema.find_asset_strategy_entry(asset_entry, strategy_name) is not None:
            return False, f"Strategy '{strategy_name}' already exists on asset '{asset_symbol}'."
        strategies.append(copy.deepcopy(strategy_payload))
        return True, ""

    @staticmethod
    def remove_strategy(raw_config: dict, asset_symbol: str, strategy_name: str) -> tuple[bool, str]:
        asset_entry = ConfigurationSchema.find_asset_entry(raw_config, asset_symbol)
        if asset_entry is None:
            return False, f"Unknown asset '{asset_symbol}'."
        strategies = asset_entry.get("strategies")
        if not isinstance(strategies, list):
            return False, f"Asset '{asset_symbol}' has no strategies configured."
        for idx, entry in enumerate(strategies):
            if isinstance(entry, dict) and ConfigurationSchema.strategy_key(entry) == strategy_name:
                strategies.pop(idx)
                return True, ""
        return False, f"Strategy '{strategy_name}' not found on asset '{asset_symbol}'."

    def _build_config_field(
            self,
            raw_config: dict,
            path: str,
            field_schema: dict,
            schema_defs: dict,
            inherited_note: Optional[str] = None,
    ) -> ConfigField:
        return ConfigField(
            path=path,
            value=self.get_value(raw_config, path),
            description=_derive_description(field_schema, schema_defs),
            type=_derive_type(field_schema, schema_defs),
            mutable=_derive_mutable(field_schema),
            constraints=_derive_constraints(field_schema, schema_defs),
            inherited_note=inherited_note,
        )

    def _expand_object_fields(
            self,
            raw_config: dict,
            base_path: str,
            properties: dict[str, Any],
            schema_defs: dict[str, Any],
    ) -> list[ConfigField]:
        fields: list[ConfigField] = []
        for field_name, field_schema in properties.items():
            path = f"{base_path}.{field_name}" if base_path else field_name
            effective_schema = _effective_schema(field_schema, schema_defs)
            if "properties" in effective_schema:
                fields.extend(
                    self._expand_object_fields(
                        raw_config,
                        path,
                        effective_schema["properties"],
                        schema_defs,
                    )
                )
            else:
                fields.append(self._build_config_field(raw_config, path, field_schema, schema_defs))
        return fields

    def _build_top_level_fields(self, raw_config: dict, schema_properties: dict, schema_defs: dict) -> list[ConfigField]:
        top_level_props = {
            name: schema for name, schema in schema_properties.items() if name != "assets"
        }
        return self._expand_object_fields(raw_config, "", top_level_props, schema_defs)

    def _build_list_item_fields(
            self,
            raw_config: dict,
            asset_symbol: str,
            field_name: str,
            list_entries: list,
            item_schema: dict,
            schema_defs: dict,
    ) -> list[ConfigField]:
        item_properties = item_schema.get("properties", {})
        if not item_properties:
            return []

        fields: list[ConfigField] = []
        for list_entry in list_entries or []:
            if not isinstance(list_entry, dict):
                continue
            entry_key = ConfigurationSchema.entry_key(list_entry)
            if not entry_key:
                continue
            for item_field_name, item_field_schema in item_properties.items():
                path = f"assets.{asset_symbol}.{field_name}.{entry_key}.{item_field_name}"
                effective_schema = _effective_schema(item_field_schema, schema_defs)
                if "properties" in effective_schema:
                    fields.extend(
                        self._expand_object_fields(
                            raw_config, path, effective_schema["properties"], schema_defs
                        )
                    )
                else:
                    inherited_note = self._inherited_strategy_note(
                        field_name, list_entry, item_field_name, self.get_value(raw_config, path)
                    )
                    fields.append(
                        self._build_config_field(
                            raw_config, path, item_field_schema, schema_defs, inherited_note=inherited_note
                        )
                    )
        return fields

    def _build_nested_object_fields(
            self,
            raw_config: dict,
            asset_symbol: str,
            field_name: str,
            nested_properties: dict,
            schema_defs: dict,
    ) -> list[ConfigField]:
        return self._expand_object_fields(
            raw_config, f"assets.{asset_symbol}.{field_name}", nested_properties, schema_defs
        )

    def _build_asset_fields(self, raw_config: dict, asset_properties: dict, schema_defs: dict) -> list[ConfigField]:
        fields: list[ConfigField] = []
        for asset_entry in raw_config.get("assets", []):
            asset_symbol = self.asset_symbol(asset_entry)
            for field_name, field_schema in asset_properties.items():
                effective_schema = _effective_schema(field_schema, schema_defs)

                if effective_schema.get("type") == "array":
                    item_schema = _effective_schema(effective_schema.get("items", {}), schema_defs)
                    fields.extend(
                        self._build_list_item_fields(
                            raw_config,
                            asset_symbol,
                            field_name,
                            asset_entry.get(field_name, []),
                            item_schema,
                            schema_defs,
                        )
                    )
                    continue

                if "properties" in effective_schema:
                    fields.extend(
                        self._build_nested_object_fields(
                            raw_config,
                            asset_symbol,
                            field_name,
                            effective_schema["properties"],
                            schema_defs,
                        )
                    )
                    continue

                path = f"assets.{asset_symbol}.{field_name}"
                fields.append(self._build_config_field(raw_config, path, field_schema, schema_defs))
        return fields

    def build_field_catalog(self, raw_config: dict) -> list[ConfigField]:
        trading_config_schema = get_trading_config_json_schema()
        schema_defs = trading_config_schema.get("$defs", {})
        schema_properties = trading_config_schema.get("properties", {})

        fields = self._build_top_level_fields(raw_config, schema_properties, schema_defs)

        asset_schema = _effective_schema(schema_properties.get("assets", {}).get("items", {}), schema_defs)
        asset_properties = asset_schema.get("properties", {})
        fields.extend(self._build_asset_fields(raw_config, asset_properties, schema_defs))

        return fields

    def render_catalog(self, fields: list[ConfigField]) -> str:
        lines = ["Current configuration fields available to change:"]
        for field in sorted(fields, key=lambda f: f.path):
            mutability_label = "editable" if field.mutable else "locked"
            inherited_suffix = f" ({field.inherited_note})" if field.inherited_note else ""
            lines.append(
                f"- {field.path} [{mutability_label}, {field.type}] = {field.value!r}{inherited_suffix} "
                f"-- {field.description}"
            )
            for constraint in field.constraints:
                lines.append(f"    constraint: {constraint}")
        return "\n".join(lines)
