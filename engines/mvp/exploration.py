"""Bounded, read-only exploration for planning; discoveries are never test verdicts.

Ported from BlindSpot/backend/app/services/browser/exploration.py. The
reference writes screenshots to a filesystem path and additionally toggles
`session.policy.writes` off for the duration of exploration (on top of its
candidate heuristics already excluding write-looking controls). Here,
screenshots go through the injected EvidenceSink instead — `screenshot_key`
below holds the evidence id the sink returned, not a storage path. And
NetworkPolicy here has no write-allowlist to toggle at all (see policy.py and
the A4 handoff notes: there is no BrowserConfiguration channel to populate
one from) — read-only-ness during exploration rests entirely on the
candidate-selection heuristics below, not on an enforced network policy.
"""
import asyncio
import hashlib
import json
import re
from collections import deque
from urllib.parse import urlsplit

from engines.mvp.form_entries import is_form_entry
from engines.mvp.goals import GoalStep
from engines.mvp.policy import origin
from engines.mvp.repeatability import control_identity, digest
from engines.mvp.checkpoints import page_state, wait_for_transition

VERSION = "scoped-discovery-v3"
STOP = re.compile(r"\b(add|create|new|save|submit|send|delete|remove|pay|purchase|logout|log out|sign out|edit|cancel|approve|reject|upload|download|confirm|link|connect|register|enroll|invite|message|checkout|book|place order)\b", re.I)
NOISE = set("the a an and or of to for in on from with that this selected selecting show shows displays display opens opening returns initially each supplied detail details page view button patient provided".split())


def words(text):
    return set(re.findall(r"[^\W_]+", str(text).casefold())) - NOISE


def candidates(observation, requirement, visited, target_url):
    documented = " ".join(str(requirement.get(k, "")) for k in ("title", "description", "acceptance_criteria"))
    query = words(documented)
    entity_words = set(re.findall(r"[^\W_]+", documented.casefold()))
    choices = []
    confirms = [c for c in observation.get("controls", []) if not c.get("disabled") and not c.get("has_form") and re.match(r"^confirm selection\b", c.get("name", ""), re.I)]
    group_cards = [c for c in observation.get("controls", []) if c.get("custom_clickable") and c.get("selection_group") and c.get("selection_confirmation")]
    selection_relevant = bool({"account", "patient", "selection", "selected"} & entity_words)
    for item in observation.get("controls", []):
        label = item.get("name", "")
        role = item.get("role")
        href = item.get("href")
        if role not in {"button", "link", "tab"} or item.get("disabled") or item.get("blocked_by_modal") or item.get("ambiguous") or not item.get("actionable", True):
            continue
        if item.get("purpose") == "commit_candidate":
            continue
        entry = is_form_entry(item)
        if (STOP.search(label) and not entry) or item.get("has_form") and item.get("input_type") == "submit":
            continue
        if href:
            if STOP.search(href) and not entry:
                continue
            try:
                if origin(href) != origin(target_url):
                    continue
            except ValueError:
                continue
        matching = len(words(label) & query)
        if entry:
            matching += len((set(re.findall(r"[^\W_]+", label.casefold())) - {"add", "new", "create"}) & entity_words)
        record = bool(re.match(r"^log\s+\d+\b", label, re.I) and {"pain", "log", "logs", "history"} & query)
        card = bool(item.get("custom_clickable") and item.get("selection_group") and selection_relevant and not confirms)
        confirm = bool(item in confirms and group_cards and selection_relevant)
        route = bool(entry or href or re.search(r"\b(view|open|back|home|dashboard|report|reports|history)\b", label, re.I))
        general_route = requirement.get("discovery_mode") and role in {"button", "link", "tab"} and not entry
        if not (card or confirm or record or route and matching or general_route):
            continue
        key = digest([observation["url"], observation["visual_content_hash"], control_identity(item)])
        if key in visited:
            continue
        # Explore another entry before returning home; avoid reselecting the current log.
        if record and any(re.match(r"^" + re.escape(re.match(r"^log\s+\d+", label, re.I)[0]) + r"\s*$", r["name"], re.I) for r in observation.get("content_regions", [])):
            continue
        back = bool(re.search(r"\b(back|home|dashboard)\b", label, re.I))
        choices.append((120 if confirm else 110 if card else 100 if record else matching - (20 if back else 0), key, item))
    choices.sort(key=lambda row: (-row[0], row[2].get("name", "")))
    # Equal candidates remain unexplored rather than choosing an arbitrary duplicate.
    if len(choices) > 1 and choices[0][0] == choices[1][0] and control_identity(choices[0][2]) == control_identity(choices[1][2]):
        return []
    return choices


DISCOVERY_ORDER_SCHEMA = {
    "type": "object",
    "properties": {
        "order": {"type": "array", "items": {"type": "integer"}},
        "stop": {"type": "boolean"},
    },
    "required": ["order", "stop"],
    "additionalProperties": False,
}


async def _rank_discovery_candidates(transport, observation, choices, usage, max_cost):
    fallback = list(range(len(choices)))
    if transport is None or not choices or float(usage["amount_usd"]) >= max_cost:
        return fallback
    # Reserve a conservative request estimate before spending. Token estimation
    # intentionally overcounts input and caps the response to keep a single call
    # from taking the run past its configured budget.
    from app.ai_transport import PRICING_USD_PER_TOKEN
    rates = PRICING_USD_PER_TOKEN.get(getattr(transport, "model", None))
    if rates is None:
        return fallback
    controls = []
    for index, (_, _, item) in enumerate(choices[:30]):
        href = item.get("href")
        try:
            parsed = urlsplit(href) if href else None
            href = parsed.scheme + "://" + parsed.netloc + parsed.path if parsed else None
        except ValueError:
            href = None
        controls.append({"index": index, "role": item.get("role"), "name": item.get("name", "")[:180], "href": href})
    system = (
        "You prioritize read-only application discovery. Rank the supplied safe candidates by how likely they are to reveal "
        "a distinct page, record detail, tab, or feature. Never invent an action or selector. These candidates were screened "
        "to exclude obvious writes. Return indices only; put every useful candidate in order."
    )
    user = json.dumps({
        "page_url": observation.get("url"),
        "visible_page": observation.get("accessible_ui", "")[:8000],
        "safe_candidates": controls,
    }, ensure_ascii=False)
    estimated_input_tokens = (len(system) + len(user) + 4000 + 1) // 2
    estimated_cost = estimated_input_tokens * rates["input"] + 128 * rates["output"]
    if usage["amount_usd"] + estimated_cost > max_cost:
        return fallback
    try:
        response = await transport.request(
            operation="application_discovery_prioritize",
            system=system,
            user=user,
            schema=DISCOVERY_ORDER_SCHEMA,
            max_output_tokens=128,
        )
    except Exception:
        return fallback
    if response.input_tokens is not None:
        usage["input_tokens"] += response.input_tokens
    if response.output_tokens is not None:
        usage["output_tokens"] += response.output_tokens
    if response.amount is not None:
        usage["amount_usd"] += response.amount
    order = response.result.get("order", [])
    valid = []
    for item in order:
        if type(item) is int and 0 <= item < min(len(choices), 30) and item not in valid:
            valid.append(item)
    if response.result.get("stop"):
        return []
    return valid + [index for index in fallback if index not in valid]


async def explore_application(session, initial_page, sink, request, *, on_progress=None, usage=None, transport=None):
    """Breadth-first, bounded discovery. Paths are replayed in isolated logged-in contexts."""
    usage = usage if usage is not None else {"input_tokens": 0, "output_tokens": 0, "amount_usd": 0, "model": getattr(transport, "model", None)}
    record = {
        "type": "discovery_map", "version": VERSION, "status": "partial", "states": [], "transitions": [], "unexplored": [],
        "message": "Bounded read-only discovery. State transitions are planning context, never acceptance evidence.",
    }
    state_ids = {}
    edge_ids = set()
    expanded_states = set()
    pending = deque([[]])
    queued = {digest([])}
    action_count = 0
    screenshot_bytes = 0
    max_screenshot_bytes = 1_500_000
    requirements = {"title": "Application overview", "description": "Explore safe in-app navigation and visible views.", "discovery_mode": True}

    async def progress(event):
        if on_progress is not None:
            await on_progress({
                **event,
                "actions_completed": action_count,
                "states_discovered": len(record["states"]),
                "queue_remaining": len(pending),
                "usage": dict(usage),
            })

    async def observe_page(page):
        nonlocal screenshot_bytes
        observation = await session.observe(page)
        key = digest([observation.get("url"), observation.get("visual_content_hash")])
        if key in state_ids:
            return observation, key, state_ids[key]
        stable = await session.capture_is_consistent(page, observation)
        screenshot_key = None
        screenshot_hash = None
        if stable and screenshot_bytes < max_screenshot_bytes:
            shot = await page.screenshot(
                full_page=False, type="jpeg", quality=40,
                mask=[page.locator('input:not([type="hidden"]),textarea,[contenteditable="true"]')],
                timeout=5000,
            )
            screenshot_hash = hashlib.sha256(shot).hexdigest()
            screenshot_key = await sink.put_screenshot(shot, step_index=None)
            if screenshot_key:
                screenshot_bytes += len(shot)
        state_id = f"s{len(record['states']) + 1}"
        observation.update(
            type="observation", state_id=state_id,
            screenshot_hash=screenshot_hash, screenshot_key=screenshot_key,
            screenshot_captured=bool(screenshot_key), capture_kind="discovery",
            evidence_integrity="verified" if stable and (observation.get("accessible_ui", "").strip() or observation.get("controls")) else "unverified",
        )
        state_ids[key] = state_id
        record["states"].append(observation)
        return observation, key, state_id

    async def perform(page, observation, state_key, state_id, identity, replay=False):
        nonlocal action_count
        current_candidates = candidates(observation, requirements, set(), session.target_url)
        selected = next((item for _, _, item in current_candidates if control_identity(item) == identity), None)
        if selected is None:
            record["unexplored"].append({"from": state_id, "control": identity, "reason": "Control was not present and safe in a fresh observation."})
            return None
        edge_key = digest([state_key, identity])
        if not await session.capture_is_consistent(page, observation):
            record["unexplored"].append({"from": state_id, "label": selected.get("name", ""), "reason": "Page changed before the action; it was not attempted."})
            return None
        prior_denials = len(session.policy.denials)
        before = await page_state(page)
        target = await session.resolve_element(selected["element_id"])
        await target.click()
        action_count += 1
        step = GoalStep(action="click", purpose="activate", intent="Safely inspect the effect of this control", expected_change="content")
        await wait_for_transition(page, before, step, timeout=5)
        if origin(page.url) != session.policy.target_origin:
            raise ValueError("Discovery attempted to leave the configured application origin")
        if any(item.get("critical") for item in session.policy.denials[prior_denials:]):
            raise ValueError("Discovery encountered a blocked application navigation")
        after, next_key, next_id = await observe_page(page)
        if edge_key not in edge_ids:
            edge_ids.add(edge_key)
            old = {r["name"]: r["text"] for r in observation.get("content_regions", [])}
            record["transitions"].append({
                "from": state_id, "to": next_id,
                "control": identity, "label": selected.get("name", "")[:180],
                "action": "click", "status": "observed",
                "effect": "navigation" if after.get("url") != observation.get("url") else "content_update",
                "changed_regions": [r["name"] for r in after.get("content_regions", []) if old.get(r["name"]) != r["text"]],
            })
        await progress({"event": "action", "step": {"from": state_id, "to": next_id, "label": selected.get("name", "")[:180], "status": "observed", "replay": replay}})
        return after, next_key, next_id

    while pending and len(record["states"]) < request.max_states and action_count < request.max_actions:
        path = pending.popleft()
        if path:
            if action_count + len(path) > request.max_actions:
                record["unexplored"].append({"reason": "Maximum browser action count would be exceeded while replaying this path."})
                continue
            context, page = await session.open_context()
            try:
                await session.open_landing(page)
                observation, key, state_id = await observe_page(page)
                replay_failed = False
                for identity in path:
                    result = await perform(page, observation, key, state_id, identity, replay=True)
                    if result is None:
                        replay_failed = True
                        break
                    observation, key, state_id = result
                if replay_failed:
                    continue
                frontier_page = page
                frontier_context = context
            except Exception:
                await context.close()
                record["unexplored"].append({"reason": "A saved safe path could not be replayed in a fresh browser context."})
                continue
        else:
            frontier_page = initial_page
            frontier_context = None
            observation, key, state_id = await observe_page(frontier_page)
        try:
            if key in expanded_states:
                continue
            expanded_states.add(key)
            choices = candidates(observation, requirements, set(), session.target_url)
            ordering = await _rank_discovery_candidates(
                transport, observation, choices, usage, float(request.max_cost_usd),
            )
            await progress({"event": "observed", "step": {"state": state_id, "url": observation.get("url"), "candidate_count": len(choices)}})
            if not choices:
                continue
            depth = len(path)
            if depth >= request.max_depth:
                record["unexplored"].extend({"from": state_id, "label": item[2].get("name", "")[:180], "reason": "Maximum discovery depth reached."} for item in choices[:30])
                continue
            for index in ordering:
                if index >= len(choices):
                    continue
                identity = control_identity(choices[index][2])
                child = [*path, identity]
                marker = digest(child)
                if action_count + len(child) <= request.max_actions and marker not in queued and len(pending) < request.max_states * 2:
                    queued.add(marker)
                    pending.append(child)
                elif action_count + len(child) > request.max_actions:
                    record["unexplored"].append({"from": state_id, "label": choices[index][2].get("name", "")[:180], "reason": "Maximum browser action count reached."})
            if len(pending) >= request.max_states * 2:
                record["unexplored"].append({"from": state_id, "reason": "The bounded discovery frontier is full."})
        finally:
            if frontier_context is not None:
                await frontier_context.close()
    if pending:
        reason = "Maximum action count reached." if action_count >= request.max_actions else "Maximum state count reached."
        record["unexplored"].append({"reason": reason, "pending_paths": len(pending)})
    record["status"] = "complete" if not record["unexplored"] and not pending else "partial"
    record["actions_completed"] = action_count
    record["usage"] = dict(usage)
    return record, []


def planning_map(record):
    return {
        "version": VERSION, "status": record["status"],
        "scope": "Partial observed application map; not acceptance evidence or complete coverage.",
        "states": [
            {
                **{k: s.get(k) for k in ("state_id", "observation_id", "url", "accessible_ui", "content_regions", "screenshot_hash", "screenshot_key", "screenshot_captured")},
                "controls": [
                    {k: c.get(k) for k in (
                        "role", "name", "href", "scope", "checked", "expanded", "element", "input_type",
                        "editable", "readonly", "has_form", "options", "placeholder", "label",
                        "custom_clickable", "selection_group", "selection_confirmation", "interaction_signals",
                    )}
                    for c in s.get("controls", [])[:20]
                ],
            }
            for s in record["states"] if s.get("evidence_integrity") == "verified"
        ],
        "transitions": record["transitions"], "unexplored": record["unexplored"],
        "actions_completed": record.get("actions_completed", len(record["transitions"])),
    }


async def explore(session, page, requirement, sink, max_actions=4, timeout=35, compact_evidence=False):
    record = {
        "type": "discovery_map", "version": VERSION, "status": "partial", "states": [], "transitions": [], "unexplored": [],
        "message": "Read-only discovery for planning. Actual test execution starts in a separate browser context.",
    }
    media = []
    visited = set()
    failures = []

    def response(response):
        if response.status >= 400 and response.request.resource_type in {"document", "script", "stylesheet", "xhr", "fetch"}:
            failures.append(response.status)

    page.on("response", response)

    async def capture():
        observation = await session.observe(page)
        png = await page.screenshot(
            full_page=not compact_evidence,
            **({"type": "jpeg", "quality": 40} if compact_evidence else {}),
            mask=[page.locator('input:not([type="hidden"]),textarea,[contenteditable="true"]')],
            timeout=5000,
        )
        evidence_id = await sink.put_screenshot(png, step_index=None)
        media.append({"evidence_type": "screenshot", "evidence_id": evidence_id, "step_index": None})
        valid = await session.capture_is_consistent(page, observation) and bool(observation.get("accessible_ui", "").strip() or observation.get("controls"))
        screenshot_hash = hashlib.sha256(png).hexdigest()
        for prior in record["states"]:
            if prior.get("screenshot_hash") == screenshot_hash and prior.get("visual_content_hash") != observation.get("visual_content_hash"):
                valid = False
        observation.update(
            type="observation", screenshot_hash=screenshot_hash, screenshot_key=evidence_id, screenshot_captured=True,
            evidence_integrity="verified" if valid else "unverified", capture_kind="discovery",
            capture_goal="Map available views and observed interaction effects before test planning.",
        )
        record["states"].append(observation)
        if not valid:
            raise ValueError("Unstable discovery checkpoint")
        return observation

    try:
        async with asyncio.timeout(timeout):
            session.discovery_hint = requirement.get("title", "")
            current = await capture()
            for _ in range(max_actions):
                choices = candidates(current, requirement, visited, session.target_url)
                if not choices:
                    break
                _, key, control = choices[0]
                visited.add(key)
                edge = {"from": current["observation_id"], "control": control_identity(control), "action": "click", "status": "unverified", "form_entry_probe": is_form_entry(control)}
                record["transitions"].append(edge)
                before = await page_state(page)
                if not await session.capture_is_consistent(page, current):
                    raise ValueError("Discovery page changed before interaction")
                prior_denials = len(session.policy.denials)
                prior_failures = len(failures)
                target = await session.resolve_element(control["element_id"])
                await target.click()
                step = GoalStep(action="click", purpose="activate", intent="Observe the effect of the selected read-only control", expected_change="content")
                await wait_for_transition(page, before, step, timeout=5)
                if origin(page.url) != session.policy.target_origin:
                    raise ValueError("Discovery left approved application")
                after = await capture()
                if failures[prior_failures:] or any(d.get("critical") for d in session.policy.denials[prior_denials:]):
                    raise ValueError("Discovery connection failed")
                old = {r["name"]: r["text"] for r in current.get("content_regions", [])}
                edge.update(
                    to=after["observation_id"], status="observed",
                    effect="navigation" if after["url"] != current["url"] else "content_update",
                    changed_regions=[r["name"] for r in after.get("content_regions", []) if old.get(r["name"]) != r["text"]],
                )
                current = after
            record["unexplored"] = [{"label": c["name"], "reason": "Outside bounded requirement-scoped exploration or not established read-only."} for c in current.get("controls", [])][:30]
    except asyncio.CancelledError:
        raise
    except Exception:
        record["unexplored"].append({"reason": "Discovery stopped at its action/time limit, an unavailable connection, or an unverified transition; no result was inferred."})
    finally:
        page.remove_listener("response", response)
        session.discovery_hint = ""
    return record, media
