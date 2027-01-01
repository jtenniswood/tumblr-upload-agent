import asyncio
import shutil
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from typing import ClassVar, Optional
from pydantic import Field

from app.agents.base import BaseAgent
from app.models.config import FileManagementConfig
from app.monitoring.tracing import trace_operation


class FileManagementAgent(BaseAgent):
    """Agent responsible for file organization, cleanup, and management"""
    
    agent_type: str = "file_management"
    config: FileManagementConfig = Field(...)
    FAILURE_DATABASE: ClassVar[str] = ".tumblr-upload-agent-failures.sqlite3"
    
    class Config:
        arbitrary_types_allowed = True
    
    def __init__(self, **data):
        super().__init__(**data)
    
    async def _start_work(self):
        """Start the file management agent"""
        await self._setup_directories()
        
        # Start periodic cleanup task
        asyncio.create_task(self._periodic_cleanup())
        
        self.logger.info("file_manager_started")
    
    async def _stop_work(self):
        """Stop the file management agent"""
        self.logger.info("file_manager_stopped")
    
    async def _setup_directories(self):
        """Setup required directories"""
        try:
            # Create failed upload directory
            self.config.failed_upload_base.mkdir(parents=True, exist_ok=True)
            
            self.logger.info("directories_setup",
                           failed_base=str(self.config.failed_upload_base))
                           
        except Exception as e:
            await self.handle_error(e, {"context": "setup_directories"})
            raise
    
    async def move_to_failed(self, file_path: Path, category: str, reason: str) -> bool:
        """Move a file to the failed uploads directory"""
        return await self.execute_task("move_to_failed", 
                                     self._move_to_failed_impl, 
                                     file_path, category, reason)
    
    async def _move_to_failed_impl(self, file_path: Path, category: str, reason: str) -> bool:
        """Implementation of moving file to failed directory"""
        async with trace_operation(self.agent_id, "move_to_failed",
                                 metadata={"file_path": str(file_path), "category": category, "reason": reason}) as span_id:
            
            if not file_path.exists():
                self.logger.warning("file_not_found_for_move",
                                  file_path=str(file_path))
                return False
            
            try:
                # Create category subdirectory in failed uploads
                failed_category_dir = self.config.failed_upload_base.resolve() / category
                failed_category_dir.mkdir(parents=True, exist_ok=True)
                
                # Generate unique filename if file already exists
                destination = failed_category_dir / file_path.name
                counter = 1
                while destination.exists() or destination.is_symlink():
                    stem = file_path.stem
                    suffix = file_path.suffix
                    destination = failed_category_dir / f"{stem}_{counter}{suffix}"
                    counter += 1
                
                # Move the file
                shutil.move(str(file_path), str(destination))
                self._record_failed_file(destination, time.time())
                
                self.logger.info("file_moved_to_failed",
                               source=str(file_path),
                               destination=str(destination),
                               category=category,
                               reason=reason)
                
                return True
                
            except Exception as e:
                self.logger.error("move_to_failed_error",
                                file_path=str(file_path),
                                category=category,
                                error=str(e))
                await self.handle_error(e, {"file_path": str(file_path), "category": category})
                return False
    
    async def cleanup_successful(self, file_path: Path) -> bool:
        """Handle cleanup of successfully processed file"""
        return await self.execute_task("cleanup_successful", 
                                     self._cleanup_successful_impl, 
                                     file_path)
    
    async def _cleanup_successful_impl(self, file_path: Path) -> bool:
        """Implementation of successful file cleanup"""
        async with trace_operation(self.agent_id, "cleanup_successful",
                                 metadata={"file_path": str(file_path)}) as span_id:
            
            if not file_path.exists():
                self.logger.warning("file_not_found_for_cleanup",
                                  file_path=str(file_path))
                return False
            
            try:
                # Delete the original file
                file_path.unlink()
                
                self.logger.info("file_cleaned_up",
                               file_path=str(file_path))
                
                return True
                
            except Exception as e:
                self.logger.error("cleanup_error",
                                file_path=str(file_path),
                                error=str(e))
                await self.handle_error(e, {"file_path": str(file_path)})
                return False
    
    async def _periodic_cleanup(self):
        """Periodic cleanup of old files"""
        while self.is_running:
            try:
                await asyncio.sleep(3600)  # Run every hour
                if self.is_running:
                    await self._cleanup_old_files()
            except Exception as e:
                self.logger.error("periodic_cleanup_error", error=str(e))
                await asyncio.sleep(3600)  # Continue trying
    
    def _record_failed_file(self, file_path: Path, failed_at: float) -> None:
        """Record retention metadata after a successful move."""
        try:
            directory = self.config.failed_upload_base.resolve()
            if not file_path.is_relative_to(directory) or file_path.resolve() != file_path:
                return
            identity = self._file_identity(file_path)
            if identity is None:
                return

            database = directory / self.FAILURE_DATABASE
            if database.is_symlink():
                raise OSError("Failure database path is a symlink")
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS failures (
                        path TEXT PRIMARY KEY, failed_at REAL NOT NULL, identity TEXT NOT NULL
                    )
                """)
                db.execute(
                    "INSERT OR REPLACE INTO failures VALUES (?, ?, ?)",
                    (str(file_path.relative_to(directory)), failed_at, identity),
                )
        except (OSError, RuntimeError, sqlite3.Error) as e:
            # The original has already moved. Missing metadata keeps it out of cleanup.
            self.logger.warning("failed_file_retention_record_error", file_path=str(file_path), error=str(e))

    @staticmethod
    def _file_identity(file_path: Path) -> Optional[str]:
        info = file_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"

    async def _cleanup_old_files(self):
        """Remove only expired, unchanged files recorded after a failed upload."""
        if self.config.cleanup_after_days <= 0:
            return

        directory = self.config.failed_upload_base.resolve()
        database = directory / self.FAILURE_DATABASE
        if database.is_symlink() or not database.is_file():
            return

        cutoff = time.time() - self.config.cleanup_after_days * 86400
        try:
            with closing(sqlite3.connect(database)) as db, db:
                expired = db.execute(
                    "SELECT path, identity FROM failures WHERE failed_at <= ?", (cutoff,)
                ).fetchall()
                for relative_path, identity in expired:
                    file_path = directory / relative_path
                    try:
                        if (
                            file_path.is_relative_to(directory)
                            and file_path.resolve() == file_path
                            and self._file_identity(file_path) == identity
                        ):
                            file_path.unlink()
                            self.logger.info("expired_failed_file_removed", file_path=str(file_path))
                    except FileNotFoundError:
                        pass
                    except (OSError, RuntimeError) as e:
                        self.logger.warning("cleanup_file_error", file_path=str(file_path), error=str(e))
                        continue

                    db.execute(
                        "DELETE FROM failures WHERE path = ? AND identity = ?",
                        (relative_path, identity),
                    )
        except (OSError, sqlite3.Error) as e:
            self.logger.error("cleanup_directory_error", directory=str(directory), error=str(e))

    async def get_storage_stats(self) -> dict:
        """Get storage statistics"""
        try:
            stats = {
                "failed_uploads": self._get_directory_stats(self.config.failed_upload_base)
            }
            
            return stats
            
        except Exception as e:
            self.logger.error("storage_stats_error", error=str(e))
            return {}
    
    def _get_directory_stats(self, directory: Path) -> dict:
        """Get statistics for a directory"""
        try:
            if not directory.exists():
                return {"exists": False, "file_count": 0, "total_size": 0}
            
            file_count = 0
            total_size = 0
            
            for file_path in directory.rglob("*"):
                if file_path.parent == directory and file_path.name.startswith(self.FAILURE_DATABASE):
                    continue
                if file_path.is_file():
                    file_count += 1
                    total_size += file_path.stat().st_size
            
            return {
                "exists": True,
                "file_count": file_count,
                "total_size": total_size,
                "total_size_mb": round(total_size / (1024 * 1024), 2)
            }
            
        except Exception as e:
            self.logger.error("directory_stats_error",
                            directory=str(directory),
                            error=str(e))
            return {"exists": False, "file_count": 0, "total_size": 0, "error": str(e)}
