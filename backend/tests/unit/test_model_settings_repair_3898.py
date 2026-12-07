"""model_settings.config with the slicer's unescaped quotes is repaired (#3898).

Bambu Studio's command-line slicer, given settings files, writes list values
such as ``compatible_printers`` with their own quotes unescaped (upstream
BambuStudio#9699). The lines below are the ones from the reporter's file.
"""

import io
import zipfile

import defusedxml.ElementTree as ET
import pytest

from backend.app.utils.threemf_tools import (
    extract_plate_extruder_set_from_3mf,
    read_model_settings,
    repair_3mf_model_settings,
    repair_model_settings_xml,
)

BROKEN = b"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value="Fensterbank.stl"/>
    <metadata key="extruder" value="2"/>
    <metadata key="compatible_printers" value=""Bambu Lab H3C 0.4 nozzle""/>
    <metadata key="compatible_printers_condition" value=""/>
    <metadata key="print_extruder_variant" value=""Direct Drive Standard";"Direct Drive High Flow""/>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value="Logo Ver."/>
    <model_instance>
      <metadata key="object_id" value="2"/>
    </model_instance>
  </plate>
</config>
"""


def _3mf(model_settings: bytes, **extra: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", b"<model/>")
        zf.writestr("Metadata/model_settings.config", model_settings)
        for name, data in extra.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _values(root, key: str) -> list[str]:
    return [m.get("value") for m in root.iter("metadata") if m.get("key") == key]


class TestRepairModelSettingsXml:
    def test_the_reported_file_did_not_parse(self):
        with pytest.raises(ET.ParseError):
            ET.fromstring(BROKEN)

    def test_the_quotes_become_part_of_the_value(self):
        root = ET.fromstring(repair_model_settings_xml(BROKEN))
        assert _values(root, "compatible_printers") == ['"Bambu Lab H3C 0.4 nozzle"']
        assert _values(root, "print_extruder_variant") == ['"Direct Drive Standard";"Direct Drive High Flow"']

    def test_values_without_quotes_are_kept(self):
        root = ET.fromstring(repair_model_settings_xml(BROKEN))
        assert _values(root, "compatible_printers_condition") == [""]
        assert _values(root, "plater_name") == ["Logo Ver."]
        assert _values(root, "name") == ["Fensterbank.stl"]

    def test_a_file_that_parses_is_returned_as_it_is(self):
        good = BROKEN.replace(b'""Bambu Lab H3C 0.4 nozzle""', b'"&quot;x&quot;"').replace(
            b'""Direct Drive Standard";"Direct Drive High Flow""', b'"y"'
        )
        assert repair_model_settings_xml(good) is good

    def test_a_file_the_repair_cannot_mend_is_returned_as_it_is(self):
        broken = BROKEN + b"<unclosed>"
        assert repair_model_settings_xml(broken) is broken


class TestRepair3mf:
    def test_only_model_settings_changes(self):
        source = _3mf(BROKEN, **{"Metadata/plate_1.gcode": b"G28\n"})
        repaired = repair_3mf_model_settings(source)
        with zipfile.ZipFile(io.BytesIO(source)) as before, zipfile.ZipFile(io.BytesIO(repaired)) as after:
            assert before.namelist() == after.namelist()
            assert after.read("Metadata/plate_1.gcode") == b"G28\n"
            assert after.read("3D/3dmodel.model") == b"<model/>"
            ET.fromstring(after.read("Metadata/model_settings.config"))

    def test_a_valid_3mf_is_returned_as_it_is(self):
        source = _3mf(b"<config/>")
        assert repair_3mf_model_settings(source) is source

    def test_not_a_zip_is_returned_as_it_is(self):
        assert repair_3mf_model_settings(b"not a zip") == b"not a zip"


class TestReaders:
    def test_read_model_settings_reads_a_broken_file(self):
        with zipfile.ZipFile(io.BytesIO(_3mf(BROKEN))) as zf:
            assert _values(read_model_settings(zf), "plater_name") == ["Logo Ver."]

    def test_the_plate_extruders_are_found_in_a_broken_file(self):
        with zipfile.ZipFile(io.BytesIO(_3mf(BROKEN))) as zf:
            assert extract_plate_extruder_set_from_3mf(zf, 1) == {2}
