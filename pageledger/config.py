"""Configuration loading for the PageLedger alpha runner."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .adapters import check_adapter_name, load_adapter
from .aligner import load_schema_spec
from .grading import GRADES, merge_thresholds, validate_thresholds
from .policy import validate_policy_rules

# ---------------------------------------------------------------------------
# Known top-level keys for v0.1.  Unknown keys trigger a warning so users
# who try old flat-config patterns get a clear message.
# ---------------------------------------------------------------------------
_KNOWN_TOP_LEVEL = frozenset(
    {
        "schema_version",
        "classify",
        "dataset_citation",
        "language",
        "taxonomy",
        "schema",
        "run",
        "processing",
    }
)

_KNOWN_RUN_KEYS = frozenset(
    {
        "adapter",
        "adapter_order",
        "adapter_options",
        "budget",
        "grading",
        "max_rerun_depth",
        "max_consecutive_failures",
        "on_page_error",
        "pricing",
        "quarantine_if",
        "rerun_if",
        "retry",
    }
)

_BUDGET_KEYS = frozenset(
    {
        "max_pages",
        "max_tokens",
        "max_usd",
        "warn_pages",
        "warn_tokens",
        "warn_usd",
        "warn_at_percent",
        "unknown_usage",
    }
)
_SECTION_KEYS = {
    "run.budget": _BUDGET_KEYS,
    "run.pricing": frozenset({"cost_per_page", "cost_per_1k_tokens"}),
    "run.retry": frozenset({"max_retries", "backoff"}),
    "run.grading": frozenset({"review_below_grade", "thresholds"}),
    "classify": frozenset(
        {"adapter", "adapter_options", "hook", "hook_options", "min_confidence", "thresholds"}
    ),
}

_INTEGER_STRING = re.compile(r"-?(?:0|[1-9][0-9]*)\Z")
_NUMBER_STRING = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")


@dataclass(frozen=True)
class PageLedgerConfig:
    schema_version: str
    data: dict[str, Any]
    warnings: list[str] = field(default_factory=list)

    @property
    def default_review_type(self) -> str:
        page_types = _mapping_at(self.data, "taxonomy", "page_types")

        if "prose" in page_types:
            return "prose"
        if page_types:
            return next(iter(page_types))
        return "unclassified"

    @property
    def max_rerun_depth(self) -> int:
        value = _walk(self.data, "run", "max_rerun_depth")
        if value is None:
            return 2
        return _nonneg_number(value, "run.max_rerun_depth", cast=int)

    @property
    def adapter_name(self) -> str | None:
        order = self.adapter_order
        if order is not None:
            return str(order[0]["adapter"])
        value = _walk(self.data, "run", "adapter")
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError("run.adapter must be a non-empty string")
        return value

    @property
    def adapter_options(self) -> dict[str, Any]:
        order = self.adapter_order
        if order is not None:
            return dict(order[0]["adapter_options"])
        value = _walk(self.data, "run", "adapter_options")
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("run.adapter_options must be a mapping")
        for key in value:
            if not isinstance(key, str):
                raise ValueError("run.adapter_options keys must be strings")
        return value

    @property
    def adapter_order(self) -> list[dict[str, Any]] | None:
        run = _mapping_at(self.data, "run")
        if "adapter_order" not in run:
            return None
        if "adapter" in run:
            raise ValueError("run.adapter_order is mutually exclusive with run.adapter")
        if "adapter_options" in run:
            raise ValueError(
                "run.adapter_options cannot be used with run.adapter_order; "
                "put adapter_options on a chain entry"
            )
        value = run["adapter_order"]
        if not isinstance(value, list) or not value:
            raise ValueError("run.adapter_order must be a non-empty list")
        normalized: list[dict[str, Any]] = []
        for index, entry in enumerate(value):
            path = f"run.adapter_order[{index}]"
            if isinstance(entry, str):
                if not entry:
                    raise ValueError(f"{path} must be a non-empty adapter string")
                normalized.append({"adapter": entry, "adapter_options": {}})
                continue
            if not isinstance(entry, dict):
                raise ValueError(f"{path} must be an adapter string or a mapping")
            unknown = sorted(set(entry) - {"adapter", "adapter_options"})
            if unknown:
                raise ValueError(f"{path}.{unknown[0]} is not supported")
            adapter = entry.get("adapter")
            if not isinstance(adapter, str) or not adapter:
                raise ValueError(f"{path}.adapter must be a non-empty string")
            if "adapter_options" in entry and not isinstance(entry["adapter_options"], dict):
                raise ValueError(f"{path}.adapter_options must be a mapping")
            options = _options_mapping(
                entry.get("adapter_options"),
                f"{path}.adapter_options",
            )
            normalized.append({"adapter": adapter, "adapter_options": dict(options)})
        return normalized

    @property
    def named_adapters(self) -> list[tuple[str, dict[str, Any]]]:
        """Every adapter this config names, with the options it gives it."""
        pairs = [(entry["adapter"], entry["adapter_options"]) for entry in self.adapter_order or []]
        if self.adapter_order is None and self.adapter_name is not None:
            pairs.append((self.adapter_name, self.adapter_options))
        if self.classify_adapter is not None:
            pairs.append((self.classify_adapter, self.classify_adapter_options))
        return pairs

    @property
    def named_code(self) -> list[str]:
        """Every adapter or hook this config names, built-in or ``module:object``."""
        names = [entry["adapter"] for entry in self.adapter_order or []]
        names += [self.adapter_name, self.classify_adapter, self.classify_hook]
        return [name for name in names if name]

    @property
    def classify_adapter(self) -> str | None:
        return _optional_nonempty_string(
            _walk(self.data, "classify", "adapter"),
            "classify.adapter",
        )

    @property
    def classify_adapter_options(self) -> dict[str, Any]:
        return _options_mapping(
            _walk(self.data, "classify", "adapter_options"),
            "classify.adapter_options",
        )

    @property
    def classify_hook(self) -> str | None:
        return _optional_nonempty_string(
            _walk(self.data, "classify", "hook"),
            "classify.hook",
        )

    @property
    def classify_hook_options(self) -> dict[str, Any]:
        return _options_mapping(
            _walk(self.data, "classify", "hook_options"),
            "classify.hook_options",
        )

    @property
    def classify_thresholds(self) -> dict[str, int | float]:
        from .classifier import merge_classify_thresholds

        return merge_classify_thresholds(_walk(self.data, "classify", "thresholds"))

    @property
    def classify_min_confidence(self) -> float:
        value = _walk(self.data, "classify", "min_confidence")
        if value is None:
            return 0.5
        confidence = _nonneg_number(value, "classify.min_confidence")
        if confidence > 1:
            raise ValueError("classify.min_confidence must be between 0 and 1")
        return confidence

    @property
    def pricing(self) -> dict[str, Any]:
        return _mapping_at(self.data, "run", "pricing")

    @property
    def cost_per_page(self) -> float | None:
        return _nonneg_number(
            _walk(self.data, "run", "pricing", "cost_per_page"),
            "run.pricing.cost_per_page",
        )

    @property
    def cost_per_1k_tokens(self) -> float | None:
        return _nonneg_number(
            _walk(self.data, "run", "pricing", "cost_per_1k_tokens"),
            "run.pricing.cost_per_1k_tokens",
        )

    @property
    def budget_max_pages(self) -> int | None:
        return _nonneg_number(
            _walk(self.data, "run", "budget", "max_pages"),
            "run.budget.max_pages",
            cast=int,
        )

    @property
    def budget_max_tokens(self) -> int | None:
        return _nonneg_number(
            _walk(self.data, "run", "budget", "max_tokens"),
            "run.budget.max_tokens",
            cast=int,
        )

    @property
    def budget_max_usd(self) -> float | None:
        return _nonneg_number(
            _walk(self.data, "run", "budget", "max_usd"),
            "run.budget.max_usd",
        )

    def refuse_new_run_slips(self) -> None:
        """Slips a new run refuses before it starts, though a recorded config with them
        still loads (with a warning), so old runs stay readable: a misspelt budget key,
        which would silently drop a spending limit, and a misnamed later chain step."""
        for entry in self.adapter_order or []:
            check_adapter_name(entry["adapter"])
        budget = _mapping_at(self.data, "run", "budget")
        unknown = sorted(str(key) for key in budget if key not in _BUDGET_KEYS)
        if unknown:
            raise ValueError(
                f"run.budget has no key {unknown[0]!r}; the keys it takes are "
                + ", ".join(sorted(_BUDGET_KEYS))
            )

    @property
    def budget_unknown_usage(self) -> str:
        """What a run does when a page leaves a capped unit (tokens, dollars) unknown:
        ``stop`` before the next request (the default), or ``continue``."""
        value = _walk(self.data, "run", "budget", "unknown_usage")
        if value is None:
            return "stop"
        if not isinstance(value, str) or value not in {"stop", "continue"}:
            raise ValueError("run.budget.unknown_usage must be stop or continue")
        return str(value)

    @property
    def budget_warn_pages(self) -> int | None:
        return _nonneg_number(
            _walk(self.data, "run", "budget", "warn_pages"),
            "run.budget.warn_pages",
            cast=int,
        )

    @property
    def budget_warn_tokens(self) -> int | None:
        return _nonneg_number(
            _walk(self.data, "run", "budget", "warn_tokens"),
            "run.budget.warn_tokens",
            cast=int,
        )

    @property
    def budget_warn_usd(self) -> float | None:
        return _nonneg_number(
            _walk(self.data, "run", "budget", "warn_usd"),
            "run.budget.warn_usd",
        )

    @property
    def budget_warn_at_percent(self) -> float | None:
        warn_at_percent = _nonneg_number(
            _walk(self.data, "run", "budget", "warn_at_percent"),
            "run.budget.warn_at_percent",
        )
        if warn_at_percent is None:
            return None
        if warn_at_percent > 100:
            raise ValueError("run.budget.warn_at_percent must be between 0 and 100")
        return warn_at_percent

    @property
    def max_retries(self) -> int:
        value = _walk(self.data, "run", "retry", "max_retries")
        if value is None:
            return 0
        return _nonneg_number(value, "run.retry.max_retries", cast=int)

    @property
    def retry_backoff(self) -> str:
        value = _walk(self.data, "run", "retry", "backoff")
        if value is None:
            return "none"
        backoff = str(value)
        if not isinstance(backoff, str) or backoff not in {"none", "exponential"}:
            raise ValueError("run.retry.backoff must be 'none' or 'exponential'")
        return backoff

    @property
    def on_page_error(self) -> str:
        value = _walk(self.data, "run", "on_page_error")
        if value is None:
            return "stop"
        if not isinstance(value, str) or value not in {"stop", "continue"}:
            raise ValueError("run.on_page_error must be 'stop' or 'continue'")
        return value

    @property
    def max_consecutive_failures(self) -> int:
        value = _walk(self.data, "run", "max_consecutive_failures")
        if value is None:
            return 3
        return _nonneg_number(
            value,
            "run.max_consecutive_failures",
            cast=int,
        )

    @property
    def has_page_types(self) -> bool:
        """True when the config declares at least one page type to route pages by."""
        return bool(_mapping_at(self.data, "taxonomy", "page_types"))

    @property
    def default_action(self) -> str:
        page_types = _mapping_at(self.data, "taxonomy", "page_types")

        page_config = page_types.get(self.default_review_type)
        if isinstance(page_config, dict) and page_config.get("default_action"):
            return str(page_config["default_action"])
        return "review"

    def review_after_extraction(self, page_type: str) -> bool:
        """True when the taxonomy extracts pages of this type and still holds them for review."""
        page_config = _mapping_at(self.data, "taxonomy", "page_types").get(page_type)
        return isinstance(page_config, dict) and page_config.get("review") is True

    @property
    def default_prompt(self) -> str | None:
        page_types = _mapping_at(self.data, "taxonomy", "page_types")
        page_config = page_types.get(self.default_review_type)
        if isinstance(page_config, dict) and page_config.get("prompt"):
            return str(page_config["prompt"])
        return None

    @property
    def review_below_grade(self) -> str | None:
        """Grade threshold below which pages join the review queue.

        Null by default: grading annotates without changing review behavior
        unless the user opts in.
        """
        value = _walk(self.data, "run", "grading", "review_below_grade")
        if value is None:
            return None
        grade = str(value).upper()
        if grade not in GRADES:
            raise ValueError(f"run.grading.review_below_grade must be one of: {', '.join(GRADES)}")
        return grade

    @property
    def grading_thresholds(self) -> dict[str, dict[str, float]]:
        overrides = _walk(self.data, "run", "grading", "thresholds")
        validate_thresholds(overrides)
        return merge_thresholds(overrides)

    @property
    def rerun_rules(self) -> list[dict[str, Any]]:
        return validate_policy_rules(
            _walk(self.data, "run", "rerun_if"),
            "run.rerun_if",
        )

    @property
    def quarantine_rules(self) -> list[dict[str, Any]]:
        return validate_policy_rules(
            _walk(self.data, "run", "quarantine_if"),
            "run.quarantine_if",
        )

    @property
    def dataset_citation(self) -> dict[str, str] | None:
        citation = self.data.get("dataset_citation")
        if citation is None:
            return None

        # Shape and value types are validated during loading.
        label = citation.get("label")
        text = citation.get("text")
        if label or text:
            return {"label": label or "", "text": text or ""}
        return None

    @property
    def language(self) -> dict[str, str] | None:
        value = self.data.get("language")
        return value if isinstance(value, dict) else None


_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_config(path: Path, *, validate_adapter: bool = True) -> PageLedgerConfig:
    if not path.exists():
        raise ValueError(f"Config path does not exist: {path}")
    try:
        loaded = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
    except yaml.YAMLError as exc:
        raise ValueError(f"Could not parse config YAML: {path}") from exc
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Config must be a YAML mapping: {path}")

    schema_version = str(loaded.get("schema_version", "0.1"))
    if schema_version != "0.1":
        raise ValueError(f"Unsupported schema_version '{schema_version}'; expected '0.1'")
    config = PageLedgerConfig(schema_version=schema_version, data=loaded)
    _validate_config(config, validate_adapter=validate_adapter)
    return config


def _validate_config(config: PageLedgerConfig, *, validate_adapter: bool) -> None:
    _validate_mapping_sections(config.data)
    _validate_dataset_citation(config.data)
    _validate_language(config.data)
    _validate_taxonomy(config)
    load_schema_spec(config.data)
    _reject_flat_keys(config)
    _warn_unknown_top_level(config)
    _warn_unknown_run_keys(config)
    _warn_impossible_budget(config)
    _warn_unreachable_adapter_steps(config)

    # Each property raises ValueError on malformed config; touch them all.
    for prop in (
        "max_rerun_depth",
        "budget_max_usd",
        "budget_unknown_usage",
        "budget_warn_pages",
        "budget_warn_tokens",
        "budget_warn_usd",
        "budget_warn_at_percent",
        "budget_max_pages",
        "budget_max_tokens",
        "cost_per_page",
        "cost_per_1k_tokens",
        "max_retries",
        "retry_backoff",
        "on_page_error",
        "max_consecutive_failures",
        "adapter_name",
        "adapter_options",
        "adapter_order",
        "classify_adapter",
        "classify_adapter_options",
        "classify_hook",
        "classify_hook_options",
        "classify_thresholds",
        "classify_min_confidence",
        "review_below_grade",
        "grading_thresholds",
        "rerun_rules",
        "quarantine_rules",
    ):
        getattr(config, prop)
    if validate_adapter and config.adapter_name is not None:
        load_adapter(config.adapter_name, config.adapter_options)
    if validate_adapter and config.classify_adapter is not None:
        load_adapter(config.classify_adapter, config.classify_adapter_options)
    if validate_adapter and config.classify_hook is not None:
        from .classifier import load_classifier_hook

        load_classifier_hook(config.classify_hook, config.classify_hook_options)


def _validate_mapping_sections(data: dict[str, Any]) -> None:
    """Reject present config objects whose contents would otherwise be ignored."""
    for key in ("run", "classify", "dataset_citation", "schema"):
        if key in data and not isinstance(data[key], dict):
            raise ValueError(f"{key} must be a mapping")
    run = data.get("run", {})
    for key in ("budget", "retry", "pricing", "grading"):
        if key in run and not isinstance(run[key], dict):
            raise ValueError(f"run.{key} must be a mapping")
    classify = data.get("classify", {})
    for key in ("adapter_options", "hook_options", "thresholds"):
        if key in classify and not isinstance(classify[key], dict):
            raise ValueError(f"classify.{key} must be a mapping")


def _validate_dataset_citation(data: dict[str, Any]) -> None:
    citation = data.get("dataset_citation")
    if citation is None:
        return
    for key in ("label", "text"):
        value = citation.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"dataset_citation.{key} must be a string")


def _validate_language(data: dict[str, Any]) -> None:
    language = data.get("language")
    if language is None:
        return
    if not isinstance(language, dict):
        raise ValueError("language must be a mapping")
    unknown = sorted(set(language) - {"script", "orthography"})
    if unknown:
        raise ValueError(f"language.{unknown[0]} is not supported")
    script = language.get("script")
    if not isinstance(script, str) or script not in {
        "Cyrillic",
        "Latin",
        "Greek",
        "Arabic",
        "Devanagari",
    }:
        raise ValueError(
            "language.script must be one of: Cyrillic, Latin, Greek, Arabic, Devanagari"
        )
    if "orthography" in language and not (
        isinstance(language["orthography"], str) and language["orthography"] == "prereform"
    ):
        raise ValueError("language.orthography must be 'prereform'")


def _validate_taxonomy(config: PageLedgerConfig) -> None:
    taxonomy = config.data.get("taxonomy")
    if taxonomy is not None and not isinstance(taxonomy, dict):
        raise ValueError("taxonomy must be a mapping")

    if isinstance(taxonomy, dict) and "page_types" in taxonomy:
        page_types = taxonomy["page_types"]
        if not isinstance(page_types, dict):
            raise ValueError("taxonomy.page_types must be a mapping")
        if not page_types:
            config.warnings.append(
                "taxonomy.page_types is empty — every page will be classified as "
                "'unclassified' and routed to 'review'"
            )
        for name, page_config in page_types.items():
            if isinstance(page_config, dict) and not isinstance(
                page_config.get("review", False), bool
            ):
                raise ValueError(f"taxonomy.page_types.{name}.review must be true or false")


def _reject_flat_keys(config: PageLedgerConfig) -> None:
    """Reject old-style flat config keys that moved under taxonomy/run."""
    flat_keys = {
        "page_types": "taxonomy.page_types",
        "adapter": "run.adapter",
        "adapter_order": "run.adapter_order",
        "max_rerun_depth": "run.max_rerun_depth",
    }
    for flat, nested in flat_keys.items():
        if flat in config.data:
            raise ValueError(f"Use {nested}; flat {flat} is not supported")


def _warn_unknown_top_level(config: PageLedgerConfig) -> None:
    """Warn about unknown top-level keys that may be old-style flat config."""
    for key in config.data:
        if key not in _KNOWN_TOP_LEVEL:
            config.warnings.append(
                f"Unknown top-level key '{key}' — ignored. Known keys in "
                f"schema_version 0.1 are: {', '.join(sorted(_KNOWN_TOP_LEVEL))}"
            )


def _warn_unknown_run_keys(config: PageLedgerConfig) -> None:
    run = _mapping_at(config.data, "run")
    for key in run:
        if key not in _KNOWN_RUN_KEYS:
            config.warnings.append(f"Unknown run key '{key}' — ignored by schema_version 0.1")
    for name, known in _SECTION_KEYS.items():
        for key in _mapping_at(config.data, *name.split(".")):
            if key not in known:
                config.warnings.append(f"Unknown {name} key '{key}' — ignored")


def _warn_impossible_budget(config: PageLedgerConfig) -> None:
    """Warn when budget thresholds make enforcement impossible."""
    budget = _mapping_at(config.data, "run", "budget")
    if not budget:
        return
    warn_pct = config.budget_warn_at_percent
    if warn_pct is not None and warn_pct >= 100:
        config.warnings.append(
            "run.budget.warn_at_percent >= 100 — budget warnings will never fire"
        )
    if warn_pct is not None and warn_pct <= 0:
        config.warnings.append(
            "run.budget.warn_at_percent <= 0 — budget warnings fire on every page"
        )
    # warn_at_percent > 100 is rejected by the property, not warned
    max_usd = config.budget_max_usd
    if max_usd is not None and max_usd == 0:
        config.warnings.append(
            "run.budget.max_usd is 0 — dollar budget will be exceeded immediately"
        )
    for unit, warning, cap in (
        ("pages", config.budget_warn_pages, config.budget_max_pages),
        ("tokens", config.budget_warn_tokens, config.budget_max_tokens),
        ("usd", config.budget_warn_usd, config.budget_max_usd),
    ):
        if warning is not None and cap is not None and warning > cap:
            config.warnings.append(
                f"run.budget.warn_{unit}={warning} exceeds "
                f"run.budget.max_{unit}={cap} — it cannot provide advance "
                "warning before cap enforcement"
            )


def _warn_unreachable_adapter_steps(config: PageLedgerConfig) -> None:
    order = config.adapter_order
    if order is None or len(order) <= config.max_rerun_depth + 1:
        return
    first_unreachable = config.max_rerun_depth + 1
    config.warnings.append(
        "run.adapter_order steps at indexes "
        f"{first_unreachable}-{len(order) - 1} are unreachable with "
        f"run.max_rerun_depth={config.max_rerun_depth}"
    )


def _nonneg_number(value: Any, name: str, *, cast: Any = float) -> Any:
    if value is None:
        return None
    kind = "an integer" if cast is int else "a number"
    if isinstance(value, bool):
        raise ValueError(f"{name} must be {kind}")

    number: int | float
    if cast is int:
        if isinstance(value, int):
            number = value
        elif isinstance(value, str) and _INTEGER_STRING.fullmatch(value):
            number = int(value)
        else:
            raise ValueError(f"{name} must be an integer")
    else:
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str) and _NUMBER_STRING.fullmatch(value):
            number = float(value)
        else:
            raise ValueError(f"{name} must be a number")
        if not math.isfinite(number):
            raise ValueError(f"{name} must be a finite number")
    if number < 0:
        raise ValueError(f"{name} must be non-negative")
    return number


def _optional_nonempty_string(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _options_mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a mapping")
    if not all(isinstance(key, str) for key in value):
        raise ValueError(f"{name} keys must be strings")
    return value


def _walk(data: dict[str, Any], *path: str) -> Any:
    """Follow *path* through nested dicts; return None on any miss."""
    value: Any = data
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _mapping_at(data: dict[str, Any], *path: str) -> dict[str, Any]:
    value = _walk(data, *path)
    return value if isinstance(value, dict) else {}
