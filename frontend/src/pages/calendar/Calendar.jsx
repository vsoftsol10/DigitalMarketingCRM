// import { Box } from "@mui/material";

// import { useMemo, useState } from "react";

// import dayjs from "dayjs";

// import CalendarHeader from "../../components/calendar/CalendarHeader";
// import CalendarToolbar from "../../components/calendar/CalendarToolbar";
// import CalendarGrid from "../../components/calendar/CalendarGrid";
// import CalendarFilters from "../../components/calendar/CalendarFilters";
// import CalendarEventDetails from "../../components/calendar/CalendarEventDetails";

// const DEFAULT_FILTERS = {
//   organization: "",
//   platform: "",
//   contentType: "",
//   status: "",
// };

// export default function Calendar() {
//   // ==========================================
//   // CURRENT CALENDAR DATE
//   // ==========================================

//   const [currentDate, setCurrentDate] = useState(dayjs());

//   // ==========================================
//   // SEARCH
//   // ==========================================

//   const [search, setSearch] = useState("");

//   // ==========================================
//   // FILTERS
//   // ==========================================

//   const [filters, setFilters] = useState(DEFAULT_FILTERS);

//   const [appliedFilters, setAppliedFilters] = useState(DEFAULT_FILTERS);

//   // ==========================================
//   // FILTER DRAWER
//   // ==========================================

//   const [filtersOpen, setFiltersOpen] = useState(false);
//   const [selectedEvent, setSelectedEvent] = useState(null);
//   const [eventDetailsOpen, setEventDetailsOpen] = useState(false);

//   // ==========================================
//   // MONTH NAVIGATION
//   // ==========================================

//   function handlePrevious() {
//     setCurrentDate((current) => current.subtract(1, "month"));
//   }

//   function handleNext() {
//     setCurrentDate((current) => current.add(1, "month"));
//   }

//   function handleToday() {
//     setCurrentDate(dayjs());
//   }

//   function handleDateChange(date) {
//     if (!date) {
//       return;
//     }

//     setCurrentDate(date);
//   }

//   function handleEventClick(event) {
//     setSelectedEvent(event);
//     setEventDetailsOpen(true);
//   }

//   function handleEventDetailsClose() {
//     setEventDetailsOpen(false);
//     setSelectedEvent(null);
//   }

//   // ==========================================
//   // SEARCH
//   // ==========================================

//   function handleSearchChange(value) {
//     setSearch(value);
//   }

//   // ==========================================
//   // FILTER CHANGE
//   // ==========================================

//   function handleFilterChange(field, value) {
//     setFilters((current) => ({
//       ...current,
//       [field]: value,
//     }));
//   }

//   // ==========================================
//   // APPLY FILTERS
//   // ==========================================

//   function handleApplyFilters() {
//     setAppliedFilters({
//       ...filters,
//     });

//     setFiltersOpen(false);
//   }

//   // ==========================================
//   // CLEAR FILTERS
//   // ==========================================

//   function handleClearFilters() {
//     const emptyFilters = {
//       ...DEFAULT_FILTERS,
//     };

//     setFilters(emptyFilters);

//     setAppliedFilters(emptyFilters);
//   }

//   // ==========================================
//   // ACTIVE FILTER COUNT
//   // ==========================================

//   const activeFilterCount = useMemo(() => {
//     return Object.values(appliedFilters).filter(Boolean).length;
//   }, [appliedFilters]);

//   // ==========================================
//   // FILTER OPTIONS
//   // ==========================================

//   /*
//     TEMPORARY UI CONFIG ONLY.

//     Later:
//     GET /api/calendar/filters/

//     இந்த data backend-லிருந்து வரும்.
//   */

//   const filterOptions = {
//     organizations: [
//       {
//         value: "ORG001",
//         label: "Lumen Coffee Co.",
//       },
//       {
//         value: "ORG002",
//         label: "Atlas Fitness",
//       },
//       {
//         value: "ORG003",
//         label: "NorthPeak Outdoors",
//       },
//     ],

//     platforms: [
//       {
//         value: "INSTAGRAM",
//         label: "Instagram",
//       },
//       {
//         value: "FACEBOOK",
//         label: "Facebook",
//       },
//       {
//         value: "LINKEDIN",
//         label: "LinkedIn",
//       },
//       {
//         value: "YOUTUBE",
//         label: "YouTube",
//       },
//       {
//         value: "THREADS",
//         label: "Threads",
//       },
//       {
//         value: "X",
//         label: "X",
//       },
//     ],

//     contentTypes: [
//       {
//         value: "POST",
//         label: "Post",
//       },
//       {
//         value: "REEL",
//         label: "Reel",
//       },
//       {
//         value: "STORY",
//         label: "Story",
//       },
//       {
//         value: "CAROUSEL",
//         label: "Carousel",
//       },
//       {
//         value: "VIDEO",
//         label: "Video",
//       },
//       {
//         value: "SHORT",
//         label: "Short",
//       },
//     ],

//     statuses: [
//       {
//         value: "SCHEDULED",
//         label: "Scheduled",
//       },
//       {
//         value: "PUBLISHED",
//         label: "Published",
//       },
//       {
//         value: "DRAFT",
//         label: "Draft",
//       },
//       {
//         value: "FAILED",
//         label: "Failed",
//       },
//     ],
//   };

//   return (
//     <Box
//       sx={{
//         width: "100%",
//       }}
//     >
//       {/* ========================================
//           PAGE HEADER
//       ======================================== */}

//       <CalendarHeader />

//       {/* ========================================
//           CALENDAR TOOLBAR
//       ======================================== */}

//       <CalendarToolbar
//         currentDate={currentDate}
//         search={search}
//         onPrevious={handlePrevious}
//         onNext={handleNext}
//         onToday={handleToday}
//         onDateChange={handleDateChange}
//         onSearchChange={handleSearchChange}
//         onFiltersChange={() => setFiltersOpen(true)}
//         activeFilterCount={activeFilterCount}
//       />

//       {/* ========================================
//           CALENDAR GRID
//       ======================================== */}

//       <Box
//         sx={{
//           mt: 2,
//         }}
//       >
//         <CalendarGrid
//           currentDate={currentDate}
//           search={search}
//           filters={appliedFilters}
//           onEventClick={handleEventClick}
//         />
//       </Box>

//       {/* ========================================
//           FILTER DRAWER
//       ======================================== */}

//       <CalendarFilters
//         open={filtersOpen}
//         onClose={() => setFiltersOpen(false)}
//         filters={filters}
//         onFilterChange={handleFilterChange}
//         onApply={handleApplyFilters}
//         onClear={handleClearFilters}
//         organizations={filterOptions.organizations}
//         platforms={filterOptions.platforms}
//         contentTypes={filterOptions.contentTypes}
//         statuses={filterOptions.statuses}
//       />

//       <CalendarEventDetails
//         open={eventDetailsOpen}
//         event={selectedEvent}
//         onClose={handleEventDetailsClose}
//       />
//     </Box>
//   );
// }

import { Box, Typography } from "@mui/material";

import { useEffect, useMemo, useRef, useState } from "react";

import dayjs from "dayjs";
import toast from "react-hot-toast";
import { useLocation, useNavigate } from "react-router-dom";

import CalendarHeader from "../../components/calendar/CalendarHeader";
import CalendarToolbar from "../../components/calendar/CalendarToolbar";
import CalendarGrid from "../../components/calendar/CalendarGrid";
import CalendarFilters from "../../components/calendar/CalendarFilters";
import CalendarEventDetails from "../../components/calendar/event-details/CalendarEventDetails";
import CalendarScheduleDialog from "../../components/calendar/event-details/CalendarScheduleDialog";
import LoadingState from "../../components/ui/LoadingState";
import LoadingSpinner from "../../components/ui/LoadingSpinner";
import ErrorState from "../../components/ui/ErrorState";
import formatApiErrorMessage from "../../utils/apiErrorMessage";
import EmptyState from "../../components/ui/EmptyState";
import OrganizationRequiredEmptyState from "../../components/organization/OrganizationRequiredEmptyState";
import ConfirmDialog from "../../components/ui/dialog/ConfirmDialog";

import useCalendar from "../../hooks/calendar/useCalendar";
import calendarService from "../../services/calendar.service";
import postService from "../../services/post.service";

import { DEFAULT_CALENDAR_FILTERS } from "../../constants/calendar/calendar.constants";
import { updateCalendarFilters } from "../../utils/calendarFilters";

const calendarStateSurfaceSx = {
  border: "1px solid #DCE3F1",
  background: "#FFFFFF",
  boxShadow: "0 8px 20px rgba(54,76,132,0.07)",
  "& > .MuiPaper-root": {
    borderColor: "#DCE3F1",
    borderRadius: "16px",
    boxShadow: "none",
  },
};

export default function Calendar() {
  const location = useLocation();
  const navigate = useNavigate();
  const calendarTargetId = location.state?.targetId;

  // ==========================================
  // CURRENT CALENDAR DATE
  // ==========================================

  const [currentDate, setCurrentDate] = useState(dayjs());

  // ==========================================
  // SEARCH
  // ==========================================

  const [search, setSearch] = useState("");

  // ==========================================
  // FILTERS
  // ==========================================

  const [filters, setFilters] = useState(DEFAULT_CALENDAR_FILTERS);

  const [appliedFilters, setAppliedFilters] = useState(
    DEFAULT_CALENDAR_FILTERS,
  );

  // ==========================================
  // FILTER DRAWER
  // ==========================================

  const [filtersOpen, setFiltersOpen] = useState(false);

  // ==========================================
  // EVENT DETAILS
  // ==========================================

  const [selectedEvent, setSelectedEvent] = useState(null);

  const [eventDetailsOpen, setEventDetailsOpen] = useState(false);

  const [actionLoading, setActionLoading] = useState(false);

  const [loadingAction, setLoadingAction] = useState(null);

  const actionInFlightRef = useRef(false);

  const [confirmation, setConfirmation] = useState(null);

  const [scheduleEvent, setScheduleEvent] = useState(null);

  // ==========================================
  // CALENDAR DATA
  // ==========================================

  const {
    events,

    filterOptions,

    loading,

    isInitialLoading,

    isRefreshing,

    isBackgroundSyncing,

    filterOptionsLoading,

    hasLoadedEvents,

    error,

    filterOptionsError,

    refresh,
    refreshFilterOptions,
    removeEvent,
    syncEvent,
  } = useCalendar({
    currentDate,
    filters: appliedFilters,
    search,
  });

  useEffect(() => {
    if (!calendarTargetId) {
      return undefined;
    }

    let isActive = true;

    async function openCalendarTarget() {
      try {
        const event = await calendarService.getEventById(calendarTargetId);

        if (!isActive || !event) {
          return;
        }

        setSelectedEvent(event);
        setEventDetailsOpen(true);
      } catch (targetError) {
        if (!isActive) {
          return;
        }

        toast.error(
          targetError?.response?.status === 404
            ? "The selected calendar event is no longer available."
            : "Unable to open the selected calendar event.",
        );
      } finally {
        if (isActive) {
          navigate(
            `${location.pathname}${location.search}${location.hash}`,
            { replace: true, state: null },
          );
        }
      }
    }

    openCalendarTarget();

    return () => {
      isActive = false;
    };
  }, [
    calendarTargetId,
    location.hash,
    location.pathname,
    location.search,
    navigate,
  ]);

  const displayedEvent = selectedEvent && (
    events.find(
      (event) => (event.targetId || event.id) === (selectedEvent.targetId || selectedEvent.id),
    ) || selectedEvent
  );

  // ==========================================
  // MONTH NAVIGATION
  // ==========================================

  function handlePrevious() {
    setCurrentDate((current) => current.subtract(1, "month"));
  }

  function handleNext() {
    setCurrentDate((current) => current.add(1, "month"));
  }

  function handleToday() {
    setCurrentDate(dayjs());
  }

  function handleDateChange(date) {
    if (!date) {
      return;
    }

    setCurrentDate(date);
  }

  // ==========================================
  // SEARCH
  // ==========================================

  function handleSearchChange(value) {
    setSearch(value);
  }

  // ==========================================
  // FILTER CHANGE
  // ==========================================

  function handleFilterChange(field, value) {
    setFilters((current) => updateCalendarFilters(current, field, value));
  }

  // ==========================================
  // APPLY FILTERS
  // ==========================================

  function handleApplyFilters() {
    setAppliedFilters({
      ...filters,
    });

    setFiltersOpen(false);
  }

  // ==========================================
  // CLEAR FILTERS
  // ==========================================

  function handleClearFilters() {
    const emptyFilters = {
      ...DEFAULT_CALENDAR_FILTERS,
    };

    setFilters(emptyFilters);

    setAppliedFilters(emptyFilters);
    setSearch("");
  }

  // ==========================================
  // ACTIVE FILTER COUNT
  // ==========================================

  const activeFilterCount = useMemo(() => {
    return Object.values(appliedFilters).filter(Boolean).length;
  }, [appliedFilters]);

  // ==========================================
  // EVENT DETAILS
  // ==========================================

  function handleEventClick(event) {
    setSelectedEvent(event);
    setEventDetailsOpen(true);
  }

  function handleEventDetailsClose() {
    setEventDetailsOpen(false);
    setSelectedEvent(null);
  }

  function getEventIdentifiers(event) {
    if (event?.isPostDraft) {
      throw new Error("This draft has no publishing destination.");
    }
    const organizationId = event?.organizationId || event?.organization?.id;
    const postId = event?.postId;
    const targetId = event?.targetId || event?.id;

    if (!organizationId || !postId || !targetId) {
      throw new Error("This calendar event is missing its post details.");
    }

    return { organizationId, postId, targetId };
  }

  function getActionErrorMessage(actionError, fallback) {
    return (
      actionError?.response?.data?.message ||
      actionError?.response?.data?.detail ||
      actionError?.message ||
      fallback
    );
  }

  async function refreshEvent(event) {
    const targetId = event?.targetId || event?.id;
    if (!targetId) {
      return false;
    }

    try {
      const refreshedEvent = await calendarService.getEventById(targetId);
      if (!refreshedEvent) {
        throw new Error("The updated calendar event was not returned.");
      }

      setSelectedEvent(refreshedEvent);
      syncEvent(refreshedEvent);
      await refresh();
      return true;
    } catch (detailError) {
      const refreshedEvents = await refresh();
      const refreshedEvent = refreshedEvents?.find(
        (candidate) => (candidate.targetId || candidate.id) === targetId,
      );

      if (refreshedEvent) {
        setSelectedEvent(refreshedEvent);
        syncEvent(refreshedEvent);
        return true;
      }

      console.error("Calendar event status could not be refreshed:", detailError);
      return false;
    }
  }

  async function runAction(action, fallbackMessage, actionType) {
    if (actionInFlightRef.current) {
      return false;
    }

    try {
      actionInFlightRef.current = true;
      setActionLoading(true);
      setLoadingAction(actionType);
      await action();
      return true;
    } catch (actionError) {
      const message = actionType === "publish" || actionType === "retry"
        ? formatApiErrorMessage(actionError, { fallback: fallbackMessage })
        : getActionErrorMessage(actionError, fallbackMessage);
      toast.error(message);
      return false;
    } finally {
      actionInFlightRef.current = false;
      setActionLoading(false);
      setLoadingAction(null);
    }
  }

  function handleSchedule(event) {
    setScheduleEvent(event);
  }

  async function handleScheduleConfirm(values) {
    const event = scheduleEvent;
    if (!event) {
      return;
    }

    const isReschedule = event.status?.toUpperCase() === "SCHEDULED";
    const succeeded = await runAction(async () => {
      const { organizationId, postId, targetId } = getEventIdentifiers(event);
      const response = await postService.schedulePostTarget(
        organizationId,
        postId,
        targetId,
        values,
      );

      if (!response?.success) {
        throw new Error(response?.message || "Unable to schedule the post.");
      }

      const synchronized = await refreshEvent(event);
      if (synchronized) {
        toast.success(
          response.message || (isReschedule
            ? "Post rescheduled successfully."
            : "Post scheduled successfully."),
        );
      } else {
        handleEventDetailsClose();
        toast.error("The schedule was saved, but the updated event could not be loaded. Reopen it before taking another action.");
      }
    }, "Unable to schedule the post.", isReschedule ? "reschedule" : "schedule");

    if (succeeded) {
      setScheduleEvent(null);
    }
  }

  function handleDeleteRequest(event) {
    setConfirmation({ type: "delete", event });
  }

  function handlePublishNowRequest(event) {
    setConfirmation({ type: "publish", event });
  }

  async function handleConfirmation() {
    const pendingConfirmation = confirmation;
    if (!pendingConfirmation) {
      return;
    }

    const { event, type } = pendingConfirmation;
    let mutationConfirmed = false;
    const succeeded = await runAction(async () => {
      const { organizationId, postId, targetId } = getEventIdentifiers(event);
      const response = type === "delete"
        ? await postService.deletePostTarget(organizationId, postId, targetId)
        : await postService.publishPostTargetNow(
          organizationId,
          postId,
          targetId,
        );

      if (!response?.success) {
        throw new Error(
          response?.message ||
            (type === "delete"
              ? "Unable to delete the post."
              : "Unable to publish the post now."),
        );
      }

      if (type === "delete") {
        mutationConfirmed = true;
        const { targetId } = getEventIdentifiers(event);
        removeEvent(targetId);
        handleEventDetailsClose();
        await refresh();
        toast.success(response.message || "Post deleted successfully.");
        return;
      }

      mutationConfirmed = true;
      const synchronized = await refreshEvent(event);
      if (synchronized) {
        toast.success(response.message || "Post queued for publishing.");
      } else {
        handleEventDetailsClose();
        toast.error("Publishing was queued, but the updated event could not be loaded. Reopen it before taking another action.");
      }
    }, type === "delete" ? "Unable to delete the post." : "Unable to publish the post now.", type);

    if (succeeded || mutationConfirmed) {
      setConfirmation(null);
    }
  }

  async function handleRetry(event) {
    await runAction(async () => {
      const { organizationId, postId, targetId } = getEventIdentifiers(event);
      const response = await postService.retryPostTarget(
        organizationId,
        postId,
        targetId,
      );

      if (!response?.success) {
        throw new Error(response?.message || "Unable to retry publishing.");
      }

      const synchronized = await refreshEvent(event);
      if (synchronized) {
        toast.success(response.message || "Publishing retry queued.");
      } else {
        handleEventDetailsClose();
        toast.error("Retry was queued, but the updated event could not be loaded. Reopen it before taking another action.");
      }
    }, "Unable to retry publishing.", "retry");
  }

  // ==========================================
  // RENDER
  // ==========================================

  if (filterOptionsLoading) {
    return (
      <LoadingState
        page="Calendar"
        sx={{ background: "linear-gradient(135deg, #F4F6FF 0%, #F3EEFF 100%)" }}
      />
    );
  }

  if (
    !filterOptionsError
    && Array.isArray(filterOptions.organizations)
    && filterOptions.organizations.length === 0
  ) {
    return <OrganizationRequiredEmptyState />;
  }

  return (
    <Box
      sx={{
        width: "100%",
        minWidth: 0,
      }}
    >
      {/* ========================================
          PAGE HEADER
      ======================================== */}

      <CalendarHeader />

      <Box
        sx={{
          minHeight: 24,
          display: "flex",
          justifyContent: "flex-end",
          alignItems: "center",
          mb: 0.5,
        }}
      >
        {isBackgroundSyncing && (
          <Typography
            role="status"
            aria-live="polite"
            sx={{
              px: 1.25,
              py: 0.35,
              borderRadius: "999px",
              background: "#F1EBFF",
              color: "#6741D9",
              fontSize: 12,
              fontWeight: 600,
            }}
          >
            Syncing...
          </Typography>
        )}
      </Box>

      {/* ========================================
          CALENDAR TOOLBAR
      ======================================== */}

      <CalendarToolbar
        currentDate={currentDate}
        search={search}
        filters={appliedFilters}
        onPrevious={handlePrevious}
        onNext={handleNext}
        onToday={handleToday}
        onDateChange={handleDateChange}
        onSearchChange={handleSearchChange}
        onFiltersChange={() => setFiltersOpen(true)}
        activeFilterCount={activeFilterCount}
      />

      <Box
        sx={{
          mt: 1,
          minHeight: 32,
          display: "flex",
          alignItems: "center",
        }}
      >
        {filterOptionsError ? (
          <ErrorState
            title="Unable to load calendar filters"
            message={filterOptionsError}
            onRetry={filterOptionsLoading ? undefined : refreshFilterOptions}
            variant="inline"
            sx={{
              justifyContent: "flex-start",
              py: 0.5,
              "& > .MuiPaper-root": {
                maxWidth: "none",
                p: 1.25,
                borderRadius: "12px",
                borderColor: "#F3D6D6",
                boxShadow: "none",
                textAlign: "left",
              },
            }}
          />
        ) : filterOptionsLoading && hasLoadedEvents && !isInitialLoading && !isRefreshing ? (
          <LoadingSpinner size={16} ariaLabel="Loading calendar filters" />
        ) : null}
      </Box>

      {/* ========================================
          CALENDAR CONTENT
      ======================================== */}

      <Box
        sx={{
          mt: 1.5,
          position: "relative",
        }}
      >
        {/* ======================================
            CALENDAR LOADING
        ====================================== */}

        {isInitialLoading && (
          <LoadingState
            page="Calendar"
            variant="container"
            minHeight={300}
            sx={{
              ...calendarStateSurfaceSx,
              borderRadius: { xs: "16px", sm: "18px" },
            }}
          />
        )}

        {/* ======================================
            CALENDAR ERROR
        ====================================== */}

        {!isInitialLoading && !hasLoadedEvents && error && (
          <ErrorState
            title="Unable to load calendar"
            message={error}
            onRetry={loading || isBackgroundSyncing ? undefined : refresh}
            variant="container"
            sx={{
              minHeight: 300,
              ...calendarStateSurfaceSx,
              borderRadius: { xs: "16px", sm: "18px" },
            }}
          />
        )}

        {hasLoadedEvents && error && (
          <ErrorState
            title="Unable to refresh calendar"
            message={error}
            onRetry={loading || isBackgroundSyncing ? undefined : refresh}
            variant="inline"
            sx={{
              justifyContent: "flex-start",
              py: 1,
              "& > .MuiPaper-root": {
                maxWidth: "none",
                p: 1.5,
                borderRadius: "12px",
                boxShadow: "none",
              },
            }}
          />
        )}

        {hasLoadedEvents && !error && events.length === 0 && (
          <EmptyState
            title="No calendar events"
            description="There are no events to show for this month and these filters."
            sx={{
              minHeight: 300,
              ...calendarStateSurfaceSx,
              borderRadius: { xs: "16px", sm: "18px" },
            }}
          />
        )}

        {/* ======================================
            CALENDAR GRID
        ====================================== */}

        {hasLoadedEvents && events.length > 0 && (
          <CalendarGrid
            currentDate={currentDate}
            events={events}
            filters={appliedFilters}
            onEventClick={handleEventClick}
          />
        )}

        {isRefreshing && (
          <LoadingState
            label="UPDATING CALENDAR..."
            variant="overlay"
            sx={{
              background: "rgba(248,250,255,0.72)",
              backdropFilter: "blur(3px)",
            }}
          />
        )}
      </Box>

      {/* ========================================
          FILTER DRAWER
      ======================================== */}

      <CalendarFilters
        open={filtersOpen}
        onClose={() => setFiltersOpen(false)}
        filters={filters}
        onFilterChange={handleFilterChange}
        onApply={handleApplyFilters}
        onClear={handleClearFilters}
        organizations={filterOptions.organizations}
        socialAccounts={filterOptions.socialAccounts}
        platforms={filterOptions.platforms}
        contentTypes={filterOptions.contentTypes}
        statuses={filterOptions.statuses}
      />

      {/* ========================================
          EVENT DETAILS DRAWER
      ======================================== */}

      <CalendarEventDetails
        open={eventDetailsOpen}
        event={displayedEvent}
        onClose={handleEventDetailsClose}
        onReschedule={handleSchedule}
        onPublishNow={handlePublishNowRequest}
        onRetry={handleRetry}
        onDelete={handleDeleteRequest}
        actionLoading={actionLoading}
        loadingAction={loadingAction}
      />

      <CalendarScheduleDialog
        open={Boolean(scheduleEvent)}
        event={scheduleEvent}
        loading={actionLoading}
        loadingAction={loadingAction}
        onClose={() => setScheduleEvent(null)}
        onConfirm={handleScheduleConfirm}
      />

      <ConfirmDialog
        crmStyle
        destructive={confirmation?.type === "delete"}
        open={Boolean(confirmation)}
        title={
          confirmation?.type === "delete"
            ? "Delete destination"
            : "Publish to this destination"
        }
        message={
          confirmation?.type === "delete"
            ? "Are you sure you want to delete"
            : "Are you sure you want to publish"
        }
        entityName={confirmation?.event?.title || "this post"}
        description={
          confirmation?.type === "delete"
          ? "Only this destination will be removed. Other destinations remain unchanged."
          : "This destination will be queued for publishing immediately."
        }
        confirmText={actionLoading
          ? loadingAction === "delete" ? "Deleting..." : "Publishing..."
          : confirmation?.type === "delete" ? "Delete" : "Publish now"}
        loading={actionLoading}
        onClose={() => {
          if (!actionLoading) {
            setConfirmation(null);
          }
        }}
        onConfirm={handleConfirmation}
      />
    </Box>
  );
}
