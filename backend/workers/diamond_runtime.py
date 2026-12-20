from __future__ import annotations

import time

from backend.agent.context import infer_context_limit
from backend.workers import diamond_observer

DEFAULT_COMPACT_RETRY_SECONDS = 30.0


class DiamondObserverRuntime:
    """Read-only Diamond observer; only its own projection tables are writable."""

    def __init__(self, db, config, *, clock=None, summarize=None, adapter_factory=None):
        self.db = db
        self.config = config
        self.clock = clock
        self._summarize_override = summarize
        self._adapter_factory = adapter_factory
        self._adapter = None
        self._retry_after: dict[str, float] = {}

    def _runtime(self, name: str, default):
        runtime = getattr(self.config, 'runtime', None)
        value = getattr(runtime, name, default)
        return default if value is None else value

    def context_window(self):
        explicit = int(self._runtime('diamond_context_window_tokens', 0) or 0)
        if explicit > 0:
            return explicit
        try:
            inferred = infer_context_limit(
                getattr(self.config, 'diamond', None),
                max_output_tokens=int(self._runtime('max_output_tokens', 0) or 0),
            )
        except Exception:
            inferred = 0
        return int(inferred) if inferred > 0 else None

    def fixed_overhead_tokens(self) -> int:
        return diamond_observer.estimate_tokens({
            'instructions': diamond_observer.SUMMARY_INSTRUCTIONS,
            'output_schema': diamond_observer.SUMMARY_SCHEMA,
        })

    def _summary_adapter(self):
        if self._adapter is None:
            if self._adapter_factory is not None:
                self._adapter = self._adapter_factory()
            else:
                from backend.members.adapters import make_adapter
                self._adapter = make_adapter(self.config.diamond, name='diamond')
        return self._adapter

    def summarize(self, input_dict):
        if self._summarize_override is not None:
            return self._summarize_override(input_dict)
        messages = diamond_observer.build_summary_messages(input_dict)
        system_prompt = messages[0]['content']
        max_output = int(self._runtime('max_output_tokens', 0) or 4096)
        return self._summary_adapter().chat(
            messages[1:],
            system_prompt=system_prompt,
            temperature=0.2,
            max_tokens=max(512, min(8192, max_output)),
        )

    def tick_project(self, project_id: str) -> dict:
        window = self.context_window()
        ratio = float(self._runtime('diamond_compaction_trigger_ratio', 0.60))
        overhead = self.fixed_overhead_tokens()
        with self.db.connect() as conn:
            synced = diamond_observer.sync(conn, project_id, context_window_tokens=window)
            metrics = diamond_observer.context_metrics(
                conn, project_id, window,
                fixed_overhead_tokens=overhead, trigger_ratio=ratio,
            )
        outcome = None
        now = time.monotonic()
        if metrics['should_compact'] and now >= self._retry_after.get(project_id, 0.0):
            outcome = diamond_observer.compact(
                self.db, project_id, self.summarize,
                context_window_tokens=window,
                fixed_overhead_tokens=overhead,
                trigger_ratio=ratio,
            )
            if outcome.get('status') == 'failed':
                self._retry_after[project_id] = now + DEFAULT_COMPACT_RETRY_SECONDS
            elif outcome.get('status') == 'success':
                self._retry_after.pop(project_id, None)
        return {'sync': synced, 'metrics': metrics, 'compacted': outcome}
