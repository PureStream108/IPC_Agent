from __future__ import annotations


class PlatformSkillError(RuntimeError):
    status = 400

    def __init__(
        self,
        message: str,
        *,
        details: list[str] | None = None,
        errors: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        items = errors if errors is not None else details
        self.errors = list(items or [])
        self.details = self.errors


class PlatformSkillNotFound(PlatformSkillError):
    status = 404


class PlatformSkillForbidden(PlatformSkillError):
    status = 403


class PlatformSkillConflict(PlatformSkillError):
    status = 409


class PlatformSkillValidationError(PlatformSkillError):
    status = 422


class PlatformSkillUnavailable(PlatformSkillError):
    status = 503
