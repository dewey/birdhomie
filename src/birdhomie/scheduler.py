"""Background task scheduler."""

import logging
import shutil
import signal
import sys
from pathlib import Path

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from . import database as db
from .config import Config
from .constants import OUTPUT_DIR
from .processor import process_files_sync
from .repositories import FileRepository
from .unifi import download_unifi_events_sync
from .utils import task_lock

logger = logging.getLogger(__name__)


def shutdown_scheduler(scheduler, signum, frame):
    """Gracefully shutdown scheduler on SIGTERM/SIGINT."""
    logger.info("shutdown_signal_received", extra={"signal": signum})
    if scheduler.running:
        scheduler.shutdown(wait=True)
    sys.exit(0)


def process_files_task(config: Config):
    """File processor task with locking to prevent overlaps."""
    try:
        with task_lock("file_processor") as task_id:
            items_processed = process_files_sync(config)

            # Update items_processed count
            with db.get_connection() as conn:
                conn.execute(
                    """
                    UPDATE task_runs
                    SET items_processed = ?
                    WHERE id = ?
                """,
                    (items_processed, task_id),
                )

            logger.info(
                "file_processor_completed",
                extra={"task_id": task_id, "items_processed": items_processed},
            )
    except BlockingIOError:
        logger.warning("file_processor_already_running")


def download_unifi_task(config: Config):
    """UniFi download task with locking."""
    try:
        with task_lock("unifi_download") as task_id:
            items_downloaded = download_unifi_events_sync(
                config, initial_sync_days=config.ufp_initial_sync_days
            )

            # Update items_processed count
            with db.get_connection() as conn:
                conn.execute(
                    """
                    UPDATE task_runs
                    SET items_processed = ?
                    WHERE id = ?
                """,
                    (items_downloaded, task_id),
                )

            logger.info(
                "unifi_download_completed",
                extra={"task_id": task_id, "items_downloaded": items_downloaded},
            )

            # Trigger processing automatically if new items were downloaded
            if items_downloaded > 0:
                logger.info(
                    "triggering_file_processor_after_download",
                    extra={"items_downloaded": items_downloaded},
                )
                process_files_task(config)
    except BlockingIOError:
        logger.warning("unifi_download_already_running")


def face_annotation_task(config: Config):
    """Face annotation task with locking to prevent overlaps."""
    from .face_annotation import annotate_batch

    try:
        with task_lock("face_annotation") as task_id:
            items_annotated = annotate_batch(
                batch_size=config.face_annotation_batch_size
            )

            # Update items_processed count
            with db.get_connection() as conn:
                conn.execute(
                    """
                    UPDATE task_runs
                    SET items_processed = ?
                    WHERE id = ?
                """,
                    (items_annotated, task_id),
                )

            logger.info(
                "face_annotation_completed",
                extra={"task_id": task_id, "items_annotated": items_annotated},
            )
    except BlockingIOError:
        logger.warning("face_annotation_already_running")


def regenerate_thumbnails_task(config: Config):
    """Update timestamps for all detections to force thumbnail regeneration."""
    try:
        with task_lock("regenerate_thumbnails") as task_id:
            with db.get_connection() as conn:
                result = conn.execute("""
                    UPDATE detections
                    SET reviewed_at = CURRENT_TIMESTAMP
                    WHERE crop_path IS NOT NULL
                """)
                items_regenerated = result.rowcount
                conn.commit()

                conn.execute(
                    """
                    UPDATE task_runs
                    SET items_processed = ?
                    WHERE id = ?
                """,
                    (items_regenerated, task_id),
                )
                conn.commit()

            logger.info(
                "thumbnail_regeneration_completed",
                extra={"task_id": task_id, "items_regenerated": items_regenerated},
            )
    except BlockingIOError:
        logger.warning("thumbnail_regeneration_already_running")


def cleanup_old_input_files_task(config: Config):
    """Delete input files older than FILE_RETENTION_DAYS for successfully processed files."""
    try:
        with task_lock("cleanup_input_files") as task_id:
            file_repo = FileRepository()
            old_files = file_repo.get_old_successful_files(config.file_retention_days)

            deleted_count = 0
            for f in old_files:
                file_path = Path(f["file_path"])
                if file_path.exists():
                    try:
                        file_path.unlink()
                        logger.info(
                            "input_file_deleted",
                            extra={"file_id": f["id"], "path": str(file_path)},
                        )
                    except OSError as e:
                        logger.warning(
                            "input_file_delete_failed",
                            extra={"file_id": f["id"], "error": str(e)},
                        )
                        continue

                file_repo.mark_input_deleted(f["id"])
                deleted_count += 1

            with db.get_connection() as conn:
                conn.execute(
                    """
                    UPDATE task_runs
                    SET items_processed = ?
                    WHERE id = ?
                """,
                    (deleted_count, task_id),
                )

            logger.info(
                "input_file_cleanup_completed",
                extra={"task_id": task_id, "files_deleted": deleted_count},
            )
    except BlockingIOError:
        logger.warning("input_file_cleanup_already_running")


def cleanup_stale_tasks():
    """Mark any running tasks as failed on startup.

    This handles cases where the application was restarted while tasks were running.
    """
    import os
    import socket

    current_hostname = socket.gethostname()
    current_pid = os.getpid()

    with db.get_connection() as conn:
        # Find all tasks that are marked as running
        stale_tasks = conn.execute("""
            SELECT id, task_type, hostname, pid
            FROM task_runs
            WHERE status = 'running'
        """).fetchall()

        for task in stale_tasks:
            # Check if it's from a different process or hostname
            if task["hostname"] != current_hostname or task["pid"] != current_pid:
                conn.execute(
                    """
                    UPDATE task_runs
                    SET status = 'failed',
                        completed_at = CURRENT_TIMESTAMP,
                        error_message = 'Task interrupted by application restart'
                    WHERE id = ?
                """,
                    (task["id"],),
                )

                logger.warning(
                    "cleaned_up_stale_task",
                    extra={
                        "task_id": task["id"],
                        "task_type": task["task_type"],
                        "old_hostname": task["hostname"],
                        "old_pid": task["pid"],
                    },
                )

        conn.commit()

        if stale_tasks:
            logger.info("stale_tasks_cleaned_up", extra={"count": len(stale_tasks)})


def cleanup_stale_files():
    """Reset any files stuck in 'processing' state back to 'pending' on startup.

    This handles cases where the application was restarted while files were being processed.
    Since no process can still be working on these files after a restart, they should be
    reprocessed rather than left orphaned.

    Also cleans up partial output artifacts (directories, crops, videos) and any
    database records (visits, detections) that were created during the interrupted run.
    """
    with db.get_connection() as conn:
        # Find all files stuck in processing state
        stale_files = conn.execute("""
            SELECT id, file_path FROM files
            WHERE status = 'processing'
        """).fetchall()

        if stale_files:
            for f in stale_files:
                file_id = f["id"]

                # Clean up partial output directory if it exists
                output_dir = OUTPUT_DIR / str(file_id)
                if output_dir.exists():
                    try:
                        shutil.rmtree(output_dir)
                        logger.info(
                            "cleaned_up_partial_output",
                            extra={"file_id": file_id, "output_dir": str(output_dir)},
                        )
                    except OSError as e:
                        logger.warning(
                            "failed_to_cleanup_output",
                            extra={"file_id": file_id, "error": str(e)},
                        )

                # Delete any partial visits/detections (cascade will handle detections)
                conn.execute("DELETE FROM visits WHERE file_id = ?", (file_id,))

                logger.warning(
                    "reset_stale_file",
                    extra={
                        "file_id": file_id,
                        "file_path": f["file_path"],
                    },
                )

            # Reset files to pending so they get reprocessed
            conn.execute("""
                UPDATE files
                SET status = 'pending',
                    output_dir = NULL,
                    error_message = 'Processing interrupted by application restart - will retry'
                WHERE status = 'processing'
            """)
            conn.commit()

            logger.info("stale_files_reset", extra={"count": len(stale_files)})


def start_scheduler(config: Config) -> BackgroundScheduler:
    """Start the background task scheduler.

    Args:
        config: Application configuration

    Returns:
        Running scheduler instance
    """
    # Clean up any stale tasks and files from previous runs
    cleanup_stale_tasks()
    cleanup_stale_files()

    executors = {"default": ThreadPoolExecutor(max_workers=2)}

    scheduler = BackgroundScheduler(executors=executors)

    # Register shutdown handler
    signal.signal(signal.SIGTERM, lambda s, f: shutdown_scheduler(scheduler, s, f))
    signal.signal(signal.SIGINT, lambda s, f: shutdown_scheduler(scheduler, s, f))

    # Configure periodic tasks
    scheduler.add_job(
        process_files_task,
        "interval",
        minutes=config.processor_interval_minutes,
        id="file_processor",
        args=[config],
    )

    scheduler.add_job(
        download_unifi_task,
        "interval",
        minutes=config.ufp_download_interval_minutes,
        id="unifi_download",
        args=[config],
    )

    # Face annotation task
    scheduler.add_job(
        face_annotation_task,
        "interval",
        minutes=10,
        id="face_annotation",
        name="Annotate bird faces",
        args=[config],
    )

    # Input file cleanup task (daily)
    scheduler.add_job(
        cleanup_old_input_files_task,
        "interval",
        hours=24,
        id="cleanup_input_files",
        name="Clean up old input files",
        args=[config],
    )

    scheduler.start()
    logger.info(
        "scheduler_started",
        extra={
            "processor_interval": config.processor_interval_minutes,
            "download_interval": config.ufp_download_interval_minutes,
            "face_annotation_interval": 10,
            "input_cleanup_interval_hours": 24,
            "file_retention_days": config.file_retention_days,
        },
    )

    return scheduler
