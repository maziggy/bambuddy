"""Tests for `SliceRequest` validator — covers both the legacy bare-int
shape and the new source-aware shape, plus the backwards-compat
normalisation that lets the route handler ignore the difference.
"""

import pytest
from pydantic import ValidationError

from backend.app.schemas.slicer import PresetRef, SliceRequest


class TestLegacyBareIntegerShape:
    """Existing clients (and stale browser tabs after upgrade) keep
    sending bare integer ids. They must continue working unchanged."""

    def test_bare_int_ids_normalise_to_local_preset_ref(self):
        req = SliceRequest(printer_preset_id=1, process_preset_id=2, filament_preset_id=3)
        assert req.printer_preset == PresetRef(source="local", id="1")
        assert req.process_preset == PresetRef(source="local", id="2")
        assert req.filament_preset == PresetRef(source="local", id="3")

    def test_legacy_ids_unchanged_in_payload(self):
        """The legacy fields stay populated — no behaviour change for
        clients that read them back from the model."""
        req = SliceRequest(printer_preset_id=10, process_preset_id=20, filament_preset_id=30)
        assert req.printer_preset_id == 10
        assert req.process_preset_id == 20
        assert req.filament_preset_id == 30


class TestNewSourceAwareShape:
    """The new modal sends source-aware refs explicitly."""

    def test_cloud_refs_pass_through(self):
        req = SliceRequest(
            printer_preset=PresetRef(source="cloud", id="PFUprinter"),
            process_preset=PresetRef(source="cloud", id="PFUprocess"),
            filament_preset=PresetRef(source="cloud", id="PFUfilament"),
        )
        assert req.printer_preset.source == "cloud"
        assert req.printer_preset.id == "PFUprinter"

    def test_mixed_sources_per_slot(self):
        """A user may pick cloud for printer, local for process, standard
        for filament — the modal is per-slot."""
        req = SliceRequest(
            printer_preset=PresetRef(source="cloud", id="PFU123"),
            process_preset=PresetRef(source="local", id="42"),
            filament_preset=PresetRef(source="standard", id="Bambu PLA Basic"),
        )
        assert req.printer_preset.source == "cloud"
        assert req.process_preset.source == "local"
        assert req.filament_preset.source == "standard"


class TestValidationErrors:
    def test_missing_printer_slot_raises(self):
        with pytest.raises(ValidationError) as exc:
            SliceRequest(process_preset_id=2, filament_preset_id=3)
        assert "printer" in str(exc.value)

    def test_invalid_source_rejected(self):
        with pytest.raises(ValidationError):
            SliceRequest(
                printer_preset={"source": "made_up", "id": "x"},
                process_preset_id=2,
                filament_preset_id=3,
            )


class TestPriorityWhenBothSet:
    """If a client sends BOTH the legacy id AND the new ref for the same
    slot (unlikely in practice, but ambiguous), the new ref wins. Tests
    pin the resolution order so a future schema change can't silently
    flip it."""

    def test_explicit_ref_wins_over_legacy_id(self):
        req = SliceRequest(
            printer_preset_id=999,  # would resolve to local:999
            printer_preset=PresetRef(source="cloud", id="PFU"),
            process_preset_id=2,
            filament_preset_id=3,
        )
        # Validator only fills the ref when it's None — the explicit cloud
        # ref stays untouched.
        assert req.printer_preset == PresetRef(source="cloud", id="PFU")


class TestFilamentPresetsList:
    """Multi-color: the new array shape carries one filament profile per
    plate slot in plate order. Backwards-compat: legacy clients still
    submit a singular `filament_preset` and the validator promotes it into
    a one-element list so the route handler only deals with one shape."""

    def test_explicit_list_passes_through(self):
        refs = [
            PresetRef(source="cloud", id="A"),
            PresetRef(source="local", id="2"),
            PresetRef(source="standard", id="Bambu PLA Basic"),
        ]
        req = SliceRequest(
            printer_preset_id=1,
            process_preset_id=2,
            filament_preset_id=99,  # explicit legacy id — should be ignored
            filament_presets=refs,
        )
        assert req.filament_presets == refs
        # Precedence pin: when caller sends both shapes, the array wins and
        # the singular gets backfilled from the array's first entry — NOT
        # from the legacy id 99. Documents the migration ordering for a
        # future change that might quietly mix them.
        assert req.filament_preset == refs[0]

    def test_empty_list_is_backfilled_from_singular(self):
        req = SliceRequest(printer_preset_id=1, process_preset_id=2, filament_preset_id=3)
        # Legacy single-color path: validator promotes the singular into a
        # one-element list so route handlers can iterate uniformly.
        assert req.filament_presets == [PresetRef(source="local", id="3")]

    def test_explicit_empty_list_with_singular_set_uses_singular(self):
        # User of the new schema can leave `filament_presets` as the empty
        # default and rely on the legacy `filament_preset_id` — same path
        # as `test_empty_list_is_backfilled_from_singular`.
        req = SliceRequest(
            printer_preset_id=1,
            process_preset_id=2,
            filament_preset=PresetRef(source="cloud", id="PFU"),
            filament_presets=[],
        )
        assert req.filament_presets == [PresetRef(source="cloud", id="PFU")]

    def test_list_preserves_order(self):
        refs = [
            PresetRef(source="cloud", id="slot1"),
            PresetRef(source="cloud", id="slot2"),
            PresetRef(source="cloud", id="slot3"),
        ]
        req = SliceRequest(
            printer_preset_id=1,
            process_preset_id=2,
            filament_preset_id=3,
            filament_presets=refs,
        )
        assert [r.id for r in req.filament_presets] == ["slot1", "slot2", "slot3"]


class TestPresetsRequired:
    """Without preset refs (and no legacy integer ids), the validator must
    reject the request. Preset selection is mandatory now that bundle mode
    is gone."""

    def test_empty_request_rejected(self):
        with pytest.raises(ValidationError):
            SliceRequest()


class TestLayoutFlags:
    """#2548: auto-orient / auto-arrange are per-slice options on the
    request, not stored settings. Both must default to off — they rewrite
    the object placement the file came with, which is never something to do
    to a user who did not ask for it."""

    def test_both_default_to_off(self):
        req = SliceRequest(
            printer_preset=PresetRef(source="local", id="1"),
            process_preset=PresetRef(source="local", id="2"),
            filament_preset=PresetRef(source="local", id="3"),
        )
        assert req.auto_orient is False
        assert req.auto_arrange is False

    def test_flags_are_independent(self):
        req = SliceRequest(
            printer_preset=PresetRef(source="local", id="1"),
            process_preset=PresetRef(source="local", id="2"),
            filament_preset=PresetRef(source="local", id="3"),
            auto_orient=True,
        )
        assert req.auto_orient is True
        assert req.auto_arrange is False


class TestObjectRotations:
    @staticmethod
    def _request(**overrides) -> SliceRequest:
        values = {
            "printer_preset_id": 1,
            "process_preset_id": 2,
            "filament_preset_id": 3,
            **overrides,
        }
        return SliceRequest(**values)

    def test_default_preserves_legacy_requests(self):
        assert self._request().object_rotations == []

    def test_accepts_instance_rotations(self):
        req = self._request(object_rotations=[{"instance_index": 2, "x": 15, "y": -90, "z": 180}])
        assert req.object_rotations[0].instance_index == 2
        assert (req.object_rotations[0].x, req.object_rotations[0].y, req.object_rotations[0].z) == (15, -90, 180)

    def test_duplicate_instances_are_rejected(self):
        with pytest.raises(ValidationError, match="at most one entry"):
            self._request(
                object_rotations=[
                    {"instance_index": 1, "x": 90},
                    {"instance_index": 1, "z": 45},
                ]
            )

    def test_auto_options_are_allowed_to_take_precedence(self):
        req = self._request(
            auto_orient=True,
            auto_arrange=True,
            object_rotations=[{"instance_index": 0, "x": 90, "translate_x_mm": 4}],
        )
        assert req.auto_orient is True
        assert req.auto_arrange is True

    def test_accepts_millimetre_translations_and_rejects_non_finite_values(self):
        req = self._request(object_rotations=[{"instance_index": 0, "translate_x_mm": 4.5, "translate_y_mm": -2.25}])
        assert req.object_rotations[0].translate_x_mm == 4.5
        assert req.object_rotations[0].translate_y_mm == -2.25
        with pytest.raises(ValidationError):
            self._request(object_rotations=[{"instance_index": 0, "translate_x_mm": float("nan")}])
        with pytest.raises(ValidationError):
            self._request(object_rotations=[{"instance_index": 0, "translate_y_mm": float("inf")}])

    @pytest.mark.parametrize("axis", ["x", "y", "z"])
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_angles_are_rejected(self, axis: str, value: float):
        with pytest.raises(ValidationError):
            self._request(object_rotations=[{"instance_index": 0, axis: value}])
