"""Read and edit recipes stored in a 3MF's embedded project settings."""

from __future__ import annotations

import copy
import json
import math
import zipfile
import zlib
from dataclasses import asdict, dataclass
from io import BytesIO

from backend.app.schemas.slicer import MixedRecipeEdit
from backend.app.utils.archive_budget import (
    MAX_FILAMENT_SLOTS,
    MAX_UPLOAD_BYTES,
    ArchiveOutputBudgetWriter,
    read_json_member,
    read_zip_member,
    validate_zip_archive,
)

_PROJECT = "Metadata/project_settings.config"
_COMPONENTS = "filament_mixed_components"
_RATIOS = "filament_mixed_sublayer_ratios"
_GRADIENT = "filament_mixed_gradient"
_GRADIENT_RANGE = "filament_mixed_gradient_range"
_ARCHIVE_ERRORS = (ValueError, KeyError, OSError, RuntimeError, zipfile.BadZipFile, zlib.error)


class MixedRecipeError(ValueError):
    """Invalid source recipes or a slice that lost their settings."""


@dataclass(frozen=True)
class MixedRecipe:
    slot_id: int
    components: tuple[int, ...]
    ratios: tuple[int, ...]
    gradient_range: tuple[int, int] | None


def _project_settings(archive: zipfile.ZipFile) -> dict:
    if _PROJECT not in archive.namelist():
        return {}
    project = read_json_member(archive, _PROJECT)
    return project if isinstance(project, dict) else {}


def _slot_value(project: dict, key: str, index: int, default: str = "") -> object:
    values = project.get(key)
    return values[index] if isinstance(values, list) and index < len(values) else default


def _shares(value: object, count: int) -> tuple[int, ...]:
    if not isinstance(value, str) or len(value) > count * 16:
        raise MixedRecipeError("The mixing recipe has an invalid share list.")
    parts = value.split(",")
    if len(parts) != count:
        raise MixedRecipeError("The mixing recipe has the wrong number of shares.")
    floats = [float(part) for part in parts]
    if any(not math.isfinite(share) or not 0 <= share <= 1 for share in floats):
        raise MixedRecipeError("The mixing recipe has a share outside 0 to 100 percent.")
    return tuple(round(share * 10_000) for share in floats)


def _recipes(project: dict) -> list[MixedRecipe]:
    flags = project.get("filament_is_mixed")
    if not isinstance(flags, list) or not any(str(flag) == "1" for flag in flags):
        return []
    if len(flags) > MAX_FILAMENT_SLOTS or any(str(flag) not in {"0", "1"} for flag in flags):
        raise MixedRecipeError("The project has invalid virtual filament slots.")
    physical = {index + 1 for index, flag in enumerate(flags) if str(flag) == "0"}
    recipes = []
    for index, flag in enumerate(flags):
        if str(flag) == "0":
            continue
        raw_components = _slot_value(project, _COMPONENTS, index)
        if not isinstance(raw_components, str) or len(raw_components) > MAX_FILAMENT_SLOTS * 4:
            raise MixedRecipeError("The mixing recipe has an invalid component list.")
        components = tuple(int(part) for part in raw_components.split(","))
        if len(components) < 2 or len(components) != len(set(components)) or not set(components) <= physical:
            raise MixedRecipeError("A mixing recipe must reference distinct physical filaments.")
        ratios = _shares(_slot_value(project, _RATIOS, index), len(components))
        # Source projects can round each component to four decimals.
        if 0 in ratios or abs(sum(ratios) - 10_000) > len(components) // 2:
            raise MixedRecipeError("The mixing recipe shares must total 100 percent.")
        gradient = str(_slot_value(project, _GRADIENT, index, "0"))
        if gradient not in {"0", "1"} or (gradient == "1" and len(components) != 2):
            raise MixedRecipeError("The mixing recipe has an unsupported gradient.")
        endpoints = None
        if gradient == "1":
            start, end = _shares(_slot_value(project, _GRADIENT_RANGE, index), 2)
            endpoints = (start, end)
        recipes.append(MixedRecipe(index + 1, components, ratios, endpoints))
    return recipes


def mixed_recipe_metadata(archive: zipfile.ZipFile) -> dict:
    """Return only the editable recipe fields for the slicer dialog."""
    try:
        recipes = _recipes(_project_settings(archive))
    except _ARCHIVE_ERRORS:
        return {"mixed_recipe_error": True}
    return {"mixed_recipes": [asdict(recipe) for recipe in recipes]} if recipes else {}


def prepare_mixed_recipe_slice(content: bytes, edits: list[MixedRecipeEdit]) -> tuple[bytes, list[MixedRecipe]]:
    if len(content) > MAX_UPLOAD_BYTES:
        raise MixedRecipeError("The source 3MF exceeds the archive size limit.")
    try:
        with zipfile.ZipFile(BytesIO(content)) as source:
            project = _project_settings(source)
            recipes = _recipes(project)
            if not recipes:
                raise MixedRecipeError("The source 3MF has no mixing recipes.")
            if not edits:
                return content, recipes
            by_slot = {recipe.slot_id: recipe for recipe in recipes}
            for edit in edits:
                recipe = by_slot.get(edit.slot_id)
                if recipe is None:
                    raise MixedRecipeError("Only existing virtual recipes can be edited.")
                if recipe.gradient_range is not None and edit.gradient_range is not None:
                    column, shares = _GRADIENT_RANGE, edit.gradient_range
                elif (
                    recipe.gradient_range is None
                    and edit.ratios is not None
                    and len(edit.ratios) == len(recipe.components)
                ):
                    column, shares = _RATIOS, edit.ratios
                else:
                    raise MixedRecipeError("The edit must match the recipe's component count and mixing mode.")
                project[column][recipe.slot_id - 1] = ",".join(f"{share / 10_000:.4f}" for share in shares)
            updated_recipes = _recipes(project)
            output = BytesIO()
            with zipfile.ZipFile(ArchiveOutputBudgetWriter(output, MAX_UPLOAD_BYTES), "w") as target:
                target.comment = source.comment
                for member in validate_zip_archive(source):
                    payload = (
                        json.dumps(project).encode() if member.filename == _PROJECT else read_zip_member(source, member)
                    )
                    target.writestr(copy.copy(member), payload)
            with zipfile.ZipFile(output) as target:
                validate_zip_archive(target)
    except MixedRecipeError:
        raise
    except _ARCHIVE_ERRORS as exc:
        raise MixedRecipeError("The source 3MF mixing recipes could not be read or edited.") from exc
    return output.getvalue(), updated_recipes


def verify_mixed_recipe_slice(content: bytes, expected: list[MixedRecipe]) -> None:
    try:
        with zipfile.ZipFile(BytesIO(content)) as output:
            actual = _recipes(_project_settings(output))
    except _ARCHIVE_ERRORS as exc:
        raise MixedRecipeError("The slicer returned unreadable mixing recipes.") from exc
    if actual != expected:
        raise MixedRecipeError("The slicer did not preserve the source mixing recipes.")
