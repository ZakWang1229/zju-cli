"""Courses site package."""

from .autosign import (
    AutosignAdapter,
    AutosignClient,
    AutosignCoordinator,
    AutosignNotifications,
    AutosignService,
    NextRun,
    distance,
    estimate_position,
    rollcall_completed,
    validate_config,
)
from .adapter import (
    COURSES,
    CoursesAdapter,
    shanghai_date,
)
from .homework import HomeworkAdapter, HomeworkService
from .materials import MaterialsAdapter, MaterialsService
from .module import CoursesModule

__all__ = [
    "AutosignClient",
    "AutosignAdapter",
    "AutosignCoordinator",
    "AutosignNotifications",
    "AutosignService",
    "COURSES",
    "CoursesAdapter",
    "CoursesModule",
    "HomeworkService",
    "HomeworkAdapter",
    "MaterialsAdapter",
    "MaterialsService",
    "NextRun",
    "distance",
    "estimate_position",
    "rollcall_completed",
    "shanghai_date",
    "validate_config",
]
