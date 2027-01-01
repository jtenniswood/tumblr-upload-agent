import asyncio
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app.monitoring.logger import get_trace_context
from app.monitoring.tracing import DistributedTracer, TracingContext


class TracingTests(unittest.IsolatedAsyncioTestCase):
    async def test_nested_spans_restore_context_and_following_upload_gets_own_trace(self):
        tracer = DistributedTracer()
        async with TracingContext(tracer, "orchestrator", "first") as first:
            first_trace = get_trace_context()
            async with TracingContext(tracer, "analysis", "child") as child:
                self.assertEqual(get_trace_context(), first_trace)
                self.assertEqual(tracer.get_span(child).parent_span_id, first)
            self.assertEqual(get_trace_context(), first_trace)

        self.assertIsNone(get_trace_context())
        async with TracingContext(tracer, "orchestrator", "second"):
            self.assertNotEqual(get_trace_context(), first_trace)
        self.assertIsNone(get_trace_context())

    async def test_completed_span_limit_keeps_active_root_and_recent_children(self):
        tracer = DistributedTracer(max_completed_spans=2)
        async with TracingContext(tracer, "orchestrator", "upload") as root:
            trace_id = get_trace_context()
            child_ids = []
            for _ in range(5):
                async with TracingContext(tracer, "analysis", "retry") as child:
                    child_ids.append(child)
            self.assertEqual([span.span_id for span in tracer.get_trace(trace_id)], [root, *child_ids[-2:]])

        self.assertEqual(len(tracer.spans), 2)
        self.assertEqual(tracer.get_span(root).status, "completed")
        self.assertIsNone(tracer.get_span(child_ids[-2]))

    async def test_age_eviction_and_disabled_tracer(self):
        tracer = DistributedTracer()
        now = datetime(2027, 1, 1)
        with patch("app.monitoring.tracing.datetime") as clock:
            clock.now.return_value = now
            async with TracingContext(tracer, "orchestrator", "old") as old:
                trace_id = get_trace_context()
            clock.now.return_value += timedelta(hours=25)
            async with TracingContext(tracer, "orchestrator", "new") as new:
                pass

        self.assertIsNone(tracer.get_span(old))
        self.assertEqual(tracer.get_trace(trace_id), [])
        self.assertIsNotNone(tracer.get_span(new))

        disabled = DistributedTracer(enabled=False)
        async with TracingContext(disabled, "orchestrator", "disabled") as span:
            self.assertIsNone(span)
            self.assertIsNone(get_trace_context())
        self.assertEqual(disabled.spans, {})

    async def test_canceled_span_completes_and_restores_context(self):
        tracer = DistributedTracer()
        with self.assertRaises(asyncio.CancelledError):
            async with TracingContext(tracer, "orchestrator", "cancelled") as span:
                raise asyncio.CancelledError
        self.assertEqual(tracer.get_span(span).status, "failed")
        self.assertIsNone(get_trace_context())
