import uuid
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List
from contextvars import ContextVar
from pydantic import BaseModel, Field
from app.monitoring.logger import current_trace_id, get_trace_context

_current_span_id: ContextVar[Optional[str]] = ContextVar("span_id", default=None)


class TraceSpan(BaseModel):
    """Represents a single span in a distributed trace"""
    trace_id: str
    span_id: str
    parent_span_id: Optional[str] = None
    agent_id: str
    operation: str
    start_time: datetime
    end_time: Optional[datetime] = None
    duration_ms: Optional[float] = None
    status: str = "started"  # started, completed, failed
    metadata: Dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None
    tags: Dict[str, str] = Field(default_factory=dict)


class DistributedTracer:
    """Distributed tracing system for tracking requests across agents"""
    
    def __init__(self, *, enabled: bool = True, max_completed_spans: int = 4096):
        self.enabled = enabled
        self.max_completed_spans = max(0, max_completed_spans)
        self.spans: Dict[str, TraceSpan] = {}
        self.active_traces: Dict[str, dict[str, None]] = {}
        self._completed: dict[str, datetime] = {}

    async def start_span(self, agent_id: str, operation: str, 
                        parent_span_id: Optional[str] = None,
                        metadata: Optional[Dict[str, Any]] = None,
                        tags: Optional[Dict[str, str]] = None) -> str:
        """Start a new span and return its ID"""
        
        span_id = str(uuid.uuid4())
        
        # Determine trace ID
        if parent_span_id and parent_span_id in self.spans:
            trace_id = self.spans[parent_span_id].trace_id
        else:
            # Check if we have a trace context
            existing_trace_id = get_trace_context()
            trace_id = existing_trace_id or str(uuid.uuid4())
        
        # Create the span
        span = TraceSpan(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            agent_id=agent_id,
            operation=operation,
            start_time=datetime.now(),
            metadata=metadata or {},
            tags=tags or {}
        )
        
        # Store the span
        self.spans[span_id] = span
        
        self.active_traces.setdefault(trace_id, {})[span_id] = None
        return span_id

    async def end_span(self, span_id: str, status: str = "completed", 
                      error: Optional[str] = None,
                      metadata: Optional[Dict[str, Any]] = None):
        """End a span and calculate duration"""
        
        span = self.spans.get(span_id)
        if span is None or span.end_time is not None:
            return
        span.end_time = datetime.now()
        span.duration_ms = (span.end_time - span.start_time).total_seconds() * 1000
        span.status = status
        span.error = error
        
        if metadata:
            span.metadata.update(metadata)
        self._completed[span_id] = span.end_time
        self.cleanup_completed_traces()
    
    async def add_span_metadata(self, span_id: str, metadata: Dict[str, Any]):
        """Add metadata to an existing span"""
        if span_id in self.spans:
            self.spans[span_id].metadata.update(metadata)
    
    async def add_span_tags(self, span_id: str, tags: Dict[str, str]):
        """Add tags to an existing span"""
        if span_id in self.spans:
            self.spans[span_id].tags.update(tags)
    
    def get_trace(self, trace_id: str) -> List[TraceSpan]:
        """Get all spans for a trace"""
        if trace_id not in self.active_traces:
            return []
        
        span_ids = self.active_traces[trace_id]
        return [self.spans[span_id] for span_id in span_ids if span_id in self.spans]
    
    def get_span(self, span_id: str) -> Optional[TraceSpan]:
        """Get a specific span"""
        return self.spans.get(span_id)
    
    def get_active_traces(self) -> List[str]:
        """Get list of active trace IDs"""
        return list(self.active_traces.keys())
    
    def cleanup_completed_traces(self, max_age_hours: int = 24):
        """Evict oldest completed spans by age or capacity, leaving open spans intact."""
        cutoff = datetime.now() - timedelta(hours=max_age_hours)
        while self._completed:
            span_id = next(iter(self._completed))
            if len(self._completed) <= self.max_completed_spans and self._completed[span_id] >= cutoff:
                break
            del self._completed[span_id]
            span = self.spans.pop(span_id)
            trace = self.active_traces[span.trace_id]
            del trace[span_id]
            if not trace:
                del self.active_traces[span.trace_id]

    def get_trace_summary(self, trace_id: str) -> Optional[Dict[str, Any]]:
        """Get a summary of a trace"""
        spans = self.get_trace(trace_id)
        if not spans:
            return None
        
        # Calculate trace duration
        start_times = [span.start_time for span in spans]
        end_times = [span.end_time for span in spans if span.end_time]
        
        if not start_times:
            return None
        
        trace_start = min(start_times)
        trace_end = max(end_times) if end_times else None
        trace_duration = (trace_end - trace_start).total_seconds() * 1000 if trace_end else None
        
        # Count span statuses
        status_counts = {}
        for span in spans:
            status_counts[span.status] = status_counts.get(span.status, 0) + 1
        
        # Get involved agents
        agents = list(set(span.agent_id for span in spans))
        
        return {
            "trace_id": trace_id,
            "span_count": len(spans),
            "agents": agents,
            "start_time": trace_start,
            "end_time": trace_end,
            "duration_ms": trace_duration,
            "status_counts": status_counts,
            "has_errors": any(span.error for span in spans)
        }


class TracingContext:
    """Context manager for automatic span lifecycle management"""
    
    def __init__(self, tracer: DistributedTracer, agent_id: str, operation: str,
                 parent_span_id: Optional[str] = None,
                 metadata: Optional[Dict[str, Any]] = None,
                 tags: Optional[Dict[str, str]] = None):
        self.tracer = tracer
        self.agent_id = agent_id
        self.operation = operation
        self.parent_span_id = parent_span_id
        self.metadata = metadata
        self.tags = tags
        self.span_id: Optional[str] = None
    
    async def __aenter__(self):
        if not self.tracer.enabled:
            return None
        self.span_id = await self.tracer.start_span(
            self.agent_id,
            self.operation,
            self.parent_span_id or _current_span_id.get(),
            self.metadata,
            self.tags,
        )
        self._trace_token = current_trace_id.set(self.tracer.spans[self.span_id].trace_id)
        self._span_token = _current_span_id.set(self.span_id)
        return self.span_id

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.span_id is None:
            return
        try:
            status = "failed" if exc_type else "completed"
            error = str(exc_val) if exc_type else None
            await self.tracer.end_span(self.span_id, status, error)
        finally:
            _current_span_id.reset(self._span_token)
            current_trace_id.reset(self._trace_token)


# Global tracer instance
_global_tracer: Optional[DistributedTracer] = None


def get_tracer() -> DistributedTracer:
    """Get the global tracer instance"""
    global _global_tracer
    if _global_tracer is None:
        _global_tracer = DistributedTracer()
    return _global_tracer


def set_tracer(tracer: DistributedTracer):
    """Set the global tracer instance"""
    global _global_tracer
    _global_tracer = tracer


def trace_operation(agent_id: str, operation: str,
                   parent_span_id: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None,
                   tags: Optional[Dict[str, str]] = None) -> TracingContext:
    """Create a tracing context for an operation"""
    tracer = get_tracer()
    return TracingContext(tracer, agent_id, operation, parent_span_id, metadata, tags)
