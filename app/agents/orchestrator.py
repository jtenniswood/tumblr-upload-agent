import asyncio
import stat
from contextlib import AsyncExitStack, aclosing
from functools import partial
from tempfile import TemporaryDirectory
from pathlib import Path
from typing import Optional, Dict, Any
from time import monotonic
from pydantic import Field, PrivateAttr

from app.agents.base import BaseAgent
from app.agents.file_watcher import FileWatcherAgent
from app.agents.image_analysis import ImageAnalysisAgent
from app.agents.image_converter import ImageConversionAgent
from app.agents.tumblr_publisher import TumblrPublishingAgent
from app.agents.file_manager import FileManagementAgent
from app.agents.rate_limiter import RateLimitingAgent

from app.models.config import SystemConfig
from app.models.events import FileEvent, UploadRequest, UploadResult, EventType
from app.monitoring.tracing import trace_operation


class UploadOrchestratorAgent(BaseAgent):
    """Main orchestrator agent that coordinates the upload workflow"""
    
    agent_type: str = "orchestrator"
    config: SystemConfig = Field(...)
    file_watcher: Optional[FileWatcherAgent] = None
    image_analyzer: Optional[ImageAnalysisAgent] = None
    image_converter: Optional[ImageConversionAgent] = None
    tumblr_publisher: Optional[TumblrPublishingAgent] = None
    file_manager: Optional[FileManagementAgent] = None
    rate_limiter: Optional[RateLimitingAgent] = None
    _workflow: Optional[asyncio.Task] = PrivateAttr(default=None)
    _work_items: set[asyncio.Task] = PrivateAttr(default_factory=set)
    _publishing: Optional[asyncio.Task] = PrivateAttr(default=None)
    
    class Config:
        arbitrary_types_allowed = True
    
    def __init__(self, **data):
        # Initialize base agent first
        super().__init__(**data)
        
        self._setup_agents()
    
    def _setup_agents(self):
        """Initialize all sub-agents"""
        try:
            # File watcher agent
            self.file_watcher = FileWatcherAgent(
                config=self.config.file_watcher,
                agent_id=f"{self.agent_id}_file_watcher"
            )
            
            # Image analysis agent
            self.image_analyzer = ImageAnalysisAgent(
                config=self.config.image_analysis,
                agent_id=f"{self.agent_id}_image_analyzer"
            )
            
            # Image conversion agent
            self.image_converter = ImageConversionAgent(
                config=self.config.image_conversion,
                agent_id=f"{self.agent_id}_image_converter"
            )
            
            # Tumblr publisher agent
            self.tumblr_publisher = TumblrPublishingAgent(
                config=self.config.tumblr,
                agent_id=f"{self.agent_id}_tumblr_publisher"
            )
            
            # File manager agent
            self.file_manager = FileManagementAgent(
                config=self.config.file_management,
                agent_id=f"{self.agent_id}_file_manager"
            )
            
            # Rate limiter agent
            self.rate_limiter = RateLimitingAgent(
                config=self.config.rate_limit,
                agent_id=f"{self.agent_id}_rate_limiter"
            )
            
            self.logger.info("agents_initialized")
            
        except Exception as e:
            self.logger.error("agents_setup_error", error=str(e))
            raise
    
    async def _start_work(self):
        """Start the orchestrator and all sub-agents"""
        try:
            # Start all sub-agents
            await self._start_agents()
            
            # Start the main workflow
            self._workflow = asyncio.create_task(self._main_workflow())
            
            self.logger.info("orchestrator_started")
            
        except Exception as e:
            await self.handle_error(e, {"context": "start_work"})
            raise
    
    async def _stop_work(self):
        """Stop the orchestrator and all sub-agents"""
        for task in tuple(self._work_items):
            if task is not self._publishing:
                task.cancel()
        try:
            if self.file_watcher:
                await self.file_watcher.stop()
            if self._workflow:
                await self._workflow
        finally:
            await self._stop_agents()
        self.logger.info("orchestrator_stopped")
    
    async def _start_agents(self):
        """Start all sub-agents"""
        agents = [
            self.file_watcher,
            self.image_analyzer,
            self.image_converter,
            self.tumblr_publisher,
            self.file_manager,
            self.rate_limiter
        ]
        
        for agent in agents:
            if agent:
                try:
                    await agent.start()
                    self.logger.info("agent_started", agent_type=agent.agent_type)
                except Exception as e:
                    self.logger.error("agent_start_error", 
                                    agent_type=agent.agent_type, 
                                    error=str(e))
                    raise
    
    async def _stop_agents(self):
        """Stop all sub-agents"""
        agents = [
            self.rate_limiter,
            self.file_manager,
            self.tumblr_publisher,
            self.image_converter,
            self.image_analyzer,
            self.file_watcher
        ]
        
        for agent in agents:
            if agent:
                try:
                    await agent.stop()
                    self.logger.info("agent_stopped", agent_type=agent.agent_type)
                except Exception as e:
                    self.logger.error("agent_stop_error", 
                                    agent_type=agent.agent_type, 
                                    error=str(e))
    
    async def _main_workflow(self):
        """Prepare a bounded number of files while publishing in discovery order."""
        self.logger.info("main_workflow_started")
        await self.file_watcher.scan_existing_files()

        slots = asyncio.Semaphore(self.config.orchestrator.max_concurrent_uploads)
        previous = asyncio.Event()
        previous.set()
        pending_paths: dict[Path, asyncio.Event] = {}

        async with asyncio.TaskGroup() as group, aclosing(self.file_watcher.get_file_events()) as events:
            while self.is_running:
                await slots.acquire()
                file_event = await anext(events, None)
                if file_event is None or not self.is_running:
                    return
                done = asyncio.Event()
                previous_version = pending_paths.get(file_event.file_path)
                pending_paths[file_event.file_path] = done
                task = group.create_task(self._run_upload(file_event, previous, previous_version))
                self._work_items.add(task)
                task.add_done_callback(partial(self._finish_upload, file_event, done, pending_paths, slots))
                previous = done

    async def _run_upload(self, file_event: FileEvent, previous: asyncio.Event,
                          previous_version: Optional[asyncio.Event]):
        if previous_version is not None:
            await previous_version.wait()
        try:
            await self.execute_task("process_upload_workflow", self._process_upload_workflow, file_event, previous)
        except Exception as error:
            await self.handle_error(error, {"file_path": str(file_event.file_path)})
        # Early exits still leave the publishing turn in discovery order.
        await previous.wait()

    def _finish_upload(self, file_event: FileEvent, done: asyncio.Event,
                       pending_paths: dict[Path, asyncio.Event], slots: asyncio.Semaphore,
                       task: asyncio.Task):
        self._work_items.discard(task)
        if pending_paths.get(file_event.file_path) is done:
            del pending_paths[file_event.file_path]
        self.file_watcher.finish_file_event(file_event)
        done.set()
        slots.release()

    async def _process_upload_workflow(self, file_event: FileEvent,
                                       previous: Optional[asyncio.Event] = None):
        """Prepare and publish one version of an image."""
        original = file_event.model_copy()
        async with trace_operation(
            self.agent_id, "upload_workflow",
            metadata={"file_path": str(original.file_path), "category": original.category},
        ), AsyncExitStack() as conversion_files:
            converted = None
            try:
                if not await self._validate_file_ready(original):
                    self.file_watcher.refresh_file_event(original)
                    return

                if self.image_converter and self.image_converter.needs_conversion(original.file_path):
                    output_dir = Path(conversion_files.enter_context(TemporaryDirectory()))
                    converted = await self.image_converter.convert_if_needed(original.file_path, output_dir)

                upload_event = original.model_copy(update={"file_path": converted}) if converted else original
                request = await self._create_upload_request(upload_event)

                if self.config.image_analysis.enable_analysis:
                    request.caption = await self._wait_for_description(upload_event.file_path, original)
                    if request.caption is None:
                        return

                if previous is not None:
                    await previous.wait()
                result = await self._publish_when_queue_available(request, original)
                if result is None:
                    return

                current = self._confirm_file_version(original)
                if result.success:
                    if current and (not converted or not self.config.image_conversion.keep_original):
                        await self.file_manager.cleanup_successful(original.file_path)
                    self.emit_event(EventType.UPLOAD_COMPLETED, {
                        "file_path": str(original.file_path),
                        "category": original.category,
                        "post_id": result.post_id,
                        "upload_time": result.upload_time,
                        "was_converted": converted is not None,
                    })
                else:
                    if current:
                        await self.file_manager.move_to_failed(
                            original.file_path, original.category, result.error_message or "Unknown error"
                        )
                    self.emit_event(EventType.UPLOAD_FAILED, {
                        "file_path": str(original.file_path),
                        "category": original.category,
                        "error_message": result.error_message,
                        "error_type": result.error_type,
                        "was_converted": converted is not None,
                    })

                self.logger.info("workflow_completed", file_path=str(original.file_path),
                                 success=result.success, post_id=result.post_id)
            except Exception as error:
                if self._confirm_file_version(original):
                    await self.file_manager.move_to_failed(
                        original.file_path, original.category, f"Workflow error: {error}"
                    )
                raise
            finally:
                if self._publishing is asyncio.current_task():
                    self._publishing = None

    def _confirm_file_version(self, file_event: FileEvent) -> bool:
        """Leave arrivals and edits at the original path for their own workflow."""
        try:
            if FileEvent.version_of(file_event.file_path.stat()) == file_event.file_version:
                return True
        except FileNotFoundError:
            return False
        except OSError as error:
            self.logger.warning("file_stat_error", file_path=str(file_event.file_path), error=str(error))
            return False
        self.logger.info("upload_source_changed", file_path=str(file_event.file_path))
        self.file_watcher.refresh_file_event(file_event)
        return False

    async def _wait_for_description(self, analysis_path: Path, original: FileEvent) -> Optional[str]:
        """Hold the upload until Gemini returns a description or the file is removed."""
        retry_delay = min(300, max(1, self.config.orchestrator.retry_delay))
        while self.is_running and self._confirm_file_version(original):
            analysis = await self.image_analyzer.analyze_image(analysis_path)
            if analysis.description and analysis.description.strip():
                return await self.image_analyzer.generate_caption(analysis)

            self.logger.warning(
                "upload_held_image_analysis_failed",
                file_path=str(original.file_path),
                error=analysis.error or "Gemini returned an empty description",
                retry_in_seconds=retry_delay,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(300, retry_delay * 2)
        return None

    async def _publish_when_queue_available(
        self, request: UploadRequest, original: FileEvent
    ) -> Optional[UploadResult]:
        """Retry a rejected queue upload while the original is still pending."""
        retry_delay = 60
        while self.is_running and self._confirm_file_version(original):
            await self.rate_limiter.wait_for_next_slot()

            if not self.is_running or not self._confirm_file_version(original):
                return None

            self._publishing = asyncio.current_task()
            result = await self.tumblr_publisher.publish_post(request)
            if result.error_type != "queue_full":
                await self.rate_limiter.record_upload()
                return result

            self._publishing = None
            if not self.is_running:
                return None
            self.logger.warning(
                "upload_deferred_queue_full",
                file_path=str(original.file_path),
                retry_in_seconds=retry_delay,
            )
            await asyncio.sleep(retry_delay)
            retry_delay = min(900, retry_delay * 2)
        return None

    async def _validate_file_ready(self, file_event: FileEvent) -> bool:
        """Wait for a stable file version, including time spent in the backlog."""
        version = file_event.file_version
        observed_at = file_event.observed_at
        deadline = monotonic() + 2.5
        while self.is_running:
            try:
                info = file_event.file_path.stat()
            except FileNotFoundError:
                return False
            except OSError as error:
                self.logger.warning("file_stat_error", file_path=str(file_event.file_path), error=str(error))
                return False
            if not stat.S_ISREG(info.st_mode):
                return False

            now = monotonic()
            current_version = FileEvent.version_of(info)
            if version is not None and current_version[:2] != version[:2]:
                return False
            if current_version != version:
                version, observed_at = current_version, now

            remaining = 0.5 - (now - observed_at)
            if remaining <= 0:
                file_event.file_size = info.st_size
                file_event.file_version = version
                return info.st_size > 0

            if now >= deadline:
                return False
            await asyncio.sleep(min(remaining, deadline - now))
        return False

    async def _create_upload_request(self, file_event: FileEvent) -> UploadRequest:
        """Create an upload request from a file event"""
        # Build tags list
        tags = [file_event.category]
        if hasattr(self.config.tumblr, 'common_tags'):
            # Parse common tags from environment if available
            common_tags_str = getattr(self.config.tumblr, 'common_tags', '')
            if common_tags_str:
                common_tags = [tag.strip() for tag in common_tags_str.split(',') if tag.strip()]
                tags.extend(common_tags)
        
        return UploadRequest(
            file_path=file_event.file_path,
            category=file_event.category,
            tags=tags,
            state=self.config.tumblr.post_state.value,
            trace_id=file_event.trace_id
        )
    
    async def get_system_status(self) -> Dict[str, Any]:
        """Get comprehensive system status"""
        try:
            status = {
                "orchestrator": self.get_health_status().dict(),
                "agents": {},
                "rate_limits": {}
            }
            
            # Get agent statuses
            agents = {
                "file_watcher": self.file_watcher,
                "image_analyzer": self.image_analyzer,
                "image_converter": self.image_converter,
                "tumblr_publisher": self.tumblr_publisher,
                "file_manager": self.file_manager,
                "rate_limiter": self.rate_limiter
            }
            
            for name, agent in agents.items():
                if agent:
                    status["agents"][name] = agent.get_health_status().dict()
            
            # Get rate limit status
            if self.rate_limiter:
                status["rate_limits"] = self.rate_limiter.get_rate_limit_status()
            
            # Get file manager stats
            if self.file_manager:
                status["storage"] = await self.file_manager.get_storage_stats()
            
            # Get queue sizes
            if self.file_watcher:
                status["queue_size"] = self.file_watcher.get_queue_size()
            
            return status
            
        except Exception as e:
            self.logger.error("system_status_error", error=str(e))
            return {"error": str(e)}
    
    async def validate_system(self) -> Dict[str, bool]:
        """Validate that all system components are working"""
        validation_results = {}
        
        try:
            # Test Tumblr connection with timeout
            self.logger.info("validation_step_starting", step="tumblr_connection")
            if self.tumblr_publisher:
                try:
                    validation_results["tumblr_connection"] = await asyncio.wait_for(
                        self.tumblr_publisher.test_connection(), 
                        timeout=10.0
                    )
                    self.logger.info("validation_step_completed", 
                                   step="tumblr_connection", 
                                   result=validation_results["tumblr_connection"])
                except asyncio.TimeoutError:
                    self.logger.warning("validation_step_timeout", step="tumblr_connection")
                    validation_results["tumblr_connection"] = False
                except Exception as e:
                    self.logger.error("validation_step_error", step="tumblr_connection", error=str(e))
                    validation_results["tumblr_connection"] = False
            else:
                validation_results["tumblr_connection"] = False
            
            # Test image analysis with timeout
            self.logger.info("validation_step_starting", step="image_analysis")
            if self.config.image_analysis.enable_analysis and self.image_analyzer:
                try:
                    validation_results["image_analysis"] = await asyncio.wait_for(
                        self.image_analyzer.test_analysis(), 
                        timeout=10.0
                    )
                    self.logger.info("validation_step_completed", 
                                   step="image_analysis", 
                                   result=validation_results["image_analysis"])
                except asyncio.TimeoutError:
                    self.logger.warning("validation_step_timeout", step="image_analysis")
                    validation_results["image_analysis"] = False
                except Exception as e:
                    self.logger.error("validation_step_error", step="image_analysis", error=str(e))
                    validation_results["image_analysis"] = False
            else:
                validation_results["image_analysis"] = False
            
            # Test metrics system
            self.logger.info("validation_step_starting", step="metrics_working")
            try:
                if self.metrics:
                    self.logger.info("metrics_validation_detail", step="checking_metrics_instance")
                    # Simple test - just check if we can access basic properties
                    validation_results["metrics_working"] = (
                        hasattr(self.metrics, 'agent_id') and 
                        hasattr(self.metrics, 'start_time') and
                        hasattr(self.metrics, 'record_agent_error')
                    )
                    self.logger.info("validation_step_completed", 
                                   step="metrics_working", 
                                   result=validation_results["metrics_working"])
                else:
                    validation_results["metrics_working"] = False
                    self.logger.info("validation_step_completed", 
                                   step="metrics_working", 
                                   result=False, 
                                   reason="no_metrics_instance")
            except Exception as e:
                self.logger.error("metrics_validation_error", error=str(e))
                validation_results["metrics_working"] = False
            
            # Check directory access and initialize directories
            self.logger.info("validation_step_starting", step="directories_accessible")
            validation_results["directories_accessible"] = True
            try:
                # Initialize directories and get discovered categories
                categories = self.config.initialize_directories()
                
                # Log discovered categories
                self.logger.info("categories_discovered", 
                               categories=categories,
                               auto_discover=self.config.file_watcher.auto_discover_categories)
                
                # Verify all category paths are accessible
                for category_path in self.config.get_category_paths().values():
                    if not category_path.exists():
                        validation_results["directories_accessible"] = False
                        break
                        
                self.logger.info("validation_step_completed", 
                               step="directories_accessible", 
                               result=validation_results["directories_accessible"])
            except Exception as e:
                self.logger.error("validation_step_error", step="directories_accessible", error=str(e))
                validation_results["directories_accessible"] = False
            
            self.logger.info("system_validation_completed", results=validation_results)
            
        except Exception as e:
            self.logger.error("system_validation_error", error=str(e))
            validation_results["validation_error"] = str(e)
        
        return validation_results
