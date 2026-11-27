# Hcalory BLE dual-model refactor changes

## Rationale
The Home Assistant integration and `hcalory-control` library were written for the W1 heater. This refactor keeps the W1 code path intact while adding first-class support for the HBH-3/HBH1S model (Bluetooth MAC `20:25:05:1A:93:2E` and others). Key user-visible fixes: HBH-3 devices are discovered, the model can be pinned during setup, and the meaningless "Heater Setting" number entity is no longer created for HBH-3.

## Files modified

### `heater.py`
- **Added `_missing_` and `display_name` to `HeaterState`/`HeaterMode`** — unknown numeric state/mode values no longer crash; enums render HBH-3 names (e.g. `hbh3_heating`) as human-friendly strings.
- **Refactored `HeaterResponse.asdict()`** — uses the new `display_name` helper so enum JSON output is stable.
- **Fixed W1 parser** — imported `DataStruct` from `datastruct` instead of the non-existent `dataclasses.DataStruct`.
- **Split `_parse_response` into `_parse_hbh3_response` and `_parse_w1_response`** — model selection is now driven by the configured/requested `model` (`auto`/`hbh3`/`w1`) instead of guessing from length alone. This makes W1 compatibility deterministic.
- **Tightened characteristic selection** — `write_characteristic_id`/`read_characteristic_id` now switch to W1 UUIDs only once `_detected_model == "w1"`; auto/HBH-3 use HBH-3 UUIDs.
- **Clarified `get_data()` model locking** — explicit `model="w1"` immediately locks to W1 parsing, avoiding false HBH-3 detection.
- **Tightened `send_command` pump_data logic** — compares `Command` objects directly (`command == Command.pump_data`) rather than string names.
- **Added docstrings and clearer error messages** for HBH-3-only methods (`set_power_level`, etc.).
- **Kept all W1 command payloads unchanged** to preserve existing W1 behaviour.

### `const.py`
- Added per-model service UUID constants: `W1_SERVICE_UUID` and `HBH3_SERVICE_UUID`.
- Updated `DEVICE_SERVICE_UUIDS` to include both W1 and HBH-3 service UUIDs so BLE discovery finds either model.
- Added config-flow constants: `CONF_MODEL`, `MODEL_AUTO`, `MODEL_W1`, `MODEL_HBH3`.
- Added `fan_speed` to `DataAttributeType` and imported `Final` for type clarity.

### `manifest.json`
- Added a second `bluetooth` matcher block for the HBH-3 service UUID (`0000bd39-0000-1000-8000-00805f9b34fb`) so Home Assistant auto-discovers HBH-3/HBH1S heaters.

### `config_flow.py`
- Added model selector dropdown (`Auto` / `W1` / `HBH-3 / HBH1S`) in both `async_step_confirm` and `async_step_user`.
- Stored selected model in config entry data under `CONF_MODEL`.
- Device probing now passes `model=` to `HCaloryHeater` and only succeeds if the requested model actually connects/parses.
- Relaxed `_is_supported` service UUID check from subset to intersection so a device advertising only one of the two UUIDs is still matched.
- Removed `self._set_confirm_only()` because the confirm step now collects the model choice.

### `__init__.py`
- Reads `CONF_MODEL` from the config entry and passes it to `HCaloryHeater(..., model=model)`.
- Added `_determine_model()` helper that safely defaults to `auto` for missing/unknown model values.
- Removed the duplicated `mac_address` line and cleaned up error message text.

### `sensor.py`
- Added optional per-sensor `models` filter so entities can be created only for specific heater models.
- Added a `fan_speed` sensor available only for HBH-3 (`models=("hbh3",)`).
- `async_setup_entry` now skips sensors whose `models` field excludes the configured heater model.
- `native_value` now returns `None` when coordinator data is missing.

### `number.py`
- HBH-3/HBH1S heaters no longer create the `Heater Setting` number entity because byte 24 of the HBH-3 status packet is not a meaningful thermostat setpoint (was showing `-17.8 °C`).
- Changed `native_unit_of_measurement` from the literal `"°F"` to `UnitOfTemperature.FAHRENHEIT`.

### `select.py`
- HBH-3/HBH1S heaters no longer create the `Heater Mode` select entity because the model exposes only off/heat/fan operating states rather than gear/thermostat modes.
- Fixed `current_option` to use the mode object directly (was double-indexing `HeaterMode[name]`) and to treat `hbh3_fan_only` as unavailable for the W1 selector.

### `entity.py`
- Fixed an f-string quoting bug (`"_"` inside an f-string caused a `SyntaxError` on Python 3.14). Replaced inline expression with a local variable.

### `strings.json`
- Left unchanged. It still contains only generic config-flow placeholders; no new translatable strings are required by the current model selector implementation. Future UI work can extend this file.

### `switch.py`
- No changes. The existing on/off logic works for both models via `Command.start_heat`/`Command.stop_heat`.

### `coordinator.py`
- No functional changes required; already uses `heater.get_data()` and handles reconnections generically.

## Notes / follow-up
- The `heater_setting` value for HBH-3 is still parsed and stored in `HeaterResponse` but is no longer exposed as an entity. If HBH-3's byte 24 meaning is reverse-engineered later, the number entity can be re-enabled with a model-specific mapping.
- `HCaloryHeater` always uses HBH-3 UUIDs until the model is locked to W1. With `model="auto"` the handshake is attempted and the first status packet locks the model.
- No Home Assistant host, container, or network was accessed; all changes are confined to `/config/clawd/hcalory_hbh3_work/`.
