"""One answer to "may this file be printed on that printer?".

Every path that names a printer for an already sliced file has to answer the
same question: `POST /print-queue/`, `PATCH /print-queue/{id}`,
`PATCH /print-queue/bulk`, `POST /webhook/queue/add` and the scheduler. The
check used to live in the first two only, because they are the paths a human
walks through; the others write `printer_id` straight into the row and dispatch
it afterwards (#629).

A file sliced for another model does not fail politely - an A1 slice on a P1S
drives the toolhead into the frame. So the decision lives here once, it is
called from every entry point, and each caller only decides *how* to refuse:
HTTP 400 for a request, a held job for the scheduler, a skipped row for a bulk
move. ``None`` as the sliced-for model means "unknown", which stays allowed:
only a proven contradiction refuses, never a missing declaration.
"""

from backend.app.models.archive import PrintArchive
from backend.app.models.library import LibraryFile
from backend.app.utils.printer_models import is_gcode_compatible


def source_sliced_for_model(archive: PrintArchive | None, library_file: LibraryFile | None) -> str | None:
    """Return the model a 3MF declares it was sliced for, from either source.

    An archive carries the declaration in its own column; a library file only
    has it inside the parsed 3MF metadata. Callers must not read the two shapes
    themselves - two copies of this rule is how one path ends up blind.

    Both sources are read, not just the first one present: a library-backed job
    dispatches through an archive that may be *reused* from an identical earlier
    upload (#629), and that reused record can carry no declaration at all. The
    library file it came from still knows, so the known declaration wins
    wherever it lives and an archive copy never hides it.
    """
    for declaration in (
        archive.sliced_for_model if archive is not None else None,
        _library_declaration(library_file),
    ):
        if declaration:
            return declaration
    return None


def _library_declaration(library_file: LibraryFile | None) -> str | None:
    """Return the slice declaration parsed out of a library file's 3MF, if any."""
    if library_file is None or not library_file.file_metadata:
        return None
    value = library_file.file_metadata.get("sliced_for_model")
    return str(value) if value else None


def sliced_model_conflict(
    archive: PrintArchive | None,
    library_file: LibraryFile | None,
    printer_model: str | None,
) -> str | None:
    """Return a human-readable refusal, or ``None`` when the print may go ahead.

    A missing printer model (a job that is not bound to a printer yet) and a
    file without a slice declaration both stay allowed.
    """
    if not printer_model:
        return None
    sliced_for = source_sliced_for_model(archive, library_file)
    if is_gcode_compatible(sliced_for, printer_model):
        return None
    return f"File was sliced for {sliced_for} and cannot be printed on {printer_model}"
