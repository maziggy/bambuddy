"""#3878: what the slice routes accept as filament settings.

Like ``process_overrides``, the field is only shape-checked when the request
arrives: a setting off the list, a value out of its range or a map past the
last filament does not refuse the request (it is dropped with a warning when
the slice runs). A body of the wrong shape is a 422, as it is for
``process_overrides``.
"""

import pytest

_BODY = {
    "printer_preset": {"source": "standard", "id": "Bambu Lab P3C 0.4 nozzle"},
    "process_preset": {"source": "standard", "id": "0.20mm Standard @BBL P3C"},
    "filament_presets": [{"source": "standard", "id": "Bambu PLA Basic @BBL P3C"}],
}

_ROUTES = ["/api/v1/library/files/999999/slice", "/api/v1/archives/999999/slice"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    "overrides",
    [
        [{"nozzle_temperature": 260}],
        [{"filament_density": 1.24}],
        [{"nozzle_temperature": 900}],
        [{"filament_flow_ratio": "lots"}],
        [{}, {"nozzle_temperature": 220}],
    ],
)
async def test_settings_do_not_refuse_the_request(async_client, route, overrides):
    # The source does not exist, so getting as far as looking for it means the
    # body was taken.
    response = await async_client.post(route, json={**_BODY, "filament_setting_overrides": overrides})

    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("overrides", [{"nozzle_temperature": 260}, [260], "hot"])
async def test_a_wrong_shape_is_a_422(async_client, route, overrides):
    response = await async_client.post(route, json={**_BODY, "filament_setting_overrides": overrides})

    assert response.status_code == 422
    assert "filament_setting_overrides" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_file_keys_are_taken_like_design_overrides(async_client, route):
    # Keys the file may not change are filtered when the slice runs, not here.
    response = await async_client.post(
        route, json={**_BODY, "design_filament_setting_keys": [["nozzle_temperature", "wall_loops"], None]}
    )

    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("keys", ["nozzle_temperature", ["nozzle_temperature"], [[1]]])
async def test_file_keys_of_the_wrong_shape_are_a_422(async_client, route, keys):
    response = await async_client.post(route, json={**_BODY, "design_filament_setting_keys": keys})

    assert response.status_code == 422
    assert "design_filament_setting_keys" in response.text
