import asyncio

from engines.base import (
    AIProvider,
    BaseEngine,
    Credentials,
    EvidenceSink,
    RequirementOutcome,
    RequirementSnapshot,
    Session,
    Target,
)
from engines.mvp.browser import MvpSession, open_session
from engines.mvp.diagnostics import explain_error
from engines.mvp.errors import ActionContractError, EngineError, PolicyDenied
from engines.mvp.exploration import explore, planning_map
from engines.mvp.execution import Execution
from engines.mvp.goal_executor import execute_goal
from engines.mvp.outcome import to_requirement_outcome
from engines.mvp.planner import generate_plan
from engines.mvp.requirement import as_dict, requires_anonymous_session
from engines.mvp.tracing import trace_step


class MvpEngine(BaseEngine):
    name = "mvp"

    def __init__(self, *, provider: AIProvider):
        self.provider = provider

    async def prepare(self, target: Target, credentials: Credentials) -> Session:
        return await open_session(target, credentials)

    async def execute(
        self,
        session: Session,
        requirement: RequirementSnapshot,
        sink: EvidenceSink,
    ) -> RequirementOutcome:
        assert isinstance(session, MvpSession)
        requirement_dict = as_dict(requirement)
        try:
            async with trace_step(session.trace, "requirement.evaluate", "Evaluate the selected requirement.", requirement_index=getattr(session, "requirement_index", None)):
                execution = await self._run(session, requirement_dict, sink)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # An engine returns a value; it does not let an environment flake
            # abort every other requirement in this run.
            #
            # A plan that violates the engine's own contract is not the
            # environment's fault, though, and reporting it as one tells the
            # user to go look at an application that is behaving perfectly.
            # generate_plan raises ActionContractError/EngineError for its own
            # validation rules (a fill step naming several fields, a submit
            # that did not declare its mutation) before the browser is touched.
            planning_fault = isinstance(exc, (ActionContractError, EngineError)) and not isinstance(exc, PolicyDenied)
            execution = Execution(
                outcome="INCONCLUSIVE",
                classification="invalid_plan" if planning_fault else "environment_failure",
                observed_behavior=explain_error(exc, "preparing the run"),
            )
        return to_requirement_outcome(requirement, execution)

    async def _run(self, session: MvpSession, requirement_dict: dict, sink: EvidenceSink) -> Execution:
        application_map = session.application_map
        if application_map is not None and (
            application_map.get("version") != "scoped-discovery-v3"
            or application_map.get("target_origin") != session.policy.target_origin
            or (session.environment_id is not None and application_map.get("environment_id") != session.environment_id)
            or (session.environment_revision is not None and application_map.get("revision") != session.environment_revision)
        ):
            application_map = None
        if application_map is None:
            async with trace_step(session.trace, "requirement.discover", "Read the target page and its visible controls.", requirement_index=getattr(session, "requirement_index", None)):
                application_map = await self._discover(session, requirement_dict, sink)
        # A requirement about what a visitor can do without an account cannot be
        # evidenced from the run-level signed-in session.
        anonymous = requires_anonymous_session(requirement_dict)
        context, page = await session.open_context(anonymous=anonymous)
        restore_auth = None
        if anonymous and session.auth_evidence.get("login_completed"):
            restore_auth = dict(session.auth_evidence)
            session.auth_evidence = {
                "method": "none", "login_completed": False, "isolated_session_verified": False,
                "withheld_for_anonymous_requirement": True,
            }
        try:
            await session.open_landing(page)
            observation = await session.observe(page)
            if application_map is not None:
                observation["application_map"] = application_map
            async with trace_step(session.trace, "requirement.plan", "Create a read-only browser action plan.", requirement_index=getattr(session, "requirement_index", None)):
                plan = await generate_plan(self.provider, requirement_dict, observation, session.target_url)
            async with trace_step(session.trace, "requirement.execute", "Execute the planned browser checks.", requirement_index=getattr(session, "requirement_index", None)):
                return await execute_goal(session, page, plan, requirement_dict, self.provider, sink)
        finally:
            if session.live_views is not None:
                await session.live_views.detach(session.run_id, page)
            if restore_auth is not None:
                session.auth_evidence = restore_auth
            await context.close()

    async def _discover(self, session: MvpSession, requirement_dict: dict, sink: EvidenceSink):
        """Bounded, read-only discovery in its own context — never the context the real run executes in."""
        context, page = await session.open_context()
        try:
            await session.open_landing(page)
            record, _ = await explore(session, page, requirement_dict, sink)
            return planning_map(record)
        finally:
            if session.live_views is not None:
                await session.live_views.detach(session.run_id, page)
            await context.close()

    async def close(self) -> None:
        return None
