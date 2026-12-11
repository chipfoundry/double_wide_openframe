# Double-Wide Openframe Dimension Calculations

This document records the reticle, seal-ring, die, and wrapper dimension calculations for `double_wide_openframe`, explaining why the die width was widened from `7176 µm` to `7288 µm` (`7300 µm` with seal ring) and how the extra `112 µm` is absorbed for this shuttle.

## 1. Authoritative Reticle & Standard Die Geometry

Sources:
- ChipFoundry KB: *ChipIgnite Bare Die Wire Bonding Specifications* (`chipignite-bare-die-bonding-specifications`)
- `QFN Assembly Build Sheet (2).xlsx` (Rev 1.0, SkyWater job `5CS8006AC_4MM`, process `SW-4mm`)
- `caravel/gds/advSeal_6um_gen.gds` (measured width `3600 µm`)

| Parameter | Value | Notes |
|---|---|---|
| Standard chip area (Caravel / Caravan / Openframe) | `3588 × 5188 µm` | Padframe before seal ring |
| Seal ring frame width (`advSeal_6um_gen`) | `6 µm` per side | `+12 µm` total in X and Y |
| Standard die with seal ring | `3600 × 5200 µm` | `3588 + 12 = 3600`, `5188 + 12 = 5200` |
| Scribe street width | `100 µm` | Between adjacent dies on wafer |
| Reticle slot pitch (X × Y) | `3700 × 5300 µm` | `3600 + 100 = 3700`, `5200 + 100 = 5300` |
| Reticle array | `6 rows × 7 columns` | `25.9 × 31.8 mm` (`7 × 3700 = 25900`, `6 × 5300 = 31800`) |

## 2. Two-Slot Reticle Budget & Double-Wide Width

A double-wide slot occupies **two standard columns** (columns 1 and 2) in the reticle:

- **Two-slot reticle pitch:** `2 × 3700 = 7400 µm`
- **Trailing street to column 3:** `100 µm`
- **Available sealed die width:** `7400 - 100 = 7300 µm`

### Composite of Two Standard Dies (Reference)

Two standard dies placed in a double-wide slot (each keeping its own `6 µm` seal ring, separated by a `100 µm` center street for shadow dicing):

```
3600 (Left sealed die) + 100 (center street) + 3600 (Right sealed die) = 7300 µm
7300 + 100 (trailing street) = 7400 µm  (exact match to 2 × 3700 µm)
```

### Native Double-Wide Die (One Outer Seal Ring)

To match the `7300 µm` sealed die outline expected by SkyWater for a two-slot site, with a single `6 µm` outer seal ring (`12 µm` total):

```
Sealed die width  = 7300 µm
Chip area width   = 7300 - 2 × 6 = 7288 µm
Chip area height  = 5188 µm  (5200 µm with seal ring; unchanged)
```

### Comparison: Previous vs. Widened Double-Wide

| Layout | Chip Area (µm) | Outer Seal Ring (µm) | Width vs. 7300 µm Target |
|---|---|---|---|
| Standard single die | `3588 × 5188` | `3600 × 5200` | — |
| Two standard dies + `100 µm` street | — | `7300 × 5200` | `0 µm` (exact) |
| Previous double-wide (`2 × 3588`) | `7176 × 5188` | `7188 × 5200` | `-112 µm` (missing `100 µm` street + `12 µm` inner seal walls) |
| **Widened double-wide (this change)** | **`7288 × 5188`** | **`7300 × 5200`** | **`0 µm` (exact)** |

## 3. Wrapper Placement Strategy (This Shuttle vs. Next Shuttle)

### This Shuttle (`7288 × 5188 µm` die, unchanged wrapper)

To avoid impacting customer projects already in tapeout, `double_wide_openframe_project_wrapper` is kept **exact** (`6754.63 × 4766.63 µm`, identical `pin_template.def`):

- **West, South, North margins:** `210.685 µm` (unchanged from openframe: `(3588 - 3166.63) / 2`)
- **Wrapper origin:** `(210.685, 210.685)` (unchanged)
- **East margin:** `210.685 + 112.0 = 322.685 µm` (absorbs the entire `+112 µm` widening)

Keeping the West edge fixed at `210.685 µm` preserves:
- `simple_por` pin-access collar alignment on the West edge (no bridge needed),
- `master_resetb_pad`, `rstb_level`, `constant_value_xres_inst`, and `user_id_value` (`x = 6803.770`) alignment,
- all North, South, and West pad-to-wrapper pin coordinates (`pin_template.def` is byte-for-byte unchanged).

Only the East pad ring, East `constant_block`s (`+112 µm`), `CF_owire_id` (`6999.500 → 7111.500`), and East `bridge_power_pads.py` straps (`WRAP_MARGIN_E_UM = 322.685`) adjust for the wider East margin.

### Next Shuttle (Planned Wrapper Expansion)

In a future shuttle release, the wrapper width will be expanded by `+112 µm` from `6754.63 µm` to **`6866.63 µm`** (`6866.63 × 4766.63 µm`), returning the East margin to the nominal `210.685 µm` on all four sides.
