"""Celery workers and the durable Insights work reconciler."""

import logging
import time

from celery import shared_task
from celery.signals import task_postrun, task_received
from django.utils import timezone

from .daily_dispatch import dispatch_daily_insights_syncs
from .models import InsightsSyncStatus, InsightsSyncWorkStage
from .sync_service import (
    StaleInsightsWorkClaim,
    claim_stage_work,
    dispatch_stage_work,
    fail_claimed_stage,
    handle_retryable_stage_result,
    process_content_sync_batch,
    reconcile_insights_sync_work,
    sync_account_snapshot,
)
from .sync_performance import (
    elapsed_since,
    emit_sync_event,
    emit_sync_lifecycle_event,
    sync_performance_scope,
    sync_request_count,
)

logger = logging.getLogger(__name__)


@task_received.connect(weak=False)
def _log_insights_task_received(sender=None, request=None, **_kwargs):
    """Record broker-to-worker arrival without logging task payloads."""
    try:
        if request is None:
            return
        task_name = str(getattr(request, "name", "") or getattr(sender, "name", ""))
        if task_name not in {
            sync_account_insights_task.name,
            sync_instagram_content_batch_task.name,
        }:
            return
        kwargs = getattr(request, "kwargs", None)
        if not isinstance(kwargs, dict):
            return
        dispatched_at = kwargs.get("dispatched_at")
        sync_state_id = kwargs.get("sync_state_id")
        work_id = kwargs.get("work_id")
        task_id = str(getattr(request, "id", "") or "")
        worker_received_at = timezone.now().isoformat()
        emit_sync_lifecycle_event(
            "INSIGHTS_WORK_TASK_RECEIVED",
            sync_state_id=sync_state_id,
            work_id=work_id,
            stage=kwargs.get("stage"),
            generation=kwargs.get("generation"),
            dispatch_attempt=kwargs.get("dispatch_attempt"),
            task_id=task_id,
            task_name=task_name,
            worker_received_at=worker_received_at,
            dispatch_to_worker_ms=elapsed_since(dispatched_at),
        )
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_RECEIVED",
            sync_state_id=sync_state_id,
            stage=kwargs.get("stage"),
            task_name=task_name,
            task_id=task_id,
            worker_received_at=worker_received_at,
            dispatch_to_worker_received_ms=elapsed_since(dispatched_at),
            batch_number=kwargs.get("batch_number"),
            handoff_count=kwargs.get("handoff_count", 0),
        )
    except Exception:
        return


@task_postrun.connect(weak=False)
def _log_insights_task_completed(sender=None, task_id=None, state=None, kwargs=None, **_signals):
    """Record worker exit state without result values or exception messages."""
    try:
        task_name = str(getattr(sender, "name", "") or "")
        if task_name not in {
            sync_account_insights_task.name,
            sync_instagram_content_batch_task.name,
        }:
            return
        task_kwargs = kwargs if isinstance(kwargs, dict) else getattr(
            getattr(sender, "request", None), "kwargs", {},
        )
        task_kwargs = task_kwargs if isinstance(task_kwargs, dict) else {}
        emit_sync_lifecycle_event(
            "INSIGHTS_WORK_TASK_COMPLETED",
            sync_state_id=task_kwargs.get("sync_state_id"),
            work_id=task_kwargs.get("work_id"),
            stage=task_kwargs.get("stage"),
            generation=task_kwargs.get("generation"),
            dispatch_attempt=task_kwargs.get("dispatch_attempt"),
            task_id=str(task_id or ""),
            task_name=task_name,
            task_state=str(state or "unknown"),
            task_completed_at=timezone.now().isoformat(),
        )
    except Exception:
        return


def _log_task_started(
    *, sync_state_id, work_id, stage, generation, dispatch_attempt,
    task_id, dispatched_at, batch_number, handoff_count,
):
    started_at = timezone.now().isoformat()
    emit_sync_lifecycle_event(
        "INSIGHTS_WORK_TASK_STARTED",
        sync_state_id=sync_state_id,
        work_id=work_id,
        stage=stage,
        generation=generation,
        dispatch_attempt=dispatch_attempt,
        task_id=str(task_id or ""),
        worker_started_at=started_at,
        dispatch_to_worker_ms=elapsed_since(dispatched_at),
        batch_number=batch_number,
        handoff_count=handoff_count,
    )
    emit_sync_event(
        "INSIGHTS_SYNC_TASK_STARTED",
        sync_state_id=sync_state_id,
        stage=stage,
        task_id=str(task_id or ""),
        worker_execution_started_at=started_at,
        dispatch_to_worker_start_ms=elapsed_since(dispatched_at),
        batch_number=batch_number,
        handoff_count=handoff_count,
    )
    return time.perf_counter(), started_at


def _claim_stage_work_with_logging(
    *, work_id, generation, sync_state_id, stage, task_id, dispatch_attempt,
):
    claim_started = time.perf_counter()
    claim_started_at = timezone.now().isoformat()
    fields = {
        "sync_state_id": sync_state_id,
        "work_id": work_id,
        "stage": stage,
        "generation": generation,
        "dispatch_attempt": dispatch_attempt,
        "task_id": str(task_id or ""),
        "claim_started_at": claim_started_at,
    }
    emit_sync_lifecycle_event("INSIGHTS_WORK_CLAIM_STARTED", **fields)
    try:
        claim = claim_stage_work(
            work_id=work_id,
            generation=generation,
            celery_task_id=task_id,
            sync_state_id=sync_state_id,
            stage=stage,
        )
    except Exception as exc:
        emit_sync_lifecycle_event(
            "INSIGHTS_WORK_CLAIM_FAILED",
            **fields,
            claim_completed_at=timezone.now().isoformat(),
            claim_duration_ms=round((time.perf_counter() - claim_started) * 1000, 3),
            claim_outcome="error",
            exception_category=type(exc).__name__,
        )
        raise

    claim_succeeded = claim is not None and claim.get("stage") == stage
    emit_sync_lifecycle_event(
        "INSIGHTS_WORK_CLAIM_SUCCEEDED" if claim_succeeded else "INSIGHTS_WORK_CLAIM_FAILED",
        **fields,
        claim_completed_at=timezone.now().isoformat(),
        claim_duration_ms=round((time.perf_counter() - claim_started) * 1000, 3),
        claim_outcome="claimed" if claim_succeeded else "not_claimed",
    )
    return claim


def _log_unexpected_failure(task, claim, exc):
    logger.exception(
        "Unexpected Insights stage worker failure.",
        exc_info=(type(exc), Exception("[exception message redacted]"), exc.__traceback__),
        extra={
            "sync_state_id": claim["sync_state_id"],
            "work_id": claim["work_id"],
            "work_generation": claim["generation"],
            "task_name": task.name,
            "task_id": task.request.id,
            "exception_type": type(exc).__name__,
        },
    )


@shared_task(bind=True)
def sync_account_insights_task(
    self, *, work_id, generation, sync_state_id=None, stage="account",
    dispatched_at=None, dispatch_attempt=None, batch_number=None, handoff_count=0,
):
    task_started, _ = _log_task_started(
        sync_state_id=sync_state_id,
        stage=stage,
        task_id=self.request.id,
        dispatched_at=dispatched_at,
        batch_number=batch_number,
        handoff_count=handoff_count,
        work_id=work_id,
        generation=generation,
        dispatch_attempt=dispatch_attempt,
    )
    claim_started = time.perf_counter()
    try:
        claim = _claim_stage_work_with_logging(
            work_id=work_id,
            generation=generation,
            sync_state_id=sync_state_id,
            stage=stage,
            task_id=self.request.id,
            dispatch_attempt=dispatch_attempt,
        )
    except Exception:
        claim_duration = time.monotonic() - claim_started
        logger.info(
            "INSIGHTS_CONTENT_TASK_CLAIM platform=instagram work_id=%s generation=%s duration_seconds=%.6f outcome=claim_error",
            work_id,
            generation,
            claim_duration,
        )
        logger.info(
            "INSIGHTS_CONTENT_TASK_END platform=instagram work_id=%s generation=%s total_duration_seconds=%.6f processed=unknown discovered=unknown total=unknown continue=false outcome=claim_error",
            work_id,
            generation,
            time.monotonic() - task_started,
        )
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=sync_state_id,
            stage=stage,
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.perf_counter() - task_started) * 1000, 3),
            outcome="claim_error",
        )
        raise
    if claim is None or claim["stage"] != InsightsSyncWorkStage.ACCOUNT:
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=sync_state_id,
            stage=stage,
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.perf_counter() - task_started) * 1000, 3),
            outcome="not_claimed",
        )
        return {"status": "not_claimed"}
    try:
        from .models import InsightsSyncState

        state = InsightsSyncState.objects.select_related("social_account").get(
            id=claim["sync_state_id"],
        )
        with sync_performance_scope(
            sync_state_id=claim["sync_state_id"],
            stage="account",
            task_id=self.request.id,
            retry_count=claim.get("provider_retry_count", 0),
        ):
            stage_started = time.perf_counter()
            emit_sync_event(
                "INSIGHTS_ACCOUNT_SYNC_STARTED",
                sync_state_id=claim["sync_state_id"],
                stage="account",
                task_id=str(self.request.id or ""),
            )
            result = sync_account_snapshot(
                claim=claim,
                social_account_id=str(state.social_account_id),
                since=state.since,
                until=state.until,
            )
            if result.get("retryable"):
                result = handle_retryable_stage_result(claim, result)
            emit_sync_event(
                "INSIGHTS_ACCOUNT_SYNC_COMPLETED",
                sync_state_id=claim["sync_state_id"],
                stage="account",
                task_id=str(self.request.id or ""),
                stage_duration_ms=round((time.perf_counter() - stage_started) * 1000, 3),
                status=result.get("status", "unknown"),
                outcome=result.get("error_code", result.get("status", "unknown")),
                provider_request_count=sync_request_count(),
            )
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="account",
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.perf_counter() - task_started) * 1000, 3),
            outcome=result.get("status", "unknown"),
        )
        return result
    except StaleInsightsWorkClaim:
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="account",
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.perf_counter() - task_started) * 1000, 3),
            outcome="fenced",
        )
        return {"status": "fenced"}
    except Exception as exc:
        _log_unexpected_failure(self, claim, exc)
        try:
            fail_claimed_stage(
                claim,
                status=InsightsSyncStatus.FAILED,
                error_code="unexpected_sync_error",
                reason="account_worker_failed_unexpectedly",
            )
        except StaleInsightsWorkClaim:
            pass
        emit_sync_event(
            "INSIGHTS_ACCOUNT_SYNC_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="account",
            task_id=str(self.request.id or ""),
            stage_duration_ms=round((time.perf_counter() - task_started) * 1000, 3),
            status="failed",
            outcome="unexpected_worker_error",
        )
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="account",
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.perf_counter() - task_started) * 1000, 3),
            outcome="unexpected_worker_error",
        )
        raise


@shared_task(bind=True)
def sync_instagram_content_batch_task(
    self, *, work_id, generation, sync_state_id=None, stage="content",
    dispatched_at=None, dispatch_attempt=None, batch_number=None, handoff_count=0,
):
    task_started = time.monotonic()
    _log_task_started(
        sync_state_id=sync_state_id,
        stage=stage,
        task_id=self.request.id,
        dispatched_at=dispatched_at,
        batch_number=batch_number,
        handoff_count=handoff_count,
        work_id=work_id,
        generation=generation,
        dispatch_attempt=dispatch_attempt,
    )
    claim_started = time.monotonic()
    logger.info(
        "INSIGHTS_CONTENT_TASK_START platform=instagram work_id=%s generation=%s",
        work_id,
        generation,
    )
    try:
        claim = _claim_stage_work_with_logging(
            work_id=work_id,
            generation=generation,
            sync_state_id=sync_state_id,
            stage=stage,
            task_id=self.request.id,
            dispatch_attempt=dispatch_attempt,
        )
    except Exception:
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=sync_state_id,
            stage=stage,
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.monotonic() - task_started) * 1000, 3),
            outcome="claim_error",
        )
        raise
    claim_duration = time.monotonic() - claim_started
    if claim is None or claim["stage"] != InsightsSyncWorkStage.CONTENT:
        logger.info(
            "INSIGHTS_CONTENT_TASK_CLAIM platform=instagram work_id=%s generation=%s duration_seconds=%.6f outcome=not_claimed",
            work_id,
            generation,
            claim_duration,
        )
        logger.info(
            "INSIGHTS_CONTENT_TASK_END platform=instagram work_id=%s generation=%s total_duration_seconds=%.6f processed=0 discovered=unknown total=unknown continue=false outcome=not_claimed",
            work_id,
            generation,
            time.monotonic() - task_started,
        )
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=sync_state_id,
            stage=stage,
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.monotonic() - task_started) * 1000, 3),
            outcome="not_claimed",
        )
        return {"status": "not_claimed"}
    logger.info(
        "INSIGHTS_CONTENT_TASK_CLAIM platform=instagram social_account_id=%s sync_state_id=%s work_id=%s generation=%s duration_seconds=%.6f outcome=claimed",
        "unknown",
        claim["sync_state_id"],
        claim["work_id"],
        claim["generation"],
        claim_duration,
    )
    outcome = "unexpected_failure"
    result = None
    try:
        with sync_performance_scope(
            sync_state_id=claim["sync_state_id"],
            stage="content",
            task_id=self.request.id,
            retry_count=claim.get("provider_retry_count", 0),
        ):
            batch_started = time.perf_counter()
            emit_sync_event(
                "INSIGHTS_CONTENT_BATCH_STARTED",
                sync_state_id=claim["sync_state_id"],
                stage="content",
                task_id=str(self.request.id or ""),
                batch_number=batch_number,
                handoff_count=handoff_count,
                retry_count=claim.get("provider_retry_count", 0),
            )
            result = process_content_sync_batch(claim=claim)
            retryable_result = bool(result.get("retryable"))
            if retryable_result:
                result = handle_retryable_stage_result(claim, result)
            emit_sync_event(
                "INSIGHTS_CONTENT_BATCH_COMPLETED",
                sync_state_id=claim["sync_state_id"],
                stage="content",
                task_id=str(self.request.id or ""),
                batch_number=batch_number,
                handoff_count=handoff_count,
                posts_processed=result.get("processed", 0),
                batch_duration_ms=round((time.perf_counter() - batch_started) * 1000, 3),
                retry_count=claim.get("provider_retry_count", 0),
                status=result.get("status", "unknown"),
                provider_request_count=sync_request_count(),
            )
        if result.get("continue"):
            # The checkpoint and pending transition committed before publish.
            handoff_started = time.perf_counter()
            handoff_started_at = timezone.now().isoformat()
            handoff_outcome = "success"
            try:
                dispatch_stage_work(claim["work_id"])
            except Exception:
                handoff_outcome = "error"
                raise
            finally:
                emit_sync_event(
                    "INSIGHTS_CONTENT_TASK_HANDOFF_COMPLETED",
                    sync_state_id=claim["sync_state_id"],
                    stage="content",
                    task_id=str(self.request.id or ""),
                    batch_number=batch_number,
                    handoff_count=handoff_count,
                    continuation_requested=True,
                    handoff_started_at=handoff_started_at,
                    handoff_duration_ms=round((time.perf_counter() - handoff_started) * 1000, 3),
                    outcome=handoff_outcome,
                )
        if retryable_result:
            outcome = "retryable_failure"
        elif result.get("status") in {InsightsSyncStatus.FAILED, InsightsSyncStatus.PARTIAL}:
            outcome = "terminal_failure"
        elif result.get("status") == InsightsSyncStatus.COMPLETE:
            outcome = "complete"
        else:
            outcome = result.get("status", "unknown")
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="content",
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.monotonic() - task_started) * 1000, 3),
            outcome=outcome,
        )
        return result
    except StaleInsightsWorkClaim:
        outcome = "fenced"
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="content",
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.monotonic() - task_started) * 1000, 3),
            outcome=outcome,
        )
        return {"status": "fenced"}
    except Exception as exc:
        _log_unexpected_failure(self, claim, exc)
        try:
            fail_claimed_stage(
                claim,
                status=InsightsSyncStatus.FAILED,
                error_code="unexpected_sync_error",
                reason="content_worker_failed_unexpectedly",
            )
        except StaleInsightsWorkClaim:
            pass
        emit_sync_event(
            "INSIGHTS_CONTENT_BATCH_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="content",
            task_id=str(self.request.id or ""),
            batch_number=batch_number,
            handoff_count=handoff_count,
            batch_duration_ms=round((time.monotonic() - task_started) * 1000, 3),
            status="failed",
            outcome="unexpected_worker_error",
        )
        emit_sync_event(
            "INSIGHTS_SYNC_TASK_COMPLETED",
            sync_state_id=claim["sync_state_id"],
            stage="content",
            task_id=str(self.request.id or ""),
            task_execution_duration_ms=round((time.monotonic() - task_started) * 1000, 3),
            outcome="unexpected_worker_error",
        )
        raise
    finally:
        result = result or {}
        logger.info(
            "INSIGHTS_CONTENT_TASK_END platform=instagram social_account_id=unknown sync_state_id=%s work_id=%s generation=%s total_duration_seconds=%.6f processed=%s discovered=unknown total=%s continue=%s outcome=%s",
            claim["sync_state_id"],
            claim["work_id"],
            claim["generation"],
            time.monotonic() - task_started,
            result.get("processed", "unknown"),
            result.get("items_total", "unknown"),
            str(bool(result.get("continue"))).lower(),
            outcome,
        )


@shared_task(name="apps.insights.tasks.reconcile_insights_sync_work_task")
def reconcile_insights_sync_work_task():
    return reconcile_insights_sync_work()


@shared_task(name="apps.insights.tasks.daily_insights_dispatcher_task")
def daily_insights_dispatcher_task():
    return dispatch_daily_insights_syncs()
