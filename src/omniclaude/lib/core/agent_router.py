# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""
Agent Router - Canonical Package Implementation (OMN-11592)

This is the CANONICAL agent router for all package consumers (tests, internal
services, CLI, routing_event_client). Import from here for all non-hooks code:
  from omniclaude.lib.core.agent_router import AgentRouter

ARCHITECTURE NOTE (OMN-11592):
  A standalone runtime copy exists at plugins/onex/hooks/lib/agent_router.py.
  That copy is required because the hooks subprocess cannot import the installed
  omniclaude package. It mirrors this file's behavioral contract with additional
  hooks-specific features. See that file's docstring for details.

  BEHAVIORAL DRIFT RULE:
  Core routing algorithm changes (TriggerMatcher, ConfidenceScorer, scoring
  weights, HARD_FLOOR) must be applied to BOTH this file and the plugins copy.
  The golden fixture tests (tests/golden/test_agent_router_golden.py) test THIS
  version. Route the plugins version's integration tests through
  route_via_events_wrapper to catch drift.

Main orchestration component that ties all Phase 1 features together.

Flow:
1. Check for explicit agent request (@agent-name)
2. Check cache for previous results
3. Fuzzy trigger matching with scoring
4. Comprehensive confidence scoring
5. Sort and rank recommendations
6. Cache results
7. Return top N recommendations

Async Event-Driven Routing:
- route_async() method provides async event-driven routing via Kafka
- Integrates with routing_event_client for distributed routing
- Falls back to local synchronous routing on failure

Performance Targets:
- Total routing time: <100ms
- Cache hit: <5ms
- Cache miss: <100ms
- Async event routing: <500ms (includes network overhead)
"""

import asyncio
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import yaml

# ONEX-compliant error handling from shared module
from omniclaude.lib.errors import EnumCoreErrorCode, OnexError
from omniclaude.models.model_lib_timeouts import lib_timeouts

logger = logging.getLogger(__name__)


def _resolve_session_id_canonical() -> str:
    try:
        from session_id import (
            resolve_session_id,  # type: ignore[import-not-found]
        )
    except ModuleNotFoundError as exc:
        if exc.name != "session_id":
            raise
        from plugins.onex.hooks.lib.session_id import (
            resolve_session_id,
        )
    return resolve_session_id()


def _get_default_registry_path() -> str:
    """Get default agent registry path with environment variable support.

    Priority:
    1. AGENT_REGISTRY_PATH environment variable
    2. REGISTRY_PATH environment variable (Docker compatibility)
    3. Default: $ONEX_STATE_DIR/agents/onex/agent-registry.yaml

    Returns:
        Path to agent registry file
    """
    # Check explicit override
    if path := os.getenv("AGENT_REGISTRY_PATH"):
        return path

    # Check Docker-compatible env var
    if path := os.getenv("REGISTRY_PATH"):
        return path

    # Default to ONEX state directory
    from omniclaude.hooks.lib.onex_state import state_path

    return str(state_path("agents", "onex", "agent-registry.yaml"))


# Use relative imports for package-based usage
from .capability_index import CapabilityIndex
from .confidence_scorer import ConfidenceScore, ConfidenceScorer
from .result_cache import ResultCache
from .trigger_matcher import TriggerMatcher


@dataclass
class AgentRecommendation:
    """
    Agent recommendation with confidence.

    Attributes:
        agent_name: Internal agent identifier
        agent_title: Human-readable agent title
        confidence: Detailed confidence breakdown
        reason: Primary match reason
        definition_path: Path to agent definition file
    """

    agent_name: str
    agent_title: str
    confidence: ConfidenceScore
    reason: str
    definition_path: str


@dataclass
class RoutingTiming:
    """
    Performance timing data for routing operations.

    All timings in microseconds for high precision.

    Attributes:
        total_routing_time_us: Total time for complete routing operation
        cache_lookup_us: Time spent checking cache
        trigger_matching_us: Time spent matching triggers
        confidence_scoring_us: Time spent calculating confidence scores
        cache_hit: Whether result was found in cache
    """

    total_routing_time_us: int
    cache_lookup_us: int
    trigger_matching_us: int
    confidence_scoring_us: int
    cache_hit: bool


class AgentRouter:
    """
    Agent routing with confidence scoring and caching.

    Combines fuzzy matching, capability indexing, confidence scoring,
    and result caching to provide intelligent agent recommendations.
    """

    def __init__(
        self,
        registry_path: str | None = None,
        cache_ttl: int | None = None,
    ):
        """
        Initialize enhanced router.

        Args:
            registry_path: Path to agent registry YAML file (uses default if None)
            cache_ttl: Cache time-to-live in seconds (default: the ResultCache default)

        Raises:
            FileNotFoundError: If the registry file does not exist.
            yaml.YAMLError: If the registry file contains invalid YAML.
            OnexError: If initialization fails due to configuration issues.

        Example:
            >>> router = AgentRouter()
            >>> router = AgentRouter(registry_path="/custom/path/registry.yaml")
            >>> router = AgentRouter(cache_ttl=7200)  # 2-hour cache
        """
        # Use default registry path if not provided
        if registry_path is None:
            registry_path = _get_default_registry_path()

        try:
            # Load registry
            with open(registry_path, encoding="utf-8") as f:
                self.registry = yaml.safe_load(f)

            # Convert relative definition_path to absolute paths
            registry_dir = Path(registry_path).parent
            for _agent_name, agent_data in self.registry.get("agents", {}).items():
                if "definition_path" in agent_data:
                    def_path = agent_data["definition_path"]
                    # Convert relative path to absolute
                    if not Path(def_path).is_absolute():
                        # Strip agents/onex/ prefix if present (already in registry_dir)
                        if def_path.startswith("agents/onex/"):
                            def_path = def_path.replace("agents/onex/", "", 1)
                        agent_data["definition_path"] = str(registry_dir / def_path)

            logger.info(
                f"Loaded agent registry from {registry_path}",
                extra={"agent_count": len(self.registry.get("agents", {}))},
            )

            # Initialize components
            self.trigger_matcher = TriggerMatcher(self.registry)
            self.confidence_scorer = ConfidenceScorer()
            self.capability_index = CapabilityIndex(registry_path)
            self.cache = ResultCache(default_ttl_seconds=cache_ttl)

            # Lock protecting routing_stats and last_routing_timing which
            # may be read/written from multiple threads concurrently.
            self._stats_lock = threading.Lock()

            # Track routing stats (guarded by _stats_lock)
            self.routing_stats = {
                "total_routes": 0,
                "cache_hits": 0,
                "cache_misses": 0,
                "explicit_requests": 0,
                "fuzzy_matches": 0,
            }

            # Track performance timing for most recent route (guarded by _stats_lock)
            self.last_routing_timing: RoutingTiming | None = None

            # Resolve emit function for routing event emission (fire-and-forget).
            # Uses the emit client wrapper which sends events via Unix socket
            # to the embedded publisher daemon, which fans them out to Kafka.
            self._emit_fn = self._resolve_emit_fn()

            logger.info("AgentRouter initialized successfully")

        except FileNotFoundError:
            logger.error(f"Registry not found: {registry_path}")
            raise
        except yaml.YAMLError as e:
            logger.error(
                f"Invalid YAML in registry: {registry_path}",
                exc_info=True,
                extra={"yaml_error": str(e)},
            )
            raise
        except Exception as e:
            logger.error(
                "Router initialization failed",
                exc_info=True,
                extra={
                    "registry_path": registry_path,
                    "error_type": type(e).__name__,
                },
            )
            raise OnexError(
                code=EnumCoreErrorCode.INITIALIZATION_FAILED,
                message=f"Router initialization failed: {e}",
                details={
                    "component": "AgentRouter",
                    "operation": "initialization",
                    "registry_path": registry_path,
                    "original_error_type": type(e).__name__,
                    "original_error": str(e),
                },
            ) from e

    @staticmethod
    def _resolve_emit_fn() -> Callable[..., Any] | None:
        """Resolve the emit_event function from emit_client_wrapper.

        Returns the emit_event callable or None if unavailable.
        Import is deferred to avoid hard dependency on plugin sys.path.
        """
        try:
            from emit_client_wrapper import emit_event

            return emit_event
        except ImportError:
            logger.debug(
                "emit_client_wrapper not available; routing events will not be emitted"
            )
            return None

    def _emit_routing_event(
        self,
        *,
        recommendations: list[AgentRecommendation],
        timing: RoutingTiming,
        routing_policy: str,
        fallback: bool,
        session_id: str | None = None,
    ) -> None:
        """Emit an llm.routing.decision event to Kafka (fire-and-forget).

        Constructs a payload matching the ``llm.routing.decision`` event
        registration (required_fields: session_id, selected_agent,
        routing_prompt_version) and delegates to the emit daemon.

        This method never raises -- emission failures are logged and swallowed.

        Args:
            recommendations: The routing result (may be empty).
            timing: Performance timing data for the routing operation.
            routing_policy: How the agent was selected (e.g. "trigger_match",
                "explicit_request", "cache_hit").
            fallback: Whether this was a fallback selection.
            session_id: Claude Code session ID from context (if available).
        """
        if self._emit_fn is None:
            return

        try:
            top = recommendations[0] if recommendations else None
            selected_agent = top.agent_name if top else "none"
            confidence = top.confidence.total if top else 0.0
            reason = top.reason if top else "no_match"

            # Determine agreement between trigger (fuzzy) and LLM-style scoring.
            # In the current Phase 1 router, both paths use the same trigger
            # matcher, so agreement is True when recommendations exist.
            agreement = len(recommendations) > 0

            payload: dict[str, object] = {
                "correlation_id": str(uuid4()),
                "request_id": str(uuid4()),
                "session_id": session_id or _resolve_session_id_canonical(),
                "selected_agent": selected_agent,
                "llm_agent": selected_agent,
                "fuzzy_agent": selected_agent,
                "agreement": agreement,
                "confidence": confidence,
                "latency_ms": timing.total_routing_time_us // 1000,
                "fallback": fallback,
                "routing_prompt_version": "phase1-trigger-v1",
                "reason": reason,
                "model_versions": {
                    "llm": "phase1-trigger-scorer",
                    "fuzzy": "phase1-trigger-matcher",
                },
                "routing_policy": routing_policy,
                "cache_hit": timing.cache_hit,
                "confidence_breakdown": (
                    {
                        "trigger_score": top.confidence.trigger_score,
                        "context_score": top.confidence.context_score,
                        "capability_score": top.confidence.capability_score,
                        "historical_score": top.confidence.historical_score,
                    }
                    if top
                    else {}
                ),
                "candidates_count": len(recommendations),
            }

            emitted = self._emit_fn("llm.routing.decision", payload)
            if emitted:
                logger.debug(
                    "Routing decision event emitted",
                    extra={
                        "selected_agent": selected_agent,
                        "topic": "llm.routing.decision",
                    },
                )
            else:
                logger.debug(
                    "Routing decision event emission returned False (daemon unavailable or dropped)"
                )

        except Exception:  # noqa: BLE001 -- boundary: emission must never break routing
            logger.debug("Failed to emit routing decision event", exc_info=True)

    def route(
        self,
        user_request: str,
        context: dict[str, Any] | None = None,
        max_recommendations: int = lib_timeouts().agent_router_max_recommendations,
    ) -> list[AgentRecommendation]:
        """
        Route user request to best agent(s).

        Performance timing is captured and stored in self.last_routing_timing.

        Args:
            user_request: User's input text
            context: Optional execution context (domain, previous agent, etc.)
            max_recommendations: Maximum number of recommendations to return

        Returns:
            List of agent recommendations sorted by confidence (highest first).
            Returns empty list on routing failure (graceful degradation).

        Raises:
            None: Exceptions are caught and logged; returns empty list on error.

        Example:
            >>> router = AgentRouter()
            >>> recommendations = router.route(
            ...     user_request="debug this performance issue",
            ...     context={"domain": "performance"},
            ...     max_recommendations=3,
            ... )
            >>> if recommendations:
            ...     best = recommendations[0]
            ...     print(f"Agent: {best.agent_name}, Confidence: {best.confidence.total:.2%}")
        """
        try:
            # Start overall timing
            routing_start_us = time.perf_counter_ns() // 1000

            with self._stats_lock:
                self.routing_stats["total_routes"] += 1
            context = context or {}
            raw_sid = context.get("session_id")
            context_session_id: str | None = (
                str(raw_sid) if raw_sid is not None else None
            )

            logger.debug(
                f"Routing request: {user_request[:100]}...",
                extra={"context": context, "max_recommendations": max_recommendations},
            )

            # Track timing for each stage
            cache_lookup_start_us = time.perf_counter_ns() // 1000

            # 1. Check cache
            cached = self.cache.get(user_request, context)
            cache_lookup_end_us = time.perf_counter_ns() // 1000
            cache_lookup_time_us = cache_lookup_end_us - cache_lookup_start_us

            if cached is not None:
                # Record timing for cache hit
                routing_end_us = time.perf_counter_ns() // 1000
                timing = RoutingTiming(
                    total_routing_time_us=routing_end_us - routing_start_us,
                    cache_lookup_us=cache_lookup_time_us,
                    trigger_matching_us=0,
                    confidence_scoring_us=0,
                    cache_hit=True,
                )
                with self._stats_lock:
                    self.routing_stats["cache_hits"] += 1
                    self.last_routing_timing = timing

                logger.debug(
                    "Cache hit - returning cached recommendations",
                    extra={"cached_count": len(cached)},
                )

                return cast("list[AgentRecommendation]", cached)

            with self._stats_lock:
                self.routing_stats["cache_misses"] += 1

            # 2. Check for explicit agent request
            explicit_agent = self._extract_explicit_agent(user_request)
            if explicit_agent:
                with self._stats_lock:
                    self.routing_stats["explicit_requests"] += 1
                recommendation = self._create_explicit_recommendation(explicit_agent)
                if recommendation:
                    result = [recommendation]
                    self.cache.set(user_request, result, context)
                    logger.info(
                        f"Explicit agent request: {explicit_agent}",
                        extra={"agent_name": explicit_agent},
                    )

                    # Record timing for explicit request
                    routing_end_us = time.perf_counter_ns() // 1000
                    timing = RoutingTiming(
                        total_routing_time_us=routing_end_us - routing_start_us,
                        cache_lookup_us=cache_lookup_time_us,
                        trigger_matching_us=0,
                        confidence_scoring_us=0,
                        cache_hit=False,
                    )
                    with self._stats_lock:
                        self.last_routing_timing = timing

                    self._emit_routing_event(
                        recommendations=result,
                        timing=timing,
                        routing_policy="explicit_request",
                        fallback=False,
                        session_id=context_session_id,
                    )

                    return result

            # 3. Trigger-based matching with scoring
            with self._stats_lock:
                self.routing_stats["fuzzy_matches"] += 1

            trigger_matching_start_us = time.perf_counter_ns() // 1000
            trigger_matches = self.trigger_matcher.match(user_request)
            trigger_matching_end_us = time.perf_counter_ns() // 1000
            trigger_matching_time_us = (
                trigger_matching_end_us - trigger_matching_start_us
            )

            logger.debug(
                f"Found {len(trigger_matches)} trigger matches",
                extra={"match_count": len(trigger_matches)},
            )

            # 4. Score each match
            confidence_scoring_start_us = time.perf_counter_ns() // 1000
            recommendations = []
            for agent_name, trigger_score, match_reason in trigger_matches:
                try:
                    agent_data = self.registry["agents"][agent_name]

                    # Calculate comprehensive confidence
                    confidence = self.confidence_scorer.score(
                        agent_name=agent_name,
                        agent_data=agent_data,
                        user_request=user_request,
                        context=context,
                        trigger_score=trigger_score,
                    )

                    recommendation = AgentRecommendation(
                        agent_name=agent_name,
                        agent_title=agent_data["title"],
                        confidence=confidence,
                        reason=match_reason,
                        definition_path=agent_data["definition_path"],
                    )

                    recommendations.append(recommendation)

                except KeyError as e:
                    logger.warning(
                        f"Agent {agent_name} missing required field: {e}",
                        extra={"agent_name": agent_name, "missing_field": str(e)},
                    )
                    continue
                except Exception as e:
                    logger.warning(
                        f"Failed to score agent {agent_name}: {type(e).__name__}",
                        exc_info=True,
                        extra={"agent_name": agent_name},
                    )
                    continue

            # 5. Sort by confidence
            recommendations.sort(key=lambda x: x.confidence.total, reverse=True)

            # 6. Limit to max recommendations
            recommendations = recommendations[:max_recommendations]

            confidence_scoring_end_us = time.perf_counter_ns() // 1000
            confidence_scoring_time_us = (
                confidence_scoring_end_us - confidence_scoring_start_us
            )

            # 7. Cache results (even empty results to avoid recomputation)
            self.cache.set(user_request, recommendations, context)

            # Calculate total routing time
            routing_end_us = time.perf_counter_ns() // 1000

            # Record detailed timing
            timing = RoutingTiming(
                total_routing_time_us=routing_end_us - routing_start_us,
                cache_lookup_us=cache_lookup_time_us,
                trigger_matching_us=trigger_matching_time_us,
                confidence_scoring_us=confidence_scoring_time_us,
                cache_hit=False,
            )
            with self._stats_lock:
                self.last_routing_timing = timing

            # 8. Log routing decision
            logger.info(
                f"Routed request to {len(recommendations)} agents",
                extra={
                    "user_request": user_request[:100],
                    "top_agent": (
                        recommendations[0].agent_name if recommendations else "none"
                    ),
                    "confidence": (
                        recommendations[0].confidence.total if recommendations else 0.0
                    ),
                    "total_candidates": len(trigger_matches),
                    "routing_time_us": timing.total_routing_time_us,
                },
            )

            # 9. Emit routing decision event to Kafka
            self._emit_routing_event(
                recommendations=recommendations,
                timing=timing,
                routing_policy="trigger_match",
                fallback=len(recommendations) == 0,
                session_id=context_session_id,
            )

            return recommendations

        except Exception as e:
            logger.error(
                f"Routing failed for request: {user_request[:100]}...",
                exc_info=True,
                extra={
                    "user_request": user_request,
                    "context": context,
                    "error_type": type(e).__name__,
                },
            )
            # Return empty list on failure (graceful degradation)
            return []

    async def route_async(
        self,
        user_request: str,
        context: dict[str, Any] | None = None,
        max_recommendations: int = lib_timeouts().agent_router_max_recommendations,
        min_confidence: float = 0.6,
        timeout_ms: int = lib_timeouts().agent_router_route_timeout_ms,
        fallback_to_local: bool = True,
    ) -> list[AgentRecommendation]:
        """
        Route user request to best agent(s) using async event-driven routing.

        This method uses the Kafka event bus for distributed routing, enabling
        integration with the routing_adapter service. Falls back to local
        synchronous routing on timeout or failure if fallback_to_local=True.

        Args:
            user_request: User's input text
            context: Optional execution context (domain, previous agent, etc.)
            max_recommendations: Maximum number of recommendations to return
            min_confidence: Minimum confidence threshold (0.0-1.0)
            timeout_ms: Response timeout in milliseconds (default: the lib timeouts contract)
            fallback_to_local: If True, use local routing on failure (default: True)

        Returns:
            List of agent recommendations sorted by confidence (highest first)

        Raises:
            OnexError: If routing fails and fallback_to_local is False.
                The error will include details about the failure type
                (timeout, connection error, etc.) and correlation ID.

        Example:
            router = AgentRouter()
            recommendations = await router.route_async(
                user_request="optimize my database queries",
                context={"domain": "database_optimization"},
                max_recommendations=3,
            )
        """
        try:
            # Import here to avoid circular imports
            from .routing_event_client import route_via_events

            logger.debug(
                f"Async routing request: {user_request[:100]}...",
                extra={"context": context, "max_recommendations": max_recommendations},
            )

            # Use event-driven routing
            recommendations_dicts = await route_via_events(
                user_request=user_request,
                context=context,
                max_recommendations=max_recommendations,
                min_confidence=min_confidence,
                timeout_ms=timeout_ms,
                fallback_to_local=False,  # Handle fallback ourselves for better typing
            )

            # Convert dict format to AgentRecommendation objects
            recommendations = []
            for rec_dict in recommendations_dicts:
                confidence_data = rec_dict.get("confidence", {})
                recommendation = AgentRecommendation(
                    agent_name=rec_dict["agent_name"],
                    agent_title=rec_dict["agent_title"],
                    confidence=ConfidenceScore(
                        total=confidence_data.get("total", 0.0),
                        trigger_score=confidence_data.get("trigger_score", 0.0),
                        context_score=confidence_data.get("context_score", 0.0),
                        capability_score=confidence_data.get("capability_score", 0.0),
                        historical_score=confidence_data.get("historical_score", 0.0),
                        explanation=confidence_data.get("explanation", ""),
                    ),
                    reason=rec_dict.get("reason", ""),
                    definition_path=rec_dict.get("definition_path", ""),
                )
                recommendations.append(recommendation)

            logger.info(
                f"Async routed request to {len(recommendations)} agents",
                extra={
                    "user_request": user_request[:100],
                    "top_agent": (
                        recommendations[0].agent_name if recommendations else "none"
                    ),
                    "confidence": (
                        recommendations[0].confidence.total if recommendations else 0.0
                    ),
                    "routing_method": "event_driven",
                },
            )

            return recommendations

        except Exception as e:
            logger.warning(
                f"Async event-driven routing failed: {e}",
                extra={
                    "user_request": user_request[:100],
                    "error_type": type(e).__name__,
                },
            )

            if fallback_to_local:
                # Fallback to synchronous local routing
                logger.info("Falling back to local synchronous routing")
                # Run sync route in executor to avoid blocking event loop
                return await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: self.route(
                        user_request=user_request,
                        context=context,
                        max_recommendations=max_recommendations,
                    ),
                )
            else:
                # Re-raise if no fallback
                raise

    def _extract_explicit_agent(self, text: str) -> str | None:
        """
        Extract explicit agent name from request.

        Supports patterns:
        - "use agent-X" - Specific agent request
        - "@agent-X" - Specific agent request
        - "agent-X" at start of text - Specific agent request
        - Generic requests like "use an agent" return None (no fallback)

        Args:
            text: User's input text

        Returns:
            Agent name if found and valid, None otherwise (no fallback).

        Raises:
            None: Exceptions are caught and logged; returns None on error.

        Example:
            >>> router = AgentRouter()
            >>> router._extract_explicit_agent("use agent-researcher to find docs")
            'agent-researcher'
            >>> router._extract_explicit_agent("@agent-debug analyze error")
            'agent-debug'
            >>> router._extract_explicit_agent("use an agent to help")
            None
            >>> router._extract_explicit_agent("just a normal query")
            None
        """
        try:
            text_lower = text.lower()

            # Patterns for specific agent requests (with agent name)
            specific_patterns = [
                r"use\s+(agent-[\w-]+)",  # "use agent-researcher"
                r"@(agent-[\w-]+)",  # "@agent-researcher"
                r"^(agent-[\w-]+)",  # "agent-researcher" at start
            ]

            # Check specific patterns first
            for pattern in specific_patterns:
                match = re.search(pattern, text_lower)
                if match:
                    agent_name = match.group(1)
                    # Verify agent exists in registry
                    if agent_name in self.registry["agents"]:
                        logger.debug(
                            f"Extracted explicit agent: {agent_name}",
                            extra={"pattern": pattern, "text_sample": text[:50]},
                        )
                        return agent_name

            # No match — fail-fast, no fallback
            return None

        except Exception as e:
            logger.warning(
                f"Failed to extract explicit agent from: {text[:50]}...",
                exc_info=True,
                extra={"error_type": type(e).__name__},
            )
            return None

    def _create_explicit_recommendation(
        self, agent_name: str
    ) -> AgentRecommendation | None:
        """
        Create recommendation for explicitly requested agent.

        Args:
            agent_name: Name of explicitly requested agent

        Returns:
            AgentRecommendation with 100% confidence, or None if agent not found
        """
        agent_data = self.registry["agents"].get(agent_name)
        if not agent_data:
            return None

        return AgentRecommendation(
            agent_name=agent_name,
            agent_title=agent_data["title"],
            confidence=ConfidenceScore(
                total=1.0,
                trigger_score=1.0,
                context_score=1.0,
                capability_score=1.0,
                historical_score=1.0,
                explanation="Explicit agent request",
            ),
            reason="Explicitly requested by user",
            definition_path=agent_data["definition_path"],
        )

    def get_cache_stats(self) -> dict[str, Any]:
        """
        Get cache statistics.

        Returns:
            Dictionary with cache performance metrics
        """
        cache_stats: dict[str, Any] = self.cache.stats()
        with self._stats_lock:
            cache_hits = self.routing_stats["cache_hits"]
            total_routes = self.routing_stats["total_routes"]
        cache_stats["cache_hit_rate"] = (
            cache_hits / total_routes if total_routes > 0 else 0.0
        )
        return cache_stats

    def get_routing_stats(self) -> dict[str, Any]:
        """
        Get routing statistics.

        Returns:
            Dictionary with routing performance metrics
        """
        with self._stats_lock:
            stats: dict[str, Any] = dict(self.routing_stats)

        # Calculate rates
        total = stats["total_routes"]
        if total > 0:
            stats["cache_hit_rate"] = stats["cache_hits"] / total
            stats["explicit_request_rate"] = stats["explicit_requests"] / total
            stats["fuzzy_match_rate"] = stats["fuzzy_matches"] / total

        return stats

    def invalidate_cache(self) -> None:
        """Invalidate entire routing cache."""
        self.cache.clear()

    def reload_registry(self, registry_path: str | None = None) -> None:
        """
        Reload agent registry.

        Useful when agent definitions change. Rebuilds trigger matcher,
        capability index, and clears the result cache.

        Args:
            registry_path: Path to registry file (uses default if None)

        Returns:
            None

        Raises:
            FileNotFoundError: If the registry file does not exist.
            yaml.YAMLError: If the registry file contains invalid YAML.
            OnexError: If reload fails due to configuration issues.

        Example:
            >>> router = AgentRouter()
            >>> # After modifying agent definitions...
            >>> router.reload_registry()  # Reload from default path
            >>> router.reload_registry("/custom/path/registry.yaml")  # Custom path
        """
        path = registry_path or _get_default_registry_path()

        try:
            logger.info(f"Reloading registry from {path}")

            with open(path, encoding="utf-8") as f:
                self.registry = yaml.safe_load(f)

            # Convert relative definition_path to absolute paths
            registry_dir = Path(path).parent
            for _agent_name, agent_data in self.registry.get("agents", {}).items():
                if "definition_path" in agent_data:
                    def_path = agent_data["definition_path"]
                    # Convert relative path to absolute
                    if not Path(def_path).is_absolute():
                        # Strip agents/onex/ prefix if present (already in registry_dir)
                        if def_path.startswith("agents/onex/"):
                            def_path = def_path.replace("agents/onex/", "", 1)
                        agent_data["definition_path"] = str(registry_dir / def_path)

            # Rebuild components
            self.trigger_matcher = TriggerMatcher(self.registry)
            self.capability_index = CapabilityIndex(path)

            # Clear cache since definitions changed
            self.cache.clear()

            logger.info(
                "Registry reloaded successfully",
                extra={"agent_count": len(self.registry.get("agents", {}))},
            )

        except FileNotFoundError:
            logger.error(f"Registry not found during reload: {path}")
            raise
        except yaml.YAMLError as e:
            logger.error(
                f"Invalid YAML during reload: {path}",
                exc_info=True,
                extra={"yaml_error": str(e)},
            )
            raise
        except Exception as e:
            logger.error(
                "Registry reload failed",
                exc_info=True,
                extra={
                    "registry_path": path,
                    "error_type": type(e).__name__,
                },
            )
            raise OnexError(
                code=EnumCoreErrorCode.CONFIGURATION_ERROR,
                message=f"Registry reload failed: {e}",
                details={
                    "component": "AgentRouter",
                    "operation": "reload_registry",
                    "registry_path": path,
                    "original_error_type": type(e).__name__,
                    "original_error": str(e),
                },
            ) from e


# Example usage and testing
if __name__ == "__main__":  # pragma: no cover
    from pathlib import Path

    from omniclaude.hooks.lib.onex_state import state_path as _sp

    registry_path = _sp("agents", "onex", "agent-registry.yaml")

    if not registry_path.exists():
        print(f"Registry not found at: {registry_path}")
        exit(1)

    router = AgentRouter(str(registry_path))

    test_queries = [
        "debug this performance issue",
        "use agent-api-architect to design API",
        "@agent-debug-intelligence analyze error",
        "optimize my database queries",
        "review security of authentication",
        "create CI/CD pipeline for deployment",
    ]

    for query in test_queries:
        print(f"\n{'=' * 70}")
        print(f"Query: {query}")
        print("=" * 70)

        recommendations = router.route(query, max_recommendations=3)

        if not recommendations:
            print("  No recommendations found")
            continue

        for i, rec in enumerate(recommendations, 1):
            print(f"\n{i}. {rec.agent_title}")
            print(f"   Agent: {rec.agent_name}")
            print(f"   Confidence: {rec.confidence.total:.2%}")
            print("   Breakdown:")
            print(f"     - Trigger:     {rec.confidence.trigger_score:.2%}")
            print(f"     - Context:     {rec.confidence.context_score:.2%}")
            print(f"     - Capability:  {rec.confidence.capability_score:.2%}")
            print(f"     - Historical:  {rec.confidence.historical_score:.2%}")
            print(f"   Reason: {rec.reason}")
            print(f"   Explanation: {rec.confidence.explanation}")

    # Show statistics
    print(f"\n{'=' * 70}")
    print("ROUTING STATISTICS")
    print("=" * 70)

    routing_stats = router.get_routing_stats()
    for key, value in routing_stats.items():
        if isinstance(value, float):
            print(f"{key}: {value:.2%}")
        else:
            print(f"{key}: {value}")

    print(f"\n{'=' * 70}")
    print("CACHE STATISTICS")
    print("=" * 70)

    cache_stats = router.get_cache_stats()
    for key, value in cache_stats.items():
        if isinstance(value, float) and "rate" in key:
            print(f"{key}: {value:.2%}")
        elif isinstance(value, float):
            print(f"{key}: {value:.1f}")
        else:
            print(f"{key}: {value}")
