"""Fakes for the timelapse scan's one-connection listing (#4008).

The scan lists all its candidate directories over one connection with
``bambu_ftp.list_directories_result_async``. Most timelapse tests describe a
card one directory at a time; these turn such a per-path fake into the
one-connection call, so a test keeps saying what each directory holds.
"""

from backend.app.services.bambu_ftp import FileListResult


def directories_from_results(list_result=None):
    """A ``list_directories_result_async`` that asks *list_result* (shaped
    like ``list_files_result_async``) for each path, over one "connection".
    Without one, whatever ``bambu_ftp.list_files_result_async`` is when the
    listing runs, so a test can still patch that afterwards. An exception
    from it is raised from the listing, as it was from the per-path call."""
    from backend.app.services import bambu_ftp

    async def _list_directories(ip, code, paths, timeout=60.0, socket_timeout=None, printer_model=None):
        per_path = list_result or bambu_ftp.list_files_result_async
        return {path: await per_path(ip, code, path, printer_model=printer_model) for path in paths}

    return _list_directories


def directories_from_files(list_files=None):
    """The same for a fake shaped like ``list_files_async``, which answers a
    plain list: a list is a listing, an exception a 550. Without one, whatever
    ``bambu_ftp.list_files_async`` is when the listing runs."""
    from backend.app.services import bambu_ftp

    async def _list_result(ip, code, path, printer_model=None):
        try:
            files = await (list_files or bambu_ftp.list_files_async)(ip, code, path, printer_model=printer_model)
        except Exception:
            return FileListResult(files=[], available=False, missing=True)
        return FileListResult(files=list(files or []), available=True)

    return directories_from_results(_list_result)
