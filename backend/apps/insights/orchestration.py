"""HTTP-facing idempotency gate for persisted Insights synchronization."""

from apps.common.exceptions import ResourceNotFoundException
from apps.social_accounts.models import SocialAccount, SocialAccountStatus, SocialPlatform

from .models import InsightsSyncState
from .sync_service import request_insights_sync
from .sync_performance import measured_atomic, set_startup_sync_state_id, startup_phase


def request_account_insights_sync(
    *, account, since, until, force_refresh=False, request_received_at=None,
):
    """Create an attempt for an explicit refresh, reusing only active work."""
    with measured_atomic("outer_orchestration_transaction", stage="request"):
        with startup_phase("first_account_lock", stage="request"):
            locked_account = (
                SocialAccount.objects.select_for_update()
                .filter(
                    id=account.id,
                    organization_id=account.organization_id,
                    is_deleted=False,
                    status=SocialAccountStatus.CONNECTED,
                    is_valid=True,
                    platform__in=(SocialPlatform.INSTAGRAM, SocialPlatform.FACEBOOK),
                )
                .first()
            )
        if locked_account is None:
            raise ResourceNotFoundException("Connected social account not found.")

        result = request_insights_sync(
            social_account_id=str(locked_account.id),
            since=since,
            until=until,
            request_received_at=request_received_at,
        )
        state_id = result.get("sync_state_id")
        if not state_id:
            raise ResourceNotFoundException("Connected social account not found.")
        set_startup_sync_state_id(state_id)
        with startup_phase("state_read", stage="request", sync_state_id=state_id):
            state = InsightsSyncState.objects.get(id=state_id, is_deleted=False)
        return state, bool(result.get("already_active"))
