"""Bounded authenticated discovery; product persistence remains the backend's job."""
import asyncio
import base64
import hashlib
import json
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field

from app.operations.errors import OperationError
from app.operations.schemas import Strict
from app.schemas.jobs import HttpUrlString
from engines.base import Credentials, Target
from engines.mvp.browser import open_session
from engines.mvp.exploration import explore_application, planning_map
from engines.mvp.policy import origin


class DiscoveryRequest(Strict):
    request_id: str = Field(min_length=1, max_length=64)
    environment_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    target_url: HttpUrlString
    credentials: dict[str, str] = Field(default_factory=dict, max_length=20, repr=False)
    max_actions: int = Field(default=80, ge=1, le=200)
    max_states: int = Field(default=80, ge=1, le=200)
    max_depth: int = Field(default=8, ge=1, le=16)
    max_duration_seconds: int = Field(default=900, ge=30, le=1800)
    max_cost_usd: Decimal = Field(default=Decimal("0.50"), gt=0, le=Decimal("2.00"), max_digits=5, decimal_places=2)


class DiscoveryResult(Strict):
    request_id: str
    environment_id: str
    revision: int
    application_map: dict
    evidence: list[dict] = Field(default_factory=list, max_length=12)


class DiscoveryAccepted(Strict):
    discovery_id: str
    status: Literal["queued", "running", "finished", "failed", "cancelled", "interrupted"]


class DiscoveryProgress(Strict):
    actions_completed: int = 0
    states_discovered: int = 0
    queue_remaining: int = 0
    current_step: str | None = None
    steps: list[dict] = Field(default_factory=list, max_length=200)


class DiscoveryUsage(Strict):
    input_tokens: int = 0
    output_tokens: int = 0
    amount_usd: Decimal = Decimal("0")
    model: str | None = None


class DiscoveryStatus(Strict):
    discovery_id: str
    environment_id: str
    revision: int
    status: Literal["queued", "running", "finished", "failed", "cancelled", "interrupted"]
    progress: DiscoveryProgress
    usage: DiscoveryUsage
    result: DiscoveryResult | None = None
    error: str | None = None


class _EvidenceCollector:
    """Inline bounded evidence lets the backend persist screenshots with its map."""
    def __init__(self):
        self.items = []
        self.size = 0

    async def put_screenshot(self, data: bytes, *, step_index=None):
        if len(self.items) >= 12 or self.size + len(data) > 1_500_000:
            return None
        evidence_id = f"discovery:{hashlib.sha256(data).hexdigest()}"
        self.items.append({
            "evidence_id": evidence_id,
            "media_type": "image/jpeg",
            "step_index": step_index,
            "content_base64": base64.b64encode(data).decode("ascii"),
        })
        self.size += len(data)
        return evidence_id

    async def put_text(self, body: str, *, kind: str):
        return f"discovery:{hashlib.sha256((kind + body).encode()).hexdigest()}"


class ApplicationDiscoverer:
    def __init__(self, config, transport=None):
        self.config = config
        self.transport = transport

    def configured(self):
        if not self.config.discovery_enabled:
            raise OperationError("Browser discovery is disabled.", 503)
        try:
            import playwright.async_api  # noqa: F401
        except ImportError:
            raise OperationError("Install the engine extra and Chromium to enable discovery.", 503) from None

    async def discover(self, request: DiscoveryRequest, *, on_progress=None, usage=None) -> dict:
        self.configured()
        session = None
        collector = _EvidenceCollector()
        try:
            async with asyncio.timeout(request.max_duration_seconds):
                session = await open_session(
                    Target(request.target_url, 1280, 800), Credentials(request.credentials)
                )
                context, page = await session.open_context()
                try:
                    await session.open_landing(page)
                    record, _ = await explore_application(
                        session, page, collector, request,
                        on_progress=on_progress, usage=usage,
                        transport=self._transport(),
                    )
                finally:
                    await context.close()
            app_map = planning_map(record)
            app_map.update(
                environment_id=request.environment_id,
                revision=request.revision,
                target_origin=origin(request.target_url),
            )
            self._bound_map(app_map)
            return DiscoveryResult(
                request_id=request.request_id,
                environment_id=request.environment_id,
                revision=request.revision,
                application_map=app_map,
                evidence=collector.items,
            ).model_dump(mode="json")
        except OperationError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            raise OperationError("Application discovery failed.", 503) from None
        finally:
            if session is not None:
                await session.close()

    def _transport(self):
        if self.transport is not None:
            return self.transport
        if not self.config.ai_api_key or not self.config.ai_model:
            return None
        from app.ai_transport import OpenAITransport
        from app.ai_transport import PRICING_USD_PER_TOKEN
        if self.config.ai_model not in PRICING_USD_PER_TOKEN:
            return None
        self.transport = OpenAITransport(self.config)
        return self.transport

    @staticmethod
    def _bound_map(application_map):
        for state in application_map.get("states", []):
            state["accessible_ui"] = (state.get("accessible_ui") or "")[:3000]
            state["content_regions"] = [
                {"name": region.get("name", "")[:120], "text": region.get("text", "")[:180]}
                for region in state.get("content_regions", [])[:8]
            ]
            state["controls"] = [
                {**control, "name": (control.get("name") or "")[:160], "label": (control.get("label") or "")[:160],
                 "placeholder": (control.get("placeholder") or "")[:160], "scope": control.get("scope")[:2] if isinstance(control.get("scope"), list) else control.get("scope"),
                 "options": control.get("options", [])[:8]}
                for control in state.get("controls", [])[:20]
            ]
            for control in state["controls"]:
                href = control.get("href")
                if href:
                    try:
                        parsed = urlsplit(href)
                        control["href"] = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.scheme in {"http", "https"} and parsed.hostname else None
                    except ValueError:
                        control["href"] = None
        application_map["transitions"] = application_map.get("transitions", [])[:160]
        application_map["unexplored"] = application_map.get("unexplored", [])[:160]
        while len(json.dumps(application_map, separators=(",", ":"), ensure_ascii=False).encode()) > 480_000 and application_map.get("states"):
            removed = application_map["states"].pop()
            valid_ids = {state.get("state_id") for state in application_map["states"]}
            application_map["transitions"] = [edge for edge in application_map["transitions"] if edge.get("from") in valid_ids and edge.get("to") in valid_ids]
            application_map["unexplored"].append({"reason": "Map response size limit reached; remaining states were omitted.", "omitted_state": removed.get("state_id")})
        application_map["status"] = "partial" if application_map.get("unexplored") else application_map.get("status", "partial")
