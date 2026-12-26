# Klipper Snapshot & `just-slicer` Backend

Print Portal can slice with either **OrcaSlicer** (`orca`, default) or the bundled **`just-slicer`** (`just-slicer`).

## Slicer selection precedence

1. Per-job override (`slicer_backend` on upload or reslice, shown in **Print options → Slicer**)
2. Saved default in **Presets → Default slicer** (`GET/PATCH /api/settings/slicer`, stored in `profile.json`)
3. `SLICER_BACKEND` environment variable (`orca` or `just-slicer`)

## Single source of truth: Klipper snapshot

Each printer stores only its connection info and the last fetched `klipper_snapshot` (refreshed on **Test**, via `POST /api/printers/{pid}/refresh-klipper`, and before each `just-slicer` slice, falling back to the last snapshot when offline):

- Bed volume (`bed_x`, `bed_y`, `max_height`) from `toolhead.axis_minimum/maximum` (fallback: `stepper_x/y/z`)
- `nozzle_diameter`, `filament_diameter`, `max_velocity`, `max_accel`, `pressure_advance`
- Optional `firmware_retraction` (`retraction_length`, `retraction_speed`, `deretraction_speed`)
- Detected lifecycle macros (`start_macro`, `end_macro`, `before_layer_macro`, `after_layer_macro`)

## Auto-detected Klipper macros

No slicer options exist for start/end/layer macros. Define them in Klipper with default names and Print Portal passes them through automatically:

| Moment | Klipper macro name | Call emitted |
|---|---|---|
| Start | `PRINT_START` (or `START_PRINT`) | `{MACRO} BED=<first> EXTRUDER=<first>` (built-in heat block skipped) |
| End | `PRINT_END` (or `END_PRINT`) | `{MACRO}` |
| Before layer | `BEFORE_LAYER_CHANGE` | `BEFORE_LAYER_CHANGE LAYER=<idx> HEIGHT=<z>` |
| After layer | `AFTER_LAYER_CHANGE` | `AFTER_LAYER_CHANGE LAYER=<idx> HEIGHT=<z>` |

## 3MF, filament & support fins

- **3MF uploads** under `just-slicer` keep the active printer and import only safe, printer-agnostic print settings from `Metadata/project_settings.config` (layer height, walls, shells, infill, supports, brim/skirt).
- **Filament preset**: nozzle/bed temps, density, flow ratio, and fan settings are mapped from the active filament preset; Klipper still wins on `filament_diameter` and `pressure_advance`.
- **Support fins**: when `support_fins` is enabled with `just-slicer`, it sets `enable_support: true` and `support_style: "fins"` natively (thin vertical ribs + perforated snap-off interface).
