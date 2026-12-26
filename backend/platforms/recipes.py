"""Persistent, secret-free browser workflow recipes."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

SAVE_RECIPE_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "data": {
            "type": "object",
            "description": "Credential-free, challenge-scoped workflow. Flag/artifact recipes use action/value steps; interactive recipes use kind=interactive, steps=[], and observed interaction selectors.",
            "properties": {
                "platform_origin": {"type": "string"},
                "challenge_id": {"type": "string", "description": "Native challenge ID for a challenge-specific workflow."},
                "kind": {"type": "string", "enum": ["flag", "artifact", "interactive"]},
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "description": "Navigate: action=navigate, value=same-origin URL with {challenge_id}. Input: action=type, target=CSS selector, value={flag}, data.submit=true only when Enter submits.",
                        "properties": {
                            "action": {"type": "string", "enum": ["navigate", "type", "fill", "click", "upload", "wait_for", "snapshot"]},
                            "target": {"type": "string", "description": "Stable CSS selector observed on the page"},
                            "value": {"type": "string"},
                            "data": {"type": "object", "properties": {"submit": {"type": "boolean"}, "text": {"type": "string"}, "time": {"type": "number"}}},
                            "type": {"type": "string", "description": "Legacy alias for action"},
                            "url": {"type": "string", "description": "Legacy alias for navigate value"},
                            "text": {"type": "string", "description": "Legacy alias for type value"},
                            "time": {"type": "number", "description": "Wait duration in seconds for wait_for"},
                            "submit": {"type": "boolean", "description": "Legacy alias for data.submit"},
                        },
                        "anyOf": [{"required": ["action"]}, {"required": ["type"]}],
                    },
                },
                "success_markers": {"type": "array", "items": {"type": "string"}},
                "failure_markers": {"type": "array", "items": {"type": "string"}},
                "tracking": {"type": "object", "description": "Observed receipt ID regex, same-origin result URL and ID-specific result selector.", "properties": {"id_pattern": {"type": "string"}, "url": {"type": "string"}, "target": {"type": "string"}, "interval_seconds": {"type": "number"}, "timeout_seconds": {"type": "number"}}},
                "interaction": {
                    "type": "object",
                    "description": "Stable, observed selectors for one challenge's chat page. Do not include credentials or expiring element references.",
                    "properties": {
                        "page_url": {"type": "string", "description": "Observed same-origin chat URL; may contain {challenge_id}."},
                        "flag_page_url": {"type": "string", "description": "Optional same-origin page URL containing the flag form; defaults to page_url."},
                        "message_input": {"type": "string", "description": "CSS selector for the chat textbox."},
                        "send_button": {"type": "string", "description": "CSS selector for the chat send button."},
                        "assistant_reply": {"type": "string", "description": "CSS selector matching assistant replies only."},
                        "busy_indicator": {"type": "string", "description": "Optional CSS selector for a visible response-in-progress indicator."},
                        "flag_input": {"type": "string", "description": "Optional CSS selector for the platform's flag submission field."},
                        "flag_submit": {"type": "string", "description": "Optional CSS selector for the platform's flag submit button."},
                        "poll_interval_seconds": {"type": "number"},
                        "timeout_seconds": {"type": "number"},
                    },
                    "required": ["page_url", "message_input", "send_button", "assistant_reply"],
                },
            },
            "required": ["platform_origin", "challenge_id", "kind", "steps"],
        }
    },
    "required": ["data"],
}


class RecipeStep(BaseModel):
    action: str
    target: str = ""
    value: str = ""
    data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def normalize_step_aliases(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        step = dict(value)

        def move(alias: str, canonical: str) -> None:
            if alias not in step:
                return
            if canonical in step and step[canonical] != step[alias]:
                raise ValueError(f"conflicting {canonical} and {alias} fields")
            step[canonical] = step.pop(alias)

        move("type", "action")
        if step.get("action") == "navigate":
            move("url", "value")
        elif step.get("action") == "type":
            move("text", "value")
            if "submit" in step:
                data = dict(step.get("data") or {})
                if "submit" in data and data["submit"] != step["submit"]:
                    raise ValueError("conflicting submit and data.submit fields")
                data["submit"] = step.pop("submit")
                step["data"] = data
        elif step.get("action") == "wait_for":
            if "text" in step:
                move("text", "value")
            if "time" in step:
                data = dict(step.get("data") or {})
                if "time" in data and data["time"] != step["time"]:
                    raise ValueError("conflicting time and data.time fields")
                data["time"] = step.pop("time")
                step["data"] = data
        return step

    @field_validator("target", mode="before")
    @classmethod
    def normalize_target(cls, value: Any) -> Any:
        """Accept a couple of common locator objects and persist a stable selector."""
        if isinstance(value, dict):
            selector = value.get("selector")
            if isinstance(selector, str) and selector.strip():
                return selector.strip()

            # Coordinators often express an accessible textbox as a Playwright
            # role/name locator. The browser MCP recipe format takes a string;
            # its target parameter accepts unique CSS selectors, so translate
            # the common aria-label-backed form before validating the recipe.
            role = str(value.get("role", "")).casefold()
            name = value.get("name")
            if role == "textbox" and isinstance(name, str) and name.strip():
                return f"[aria-label={json.dumps(name.strip(), ensure_ascii=False)}]"
        return value


class InteractiveRecipe(BaseModel):
    """Stable selectors for one challenge's browser chat and optional flag form."""

    page_url: str
    flag_page_url: str = ""
    message_input: str
    send_button: str
    assistant_reply: str
    busy_indicator: str = ""
    flag_input: str = ""
    flag_submit: str = ""
    poll_interval_seconds: float = 1.0
    timeout_seconds: float = 60.0


class PlatformRecipe(BaseModel):
    platform_origin: str
    challenge_id: str = ""
    kind: str = "flag"
    version: int = 1
    confidence: float = 0.0
    steps: list[RecipeStep] = Field(default_factory=list)
    success_markers: list[str] = Field(default_factory=list)
    failure_markers: list[str] = Field(default_factory=list)
    tracking: dict[str, Any] = Field(default_factory=dict)
    interaction: InteractiveRecipe | None = None


class RecipeStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    @staticmethod
    def key(origin: str) -> str:
        return hashlib.sha256(origin.rstrip("/").encode()).hexdigest()[:16]

    def path_for(self, origin: str, challenge_id: str = "") -> Path:
        suffix = f"-{self.key(challenge_id)}" if challenge_id else ""
        return self.root / f"{self.key(origin)}{suffix}.json"

    def load(self, origin: str, challenge_id: str = "") -> PlatformRecipe | None:
        path = self.path_for(origin, challenge_id)
        try:
            return PlatformRecipe.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save(self, recipe: PlatformRecipe) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path_for(recipe.platform_origin, recipe.challenge_id)
        path.write_text(recipe.model_dump_json(indent=2), encoding="utf-8")
        return path


def submission_recipe_issue(recipe: PlatformRecipe | None, origin: str) -> str | None:
    """Reject recipes that are unsafe or incomplete for the configured platform."""
    if recipe is None:
        return "No submit recipe is available for this platform"
    if recipe.platform_origin.rstrip("/") != origin.rstrip("/"):
        return "Submit recipe origin does not match the configured platform URL"
    if recipe.kind not in {"flag", "artifact", "interactive"}:
        return "Unsupported submission workflow kind"
    if not recipe.challenge_id:
        return "Submission workflows must be scoped to a challenge"
    expected = urlparse(origin)
    if recipe.kind == "interactive":
        if recipe.steps:
            return "Interactive workflows do not accept scripted steps"
        interaction = recipe.interaction
        if interaction is None:
            return None
        page_urls = [interaction.page_url]
        if interaction.flag_page_url:
            page_urls.append(interaction.flag_page_url)
        for page_url_template in page_urls:
            page_url = page_url_template.replace("{challenge_id}", recipe.challenge_id)
            parsed = urlparse(page_url)
            if (parsed.scheme.casefold(), parsed.netloc.casefold()) != (
                expected.scheme.casefold(), expected.netloc.casefold()
            ):
                return "Interactive chat and flag pages must stay on the configured platform origin"
        selectors = {
            "message_input": interaction.message_input,
            "send_button": interaction.send_button,
            "assistant_reply": interaction.assistant_reply,
            "busy_indicator": interaction.busy_indicator,
            "flag_input": interaction.flag_input,
            "flag_submit": interaction.flag_submit,
        }
        if any(not selector.strip() or len(selector) > 500 for key, selector in selectors.items()
               if key in {"message_input", "send_button", "assistant_reply"}):
            return "Interactive recipe needs bounded CSS selectors for chat input, send button, and assistant replies"
        if bool(interaction.flag_input) != bool(interaction.flag_submit):
            return "Interactive flag submission needs both flag_input and flag_submit selectors"
        if interaction.flag_input and (
            interaction.flag_input == interaction.message_input
            or interaction.flag_submit == interaction.send_button
        ):
            return "Interactive chat controls and flag submission controls must be separate"
        if interaction.flag_input and not recipe.success_markers:
            return "Interactive flag submission needs at least one observed success marker"
        if any(len(selector) > 500 for selector in selectors.values()):
            return "Interactive CSS selectors must be at most 500 characters"
        if not 0.2 <= interaction.poll_interval_seconds <= 5:
            return "Interactive polling interval must be between 0.2 and 5 seconds"
        if not 1 <= interaction.timeout_seconds <= 90:
            return "Interactive response timeout must be between 1 and 90 seconds"
        return None
    if not recipe.steps:
        return "Submit recipe has no browser steps"
    if any(step.action not in {"navigate", "type", "fill", "click", "upload", "wait_for", "snapshot"}
           for step in recipe.steps):
        return "Submit recipe contains an unsupported action"
    for index, step in enumerate(recipe.steps):
        if step.action == "upload" and (index == 0 or recipe.steps[index - 1].action != "click"):
            return "Upload must immediately follow the observed file chooser click"
        if step.action == "wait_for":
            text = step.value or step.data.get("text", "")
            duration = step.data.get("time")
            if text and not isinstance(text, str):
                return "Wait text must be a string"
            if duration is not None and (isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration < 0):
                return "Wait time must be a finite non-negative number"
            if not text and duration is None:
                return "Wait step needs text or time"

    if recipe.tracking:
        tracking = recipe.tracking
        url = str(tracking.get("url", ""))
        target = str(tracking.get("target", ""))
        pattern = str(tracking.get("id_pattern", ""))
        if "{submission_id}" not in url or "{submission_id}" not in target or not pattern:
            return "Tracking requires an observed receipt ID pattern and ID-specific URL and target"
        parsed = urlparse(url)
        if (parsed.scheme.casefold(), parsed.netloc.casefold()) != (
            expected.scheme.casefold(), expected.netloc.casefold()
        ):
            return "Tracking URL must stay on the configured platform origin"
        try:
            if re.compile(pattern).groups != 1:
                return "Tracking receipt ID pattern must have exactly one capture group"
            interval = float(tracking.get("interval_seconds", 5))
            timeout = float(tracking.get("timeout_seconds", 30))
            if not 1 <= interval <= 60 or not 0 <= timeout <= 60:
                return "Tracking interval or timeout is out of bounds"
        except (ValueError, TypeError, re.error):
            return "Invalid tracking configuration"
        if not recipe.success_markers or not recipe.failure_markers:
            return "Tracking needs observed success and failure markers"
    navigations = [
        (index, step.value or step.data.get("url", ""))
        for index, step in enumerate(recipe.steps) if step.action == "navigate"
    ]
    if not navigations or not any("{challenge_id}" in str(url) for _, url in navigations):
        return "Submit recipe needs a challenge-specific navigate step with {challenge_id}"
    if any(
        (urlparse(str(url)).scheme.casefold(), urlparse(str(url)).netloc.casefold())
        != (expected.scheme.casefold(), expected.netloc.casefold())
        for _, url in navigations
    ):
        return "Submit recipe navigation must stay on the configured platform origin"

    def inputs_flag(step: RecipeStep) -> bool:
        if step.action == "type":
            return step.value == "{flag}" and bool(step.target or step.data.get("target"))
        if step.action == "fill":
            return any(
                field.get("value") == "{flag}" and bool(field.get("target"))
                for field in step.data.get("fields", []) if isinstance(field, dict)
            )
        return False

    if recipe.kind == "artifact":
        input_indices = [index for index, step in enumerate(recipe.steps)
                         if (step.action == "type" and step.target or step.action == "upload")
                         and re.fullmatch(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", step.value)]
        if not input_indices:
            return "Artifact workflow needs a named input placeholder"
        if not any(step.action == "click" and step.target and index > max(input_indices)
                   and any(nav_index < min(input_indices) for nav_index, _ in navigations)
                   for index, step in enumerate(recipe.steps)):
            return "Artifact workflow needs a submit click after its inputs"
        return None

    input_indices = [index for index, step in enumerate(recipe.steps) if inputs_flag(step)]
    if not input_indices:
        return "Submit recipe needs a visible input step with the {flag} placeholder"

    def submits_after_input(index: int, step: RecipeStep) -> bool:
        if step.action == "click" and (step.target or step.data.get("target")):
            return any(
                nav_index < input_index < index
                for nav_index, _ in navigations for input_index in input_indices
            )
        # Playwright's browser_type supports submit=True, which presses Enter
        # after typing. This is the complete submit action for textarea-based CTF UIs.
        if step.action == "type" and inputs_flag(step) and step.data.get("submit") is True:
            return any(nav_index < index for nav_index, _ in navigations)
        return False

    if not any(submits_after_input(index, step) for index, step in enumerate(recipe.steps)):
        return "Submit recipe needs a submit-button click after entering the flag or an Enter-enabled flag input"
    return None


def redact_sensitive_text(value: str) -> str:
    """Remove common auth material without corrupting surrounding JSON delimiters."""
    # Match quoted JSON/key-value secrets first without consuming closing quotes/braces.
    value = re.sub(
        r'''(?i)(["']\b(?:authorization|cookie|set-cookie|token|password|x-api-key|api_key|secret|csrf|jwt)\b["']\s*[:=]\s*["'])[^"'\r\n]+(["'])''',
        r"\1<redacted>\2",
        value,
    )
    # Match unquoted header/query/assignment values, stopping before JSON/delimiter chars.
    value = re.sub(
        r"""(?i)\b(authorization|cookie|set-cookie|token|password|x-api-key|api_key|secret)\b(\s*[:=]\s*)(?!["'<])[^\s,"'}\]\r\n&]+(?:\s+[A-Za-z0-9._-]+)?""",
        r"\1\2<redacted>",
        value,
    )
    value = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer <redacted>", value)
    value = re.sub(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}\b", "<redacted-key>", value)
    return value
