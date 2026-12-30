# WLED spool search (Filament search → LEDs at the storage location)

This extension connects the **Filament search** (Spool Inventory) with WLED:
while you search the inventory, the storage locations of the matching spools
light up on the WLED strips configured for those locations.

It builds on Bambuddy's real **storage locations** (Filament → Storage tab).
Printer status presets of the existing WLED integration stay untouched: the
spool search only drives the LED ranges configured on the locations.

## 1. Prepare WLED

Each storage location can use a WLED controller URL, a WLED segment, a first
LED and a number of LEDs:

- **One location per shelf cell** (for example `Billy-01 R4C1`): the location
  covers just that cell's LEDs.
- **One location for a whole shelf or drybox**: the location covers the whole
  LED range.
- Several locations can share a WLED controller and segment; their LED ranges
  simply must not overlap. Different locations can also use different
  controllers or segments.
- The range (`first LED` + `number of LEDs`) is relative to the chosen WLED
  segment (0-based). WLED segment features such as grouping, spacing, reverse
  or mirroring are applied by WLED; Bambuddy assumes a 1:1 mapping.
- Do not reuse the same segment range for printer status and a spool location:
  while a search is active, the spool highlight overwrites that range. Other
  segments (and untouched ranges) on the same controller stay untouched.
- WLED must be reachable from Bambuddy over the network (`http://` or
  `https://`, IP address or resolvable hostname, no credentials in the URL).
  `.local` hostnames need working mDNS resolution and may not resolve in Docker.

## 2. Configure the storage locations

1. Open **Filament → Storage** (or **Manage locations** in the Filament
   toolbar).
2. Create or edit a storage location. Besides name, slot count and parent
   location, the editor has an optional **WLED** section:
   - **WLED URL** – controller address; leave empty to disable the highlight
     for this location.
   - **WLED segment** – segment ID in WLED (`0–31`).
   - **First LED** – first LED of the location relative to the segment
     (`0–1199`).
   - **Number of LEDs** – how many consecutive LEDs belong to the location
     (`1–1200`; first LED + number of LEDs at most 1200).
3. Click **Test connection** to check the URL; WLED reports its name, version
   and LED count back.
4. Click **Save**.

Locations with WLED settings show a small lightbulb icon in the Storage tab and
in the location list. Spools must be assigned to a location in the **Location**
field (not just a free-text storage note); spools without a location or on a
location without WLED settings are not highlighted.

## 3. Global highlight options

Under **Settings → WLED → Spool search highlighting**:

- **Enable spool search highlighting** – master switch.
- **Brightness** – 0–100 %.
- **Highlight colour** – used for every highlighted location by default.
- **Use spool colour** – a location with exactly one matching spool lights up
  in that spool's filament colour (`rgba` from Bambuddy). Black and near-black
  neutral spool colours fall back to the highlight colour; other very dark
  spool colours are raised to a minimum brightness while keeping their hue.
  The configured brightness is applied afterwards. When several matching
  spools share the same location, the location uses the fixed highlight colour
  instead.

## 4. Behaviour during search

- As soon as text is entered in the **Filament** search box, the page sends the
  spools currently shown (including active filter chips) with their storage
  location and colour to Bambuddy. Each configured location lights its LED
  range; gaps and other ranges in a highlighted segment stay dark.
- When the search changes, ranges that no longer match are cleared again in
  the same segment. When the search is emptied, returns no matches, or the
  Filament page is left, the touched segments are released (`frz: false`) and
  the previously configured effect / printer status preset continues.
- If a WLED controller was off, Bambuddy switches it on for the highlight
  (`on: true`). It stays switched on after the search ends.
- **Server-side expiry:** the highlight clears automatically after
  **2 minutes** without an update, so a closed browser tab cannot leave a
  segment frozen. While the search stays open, the page refreshes the
  highlight every **60 seconds**; an unchanged refresh only extends the expiry
  and does not send LED frames again.
- An empty search (no search text) highlights nothing, even when filters are
  set.
- The highlight works in both the built-in inventory and Spoolman mode: the
  page sends each match's storage location and colour itself.
- If WLED is unreachable, Bambuddy retries with exponential backoff (2 s, 4 s,
  8 s … capped at 30 s) without blocking the page and logs one warning; a
  pending clear is retried once WLED answers again.

## 5. REST API

All endpoints live under `/api/v1/inventory/wled-search`.

| Method | Path | Permission | Description |
| --- | --- | --- | --- |
| GET | `/config` | `inventory:update` | Read the stored global settings |
| PUT | `/config` | `inventory:update` | Save the global settings and apply them immediately |
| POST | `/highlight` | `inventory:read` | Highlight matches; empty clears |
| POST | `/clear` | `inventory:read` | Clear the highlight and release segments |
| POST | `/test-connection` | `inventory:update` | Test a WLED controller (`/json/info`) |

The WLED settings of a location are part of the location API
(`GET/POST/PATCH /api/v1/inventory/locations`):

```json
{
  "name": "Billy-01 R4C1",
  "wled_config": {
    "url": "http://192.168.1.50",
    "segment": 0,
    "first_led": 10,
    "led_count": 2
  }
}
```

`wled_config` is optional; send `null` (PATCH) to clear it, omit it to keep the
stored settings.

`POST /highlight` accepts either the spool data sent by the Filament page
(works in Spoolman mode too):

```json
{
  "spools": [
    {"id": 12, "location_id": 3, "rgba": "FF0000FF"}
  ]
}
```

or internal spool IDs that Bambuddy looks up itself (e.g. for other tools):

```json
{"spool_ids": [12, 13]}
```

Empty lists (`{"spools": []}` or `{"spool_ids": []}`) clear the highlight.
Response:

```json
{
  "active": true,
  "matched_spools": 1,
  "located_spools": 1,
  "locations": [{"location_id": 3, "name": "Billy-01 R4C1", "count": 1}]
}
```

`spools` takes precedence when both fields are sent.

## 6. Limits, migration and notes

- WLED segment IDs `0–31`, first LED `0–1199`, LEDs `1–1200`, and
  `first LED + LEDs` at most 1200 per location.
- WLED receives at most 256 colours per request; larger ranges are split into
  several sequential requests automatically.
- The location's `wled_config` is stored as a JSON column on `locations`; the
  migration adds it to existing SQLite and PostgreSQL databases.
- The global settings are stored as the `wled_spool_search_config` entry in
  Bambuddy's `settings` table and reset by the settings reset.

## 7. Implementation / files

- `backend/app/schemas/wled_spool_search.py` – `LocationWLEDConfig`, global
  settings and highlight API schemas, URL/range validation
- `backend/app/services/wled_spool_search.py` – plan/render logic and the WLED
  controller manager (`WLEDSpoolSearchManager`, expiry timer, backoff)
- `backend/app/api/routes/wled_spool_search.py` – REST endpoints
- `backend/app/models/location.py`, `backend/app/schemas/location.py`,
  `backend/app/api/routes/inventory.py`, `backend/app/core/database.py` – WLED
  settings on storage locations + migration
- `frontend/src/components/LocationsModal.tsx` – WLED section in the location
  editor (Storage tab)
- `frontend/src/components/WLEDSpoolSearchSettings.tsx` +
  `frontend/src/utils/wledSpoolSearch.ts` – global options on the WLED tab
- `frontend/src/pages/InventoryPage.tsx` – highlight during the Filament search
  (debounced, 60 s refresh, cleaned up when leaving the page)
- Tests:
  - `backend/tests/unit/services/test_wled_spool_search.py`
  - `backend/tests/integration/test_wled_spool_search_api.py`
  - `frontend/src/__tests__/components/WLEDSpoolSearchSettings.test.tsx`
  - `frontend/src/__tests__/pages/InventoryPageWledHighlight.test.tsx`
  - `frontend/src/__tests__/components/LocationsModal.test.tsx`
