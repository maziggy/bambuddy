"""Resolve the queue's plate-clear requirement for each printer."""

_overrides: dict[int, bool] = {}


def set_override(printer_id: int, requirement: bool | None) -> None:
    if requirement is None:
        _overrides.pop(printer_id, None)
    else:
        _overrides[printer_id] = requirement


def load_overrides(requirements: dict[int, bool]) -> None:
    _overrides.clear()
    _overrides.update(requirements)


def applies(printer_id: int, app_requirement: bool) -> bool:
    return _overrides.get(printer_id, app_requirement)


def override(printer_id: int) -> bool | None:
    """The printer's own plate-clear setting, or None when it follows the app."""
    return _overrides.get(printer_id)


def finish_requires_confirmation(printer_id: int, app_requirement: bool, *, job_clears_plate: bool) -> bool:
    """Whether a printer must wait for a plate confirmation after a print.

    The printer's own setting decides on its own; only when it is unset does the
    app setting apply, and then a job that clears its own plate (#630) needs no
    confirmation. Without ``job_clears_plate`` this is exactly ``applies``, so
    nothing changes for files that do not declare it.
    """
    own_setting = _overrides.get(printer_id)
    if own_setting is not None:
        return own_setting
    return app_requirement and not job_clears_plate
