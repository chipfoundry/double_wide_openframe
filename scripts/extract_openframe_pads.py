#!/usr/bin/env python3
"""Extract the caravel openframe pad ring and generate the double-wide project.

Parses caravel/mag/chip_io_openframe.mag, classifies every functional pad
(signal gpiov2 pads and power clamp pads) by which die edge it sits on, then
builds the *double-wide* ring:

  * West (left) and East (right): kept exactly as openframe.
  * North (top) and South (bottom): duplicated -> two copies side by side, the
    second copy shifted by +HALF_WIDTH in x (continuous rows, only 4 corners).

From that inventory it generates, so that RTL / pad tables / pin map never drift:

  * verilog/rtl/double_wide_chip_io.v                 (padframe RTL + POR/reset)
  * verilog/rtl/double_wide_openframe_project_wrapper.v (empty user-area wrapper)
  * verilog/rtl/por_reset_blackboxes.v                (POR / xres / constant bb)
  * verilog/rtl/dw_defines.vh                         (pad-count defines)
  * librelane/padframe/pad_pos.tcl                    (bond-pad-center coords)
  * librelane/padframe/pad_lists.yaml                 (PAD_* ordered inst lists)
  * pad_summary.json                                  (counts + gpio index map)

Magic transform "transform a b c d e f" maps a child point (x,y) to parent:
    x' = a*x + b*y + c ;  y' = d*x + e*y + f
The per-use "box" line is the child-space bbox.
"""
import argparse
import json
import os
import re
import sys

UNIT_UM = 0.005            # calibrated: 717600 magic units == 3588 um
OF_W_UM = 3588.0           # openframe die width
OF_H_UM = 5188.0           # openframe die height
HALF_UM = OF_W_UM          # x-offset applied to the second top/bottom copy
# Extra east-side width so the sealed die (7288 + 2*6 = 7300 um) matches two
# standard 3600 um sealed dies + 100 um street inside the 7400 um two-slot
# reticle pitch. Absorbed on the east edge so the wrapper stays at (210.685,
# 210.685) with an unchanged pin template for this shuttle.
DW_EXTRA_E_UM = 112.0
DW_W_UM = 2 * OF_W_UM + DW_EXTRA_E_UM  # 7288 double-wide width (7300 w/ 6um seal)
DW_H_UM = OF_H_UM                      # 5188 unchanged height

# Openframe user wrapper is 3166.63 x 4766.63 inside the 3588 x 5188 die
# (a 210.685 um margin on every edge). Preserve the 210.685 um margin on W/S/N
# and keep the wrapper 6754.63 x 4766.63; the extra 112 um sits on the east edge.
WRAP_MARGIN_UM = (OF_W_UM - 3166.63) / 2.0      # 210.685 (W, S, N)
WRAP_MARGIN_E_UM = WRAP_MARGIN_UM + DW_EXTRA_E_UM  # 322.685 (E)
WRAP_W_UM = DW_W_UM - WRAP_MARGIN_UM - WRAP_MARGIN_E_UM  # 6754.63 (unchanged)
WRAP_H_UM = DW_H_UM - 2 * WRAP_MARGIN_UM                 # 4766.63 (unchanged)

# POR / reset support (openframe-style), baked into every padframe reharden.
# simple_por: dw_openframe GDS + LEF abstract with pin-access collar (SIZE 63.72).
# X locked to Mag west-gap column; Y nudged so signal-pin centers sit on met3
# tracks (LibreLane orient E = OpenROAD R270).
POR_INST = "por"
POR_LOCATION_UM = (55.300, 733.780)
POR_ORIENT = "E"

# Master reset pad: openframe Mag south edge (bond-pad center X).
RESET_INST = "master_resetb_pad"
RESET_SIDE = "S"
RESET_BOND_UM = 700.447
# Low end of the xres4v2 cell along the south edge, as in the openframe.
RESET_CELL_LO_UM = 663.0

# Level-shifter + constant one for ENABLE_VDDIO (openframe Mag / Jul-14 places).
XRES_BUF_INST = "rstb_level"
XRES_BUF_LOCATION_UM = (742.915, 80.355)
XRES_BUF_ORIENT = "N"   # flip in place: horizontal mirror of the openframe FN
XRES_BUF_NUDGE_UM = (0.0, 2.0)
CONSTANT_INST = "constant_value_xres_inst"
CONSTANT_LOCATION_UM = (739.080, 200.240)
# South (bottom) const block: extended power straps must point outward toward the
# pad-ring power (local +Y -> -Y), i.e. orientation S. See SIDE_CONST_ORIENT.
CONSTANT_ORIENT = "S"

# Per-side orientation for the per-gpio constant_block. The block's extended
# met3/met4 power straps run in local +Y (GDS reaches y=57.33 vs the 14x13
# prBoundary); they must point OUTWARD toward the pad-ring power rails, not
# inward into the wrapper/core. That makes each side a pure rotation:
#   S -> S (+Y->-Y, down/out)   N -> N (+Y->+Y, up/out)
#   W -> W (+Y->-X, left/out)   E -> E (+Y->+X, right/out)
# The LEF SIZE (14x13, or 13x14 rotated) is identical for each flip pair
# (FN/S, FS/N, FE/W, FW/E), so the bbox-LL 'location' is unchanged; only the
# overhang direction flips.
SIDE_CONST_ORIENT = {"S": "S", "N": "N", "W": "W", "E": "E"}

# Shift every const block outward (toward the pad ring) by this much so its
# extended power straps abut the correct pad-ring power rail instead of landing
# across two rails and shorting supplies. Outward is -Y on south, +Y on north,
# -X on west, +X on east.
CONST_BLOCK_OUTWARD_SHIFT_UM = 1.53
SIDE_OUTWARD = {"S": (0.0, -1.0), "N": (0.0, 1.0), "W": (-1.0, 0.0), "E": (1.0, 0.0)}

# Additional per-side fine placement adjustments (um), applied on top of the
# outward shift, to line the power straps up precisely with the ring rails.
SIDE_FINE_ADJUST_UM = {
    "S": (0.75, -0.35),    # bottom: south 1.02 + east 0.75 for nwell.SP.1 clearance
    "N": (0.0, -3.74),     # top blocks: move south (-3.465 fit + 0.16 + 0.115 DRC)
    "W": (-0.58, 0.0),     # left blocks: move left (-0.065 + 0.515 DRC)
    "E": (-4.94, 0.0),     # right: west -0.61 more for 1.27um nwell clearance (was -4.33)
}

# Pad-ring routing obstruction (keep DRT out of the pad interior) + the two
# windows we cut through it so TritonRoute can actually wire the reset / POR
# cluster (instead of marking those nets SPECIAL and never filling the metal).
#   * South window: the xres pad / xres_buf / constant_block column and the
#     wrapper resetb_h/resetb_l pins (all near x ~ 700-762).
#   * West window : the simple_por cell and the wrapper porb_h/por_l/porb_l
#     pin band (near y ~ 735-740).
ROUTE_OBS_DEPTH_UM = 198.5
ROUTE_OBS_LAYERS = ("met1", "met2", "met3", "met4", "met5")
RESET_ROUTE_WINDOW_S_UM = (655.0, 800.0)   # x gap on the south edge
POR_ROUTE_WINDOW_W_UM = (695.0, 820.0)     # y gap on the west edge

# Openframe chip_io_openframe.mag places user_id_value at (3215.770, 46.230)
# on the 3588 um die (magic transform / 200). The same offset from the
# south-east corner is the right-hand pad-ring slot beside GPIO 0.
OF_UID_PROG_X_UM = 3215.770
OF_UID_PROG_Y_UM = 46.230
UID_PROG_W_UM = 35.545
UID_PROG_H_UM = 35.385
# Keep user_id_value anchored to the wrapper's south-east corner (not DW_W_UM)
# so mask_rev[0..31] wrapper pins stay at the exact same coordinates.
UID_PROG_X_UM = 2 * OF_W_UM - (OF_W_UM - OF_UID_PROG_X_UM)  # 6803.770
UID_PROG_Y_UM = OF_UID_PROG_Y_UM
# Openframe mask_rev bus: mask_rev[0]'s left edge is 20.325 um right of the
# block origin, then 32 met2 pins at 1.12 um pitch, 0.26 um wide. The bus
# runs past the block's right edge. The route window covers both, plus 10 um.
MASK_REV_COUNT = 32
MASK_REV_DX_UM = 20.325
MASK_REV_PITCH_UM = 1.120
MASK_REV_WIDTH_UM = 0.260
_UID_BUS_RIGHT_UM = (
    UID_PROG_X_UM
    + MASK_REV_DX_UM
    + (MASK_REV_COUNT - 1) * MASK_REV_PITCH_UM
    + MASK_REV_WIDTH_UM
)
UID_ROUTE_WINDOW_S_UM = (UID_PROG_X_UM - 10.0, _UID_BUS_RIGHT_UM + 10.0)
if not RESET_ROUTE_WINDOW_S_UM[1] < UID_ROUTE_WINDOW_S_UM[0]:
    raise RuntimeError("user-id route window overlaps the reset route window")
if UID_ROUTE_WINDOW_S_UM[1] >= DW_W_UM - ROUTE_OBS_DEPTH_UM:
    raise RuntimeError("user-id route window overlaps the east pad-ring obstruction")

# CF_owire_id occupies the south-east pad-ring bay below GPIO 0 (the lowest
# east pad, origin y=503). West-edge pins face the core. The east routing
# obstruction is split over this span so those pins can be reached; the
# window stops below the GPIO 0 pad.
OWIRE_W_UM = 155.0
OWIRE_H_UM = 240.0
OWIRE_X_UM = 6999.500 + DW_EXTRA_E_UM
OWIRE_Y_UM = 243.500
OWIRE_ROUTE_WINDOW_E_UM = (230.0, 495.0)
if not OWIRE_Y_UM > OWIRE_ROUTE_WINDOW_E_UM[0]:
    raise RuntimeError("CF_owire_id sits outside its east route window")
if not OWIRE_Y_UM + OWIRE_H_UM < OWIRE_ROUTE_WINDOW_E_UM[1]:
    raise RuntimeError("CF_owire_id extends past its east route window")

# Per-pad routing obstructions: the reset/POR windows cut through the pad-ring
# obstruction let DRT route *under* the pads sitting in those windows. Stamp an
# OBS box over every pad's footprint (all metal layers) so DRT is confined to the
# inter-pad gaps (where the reset/POR nets actually run) and never routes beneath
# a pad. Widths from the sky130 IO LEF SIZEs (gpio 80, clamp/xres 75); the bond
# center is offset ~2-3um from the cell center, so widen each box by a margin.
PAD_WIDTH_GPIO_UM = 80.0
PAD_WIDTH_CLAMP_UM = 75.0
PAD_WIDTH_RESET_UM = 75.0
PAD_CELL_HEIGHT_UM = 197.965
PAD_CELL_WIDTH_UM = {
    "sky130_ef_io__gpiov2_pad": PAD_WIDTH_GPIO_UM,
    "sky130_fd_io__top_xres4v2": PAD_WIDTH_RESET_UM,
}
# Bond pad centre along the cell (LEF local x of the PAD / *_PAD met5 opening).
BOND_CX_UM = {"gpio": 42.5, "clamp": 37.47, "reset": 35.8425}
# Pads are placed as in the caravel openframe: rotated round the ring, never
# mirrored. A cell's local x then runs down the south and east edges and up
# the north and west edges.
SIDE_ORIENT = {"S": "S", "E": "E", "N": "N", "W": "W"}
LOCAL_X_ASCENDS = {"S": False, "E": False, "N": True, "W": True}


def along_of(side, lo, width, cx):
    """Along-edge position of a pad's LEF-local x coordinate cx."""
    return lo + cx if LOCAL_X_ASCENDS[side] else lo + width - cx
PAD_OBS_MARGIN_UM = 4.0

# gpiov2 core-facing signal pins protrude ~2.035um past the pad body into the
# core (LEF pin RECTs at y in [-2.035, 0]); the pad-body OBS above (depth
# ROUTE_OBS_DEPTH_UM) only covers the top 0.535um of them, leaving a crowded
# ~1.5um "pin-tip strip" where DRT drops every net's met2 stub right next to its
# neighbours. That is where KLayout's stricter m2.2 (0.14um) flags 0.08-0.09um
# near-misses (all on the short DM[0] tip stub). Fix: extend the OBS over the pin
# strip on met2, but cut a notch at every pin so DRT drops straight down onto each
# pin (no sideways met2) -- i.e. the obstruction surrounds each pin, notched to
# touch it. Only met2 is walled (that is the violating layer); met1/met3 pins keep
# a notch too so their routes can still transition down through the strip.
PIN_STRIP_DEPTH_UM = 200.5     # OBS reaches this deep only in the notched pin band
PIN_NOTCH_HALF_UM = 0.45       # half-width of each pin access notch (0.90um opening)
# Per-side DM[0] notch half-width. W/E clear fully at 0.45; the N/S residual is a
# vertical 0.07um near-miss at the DM[0] tip, so tighten N/S to force a straighter
# drop (0.30 broke DRT access -> 2 routing errors; 0.38 is the asymmetric middle).
DM0_NOTCH_HALF_BY_SIDE = {"N": 0.38, "S": 0.38, "E": 0.45, "W": 0.45}
# Minimal DM[0] isolation: all 39 m2.2 near-misses are the DM[0] met2 tip stub
# (LEF cx 49.985). Walling the *whole* pin strip shorts DRT (it fans out ~25 pins
# there); instead wall only the two small gaps flanking DM[0], and only in the
# deep pin-tip band (DM0_WALL_D0..PIN_STRIP_DEPTH_UM), so the fan-out above stays
# open. This forces the DM[0] route straight down through its notch, off the pad
# met2 it currently grazes to 0.09um.
DM0_CX_UM = 49.985             # DM[0] pin along-edge center (LEF local x)
DM0_WALL_D0_UM = 199.0         # deep pin-tip band start (fan-out above stays open)
DM0_WALL_LEFT_UM = 3.0         # wall span toward DM[1] (open gap, no met2 pin near)
DM0_WALL_RIGHT_UM = 4.1        # wall span toward INP_DIS (stops ~0.5um short of it)
# ENABLE_INP_H pocket wall. Inside the pad (sky130_fd_io__gpiov2_ctl) the
# ENABLE_INP_H wire runs through the pin-tip band on the high-cx side of the pin,
# at ~198.87-199.13um depth, and meets the pin with a 45-degree chamfer that
# reaches ~199.32um. A route that enters the pin from that side, just past the
# chamfer, leaves a 0.02um same-net met2 notch (KLayout m2.2). TritonRoute did
# exactly that on one pad once the tie nets had to hop over the porb_h ENABLE_H
# stub. Wall the pocket so the pin is reached from the core side, or along the
# edge >= 0.4um clear of the chamfer.
ENINP_CX_UM = 38.52            # ENABLE_INP_H pin along-edge centre (LEF local x)
ENINP_PIN_HALF_UM = 0.13       # half pin width (RECT 38.39..38.65)
ENINP_WALL_SPAN_UM = 2.85      # pin edge (38.65) to past the internal wire (~41.27)
ENINP_WALL_DEPTH_UM = (199.0, 199.6)
# gpiov2 core-facing signal-pin along-edge centers (LEF local x, um), every pin
# that reaches the pin-tip strip and gets routed. Walls between these notches keep
# adjacent nets' met2 apart.
GPIO_PIN_CX_UM = (
    0.710, 3.490, 5.535, 12.885, 16.440, 22.485, 26.730, 28.620, 30.880,
    31.945, 35.590, 38.520, 45.375, 46.030, 49.985, 62.560, 63.355, 66.965,
    68.600, 76.600, 77.740, 78.745, 78.805, 79.405, 79.815,
)
GPIO_PAD_WIDTH_UM = 80.0       # gpiov2 LEF SIZE width (along-edge span of the pins)

# Openframe-style wrapper power edge ports: met3, ~24um along-edge, 2.3um deep
# with a small overhang past the die edge (LAYER (-1.15,-w/2)-(1.15,w/2) at
# PLACED (-0.85, y) -> absolute x in [-2.0, 0.3]).
POWER_PIN_LAYER = "met3"
POWER_PIN_OUT_NM = 2000          # overhang outside the wrapper die edge
POWER_PIN_IN_NM = 300            # into the die
# GPIO, loopback and power pins are copied from the caravel openframe wrapper
# (see openframe_pins / _wrapper_pins): this is its DEF and its size.
DEFAULT_OPENFRAME_DEF = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "caravel", "def",
    "openframe_project_wrapper.def")
OPENFRAME_DEF = {"path": DEFAULT_OPENFRAME_DEF, "pins": None}
OF_WRAP_W_NM = 3166630
OF_WRAP_H_NM = 4766630
# Openframe POR: met3, 0.35 um along the edge, -2.0 .. +0.3.
POR_PIN_HALF_NM = 175
POR_PIN_IN_NM = POWER_PIN_IN_NM
# Openframe reset: met2, 0.28 um along the edge, -2.0 .. +0.28.
RESET_PIN_HALF_NM = 140
RESET_PIN_IN_NM = 280
# Openframe mask_rev: met2, 0.26 um along the edge, -2.0 .. +0.28.
MASK_REV_PIN_OUT_NM = POWER_PIN_OUT_NM
MASK_REV_PIN_IN_NM = 280
GND_RAIL_NAMES = {
    "vssd", "vssd1", "vssd2", "vssio", "vssa", "vssa1", "vssa2",
}

# Openframe POR place Y (E); used to shift wrapper POR pins with our POR Y.
OF_POR_LOCATION_Y_UM = 472.460

# Frame -> user-wrapper control signals (openframe_project_wrapper set).
# West met3: POR trio abutting simple_por's Y-band. South met2: resetb_*.
WRAPPER_POR_PINS_WEST = ("porb_h", "por_l", "porb_l")  # bottom -> top
WRAPPER_RESET_PINS_SOUTH = ("resetb_h", "resetb_l")    # left -> right
WRAPPER_CONTROL_PINS = WRAPPER_POR_PINS_WEST + WRAPPER_RESET_PINS_SOUTH

# Openframe wrapper-local pin centers (um), before POR-Y shift / as-is for south.
OF_WRAP_POR_Y_UM = (265.910, 267.035, 268.150)   # porb_h, por_l, porb_l
OF_WRAP_RESET_X_UM = (498.020, 550.960)          # resetb_h, resetb_l

GPIO_MASTER = "sky130_ef_io__gpiov2_pad"
XRES_MASTER = "sky130_fd_io__top_xres4v2"
SLICE_MASTER = "sky130_ef_io__connect_vcchib_vccd_and_vswitch_vddio_slice_20um"
CLAMP_RE = re.compile(r"sky130_ef_io__(vddio|vssio|vdda|vssa|vccd|vssd)_(hvc|lvc)_clamped(3)?_pad")
CORNER_MASTER = "sky130_ef_io__corner_pad"
DEFAULT_EF_IO_V = os.path.expanduser(
    "~/.ciel/sky130A/libs.ref/sky130_fd_io/verilog/sky130_ef_io.v"
)


# --------------------------------------------------------------------------- #
# Magic parsing
# --------------------------------------------------------------------------- #
class Use:
    __slots__ = ("master", "inst", "xf", "box", "cx", "cy", "side", "domain", "lo")

    def __init__(self, master, inst):
        self.master, self.inst = master, inst
        self.xf = self.box = None


def parse_mag(path):
    uses, cur = [], None
    with open(path) as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("use "):
                p = line.split()
                cur = Use(p[1], p[2])
                uses.append(cur)
            elif cur is not None and line.startswith("transform "):
                cur.xf = [int(v) for v in line.split()[1:7]]
            elif cur is not None and line.startswith("box "):
                cur.box = [int(v) for v in line.split()[1:5]]
    return uses


def xform_bbox(xf, box):
    a, b, c, d, e, f = xf
    llx, lly, urx, ury = box
    xs, ys = [], []
    for (x, y) in [(llx, lly), (urx, lly), (urx, ury), (llx, ury)]:
        xs.append(a * x + b * y + c)
        ys.append(d * x + e * y + f)
    return min(xs), min(ys), max(xs), max(ys)


def classify(uses):
    W, H = OF_W_UM / UNIT_UM, OF_H_UM / UNIT_UM
    for u in uses:
        if u.xf is None or u.box is None:
            continue
        minx, miny, maxx, maxy = xform_bbox(u.xf, u.box)
        u.cx = (minx + maxx) / 2.0 * UNIT_UM
        u.cy = (miny + maxy) / 2.0 * UNIT_UM
        d = {"S": miny, "N": H - maxy, "W": minx, "E": W - maxx}
        u.side = min(d, key=d.get)
        # Where the cell itself sits along its edge: the low end of its LEF
        # abutment box. (The Magic bounding box above also covers metal that
        # overhangs the cell, by a different amount per pad type, so its centre
        # is not the cell's.)
        u.lo = None
        width = PAD_CELL_WIDTH_UM.get(u.master)
        if width is None and CLAMP_RE.match(u.master):
            width = PAD_WIDTH_CLAMP_UM
        if width is not None:
            ax0, ay0, _, _ = xform_bbox(
                u.xf, [0, 0, int(round(width / UNIT_UM)), int(round(PAD_CELL_HEIGHT_UM / UNIT_UM))])
            u.lo = (ax0 if u.side in "NS" else ay0) * UNIT_UM


# --------------------------------------------------------------------------- #
# Inventory model
# --------------------------------------------------------------------------- #
# analog rail suffix per domain
DOM_SUF = {"user0": "", "user1": "1", "user2": "2"}

# Analog power cuts. The pad ring's VDDA/VSSA rails are split into three
# segments by sky130_ef_io__disconnect_vdda_slice_5um cells, which carry every
# ring rail except VDDA and VSSA (as the three in chip_io_openframe.mag do).
# Each entry is the cell's low coordinate along its edge and the domain on
# either side of it. Positions are D. Mitch Bailey's (lvs-fix-2612):
#   south segment (west below the cut, south, east below the cut)  vdda /vssa
#   east above the cut and north right of the cut                  vdda1/vssa1
#   north left of the cut and west above the cut                   vdda2/vssa2
DISCONNECT_MASTER = "sky130_ef_io__disconnect_vdda_slice_5um"
DISCONNECT_W_UM = 5.0
ANALOG_CUTS = {
    # side: (low coord um, domain below, domain above, instance)
    "N": (1742.0, "user2", "user1", "disconnect_vdda_n"),
    "W": (831.0, "user0", "user2", "disconnect_vdda_w"),
    "E": (349.0, "user0", "user1", "disconnect_vdda_e"),
}


def ring_domain(side, lo, hi=None):
    """Analog domain of the ring segment a cell spanning [lo, hi] sits in."""
    if side not in ANALOG_CUTS:
        return "user0"
    hi = lo if hi is None else hi
    cut, below, above, _ = ANALOG_CUTS[side]
    if hi <= cut:
        return below
    if lo >= cut + DISCONNECT_W_UM:
        return above
    raise RuntimeError(
        f"{side} cell at {lo:.3f}..{hi:.3f} overlaps the analog cut at {cut:.3f}")


def clamp_info(u):
    """Return (base, domain, pkgnet, clamped3) for a clamp use, else None."""
    m = CLAMP_RE.match(u.master)
    if not m:
        return None
    base, _, three = m.group(1), m.group(2), m.group(3)
    if u.inst.startswith("user1"):
        dom = "user1"
    elif u.inst.startswith("user2"):
        dom = "user2"
    else:
        dom = "user0"
    # package net: vddio/vssio never get a domain suffix; vdda/vssa/vccd/vssd do
    if base in ("vddio", "vssio"):
        pkg = base
    else:
        pkg = base + DOM_SUF[dom]
    return dict(base=base, domain=dom, pkg=pkg, clamped3=bool(three), master=u.master)


def _orient(xf):
    """Decode a Magic 6-int transform into a LibreLane/OpenROAD orientation."""
    a, b, c, d, e, f = xf
    return {
        (1, 0, 0, 1): "N", (0, -1, 1, 0): "R90", (-1, 0, 0, -1): "R180",
        (0, 1, -1, 0): "R270", (-1, 0, 0, 1): "FN", (1, 0, 0, -1): "FS",
        (0, 1, 1, 0): "FE", (0, -1, -1, 0): "FW",
    }[(a, b, d, e)]


class Signal:
    def __init__(self, side, domain, coord, src=None, lo=None):
        self.side, self.domain, self.coord = side, domain, coord
        self.lo = lo        # low end of the pad cell along its edge (um)
        # (side, along-edge coordinate) of the openframe pad this one copies;
        # its wrapper pins come from that pad's (see _wrapper_pins).
        self.src = src
        self.g = None
        self.inst = None
        # openframe per-pad constant_block placement: dict(llx, lly, orient).
        self.cb = None


class Clamp:
    def __init__(self, side, coord, ci, src=None, lo=None):
        self.side, self.coord = side, coord
        self.lo = lo        # low end of the pad cell along its edge (um)
        self.src = src      # (side, coordinate) of the openframe clamp it copies
        self.__dict__.update(ci)
        self.k = None       # index within its package-net vector
        self.inst = None


def build_inventory(uses):
    gpio = [u for u in uses if u.master == GPIO_MASTER]
    clamps = [u for u in uses if CLAMP_RE.match(u.master)]
    # Per-gpio constant_block instances (openframe: one per pad). The xres one
    # (constant_value_xres_inst) is placed separately via CONSTANT_* constants.
    cblk = [u for u in uses if u.master == "constant_block"
            and u.inst.startswith("constant_value_inst")]

    sig_by_side = {s: [] for s in "WENS"}
    clp_by_side = {s: [] for s in "WENS"}
    cb_by_side = {s: [] for s in "WENS"}

    for u in gpio:
        axis = u.cx if u.side in "NS" else u.cy
        sig_by_side[u.side].append(Signal(u.side, None, axis, src=(u.side, axis), lo=u.lo))
    for u in clamps:
        axis = u.cx if u.side in "NS" else u.cy
        clp_by_side[u.side].append(Clamp(u.side, axis, clamp_info(u), src=(u.side, axis), lo=u.lo))
    for u in cblk:
        minx, miny, _, _ = xform_bbox(u.xf, u.box)
        axis = u.cx if u.side in "NS" else u.cy
        cb_by_side[u.side].append(
            dict(coord=axis, llx=minx * UNIT_UM, lly=miny * UNIT_UM,
                 orient=_orient(u.xf)))

    for s in "WENS":
        sig_by_side[s].sort(key=lambda o: o.coord)
        clp_by_side[s].sort(key=lambda o: o.coord)
        cb_by_side[s].sort(key=lambda d: d["coord"])
        # openframe has exactly one constant_block per gpio pad; attach each to
        # its pad in the same per-side coord order.
        for o, cb in zip(sig_by_side[s], cb_by_side[s]):
            o.cb = dict(llx=cb["llx"], lly=cb["lly"], orient=cb["orient"])

    # East ring is kept as openframe but shifted to the double-wide east edge;
    # its constant_blocks move with it (+HALF + DW_EXTRA_E_UM in x).
    for o in sig_by_side["E"]:
        if o.cb:
            o.cb["llx"] += HALF_UM + DW_EXTRA_E_UM

    # Reference for synthesizing the mid-seam const blocks (N/S have no openframe
    # counterpart): fixed perpendicular coord + along-edge delta from pad center.
    seam_cb = {}
    for s in "NS":
        r = sig_by_side[s][0]
        seam_cb[s] = dict(dalong=r.cb["llx"] - r.coord,
                          perp=r.cb["lly"], orient=r.cb["orient"], src=r.src,
                          cell=r.lo - r.coord)

    # ---- duplicate north/south ------------------------------------------- #
    def dup(objs, cls_axis_only=False):
        out = []
        for o in objs:                      # left copy (original x)
            out.append(o)
        for o in objs:                      # right copy (+HALF)
            if isinstance(o, Signal):
                n = Signal(o.side, o.domain, o.coord + HALF_UM, src=o.src,
                           lo=o.lo + HALF_UM)
                if o.cb:
                    n.cb = dict(o.cb)
                    n.cb["llx"] += HALF_UM
            else:
                n = Clamp(o.side, o.coord + HALF_UM,
                          dict(base=o.base, domain=o.domain, pkg=o.pkg,
                               clamped3=o.clamped3, master=o.master), src=o.src,
                          lo=o.lo + HALF_UM)
            out.append(n)
        out.sort(key=lambda o: o.coord)
        return out

    sig_by_side["N"] = dup(sig_by_side["N"])
    sig_by_side["S"] = dup(sig_by_side["S"])
    clp_by_side["N"] = dup(clp_by_side["N"])
    clp_by_side["S"] = dup(clp_by_side["S"])

    # ---- fill N/S mid-seam with extra GPIOs at the existing pitch -------- #
    # Duplicating left/right openframe halves leaves an empty seam around
    # X=3588. Branding moves into left-half gaps; these pads occupy the seam.
    # North: after left-half gpio @ 3169.977, pitch 257 -> 3426.977, 3683.977
    # South: after left-half clamp_vdda @ 3151.500, pitch 274 -> 3425.500, 3699.500
    # A seam pad's constant_block copies the side's reference pad (seam_cb), so
    # its wrapper pins copy that pad's too.
    for coord in (3426.977, 3683.977):
        sig_by_side["N"].append(Signal("N", None, coord, src=seam_cb["N"]["src"],
                                       lo=float(round(coord + seam_cb["N"]["cell"]))))
    for coord in (3425.500, 3699.500):
        sig_by_side["S"].append(Signal("S", None, coord, src=seam_cb["S"]["src"],
                                       lo=float(round(coord + seam_cb["S"]["cell"]))))
    sig_by_side["N"].sort(key=lambda o: o.coord)
    sig_by_side["S"].sort(key=lambda o: o.coord)

    # Synthesize constant_block placement for the mid-seam pads (openframe has
    # none there): same perpendicular + orientation as the side, along-edge
    # position offset from the seam pad center like the openframe pads.
    for s in "NS":
        r = seam_cb[s]
        for o in sig_by_side[s]:
            if o.cb is None:
                o.cb = dict(llx=o.coord + r["dalong"], lly=r["perp"],
                            orient=r["orient"])

    # Number from the lower-right corner, counterclockwise, matching
    # caravel openframe: GPIO 0 is the lowest pad on the east edge, then up
    # the east side, right-to-left across the north, top-to-bottom down the
    # west, and left-to-right across the south. N/W lists are stored in that
    # walk order so the generate loops' `base + i` follows it.
    for s in "NW":
        sig_by_side[s].reverse()
    # Each pad's analog domain is the ring segment it sits in (ANALOG_CUTS).
    for s in "ENWS":
        for o in sig_by_side[s]:
            o.domain = ring_domain(s, o.coord)
    g = 0
    for s in "ENWS":
        for label, run in signal_runs(s, sig_by_side[s]):
            for i, o in enumerate(run):
                o.g = g
                o.inst = f"{label}[{i}].u"
                g += 1
    n_gpio = g
    pad0 = next(o for s in "ENWS" for o in sig_by_side[s] if o.g == 0)
    east_bottom = min(sig_by_side["E"], key=lambda o: o.coord)
    if pad0 is not east_bottom:
        raise RuntimeError(
            f"GPIO 0 must be the lowest east pad, got {pad0.side} @ {pad0.coord}"
        )
    expect = 0
    for s in "ENWS":
        got = [o.g for o in sig_by_side[s]]
        want = list(range(expect, expect + len(got)))
        if got != want:
            raise RuntimeError(f"{s} GPIO indices {got} are not the walk {want}")
        expect += len(got)

    # ---- clamp ring segments --------------------------------------------- #
    # An analog clamp bonds its pad straight onto the VDDA/VSSA rail it abuts,
    # so it must sit in the segment of its own domain.
    for s in "WENS":
        for c in clp_by_side[s]:
            c.ring = ring_domain(s, c.coord)
            if c.base in ("vdda", "vssa") and c.ring != c.domain:
                raise RuntimeError(
                    f"{c.pkg} clamp on {s} @ {c.coord:.3f} is in the "
                    f"{c.ring} analog segment")

    # ---- assign clamp package-net vector indices ------------------------- #
    pkg_counts = {}
    # deterministic order: by side W,E,N,S then coord
    for s in "WENS":
        for c in clp_by_side[s]:
            c.k = pkg_counts.get(c.pkg, 0)
            pkg_counts[c.pkg] = c.k + 1
            c.inst = f"clamp_{c.pkg}_{c.k}"

    return dict(
        sig=sig_by_side,
        clp=clp_by_side,
        n_gpio=n_gpio,
        pkg_counts=pkg_counts,
        reset=dict(side=RESET_SIDE, coord=RESET_BOND_UM, lo=RESET_CELL_LO_UM,
                   inst=RESET_INST),
    )


# --------------------------------------------------------------------------- #
# RTL emission helpers
# --------------------------------------------------------------------------- #
def abut(domain):
    """Inline gpiov2/clamp/xres abutment power pins.

    AMUXBUS/VDDIO_Q/VSSIO_Q/VCCHIB/VSWITCH/VDDIO/VCCD/VSSIO/VSSD run through
    every pad, corner and filler cell, so each is one ring net. The analog
    rails are not: VDDA and VSSA are cut into three segments by the disconnect
    slices (ANALOG_CUTS), and `domain` is the segment the pad sits in. Each
    segment is the net its own analog clamps bond to: vdda/vssa, vdda1/vssa1,
    vdda2/vssa2. This is chip_io_openframe.v's MGMT/USER1/USER2_ABUTMENT_PINS.
    """
    suf = DOM_SUF[domain]
    return (
        "        .AMUXBUS_A(analog_a), .AMUXBUS_B(analog_b),\n"
        "`ifdef USE_POWER_PINS\n"
        f"        .VSSA(vssa{suf}), .VDDA(vdda{suf}), .VSWITCH(vddio), .VDDIO_Q(vddio_q),\n"
        "        .VCCHIB(vccd), .VDDIO(vddio), .VCCD(vccd), .VSSIO(vssio),\n"
        "        .VSSD(vssd), .VSSIO_Q(vssio_q),\n"
        "`endif\n"
    )


def signal_runs(side, sigs):
    """Split a side's pads (walk order) into runs sharing an analog domain.

    Returns [(generate label, [Signal, ...]), ...]. A side with one domain keeps
    the plain `gpio_<side>` label; on a side an analog cut crosses, the run in
    the side's own domain keeps it and the other is `gpio_<side>_<domain>`.
    """
    runs = []
    for o in sigs:
        if runs and runs[-1][0].domain == o.domain:
            runs[-1].append(o)
        else:
            runs.append([o])
    sl = side.lower()
    if len(runs) <= 1:
        return [(f"gpio_{sl}", r) for r in runs]
    return [(f"gpio_{sl}" if n == 0 else f"gpio_{sl}_{r[0].domain}", r)
            for n, r in enumerate(runs)]


# GPIO 0 pad controls that CF_owire_id sits on. analog_io / analog_noesd_io /
# gpio_in / gpio_in_h are not in this list: they stay on the pad, and the
# wrapper pins are the same set the openframe wrapper exports.
OWIRE_PAD_CTRLS = (
    "gpio_out", "gpio_oeb", "gpio_inp_dis", "gpio_ib_mode_sel", "gpio_vtrip_sel",
    "gpio_slow_sel", "gpio_holdover", "gpio_analog_en", "gpio_analog_sel",
    "gpio_analog_pol", "gpio_dm0", "gpio_dm1", "gpio_dm2",
)


def _gpio0_net(sig, base):
    """Pad-pin net. GPIO 0's controls come from the *_pad bus, whose bit 0
    is the CF_owire_id pin. The genvar only indexes that bus."""
    if base == 0 and sig in OWIRE_PAD_CTRLS:
        return f"{sig}_pad[{base} + i]"
    return f"{sig}[{base} + i]"


def emit_signal_loop(side, sigs, label):
    """Emit one generate loop of gpiov2 pass-through pads (one analog domain)."""
    if not sigs:
        return ""
    dom = sigs[0].domain
    n = len(sigs)
    base = sigs[0].g
    if base == 0 and side != "E":
        raise RuntimeError(f"GPIO 0 is not on the east side ({side} {label})")
    dm = "{{{0}, {1}, {2}}}".format(
        _gpio0_net("gpio_dm2", base),
        _gpio0_net("gpio_dm1", base),
        _gpio0_net("gpio_dm0", base),
    )
    return f"""
    // ---- {side} side signal pads ({n}) : domain {dom} ----
    generate for (genvar i = 0; i < {n}; ++i) begin : {label}
        wire tie_hi, tie_lo;
        // openframe per-pad constant one/zero (buffered 1.8V). `one` drives the
        // pad ENABLE_VDDIO; both are exported to the user wrapper for loopback.
        constant_block const_val (
`ifdef USE_POWER_PINS
            .vccd(vccd),
            .vssd(vssd),
`endif
            .one(gpio_loopback_one[{base} + i]),
            .zero(gpio_loopback_zero[{base} + i])
        );
        sky130_ef_io__gpiov2_pad u (
{abut(dom)}\
`ifndef TOP_ROUTING
            .PAD(gpio_pad[{base} + i]),
`endif
            .OUT({_gpio0_net("gpio_out", base)}),
            .OE_N({_gpio0_net("gpio_oeb", base)}),
            .HLD_H_N(tie_hi),
            // ENABLE_H/VDDA_H follow the power-on reset, exactly as in
            // chip_io_openframe.v: the pad is held in its safe state until
            // porb_h releases. porb_h reaches every pad over the hand-drawn
            // met1 loop (Padframe.PorbRing), not through the router.
            .ENABLE_H(porb_h),
            .ENABLE_INP_H(tie_lo),
            .ENABLE_VDDA_H(porb_h),
            .ENABLE_VSWITCH_H(tie_lo),
            .ENABLE_VDDIO(gpio_loopback_one[{base} + i]),
            .INP_DIS({_gpio0_net("gpio_inp_dis", base)}),
            .IB_MODE_SEL({_gpio0_net("gpio_ib_mode_sel", base)}),
            .VTRIP_SEL({_gpio0_net("gpio_vtrip_sel", base)}),
            .SLOW({_gpio0_net("gpio_slow_sel", base)}),
            .HLD_OVR({_gpio0_net("gpio_holdover", base)}),
            .ANALOG_EN({_gpio0_net("gpio_analog_en", base)}),
            .ANALOG_SEL({_gpio0_net("gpio_analog_sel", base)}),
            .ANALOG_POL({_gpio0_net("gpio_analog_pol", base)}),
            .DM({dm}),
            .PAD_A_NOESD_H(analog_noesd_io[{base} + i]),
            .PAD_A_ESD_0_H(analog_io[{base} + i]),
            .PAD_A_ESD_1_H(),
            .IN(gpio_in[{base} + i]),
            .IN_H(gpio_in_h[{base} + i]),
            .TIE_HI_ESD(tie_hi),
            .TIE_LO_ESD(tie_lo)
        );
    end endgenerate
"""


HV_FN = {"vddio": "VDDIO_PAD", "vssio": "VSSIO_PAD",
         "vdda": "VDDA_PAD", "vssa": "VSSA_PAD"}
LV_FN = {"vccd": "VCCD_PAD", "vssd": "VSSD_PAD"}


def emit_clamp(c):
    """Emit a single power clamp pad instance."""
    padport_line = ""
    extra = ""
    if c.base in HV_FN:
        fn = HV_FN[c.base]
        padport_line = f"        .{fn}({c.pkg}_pad[{c.k}])\n"
    else:
        fn = LV_FN[c.base]
        if c.clamped3:
            d = c.domain
            # VCCD1/VSSD1 are the core-side power pins of the clamped3 cell.
            # They must be guarded by USE_POWER_PINS: in the (non power-aware)
            # synthesis pass the pad cells come from Liberty blackboxes, whose
            # pg_pins are NOT exposed as module ports, so connecting them there
            # is an error. The power-aware passes (JSON header) parse the full
            # Verilog models and do expose these pins.
            extra = (f"`ifdef USE_POWER_PINS\n"
                     f"        .VCCD1(vccd{DOM_SUF[d]}), .VSSD1(vssd{DOM_SUF[d]}),\n"
                     f"`endif\n")
        padport_line = f"        .{fn}({c.pkg}_pad[{c.k}])\n"
    # The analog abutment rails (VSSA/VDDA) follow the ring segment the clamp
    # sits in (c.ring), not the clamp's own supply: a vssio or vccd2 clamp just
    # passes its neighbours' analog rails through.
    return f"""
    sky130_ef_io__{c.master.split('__')[1]} {c.inst} (
{abut(c.ring)}\
{extra}\
`ifndef TOP_ROUTING
{padport_line}\
`endif
    );
"""


# Ring segment of each power-domain bridge slice, by its pad_cfg.tcl position:
# [0] south, west end   [1] south, east end   [2] east, south end
# [3] east, north end   [4] north, east end   [5] north, west end
# [6] west, north end   [7] west, south end
BRIDGE_SLICE_DOMAIN = ["user0", "user0", "user0", "user1",
                       "user1", "user2", "user2", "user0"]


def emit_bridge_slices():
    """Power-domain bridge slices (VCCHIB<->VCCD, VSWITCH<->VDDIO), 2 per side.

    Each passes its ring segment's VDDA/VSSA through, so the eight differ in
    those two pins. They are written out one by one under the names a generate
    loop would give them, which pad_cfg.tcl and earlier netlists use. The full
    LEF pin list is wired (not the 4-pin sky130_ef_io.v stub) so LibreLane and
    netgen agree with Magic's abstract extract of the LEF view.
    """
    out = ["""
    // ---- power-domain bridge slices ----
    // The sky130_ef_io.v functional model of this slice only has the 4 bridged
    // rail pins (already tied together here), so it is omitted in simulation.
`ifndef FUNCTIONAL"""]
    for i, dom in enumerate(BRIDGE_SLICE_DOMAIN):
        suf = DOM_SUF[dom]
        out.append(f"""    (* keep *)
    {SLICE_MASTER} \\vcchib_vccd_and_vswitch_vddio_slices[{i}].u  (
        .AMUXBUS_A(analog_a),
        .AMUXBUS_B(analog_b),
`ifdef USE_POWER_PINS
        .VSSA(vssa{suf}),
        .VDDA(vdda{suf}),
        .VSWITCH(vddio),
        .VDDIO_Q(vddio_q),
        .VCCHIB(vccd),
        .VDDIO(vddio),
        .VCCD(vccd),
        .VSSIO(vssio),
        .VSSD(vssd),
        .VSSIO_Q(vssio_q)
`endif
    );""")
    out.append("`endif\n")
    return "\n".join(out)


def emit_analog_cuts():
    """The three disconnect slices that end the VDDA/VSSA segments."""
    out = ["""
    // ---- analog power cuts ----
    // Each carries every ring rail except VDDA and VSSA, so it separates
    // vdda/vdda1/vdda2 and vssa/vssa1/vssa2 (see ANALOG_CUTS in
    // scripts/extract_openframe_pads.py). The PDK has no verilog model of it.
`ifndef FUNCTIONAL"""]
    for side in "NWE":
        inst = ANALOG_CUTS[side][3]
        out.append(f"""    (* keep *)
    {DISCONNECT_MASTER} {inst} (
        .AMUXBUS_A(analog_a),
        .AMUXBUS_B(analog_b),
`ifdef USE_POWER_PINS
        .VSWITCH(vddio),
        .VDDIO_Q(vddio_q),
        .VCCHIB(vccd),
        .VDDIO(vddio),
        .VCCD(vccd),
        .VSSIO(vssio),
        .VSSD(vssd),
        .VSSIO_Q(vssio_q)
`endif
    );""")
    out.append("`endif\n")
    return "\n".join(out)


def emit_corner(idx):
    return f"""
    sky130_ef_io__corner_pad corner_{idx} (
`ifndef TOP_ROUTING
        .VSSIO(vssio), .VDDIO(vddio), .VDDIO_Q(vddio_q), .VSSIO_Q(vssio_q),
        .AMUXBUS_A(analog_a), .AMUXBUS_B(analog_b),
        .VSSD(vssd), .VSSA(vssa), .VSWITCH(vddio), .VDDA(vdda),
        .VCCD(vccd), .VCCHIB(vccd)
`endif
    );
"""


# --------------------------------------------------------------------------- #
# Full RTL generation
# --------------------------------------------------------------------------- #
GPIO_VEC_SIGS_IN = [   # driven by the user-area wrapper -> pad
    "gpio_out", "gpio_oeb", "gpio_inp_dis", "gpio_ib_mode_sel", "gpio_vtrip_sel",
    "gpio_slow_sel", "gpio_holdover", "gpio_analog_en", "gpio_analog_sel",
    "gpio_analog_pol", "gpio_dm0", "gpio_dm1", "gpio_dm2",
]
GPIO_VEC_SIGS_OUT = [  # pad -> user-area wrapper
    "gpio_in", "gpio_in_h",
]
GPIO_VEC_SIGS_INOUT = ["analog_io", "analog_noesd_io"]
# Per-pad buffered constant one/zero (openframe constant_block outputs). Driven
# inside the padframe by one constant_block per GPIO; pad -> wrapper (wrapper
# input) so the user project can loop them back to any pad control.
GPIO_VEC_SIGS_LOOPBACK = ["gpio_loopback_one", "gpio_loopback_zero"]

# gpiov2 core-side signal pins in ascending pad-local-x order (extracted from
# sky130_ef_io__gpiov2_pad.lef). Used to arrange the user-wrapper boundary pins
# so every pad->wrapper net is a straight, non-crossing hop.
GPIO_PAD_PIN_ORDER = [
    "gpio_in_h", "gpio_oeb", "gpio_ib_mode_sel", "gpio_vtrip_sel", "gpio_out",
    "gpio_holdover", "gpio_dm2", "gpio_analog_sel", "gpio_inp_dis",
    "gpio_analog_pol", "gpio_dm0", "gpio_analog_en", "analog_noesd_io",
    "gpio_dm1", "analog_io", "gpio_slow_sel", "gpio_in",
]

CORE_RAILS = ["vddio", "vssio", "vccd", "vssd", "vdda", "vssa",
              "vdda1", "vssa1", "vccd1", "vssd1",
              "vdda2", "vssa2", "vccd2", "vssd2"]


def emit_por():
    """Power-on-reset macro (placed via LibreLane MACROS at fixed coords)."""
    return f"""
    // ---- power-on-reset (simple_por; fixed MACROS placement) ----
    // All three POR outputs (porb_h, porb_l, por_l) go to the user wrapper
    // (west-edge pins abutting the POR Y-band). As in the openframe, porb_h
    // also drives ENABLE_H / ENABLE_VDDA_H of every GPIO pad and ENABLE_H of
    // the reset pad, over the porb_h met1 loop drawn by Padframe.PorbRing.
    wire porb_h, porb_l, por_l;

    simple_por {POR_INST} (
`ifdef USE_POWER_PINS
        .vdd3v3(vddio),
        .vdd1v8(vccd),
        .vss3v3(vssio),
        .vss1v8(vssd),
`endif
        .porb_h(porb_h),
        .porb_l(porb_l),
        .por_l(por_l)
    );
"""


def emit_reset_subsystem():
    """Openframe master reset: constant_block + xres4v2 + xres_buf -> wrapper."""
    return f"""
    // ---- master reset (south xres4v2; openframe connectivity) ----
    wire xres_loopback_one, xres_loopback_zero;
    wire xresloop, xres_vss_loop;
    wire resetb_h, resetb_l;

    constant_block {CONSTANT_INST} (
`ifdef USE_POWER_PINS
        .vccd(vccd),
        .vssd(vssd),
`endif
        .one(xres_loopback_one),
        .zero(xres_loopback_zero)
    );

    {XRES_MASTER} {RESET_INST} (
{abut("user0")}\
`ifndef TOP_ROUTING
        .PAD(resetb_pad),
`endif
        .TIE_WEAK_HI_H(xresloop),
        .TIE_HI_ESD(),
        .TIE_LO_ESD(xres_vss_loop),
        .PAD_A_ESD_H(xresloop),
        .XRES_H_N(resetb_h),
        .DISABLE_PULLUP_H(xres_vss_loop),
        // ENABLE_H: power-on reset, as in the openframe (porb_h met1 loop).
        .ENABLE_H(porb_h),
        .EN_VDDIO_SIG_H(xres_vss_loop),
        .INP_SEL_H(xres_vss_loop),
        .FILT_IN_H(xres_vss_loop),
        .PULLUP_H(xres_vss_loop),
        .ENABLE_VDDIO(xres_loopback_one)
    );

    // 3.3V resetb_h -> 1.8V resetb_l for the user wrapper
    xres_buf {XRES_BUF_INST} (
`ifdef USE_POWER_PINS
        .VPWR(vddio),
        .LVPWR(vccd),
        .LVGND(vssd),
        .VGND(vssio),
`endif
        .A(resetb_h),
        .X(resetb_l)
    );
"""


def gen_padframe_rtl(inv):
    n = inv["n_gpio"]
    pkg = inv["pkg_counts"]

    # top-level bond-pad ports
    pad_ports = [f"    inout [{n-1}:0] gpio_pad"]
    pad_ports.append("    inout resetb_pad")
    for name in sorted(pkg):
        pad_ports.append(f"    inout [{pkg[name]-1}:0] {name}_pad")

    # wrapper-facing internal wires
    body = []
    body.append("    // Internal analog / quiet-rail nets")
    body.append("    wire analog_a, analog_b, vddio_q, vssio_q;")
    body.append("")
    body.append("    // Core-side power rails (driven by clamps, shared with user area)")
    body.append("`ifdef USE_POWER_PINS")
    body.append("    wire " + ", ".join(CORE_RAILS) + ";")
    body.append("`endif")
    body.append("")
    for s in GPIO_VEC_SIGS_IN:
        body.append(f"    wire [{n-1}:0] {s};")
    for s in GPIO_VEC_SIGS_OUT:
        body.append(f"    wire [{n-1}:0] {s};")
    for s in GPIO_VEC_SIGS_INOUT:
        body.append(f"    wire [{n-1}:0] {s};")
    for s in GPIO_VEC_SIGS_LOOPBACK:
        body.append(f"    wire [{n-1}:0] {s};")
    body.append("    wire [31:0] mask_rev;")
    body.append("    // GPIO 0 pad controls. CF_owire_id drives bit 0 of each *_pad bus.")
    body.append("    // The generate loops only index those buses: a genvar inside a")
    body.append("    // ternary cannot be unrolled by Verilator 5.")
    for sig in OWIRE_PAD_CTRLS:
        body.append(f"    wire {sig}_owire;")
    for sig in OWIRE_PAD_CTRLS:
        body.append(f"    wire [{n-1}:0] {sig}_pad = {{{sig}[{n-1}:1], {sig}_owire}};")
    body.append("")

    # POR before reset/GPIO: reset ENABLE_H and (openframe) gpio ENABLE use porb_h.
    body.append(emit_por())
    body.append(emit_reset_subsystem())

    # signal pad loops
    for s in "WENS":
        for label, run in signal_runs(s, inv["sig"][s]):
            body.append(emit_signal_loop(s, run, label))

    # clamp pads
    body.append("    // ---- power clamp pads (preserved multi-domain) ----")
    for s in "WENS":
        for c in inv["clp"][s]:
            body.append(emit_clamp(c))

    # corner cells: NOT instantiated in RTL. In the LibreLane Chip flow the 4
    # outer corners are created physically by `place_corners` in pad_cfg.tcl and
    # tied into the ring by `connect_by_abutment` (same approach as the
    # sky130-fabulous-testchip), so they must not appear in the netlist.
    body.append("    // ---- corner cells: placed physically by pad_cfg.tcl "
                "(place_corners), not instantiated here ----")

    # power-domain bridge slices (VCCHIB<->VCCD, VSWITCH<->VDDIO), 2 per side.
    # Wire the full LEF pin list (not the 4-pin sky130_ef_io.v stub) so LibreLane
    # / netgen agree with Magic abstract extract of the LEF view.
    body.append(emit_bridge_slices())
    body.append(emit_analog_cuts())

    # user-area wrapper instance
    conn = []
    conn.append("`ifdef USE_POWER_PINS")
    conn.append("        .vddio(vddio), .vssio(vssio), .vccd(vccd), .vssd(vssd),")
    # Every wrapper power pin connects to its identically-named net. This is a
    # hard requirement of Odb.SetPowerConnections: it re-applies the JSON-netlist
    # power connections onto the placed macro, and OpenROAD's addGlobalConnect
    # only succeeds when the pin is already bound to that same net (macro power
    # pins are auto-bound by name during floorplan, which reads the non-powered
    # netlist). Wiring e.g. pin `vdda1` to net `vdda` makes 0 connections -> error.
    #
    # The multi-domain *core* supplies (vccd/vccd1/vccd2, vssd/vssd1/vssd2) are
    # genuinely isolated and sourced by the clamped3 pads. The analog supplies
    # (vdda/vdda1/vdda2, vssa/vssa1/vssa2) are isolated too: each is one segment
    # of the pad ring's VDDA/VSSA rails between two disconnect slices (see
    # abut() and ANALOG_CUTS), fed by its own analog clamps.
    conn.append("        .vdda(vdda), .vssa(vssa),")
    conn.append("        .vdda1(vdda1), .vssa1(vssa1), .vccd1(vccd1), .vssd1(vssd1),")
    conn.append("        .vdda2(vdda2), .vssa2(vssa2), .vccd2(vccd2), .vssd2(vssd2),")
    conn.append("`endif")
    for p in WRAPPER_CONTROL_PINS:
        conn.append(f"        .{p}({p}),")
    conn.append("        .mask_rev(mask_rev),")
    all_vecs = (GPIO_VEC_SIGS_OUT + GPIO_VEC_SIGS_IN + GPIO_VEC_SIGS_INOUT
                + GPIO_VEC_SIGS_LOOPBACK)
    conn += [f"        .{v}({v})," for v in all_vecs]
    conn[-1] = conn[-1].rstrip(",")
    body.append(f"""
    // ---- user-area wrapper (the double-wide openframe user project) ----
    double_wide_openframe_project_wrapper user_project (
{os.linesep.join(conn)}
    );
""")

    # Branding macros: pinless keep-instances placed via LibreLane MACROS in the
    # left-half north/south pad-ring gaps (mid-seam holds extra GPIOs).
    body.append("""
    // ---- branding (placed by LibreLane MACROS; no electrical pins) ----
    (* keep *) open_source open_source ();
    (* keep *) logo_dw_openframe logo_dw_openframe ();

    // Openframe user-id cells. The shadow tapeout path replaces these by
    // cell name. user_id_programming drives mask_rev into the wrapper, the
    // same port the openframe wrapper exports. The text block has no pins.
    (* keep *) user_id_programming user_id_value (
`ifdef USE_POWER_PINS
        .VPWR(vccd),
        .VGND(vssd),
`endif
        .mask_rev(mask_rev)
    );
    (* keep *) user_id_textblock user_id_textblock ();
""")
    body.append(emit_owire())

    ports = ",\n".join(pad_ports)
    return f"""// AUTO-GENERATED by scripts/extract_openframe_pads.py  --  do not edit by hand.
//
// Double-wide openframe padframe: pad ring + openframe-style POR / reset.
// Left/right sides replicate the caravel openframe; top/bottom rows are the
// openframe rows duplicated across the doubled width. simple_por sits in the
// west ring gap; the xres4v2 reset pad is on the south edge (bond @
// {RESET_BOND_UM:.3f} um) with constant_block + xres_buf like openframe.
//
// {n} signal GPIOs total + resetb_pad.

`default_nettype none

module double_wide_chip_io (
{ports}
);
{os.linesep.join(body)}
endmodule

`default_nettype wire
"""


def gen_wrapper_rtl(inv, empty=True):
    n = inv["n_gpio"]
    lines = []
    lines.append("// AUTO-GENERATED by scripts/extract_openframe_pads.py")
    lines.append("//")
    lines.append("// Empty double-wide openframe user-area wrapper (pin template).")
    lines.append("// Users instantiate their design inside this module, keeping the port")
    lines.append("// list and cell footprint identical, then re-harden and cell-swap.")
    lines.append("")
    lines.append("`default_nettype none")
    lines.append("")
    lines.append("module double_wide_openframe_project_wrapper (")
    lines.append("`ifdef USE_POWER_PINS")
    lines.append("    inout vddio, vssio, vccd, vssd, vdda, vssa,")
    lines.append("    inout vdda1, vssa1, vccd1, vssd1,")
    lines.append("    inout vdda2, vssa2, vccd2, vssd2,")
    lines.append("`endif")
    lines.append("    // Frame POR / reset / user id (openframe-compatible)")
    for p in WRAPPER_CONTROL_PINS:
        lines.append(f"    input  {p},")
    lines.append("    input  [31:0] mask_rev,")
    for s in GPIO_VEC_SIGS_OUT:      # pad -> wrapper => wrapper input
        lines.append(f"    input  [{n-1}:0] {s},")
    for s in GPIO_VEC_SIGS_LOOPBACK:  # constant one/zero: pad -> wrapper input
        lines.append(f"    input  [{n-1}:0] {s},")
    for s in GPIO_VEC_SIGS_IN:       # wrapper -> pad => wrapper output
        lines.append(f"    output [{n-1}:0] {s},")
    io = ",\n".join(f"    inout  [{n-1}:0] {s}" for s in GPIO_VEC_SIGS_INOUT)
    lines.append(io)
    lines.append(");")
    lines.append("")
    if empty:
        lines.append("    // Empty template: drive all pads to a safe high-impedance input state.")
        lines.append(f"    assign gpio_out       = {n}'b0;")
        lines.append(f"    assign gpio_oeb       = {{{n}{{1'b1}}}};   // output disabled")
        lines.append(f"    assign gpio_inp_dis   = {n}'b0;")
        lines.append(f"    assign gpio_ib_mode_sel = {n}'b0;")
        lines.append(f"    assign gpio_vtrip_sel = {n}'b0;")
        lines.append(f"    assign gpio_slow_sel  = {n}'b0;")
        lines.append(f"    assign gpio_holdover  = {n}'b0;")
        lines.append(f"    assign gpio_analog_en = {n}'b0;")
        lines.append(f"    assign gpio_analog_sel = {n}'b0;")
        lines.append(f"    assign gpio_analog_pol = {n}'b0;")
        lines.append(f"    assign gpio_dm0       = {{{n}{{1'b1}}}};")
        lines.append(f"    assign gpio_dm1       = {n}'b0;")
        lines.append(f"    assign gpio_dm2       = {n}'b0;")
    lines.append("")
    lines.append("endmodule")
    lines.append("")
    lines.append("`default_nettype wire")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# LibreLane pad tables
# --------------------------------------------------------------------------- #
SIDE_NAME = {"S": "PAD_SOUTH", "E": "PAD_EAST", "N": "PAD_NORTH", "W": "PAD_WEST"}
ROW_NAME = {"S": "IO_SOUTH", "E": "IO_EAST", "N": "IO_NORTH", "W": "IO_WEST"}


def side_ordered(inv, s):
    """Return list of (cell low coordinate, inst_name) for all real pads on
    side s, sorted along the edge."""
    items = []
    for o in inv["sig"][s]:
        items.append((o.lo, o.inst))
    for c in inv["clp"][s]:
        items.append((c.lo, c.inst))
    rst = inv.get("reset")
    if rst and rst["side"] == s:
        items.append((rst["lo"], rst["inst"]))
    items.sort(key=lambda t: t[0])
    return items


def tcl_escape(inst):
    # gpio_w[0].u -> gpio_w\\[0\\].u  (for pad_cfg findInst)
    return inst.replace("[", "\\[").replace("]", "\\]")


def gen_pad_pos_tcl(inv):
    lines = ["# AUTO-GENERATED pad cell positions (um) for the double-wide ring: the low",
             "# end of each pad cell along its row, taken from the caravel openframe",
             "# layout (north and south twice, the right-hand copy 3588 um on).",
             "set caravel_pad_pos [dict create]", ""]
    for s in "SENW":
        coords = [f"{c:.3f}" for (c, _) in side_ordered(inv, s)]
        lines.append(f"dict set caravel_pad_pos {SIDE_NAME[s]} \"\\")
        for c in coords:
            lines.append(f"    {c} \\")
        lines.append("\"")
        lines.append("")
    lines.append("# Analog power cuts: row, low coordinate along the edge (um), instance.")
    lines.append("set analog_cuts {")
    for s in "NWE":
        cut, _, _, inst = ANALOG_CUTS[s]
        lines.append(f"    {{{ROW_NAME[s]} {cut:.3f} {inst}}}")
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def gen_pad_lists_yaml(inv):
    lines = ["# AUTO-GENERATED per-side ordered pad instance lists (match pad_pos.tcl)."]
    for s in "SENW":
        lines.append(f"{SIDE_NAME[s]}: [")
        items = side_ordered(inv, s)
        for i, (_, inst) in enumerate(items):
            esc = inst.replace("[", "\\\\[").replace("]", "\\\\]")
            comma = "," if i < len(items) - 1 else ""
            lines.append(f'    "{esc}"{comma}')
        lines.append("]")
    return "\n".join(lines)


def _yaml_pad_block(inv, s):
    items = side_ordered(inv, s)
    out = [f"{SIDE_NAME[s]}: ["]
    for i, (_, inst) in enumerate(items):
        esc = inst.replace("[", "\\\\[").replace("]", "\\\\]")
        comma = "," if i < len(items) - 1 else ""
        out.append(f'  "{esc}"{comma}')
    out.append("]")
    return "\n".join(out)


# Corner-aware std-cell liberty map for OpenROAD STA. Pad cells are blackboxed
# via PAD_VERILOG_MODELS (not behavioral sky130_ef_io.v in VERILOG_FILES) so
# Yosys/OpenROAD keep ef_io composites as single LEF instances; listing pad
# .lib here makes Yosys liberty blackboxes that omit pg_pin ports. PAD_LIBS is
# cleared so LibreLane 3.0.x does not pass corner-key dict entries to OpenROAD.
_SCL_LIB = "pdk_dir::libs.ref/sky130_fd_sc_hd/lib/sky130_fd_sc_hd__{}.lib"


def _verilog_files_block():
    # Blackboxes first (LEF-accurate port lists), then design RTL. Clear
    # PAD_VERILOG_MODELS so the PDK sky130_ef_io.v stubs (e.g. 4-pin connect)
    # do not override or clash with our blackboxes.
    return "\n".join(
        [
            "VERILOG_FILES:",
            "- dir::../../verilog/rtl/pad_ef_io_blackboxes.v",
            "- dir::../../verilog/rtl/por_reset_blackboxes.v",
            "- dir::../../verilog/rtl/double_wide_chip_io.v",
            "",
            "PAD_VERILOG_MODELS: []",
        ]
    )


def _ef_io_pad_modules(inv):
    mods = {GPIO_MASTER, SLICE_MASTER}
    for side in "WENS":
        for c in inv["clp"][side]:
            mods.add(c.master)
    return sorted(mods)


def gen_por_reset_blackboxes_v():
    """Blackboxes for POR / reset macros + the xres4v2 pad cell."""
    return f"""// AUTO-GENERATED by scripts/extract_openframe_pads.py -- do not edit by hand.
// Blackboxes for simple_por, xres_buf, constant_block, and sky130_fd_io__top_xres4v2.

`default_nettype none

module simple_por (
`ifdef USE_POWER_PINS
    inout vdd3v3,
    inout vdd1v8,
    inout vss3v3,
    inout vss1v8,
`endif
    output porb_h,
    output porb_l,
    output por_l
);
endmodule

module constant_block (
`ifdef USE_POWER_PINS
    inout vccd,
    inout vssd,
`endif
    output one,
    output zero
);
endmodule

module xres_buf (
`ifdef USE_POWER_PINS
    inout VPWR,
    inout LVPWR,
    inout LVGND,
    inout VGND,
`endif
    input  A,
    output X
);
endmodule

module {XRES_MASTER} (
    XRES_H_N, AMUXBUS_A, AMUXBUS_B, PAD, DISABLE_PULLUP_H, ENABLE_H,
    EN_VDDIO_SIG_H, INP_SEL_H, FILT_IN_H, PULLUP_H, ENABLE_VDDIO,
    PAD_A_ESD_H, TIE_HI_ESD, TIE_LO_ESD, TIE_WEAK_HI_H,
    VCCD, VCCHIB, VDDA, VDDIO, VDDIO_Q, VSSA, VSSD, VSSIO, VSSIO_Q, VSWITCH
);
  output XRES_H_N;
  inout  AMUXBUS_A, AMUXBUS_B, PAD, PULLUP_H, PAD_A_ESD_H, TIE_WEAK_HI_H;
  input  DISABLE_PULLUP_H, ENABLE_H, EN_VDDIO_SIG_H, INP_SEL_H, FILT_IN_H, ENABLE_VDDIO;
  output TIE_HI_ESD, TIE_LO_ESD;
  inout  VCCD, VCCHIB, VDDA, VDDIO, VDDIO_Q, VSSA, VSSD, VSSIO, VSSIO_Q, VSWITCH;
endmodule

`default_nettype wire
"""


def _parse_ef_io_module_ports(ef_io_v, module_name):
    with open(ef_io_v) as f:
        text = f.read()
    m = re.search(
        rf"module\s+{re.escape(module_name)}\s*\((.*?)\)\s*;",
        text,
        re.DOTALL,
    )
    if not m:
        raise KeyError(f"{module_name} not found in {ef_io_v}")
    return [p.strip() for p in re.split(r"[,\n]", m.group(1)) if p.strip()]


def _parse_ef_io_module_port_widths(ef_io_v, module_name):
    """Return port -> bus range (e.g. '[2:0]') from sky130_ef_io.v body declarations."""
    with open(ef_io_v) as f:
        text = f.read()
    m = re.search(
        rf"module\s+{re.escape(module_name)}\s*\(.*?\)\s*;\s*(.*?)\nendmodule",
        text,
        re.DOTALL,
    )
    if not m:
        raise KeyError(f"{module_name} body not found in {ef_io_v}")
    widths = {}
    for line in m.group(1).splitlines():
        line = line.split("//")[0].strip()
        decl = re.match(
            r"(?:input|output|inout)\s+((?:\[[^\]]+\]\s*)?)([A-Za-z0-9_,\s]+)\s*;",
            line,
        )
        if not decl:
            continue
        bus = decl.group(1).strip()
        for port in decl.group(2).split(","):
            port = port.strip()
            if port:
                widths[port] = bus
    return widths


# LEF pin order for cells whose sky130_ef_io.v stub is incomplete (connect has
# only 4 ports in verilog but 12 in LEF). Prefer LEF so PnR + abstract LVS match.
_LEF_PIN_OVERRIDES = {
    # No VDDA/VSSA: this is the cell that cuts them. Not in sky130_ef_io.v.
    DISCONNECT_MASTER: [
        "AMUXBUS_A", "AMUXBUS_B", "VSWITCH", "VDDIO_Q",
        "VCCHIB", "VDDIO", "VCCD", "VSSIO", "VSSD", "VSSIO_Q",
    ],
    "sky130_ef_io__connect_vcchib_vccd_and_vswitch_vddio_slice_20um": [
        "AMUXBUS_A", "AMUXBUS_B", "VSSA", "VDDA", "VSWITCH", "VDDIO_Q",
        "VCCHIB", "VDDIO", "VCCD", "VSSIO", "VSSD", "VSSIO_Q",
    ],
    "sky130_ef_io__com_bus_slice_1um": [
        "AMUXBUS_A", "AMUXBUS_B", "VSSA", "VDDA", "VSWITCH", "VDDIO_Q",
        "VCCHIB", "VDDIO", "VCCD", "VSSIO", "VSSD", "VSSIO_Q",
    ],
    "sky130_ef_io__com_bus_slice_5um": [
        "AMUXBUS_A", "AMUXBUS_B", "VSSA", "VDDA", "VSWITCH", "VDDIO_Q",
        "VCCHIB", "VDDIO", "VCCD", "VSSIO", "VSSD", "VSSIO_Q",
    ],
    "sky130_ef_io__com_bus_slice_10um": [
        "AMUXBUS_A", "AMUXBUS_B", "VSSA", "VDDA", "VSWITCH", "VDDIO_Q",
        "VCCHIB", "VDDIO", "VCCD", "VSSIO", "VSSD", "VSSIO_Q",
    ],
    "sky130_ef_io__com_bus_slice_20um": [
        "AMUXBUS_A", "AMUXBUS_B", "VSSA", "VDDA", "VSWITCH", "VDDIO_Q",
        "VCCHIB", "VDDIO", "VCCD", "VSSIO", "VSSD", "VSSIO_Q",
    ],
    "sky130_ef_io__corner_pad": [
        "AMUXBUS_A", "AMUXBUS_B", "VSSA", "VDDA", "VSWITCH", "VDDIO_Q",
        "VCCHIB", "VDDIO", "VCCD", "VSSIO", "VSSD", "VSSIO_Q",
    ],
}


def gen_pad_ef_io_blackboxes_v(inv, ef_io_v=DEFAULT_EF_IO_V):
    lines = [
        "// AUTO-GENERATED by scripts/extract_openframe_pads.py -- do not edit by hand.",
        "// Empty ef_io composite-pad blackboxes for Yosys/OpenROAD (-lib read).",
        "// Ports from sky130_ef_io.v, with LEF overrides where the verilog stub is short.",
        "",
        "`default_nettype none",
        "",
    ]
    modules = set(_ef_io_pad_modules(inv)) | set(_LEF_PIN_OVERRIDES)
    for module in sorted(modules):
        if module in _LEF_PIN_OVERRIDES:
            ports = _LEF_PIN_OVERRIDES[module]
            widths = {}
        else:
            ports = _parse_ef_io_module_ports(ef_io_v, module)
            widths = _parse_ef_io_module_port_widths(ef_io_v, module)
        port_csv = ", ".join(ports)
        lines.append(f"module {module} ({port_csv});")
        for port in ports:
            bus = widths.get(port, "")
            if bus:
                lines.append(f"  inout {bus} {port};")
            else:
                lines.append(f"  inout {port};")
        lines.append("endmodule")
        lines.append("")
    lines.append("`default_nettype wire")
    lines.append("")
    return "\n".join(lines)


def emit_owire():
    """CF_owire_id between the wrapper's GPIO 0 controls and the pad.

    The wrapper pin list is the openframe set. mask_rev stays the only id
    port: user_id_programming drives it, and this block taps the same net.
    """
    lines = [
        "    // GPIO 0 pad controls pass through CF_owire_id. Wrapper pins are",
        "    // unchanged from the openframe (mask_rev is the only id port).",
        "    // analog_io[0] and analog_noesd_io[0] stay on the pad. The default",
        "    // cell shorts each user pin to its pad pin; the tapeout GDS swap",
        "    // replaces those shorts with the reset mux.",
        "    (* keep *) CF_owire_id CF_owire_id (",
        "`ifdef USE_POWER_PINS",
        "        .VPWR(vccd),",
        "        .VGND(vssd),",
        "`endif",
        "        .chip_reset_n(resetb_l),",
        "        .mask_rev(mask_rev),",
        "        .gpio_in_pin(gpio_in[0]),",
    ]
    for sig in OWIRE_PAD_CTRLS:
        lines.append(f"        .{sig}_user({sig}[0]),")
        lines.append(f"        .{sig}_pin({sig}_owire),")
    lines[-1] = lines[-1].rstrip(",")
    lines.append("    );")
    return "\n".join(lines) + "\n"


def _routing_obstructions_yaml(inv):
    """Pad-ring OBS with west (POR), south (reset, user-id) and east
    (CF_owire_id) windows cut for DRT.

    The reset / POR cluster, the user-id programming block, and CF_owire_id
    are routed by TritonRoute rather than marked SPECIAL, so the full-ring
    obstruction is split on the west, south, and east edges. The south edge
    has two gaps: the xres column, and the user_id_programming block plus
    its mask_rev bus. The east gap is the bay below GPIO 0.
    """
    d = ROUTE_OBS_DEPTH_UM
    sx0, sx1 = RESET_ROUTE_WINDOW_S_UM
    ux0, ux1 = UID_ROUTE_WINDOW_S_UM
    wy0, wy1 = POR_ROUTE_WINDOW_W_UM
    ey0, ey1 = OWIRE_ROUTE_WINDOW_E_UM
    dw = "expr::$DIE_AREA[2]"
    dh = "expr::$DIE_AREA[3]"
    lines = ["ROUTING_OBSTRUCTIONS:"]
    for L in ROUTE_OBS_LAYERS:      # West edge, split around the POR window
        lines.append(f"- [{L}, 0, 0, {d}, {wy0}]")
        lines.append(f'- [{L}, 0, {wy1}, {d}, "{dh}"]')
    for L in ROUTE_OBS_LAYERS:      # East edge, split around CF_owire_id
        lines.append(f'- [{L}, "expr::$DIE_AREA[2] - {d}", 0, "{dw}", {ey0}]')
        lines.append(f'- [{L}, "expr::$DIE_AREA[2] - {d}", {ey1}, "{dw}", "{dh}"]')
    for L in ROUTE_OBS_LAYERS:      # South edge: reset window, then user-id window
        lines.append(f"- [{L}, 0, 0, {sx0}, {d}]")
        lines.append(f"- [{L}, {sx1}, 0, {ux0:.3f}, {d}]")
        lines.append(f'- [{L}, {ux1:.3f}, 0, "{dw}", {d}]')
    for L in ROUTE_OBS_LAYERS:      # North edge, full width
        lines.append(f'- [{L}, 0, "expr::$DIE_AREA[3] - {d}", "{dw}", "{dh}"]')
    lines.extend(_pad_obstruction_lines(inv))
    # NOTE: _pad_pin_notch_lines() (walling the *whole* pin-tip strip on met2,
    # notched per pin) shorts DRT (72 shorts) -- the strip carries the dense 25-pin
    # fan-out. Use the minimal DM[0]-only version instead.
    lines.extend(_pad_dm0_wall_lines(inv))
    lines.extend(_pad_enable_inp_wall_lines(inv))
    lines.extend(_xres_const_obstruction_lines())
    lines.extend(_user_area_keepout_lines(inv))
    return "\n".join(lines)


# User-area keep-out. The empty wrapper's LEF has no obstructions, so without
# these TritonRoute treats the whole user area as free and jogs padframe nets
# along the inside of the wrapper edge. With a hardened user design swapped in,
# that metal shorts to the user's own edge routing (seen: a pad tie_hi landing on
# a user strap 0.3um inside the east edge). Block met1..met5 over the wrapper,
# except an opening around each pin the router must reach. Signal pins sit
# PIN_DEPTH_UM deep inside the edge; the opening keeps one layer spacing on
# either side so the router can land on the pin. POR pins and power ports are
# not routed (SPECIAL), so they get no opening.
#
# There is no wider opening at the east constant_blocks any more. Each one sits
# 0.855 um in front of its two loopback pins, and while its LEF showed met2 and
# met3 as solid blocks the router could only reach those pins by jogging inside
# the user area. lef/constant_block.lef now carries the block's real met2/met3
# (scripts/exact_macro_obs.py), which leaves a straight lane to each pin.
KEEPOUT_LAYERS = ("met1", "met2", "met3", "met4", "met5")
KEEPOUT_SPACING_UM = {"met1": 0.14, "met2": 0.14, "met3": 0.3, "met4": 0.3, "met5": 1.6}


def _user_area_keepout_lines(inv):
    """Routing obstructions over the user area, open only at routed wrapper pins."""
    pins, WW, HH, OFF = _wrapper_pins(inv)
    um = 1000.0
    def inside(x1, y1, x2, y2):
        # how far the pin reaches into the wrapper from the edge it sits on
        return max(min(x2, WW) if x1 <= 0 else 0, WW - max(x1, 0) if x2 >= WW else 0,
                   min(y2, HH) if y1 <= 0 else 0, HH - max(y1, 0) if y2 >= HH else 0)

    depth = max(inside(*p[3:]) for p in pins) / um
    X0, Y0 = OFF / um, OFF / um
    X1, Y1 = (OFF + WW) / um, (OFF + HH) / um
    # openings: (side, layer) -> [(lo, hi)] along the edge, die coordinates
    opens = {}
    for name, _d, layer, x1, y1, x2, y2 in pins:
        if name in WRAPPER_POR_PINS_WEST:
            continue
        if x1 <= 0:
            side, lo, hi = "W", y1, y2
        elif x2 >= WW:
            side, lo, hi = "E", y1, y2
        elif y1 <= 0:
            side, lo, hi = "S", x1, x2
        else:
            side, lo, hi = "N", x1, x2
        sp = KEEPOUT_SPACING_UM[layer]
        opens.setdefault((side, layer), []).append(((lo + OFF) / um - sp, (hi + OFF) / um + sp))
    def gaps(span_lo, span_hi, holes):
        out, cur = [], span_lo
        for lo, hi in sorted(holes):
            if lo > cur:
                out.append((cur, lo))
            cur = max(cur, hi)
        if cur < span_hi:
            out.append((cur, span_hi))
        return out

    lines = [f"# User-area keep-out (open only at routed wrapper pins); band depth {depth:.3f} um."]
    for L in KEEPOUT_LAYERS:
        lines.append(f"- [{L}, {X0 + depth:.3f}, {Y0 + depth:.3f}, {X1 - depth:.3f}, {Y1 - depth:.3f}]")
        for side in "WESN":
            if side in "WE":
                x_lo, x_hi = (X0, X0 + depth) if side == "W" else (X1 - depth, X1)
                for lo, hi in gaps(Y0, Y1, opens.get((side, L), [])):
                    lines.append(f"- [{L}, {x_lo:.3f}, {lo:.3f}, {x_hi:.3f}, {hi:.3f}]")
            else:
                y_lo, y_hi = (Y0, Y0 + depth) if side == "S" else (Y1 - depth, Y1)
                for lo, hi in gaps(X0, X1, opens.get((side, L), [])):
                    lines.append(f"- [{L}, {lo:.3f}, {y_lo:.3f}, {hi:.3f}, {y_hi:.3f}]")
    return lines


def _xres_const_obstruction_lines():
    """Block DRT out of the xres constant_block footprint.

    The constant_block LEF met2 OBS only covers local x<=11.8 of its 14um SIZE,
    leaving a ~2.2um met2-open strip inside the placed macro. With resetb_h routed
    (not abut), DRT crammed its route + met2/met3 vias into that strip against the
    block body, producing same-net m2.2 notches + a via2.2. The block's own outputs
    (one=abut/SPECIAL, zero=unconnected) are never DRT-routed, so we can safely wall
    the whole placed footprint on met2/met3 and force resetb_h to route cleanly
    around the block.
    """
    x0 = CONSTANT_LOCATION_UM[0]
    y0 = CONSTANT_LOCATION_UM[1] - CONST_BLOCK_OUTWARD_SHIFT_UM
    x1, y1 = x0 + 14.0, y0 + 13.0  # LEF SIZE 14x13, orientation S keeps dims
    lines = ["# xres constant_block footprint: keep DRT out (resetb_h routes around)."]
    for L in ("met2", "met3"):
        lines.append(f"- [{L}, {x0:.3f}, {y0:.3f}, {x1:.3f}, {y1:.3f}]")
    return lines


def _pad_dm0_wall_lines(inv):
    """met2 walls flanking each gpio pad's DM[0] pin, in the deep pin-tip band.

    All the m2.2 near-misses are the DM[0] met2 tip stub. Wall the two small gaps
    on either side of DM[0]'s notch (deep band only) so the DM[0] route drops
    straight down through the notch instead of grazing the pad met2 to 0.09um. The
    rest of the strip (and the shallower fan-out region) stays open.
    """
    d0 = DM0_WALL_D0_UM
    d1 = PIN_STRIP_DEPTH_UM
    lines = ["# Per-pad DM[0] flank walls (deep pin-tip band) to clear m2.2 at DM[0]."]
    for s in "WENS":
        nhw = DM0_NOTCH_HALF_BY_SIDE.get(s, PIN_NOTCH_HALF_UM)
        for o in inv["sig"][s]:
            dm0 = along_of(s, o.lo, GPIO_PAD_WIDTH_UM, DM0_CX_UM)
            # two flank walls, notch [dm0-nhw, dm0+nhw] left open
            for wlo, whi in ((dm0 - DM0_WALL_LEFT_UM, dm0 - nhw),
                             (dm0 + nhw, dm0 + DM0_WALL_RIGHT_UM)):
                if s == "S":
                    lines.append(f"- [met2, {wlo:.3f}, {d0}, {whi:.3f}, {d1}]")
                elif s == "N":
                    lines.append(f'- [met2, {wlo:.3f}, "expr::$DIE_AREA[3] - {d1}", {whi:.3f}, "expr::$DIE_AREA[3] - {d0}"]')
                elif s == "W":
                    lines.append(f"- [met2, {d0}, {wlo:.3f}, {d1}, {whi:.3f}]")
                else:  # E
                    lines.append(f'- [met2, "expr::$DIE_AREA[2] - {d1}", {wlo:.3f}, "expr::$DIE_AREA[2] - {d0}", {whi:.3f}]')
    return lines


def _pad_enable_inp_wall_lines(inv):
    """met2 wall over the ENABLE_INP_H pocket of each gpio pad (see ENINP_*)."""
    d0, d1 = ENINP_WALL_DEPTH_UM
    lines = ["# Per-pad ENABLE_INP_H pocket walls (keep routes off the pad-internal chamfer)."]
    for s in "WENS":
        for o in inv["sig"][s]:
            # The wall runs from the pin's high-local-x edge on past the pad's
            # internal wire, i.e. towards higher local x.
            a = along_of(s, o.lo, GPIO_PAD_WIDTH_UM, ENINP_CX_UM + ENINP_PIN_HALF_UM)
            b = along_of(s, o.lo, GPIO_PAD_WIDTH_UM,
                         ENINP_CX_UM + ENINP_PIN_HALF_UM + ENINP_WALL_SPAN_UM)
            wlo, whi = min(a, b), max(a, b)
            if s == "S":
                lines.append(f"- [met2, {wlo:.3f}, {d0}, {whi:.3f}, {d1}]")
            elif s == "N":
                lines.append(f'- [met2, {wlo:.3f}, "expr::$DIE_AREA[3] - {d1}", {whi:.3f}, "expr::$DIE_AREA[3] - {d0}"]')
            elif s == "W":
                lines.append(f"- [met2, {d0}, {wlo:.3f}, {d1}, {whi:.3f}]")
            else:  # E
                lines.append(f'- [met2, "expr::$DIE_AREA[2] - {d1}", {wlo:.3f}, "expr::$DIE_AREA[2] - {d0}", {whi:.3f}]')
    return lines


def _pad_pin_notch_lines(inv):
    """met2 walls over each gpio pad's pin-tip strip, notched at every pin.

    Extends the pad OBS over the exposed pin protrusion (depth ROUTE_OBS_DEPTH_UM
    -> PIN_STRIP_DEPTH_UM) on met2 only, leaving a PIN_NOTCH_HALF_UM notch at each
    core-facing pin so DRT drops straight down onto it. The walls between notches
    stop adjacent nets' met2 from crowding to <0.14um (the m2.2 near-misses).
    """
    d0 = ROUTE_OBS_DEPTH_UM
    d1 = PIN_STRIP_DEPTH_UM
    nhw = PIN_NOTCH_HALF_UM
    half = GPIO_PAD_WIDTH_UM / 2.0 + PAD_OBS_MARGIN_UM
    lines = ["# Per-pad pin-strip met2 walls, notched at each pin (fix m2.2 at DM[0])."]
    for s in "WENS":
        for o in inv["sig"][s]:
            c = o.lo + GPIO_PAD_WIDTH_UM / 2.0
            # notch intervals (merged) in along-edge coords, within [c-half, c+half].
            centers = sorted(along_of(s, o.lo, GPIO_PAD_WIDTH_UM, cx)
                             for cx in GPIO_PIN_CX_UM)
            notches = []
            for ct in centers:
                lo, hi = ct - nhw, ct + nhw
                if notches and lo <= notches[-1][1]:
                    notches[-1][1] = max(notches[-1][1], hi)
                else:
                    notches.append([lo, hi])
            # walls = [c-half, c+half] minus the notch openings
            walls = []
            cur = c - half
            for lo, hi in notches:
                if lo > cur:
                    walls.append((cur, lo))
                cur = max(cur, hi)
            if cur < c + half:
                walls.append((cur, c + half))
            for wlo, whi in walls:
                if whi - wlo < 0.03:
                    continue
                if s == "S":
                    lines.append(f"- [met2, {wlo:.3f}, {d0}, {whi:.3f}, {d1}]")
                elif s == "N":
                    lines.append(f'- [met2, {wlo:.3f}, "expr::$DIE_AREA[3] - {d1}", {whi:.3f}, "expr::$DIE_AREA[3] - {d0}"]')
                elif s == "W":
                    lines.append(f"- [met2, {d0}, {wlo:.3f}, {d1}, {whi:.3f}]")
                else:  # E
                    lines.append(f'- [met2, "expr::$DIE_AREA[2] - {d1}", {wlo:.3f}, "expr::$DIE_AREA[2] - {d0}", {whi:.3f}]')
    return lines


def _pad_footprints(inv):
    """(side, along-edge center, pad width, kind) for every real pad in the ring.

    kind is 'gpio', 'clamp', or 'reset' -- clamp footprints omit met3 from the
    per-pad OBS so the core-facing power stubs stay reachable for special straps.
    """
    pads = []
    for s in "WENS":
        for o in inv["sig"][s]:
            pads.append((s, o.lo + PAD_WIDTH_GPIO_UM / 2.0, PAD_WIDTH_GPIO_UM, "gpio"))
        for c in inv["clp"][s]:
            pads.append((s, c.lo + PAD_WIDTH_CLAMP_UM / 2.0, PAD_WIDTH_CLAMP_UM, "clamp"))
    rst = inv.get("reset")
    if rst:
        pads.append((rst["side"], rst["lo"] + PAD_WIDTH_RESET_UM / 2.0,
                     PAD_WIDTH_RESET_UM, "reset"))
    return pads


def _pad_obstruction_lines(inv):
    """OBS boxes over each pad footprint (all metal layers) to keep DRT from
    routing under pads through the reset/POR windows.

    Clamp pads skip met3: their core-facing domain pins are wide met3 stubs that
    Padframe.BridgePowerPads straps into the wrapper; walling met3 over those
    stubs would only fight the special straps / later manual PDN.
    """
    d = ROUTE_OBS_DEPTH_UM
    m = PAD_OBS_MARGIN_UM
    dw = "expr::$DIE_AREA[2]"
    dh = "expr::$DIE_AREA[3]"
    lines = ["# Per-pad OBS: block routing under the pads in the reset/POR windows."]
    for s, c, w, kind in _pad_footprints(inv):
        lo = c - w / 2.0 - m
        hi = c + w / 2.0 + m
        layers = tuple(L for L in ROUTE_OBS_LAYERS if not (kind == "clamp" and L == "met3"))
        for L in layers:
            if s == "S":
                lines.append(f"- [{L}, {lo:.3f}, 0, {hi:.3f}, {d}]")
            elif s == "N":
                lines.append(f'- [{L}, {lo:.3f}, "expr::$DIE_AREA[3] - {d}", {hi:.3f}, "{dh}"]')
            elif s == "W":
                lines.append(f"- [{L}, 0, {lo:.3f}, {d}, {hi:.3f}]")
            else:  # E
                lines.append(f'- [{L}, "expr::$DIE_AREA[2] - {d}", {lo:.3f}, "{dw}", {hi:.3f}]')
    return lines


# Per-instance placement nudges (um) to clear localized detailed-routing DRCs.
# The E const block sits in a narrow channel (west edge ~1.7um off the wrapper,
# east side against the pad ring / east routing obstruction), so it can only be
# nudged along the edge (Y). gpio_e[13] otherwise leaves a single met3 short at
# its south edge against its own pad's gpio_in_h[27] fanout; shift it north.
CONST_BLOCK_NUDGE_UM = {
    "gpio_e[13].const_val": (0.0, 6.0),
}


def _gpio_const_block_instances(inv):
    """YAML instance entries for the 63 per-gpio constant_block placements.

    Placed exactly like the caravel openframe (each just inside the pad ring at
    its pad, extended metal reaching inward toward the wrapper), transformed to
    the double-wide ring (east +HALF, north/south duplicated, mid-seam
    synthesized). Instance names match the RTL generate blocks: gpio_<s>[i].const_val.
    A few instances carry a small along-edge nudge (CONST_BLOCK_NUDGE_UM) to
    clear localized detailed-routing DRCs. The blocks' own metal has to stay
    clear of the wrapper pins, which reach 2 um outside the user area:
    scripts/check_const_block_pins.py (run by `make pads`) checks that.
    """
    lines = []
    for s in "WENS":
        ux, uy = SIDE_OUTWARD[s]
        fx, fy = SIDE_FINE_ADJUST_UM[s]
        ox = ux * CONST_BLOCK_OUTWARD_SHIFT_UM + fx
        oy = uy * CONST_BLOCK_OUTWARD_SHIFT_UM + fy
        for o in inv["sig"][s]:
            name = o.inst.replace("].u", "].const_val")
            cb = o.cb
            dx, dy = CONST_BLOCK_NUDGE_UM.get(name, (0.0, 0.0))
            llx = cb["llx"] + ox + dx
            lly = cb["lly"] + oy + dy
            lines.append(f"      {name}:")
            lines.append(f"        location: [{llx:.3f}, {lly:.3f}]")
            lines.append(f"        orientation: {SIDE_CONST_ORIENT[s]}")
    return "\n".join(lines)


def gen_config_yaml(inv):
    pad_blocks = "\n".join(_yaml_pad_block(inv, s) for s in "SENW")
    routing_obs = _routing_obstructions_yaml(inv)
    gpio_const_insts = _gpio_const_block_instances(inv)
    return f"""# AUTO-GENERATED by scripts/extract_openframe_pads.py -- do not edit by hand.
# Double-wide openframe padframe, LibreLane 3 Chip flow (sky130-fabulous-testchip style).
meta:
  version: 3
  flow: Chip
  substituting_steps:

    # Magic reports some overlaps which can be ignored
    Checker.IllegalOverlap: null

    # GPIO 0's pad-facing buses are aliases (bit 0 is the CF_owire_id
    # pin). A genvar ternary is rejected by Verilator 5, and a
    # concatenation select is rejected by Yosys, so the alias is an
    # assign and this checker is off.
    Checker.NetlistAssignStatements: null

    # Disable KLayout DRC
    #KLayout.DRC: null
    #Checker.KLayoutDRC: null

    # Disable magic DRC
    Magic.DRC: null
    Checker.MagicDRC: null
    KLayout.DRC: null
    Checker.KLayoutDRC: null
    KLayout.XOR: null
    Checker.XOR: null
    Netgen.LVS: null
    Checker.LVS: null

    # Disable KLayout antenna check
    #KLayout.Antenna: null
    #Checker.KLayoutAntenna: null

    # Disable KLayout density check
    #KLayout.Density: null
    #Checker.KLayoutDensity: null

    # Save time
    #OpenROAD.IRDropReport: null
    #KLayout.XOR: null
    #Netgen.LVS: null
    #Checker.LVS: null

    # Disable chip finishing
    # KLayout.Antenna: null
    # Checker.KLayoutAntenna: null
    # KLayout.SealRing: null
    # KLayout.Filler: null
    # KLayout.Density: null
    # Checker.KLayoutDensity: null

    # Because of hierarchy
    Checker.YosysUnmappedCells: null

    # Macro-only padframe: wrapper fills the core, no std-cell rows / PDN rails.
    Odb.AddPDNObstructions: null
    OpenROAD.GeneratePDN: null
    Odb.RemovePDNObstructions: null
    Checker.PowerGridViolations: null
    OpenROAD.GlobalPlacementSkipIO: null
    OpenROAD.GlobalPlacement: null
    Odb.ManualGlobalPlacement: null
    OpenROAD.RepairDesignPostGPL: null
    OpenROAD.DetailedPlacement: null
    OpenROAD.CTS: null
    OpenROAD.ResizerTimingPostCTS: null
    OpenROAD.FillInsertion: null
    OpenROAD.IRDropReport: null
    OpenROAD.CheckAntennas*: null

    # resetb_h / resetb_l are routed by TritonRoute through the south obstruction
    # window (see ROUTING_OBSTRUCTIONS). The simple_por outputs por_l/porb_l/
    # porb_h sit on thin met3 pins ~113um from the wrapper that never get a
    # routing access point (DRT-0419 -> crash), and the xres tie/loopback nets
    # are pad-local, so Padframe.ResetSpecialNets marks them SPECIAL; DRT leaves
    # them alone. The POR outputs reach the wrapper through the simple_por GDS
    # collar; the xres nets are drawn by Padframe.XresLoops.
    -OpenROAD.GlobalRouting: Padframe.ResetSpecialNets
    # porb_h drives ENABLE_H / ENABLE_VDDA_H on every GPIO pad and ENABLE_H on
    # the reset pad, as in the openframe. Like the openframe, that fan-out is
    # hand-drawn rather than routed: a met1 loop around the user area at the
    # openframe offset, with a via1 + met2 stub to each enable pin and a tap on
    # the simple_por porb_h collar. Drawn before global routing so GRT and DRT
    # both see it as fixed metal.
    +Padframe.ResetSpecialNets: Padframe.PorbRing
    # The reset pad's tie-off and loopback nets (xres_vss_loop, xresloop,
    # xres_loopback_one) never leave the pad's core edge and get no router
    # access. The openframe draws them by hand; Padframe.XresLoops places the
    # same wiring relative to the pad.
    +Padframe.PorbRing: Padframe.XresLoops
    # Each clamped3 pad's middle core stub is the other rail of its clamp and
    # goes nowhere on its own. Padframe.ClampLinks joins the vccd<n> and
    # vssd<n> pads of a domain with two met5 straps in the pad-ring gap.
    +Padframe.XresLoops: Padframe.ClampLinks
    # user_id_programming sits in the pad ring with no power grid around it.
    # Padframe.UserIdPower draws the openframe's hookup from its met5 rails to
    # the ring's own vccd / vssd rails, so mask_rev is driven.
    +Padframe.ClampLinks: Padframe.UserIdPower
    +OpenROAD.GlobalRouting: Odb.InsertECODiodes
    # Power nets are SPECIAL (VDD_NETS/GND_NETS) so DRT will not bridge clamp
    # met3 stubs to the wrapper. Draw wide special met3 straps from each clamp
    # domain pin to the facing wrapper edge port before detailed routing -- the
    # power equivalent of the signal pad<->wrapper hop.
    +Odb.InsertECODiodes: Padframe.BridgePowerPads

    # After detailed routing, each gpio_dm0[i] route reaches its own DM[0] pad pin
    # (a short met2 tip stub) but stops 0.07-0.13um short of the pin metal, leaving
    # a *same-net* met2 gap that KLayout flags as m2.2. Bridge each with a small
    # same-net met2 patch (electrically a no-op; only gpio_dm0 metal is present
    # there) so the shapes merge and the gap disappears.
    +OpenROAD.DetailedRouting: Padframe.BridgeDM0
    # The router only touches the tip of each wrapper pin. As in the openframe,
    # the padframe carries its own metal over the whole pin footprint (2.0 um
    # outside the user area, 0.28 / 0.30 um inside), for signals and power.
    +Padframe.BridgeDM0: Padframe.WrapperPinLanding

DESIGN_NAME: double_wide_chip_io
{_verilog_files_block()}

SYNTH_HIERARCHY_MODE: keep

# Macro-only padframe: pads + placed wrapper macro, no std-cell logic to map.
SYNTH_ELABORATE_ONLY: true

RUN_CTS: false
RUN_TAP_ENDCAP_INSERTION: false
RUN_FILL_INSERTION: false
RUN_IRDROP_REPORT: false
RUN_ANTENNA_REPAIR: false
RUN_HEURISTIC_DIODE_INSERTION: false

PRIMARY_GDSII_STREAMOUT_TOOL: klayout

LINTER_DISABLE_WARNINGS:
- DECLFILENAME
- EOFNEWLINE
- PINCONNECTEMPTY
- PINMISSING
- UNUSEDSIGNAL

PAD_CFG: dir::pad_cfg.tcl

# PDK PAD_LEFS is only sky130_ef_io.lef; the openframe reset pad lives in
# sky130_fd_io.lef (sky130_fd_io__top_xres4v2).
EXTRA_LEFS:
- pdk_dir::libs.ref/sky130_fd_io/lef/sky130_fd_io.lef

# PDK PAD_GDS has the pads and the two connect slices but not the disconnect
# slice that cuts the analog rails; without it the cell is streamed out empty.
EXTRA_GDS:
- pdk_dir::libs.ref/sky130_fd_io/gds/sky130_ef_io__disconnect_vdda_slice_5um.gds

# Macro-only padframe (no std-cell rows); keep SCL global-connects off.
PDN_ENABLE_GLOBAL_CONNECTIONS: false

# PDK default omits clamped3 / vdda / vssa HVC clamps — without these their
# bond nets get no DEF PORT / GDS pin label and padframe LVS fails pin matching.
PAD_PLACE_IO_TERMINALS:
- sky130_ef_io__gpiov2_pad/PAD
- sky130_fd_io__top_xres4v2/PAD
- sky130_ef_io__vccd_lvc_clamped_pad/VCCD_PAD
- sky130_ef_io__vccd_lvc_clamped3_pad/VCCD_PAD
- sky130_ef_io__vssd_lvc_clamped_pad/VSSD_PAD
- sky130_ef_io__vssd_lvc_clamped3_pad/VSSD_PAD
- sky130_ef_io__vddio_hvc_clamped_pad/VDDIO_PAD
- sky130_ef_io__vssio_hvc_clamped_pad/VSSIO_PAD
- sky130_ef_io__vdda_hvc_clamped_pad/VDDA_PAD
- sky130_ef_io__vssa_hvc_clamped_pad/VSSA_PAD

{pad_blocks}

# No functional clock in the passive frame; provide SDCs for the STA steps.
PNR_SDC_FILE: dir::chip.sdc
SIGNOFF_SDC_FILE: dir::chip.sdc
FALLBACK_SDC: dir::chip.sdc

# Floorplan: double-wide die (2 x 3588 um) x (5188 um), height unchanged.
FP_SIZING: absolute
DIE_AREA: [0, 0, {DW_W_UM:.0f}, {DW_H_UM:.0f}]
CORE_AREA: [{WRAP_MARGIN_UM:.3f}, {WRAP_MARGIN_UM:.3f}, "expr::$DIE_AREA[2] - {WRAP_MARGIN_UM:.3f}", "expr::$DIE_AREA[3] - {WRAP_MARGIN_UM:.3f}"]

# Keep routing outside the pad ring. Pad cells (e.g. gpiov2) extend ~197.965 um
# from the die edge. Cut-in is 198.5 um: still far tighter than the 197.0 value
# that let the router into the pad interior (met2 spacing m2.2), but loose
# enough for west/east met3 IN_H pin-access vias near x≈199.18 — both a 199.7
# cut-in (met3 short) and a 199.0 cut-in (met3 spacing vs obstruction) flagged
# deferred DRT on gpio_in_h[3].
#
# Pad-ring OBS with windows cut on the west (POR) and south (reset, and the
# user-id programming block) so TritonRoute can wire resetb_*, porb_*, and
# mask_rev. East/north stay full-depth; see _routing_obstructions_yaml().
{routing_obs}

# Power / ground nets (preserved multi-domain). LibreLane 3 only accepts the
# plural VDD_NETS/GND_NETS; the singular VDD_NET/GND_NET keys abort the flow.
VDD_NETS: [vccd, vccd1, vccd2, vddio, vdda, vdda1, vdda2]
GND_NETS: [vssd, vssd1, vssd2, vssio, vssa, vssa1, vssa2]

# PDN is intentionally omitted from the padframe -- it will be drawn manually
# later. The OpenROAD.GeneratePDN / Odb.AddPDNObstructions steps are dropped in
# meta.substituting_steps above, so all PDN_* knobs and PDN_CFG are left unset.

IGNORE_DISCONNECTED_MODULES:
- sky130_fd_io__top_power_hvc_wpad
- sky130_fd_io__top_ground_hvc_wpad
- sky130_fd_io__top_power_lvc_wpad
- sky130_fd_io__top_ground_lvc_wpad
- open_source
- logo_dw_openframe
- user_id_textblock

# Multiple power pads share one domain net.
MAGIC_EXT_UNIQUE: notopports

# The double-wide user-area wrapper, placed centered in the die.
# Branding sits in left-half N/S pad-ring gaps; mid-seam holds extra GPIOs.
# POR sits in the west ring gap (fixed reharden coords).
MACROS:
  double_wide_openframe_project_wrapper:
    gds:
    - dir::../../build/wrapper/gds/double_wide_openframe_project_wrapper.gds
    lef:
    - dir::../../build/wrapper/lef/double_wide_openframe_project_wrapper.lef
    pnl:
    - dir::../../verilog/gl/double_wide_openframe_project_wrapper.v
    instances:
      user_project:
        location: [{WRAP_MARGIN_UM:.3f}, {WRAP_MARGIN_UM:.3f}]
        orientation: N

  # West-gap Mag drop-in (dw_openframe GDS); X locked, Y free.
  simple_por:
    gds:
    - dir::../../gds/simple_por.gds
    lef:
    - dir::../../lef/simple_por.lef
    instances:
      {POR_INST}:
        location: [{POR_LOCATION_UM[0]:.3f}, {POR_LOCATION_UM[1]:.3f}]
        orientation: {POR_ORIENT}

  # South-edge reset level shifter + constant one (openframe Mag places).
  xres_buf:
    gds:
    - dir::../../gds/xres_buf.gds
    lef:
    - dir::../../lef/xres_buf.lef
    instances:
      {XRES_BUF_INST}:
        location: [{XRES_BUF_LOCATION_UM[0] + XRES_BUF_NUDGE_UM[0]:.3f}, {XRES_BUF_LOCATION_UM[1] + XRES_BUF_NUDGE_UM[1]:.3f}]
        orientation: {XRES_BUF_ORIENT}

  constant_block:
    gds:
    - dir::../../gds/constant_block.gds
    lef:
    - dir::../../lef/constant_block.lef
    instances:
      {CONSTANT_INST}:
        location: [{CONSTANT_LOCATION_UM[0]:.3f}, {CONSTANT_LOCATION_UM[1] - CONST_BLOCK_OUTWARD_SHIFT_UM:.3f}]
        orientation: {CONSTANT_ORIENT}
{gpio_const_insts}

  # North left gap (pad cell ends ~2002, next starts ~2367).
  # Logo only (198.4 x 54), centered in the clear filler span with margin from both
  # pad cells; com_bus_slice filler underneath (artwork met4/met5 OBS).
  logo_dw_openframe:
    gds:
    - dir::../../ip/logo_dw_openframe/gds/logo_dw_openframe.gds.gz
    lef:
    - dir::../../ip/logo_dw_openframe/lef/logo_dw_openframe.lef
    vh:
    - dir::../../ip/logo_dw_openframe/vh/logo_dw_openframe.vh
    instances:
      logo_dw_openframe:
        location: [2085.300, 5095.200]
        orientation: N

  # Clean mid-south gap (~3742-3982), away from the reset pad / xres cluster and
  # the south reset routing window. open_source is 141.4 wide -> centered here.
  open_source:
    gds:
    - dir::../../ip/open_source/gds/open_source.gds.gz
    lef:
    - dir::../../ip/open_source/lef/open_source.lef
    vh:
    - dir::../../ip/open_source/vh/open_source.vh
    instances:
      open_source:
        location: [3791.300, 35.000]
        orientation: N

  # The single chip-id text block: eight alpha_0 digits, 173.75 x 51.72.
  # Same cell name as the OpenFrame harness. The slot is the south-west gap,
  # between the SW connect slice (ends x=220) and the first vssa clamp (starts
  # x=394). Origin is offset 3.28 in x, so location x = 220 + 3.28.
  user_id_textblock:
    gds:
    - dir::../../ip/user_id_textblock/gds/user_id_textblock.gds.gz
    lef:
    - dir::../../ip/user_id_textblock/lef/user_id_textblock.lef
    vh:
    - dir::../../ip/user_id_textblock/vh/user_id_textblock.vh
    instances:
      user_id_textblock:
        location: [223.280, 35.000]
        orientation: N

  # Same cell and offset from the south-east corner as openframe chip_io.
  # Sits in the right-hand pad-ring slot beside GPIO 0. mask_rev routes
  # through UID_ROUTE_WINDOW_S_UM up to the wrapper's south-edge pins.
  user_id_programming:
    gds:
    - dir::../../ip/user_id_programming/gds/user_id_programming.gds.gz
    lef:
    - dir::../../ip/user_id_programming/lef/user_id_programming.lef
    vh:
    - dir::../../ip/user_id_programming/vh/user_id_programming.vh
    instances:
      user_id_value:
        location: [{UID_PROG_X_UM:.3f}, {UID_PROG_Y_UM:.3f}]
        orientation: N

  # GPIO 0 electronic-id mux. West-edge pins face the core through the east
  # route window. The default GDS shorts each user control to its pad pin.
  # Tapeout replaces the cell by name
  # (run_shadow_fill.py --replace CF_owire_id=<gds>); the origin stays put.
  CF_owire_id:
    gds:
    - dir::../../ip/CF_owire_id/gds/CF_owire_id.gds.gz
    lef:
    - dir::../../ip/CF_owire_id/lef/CF_owire_id.lef
    vh:
    - dir::../../ip/CF_owire_id/vh/CF_owire_id.vh
    instances:
      CF_owire_id:
        location: [{OWIRE_X_UM:.3f}, {OWIRE_Y_UM:.3f}]
        orientation: N

GRT_ALLOW_CONGESTION: true
PL_TARGET_DENSITY_PCT: 40
"""


def openframe_pins():
    """Pin shapes of the caravel openframe wrapper, from its DEF.

    Returns a list of dicts: base name, bus index (None for scalars), side,
    layer, lo/hi along the edge and out/inn across it, all in nm, with lo/hi in
    openframe *chip* coordinates (the wrapper sits WRAP_MARGIN_UM inside the
    openframe die, as it does here). A shape the DEF lists twice (four GPIO 38
    pins are) is returned once.
    """
    if OPENFRAME_DEF["pins"] is not None:
        return OPENFRAME_DEF["pins"]
    text = open(OPENFRAME_DEF["path"]).read()
    body = text[text.index("\nPINS "):text.index("END PINS")]
    off = int(round(WRAP_MARGIN_UM * 1000))
    W, H = OF_WRAP_W_NM, OF_WRAP_H_NM
    pins = []
    for stmt in re.split(r"\n\s*- ", body)[1:]:
        name = stmt.split()[0]
        m = re.match(r"(\w+)\[(\d+)\]$", name)
        base, index = (m.group(1), int(m.group(2))) if m else (name, None)
        for b in re.finditer(
                r"\+ LAYER (\w+) \( (-?\d+) (-?\d+) \) \( (-?\d+) (-?\d+) \)"
                r"\s*\+ (?:PLACED|FIXED) \( (-?\d+) (-?\d+) \)", stmt):
            layer = b.group(1)
            x1, y1, x2, y2, px, py = (int(v) for v in b.groups()[1:])
            x1, x2, y1, y2 = px + x1, px + x2, py + y1, py + y2
            if x1 < 0:
                side, lo, hi, out, inn = "W", y1, y2, -x1, x2
            elif x2 > W:
                side, lo, hi, out, inn = "E", y1, y2, x2 - W, W - x1
            elif y1 < 0:
                side, lo, hi, out, inn = "S", x1, x2, -y1, y2
            elif y2 > H:
                side, lo, hi, out, inn = "N", x1, x2, y2 - H, H - y1
            else:
                raise RuntimeError(f"openframe pin {name} does not cross the boundary")
            pin = dict(base=base, index=index, side=side, layer=layer,
                       lo=lo + off, hi=hi + off, out=out, inn=inn)
            if pin not in pins:
                pins.append(pin)
    OPENFRAME_DEF["pins"] = pins
    return pins


def _wrapper_pins(inv):
    """Signal, loopback, POR and reset pins of the user-area wrapper template.

    Returns (pins, WW, HH, OFF): pins are (name, direction, layer, x1, y1, x2,
    y2) in wrapper-local DEF units (nm); WW/HH are the wrapper size and OFF its
    offset inside the die, also in nm. Shared by gen_pin_template_def (which
    writes them) and _user_area_keepout_lines (which keeps the padframe router
    out of the user area except where it has to reach these pins).

    Every GPIO pad's pins are the caravel openframe's: the pad copies an
    openframe pad (Signal.src), and each of that pad's wrapper pins is placed
    at the same offset from the pad, on the same layer, with the same width and
    the same reach either side of the boundary. Only the bus index changes.
    """
    UPM = 1000                       # DEF database units per micron
    GRID = 5                         # sky130 manufacturing grid (nm)

    def nm(um):
        return int(round(um * UPM))

    def snap(v):
        return int(round(v / GRID)) * GRID

    WW, HH = nm(WRAP_W_UM), nm(WRAP_H_UM)
    OFF = nm(WRAP_MARGIN_UM)          # wrapper origin offset inside the die
    HLAYER, VLAYER = "met3", "met2"

    _inout = set(GPIO_VEC_SIGS_INOUT)
    _wr_in = set(GPIO_VEC_SIGS_OUT) | set(GPIO_VEC_SIGS_LOOPBACK)   # wrapper INPUT

    def _pin_dir(sig):
        if sig in _inout:
            return "INOUT"
        if sig in _wr_in:
            return "INPUT"
        return "OUTPUT"

    per_pad = set(GPIO_PAD_PIN_ORDER) | set(GPIO_VEC_SIGS_LOOPBACK)
    of_sig = [p for p in openframe_pins() if p["base"] in per_pad]
    of_by_index = {}
    for p in of_sig:
        of_by_index.setdefault(p["index"], []).append(p)
    # openframe GPIO index of the pad at (side, coordinate): the one whose
    # gpio_in pin is on that side and nearest (pads are over 200 um apart).
    of_gpio_in = [p for p in of_sig if p["base"] == "gpio_in"]

    def of_index(src):
        side, coord = src
        best = min((p for p in of_gpio_in if p["side"] == side),
                   key=lambda p: abs((p["lo"] + p["hi"]) / 2 - nm(coord)))
        if abs((best["lo"] + best["hi"]) / 2 - nm(coord)) > 60000:
            raise RuntimeError(f"no openframe GPIO pins at {side} {coord}")
        return best["index"]

    pins = []   # (name, direction, layer, x1, y1, x2, y2)
    for s in "WENS":
        for o in inv["sig"][s]:
            shapes = of_by_index[of_index(o.src)]
            if {p["base"] for p in shapes} != per_pad or len(shapes) != len(per_pad):
                raise RuntimeError(f"openframe pad at {o.src} lacks some GPIO pins")
            delta = snap(nm(o.coord) - nm(o.src[1])) - OFF
            for p in shapes:
                if p["side"] != s:
                    raise RuntimeError(f"{p['base']}[{o.g}] is on another edge in the openframe")
                lo, hi = p["lo"] + delta, p["hi"] + delta
                if s == "S":
                    box = (lo, -p["out"], hi, p["inn"])
                elif s == "N":
                    box = (lo, HH - p["inn"], hi, HH + p["out"])
                elif s == "W":
                    box = (-p["out"], lo, p["inn"], hi)
                else:
                    box = (WW - p["inn"], lo, WW + p["out"], hi)
                pins.append((f"{p['base']}[{o.g}]", _pin_dir(p["base"]), p["layer"]) + box)

    # POR pins (west met3): openframe geometry, Y shifted with our POR place so
    # they abut the simple_por pin band. Order porb_h / por_l / porb_l.
    # -2 um outside the prBoundary, 0.3 um inside, 0.35 um along the edge.
    dy = POR_LOCATION_UM[1] - OF_POR_LOCATION_Y_UM
    for sig, y_of in zip(WRAPPER_POR_PINS_WEST, OF_WRAP_POR_Y_UM):
        y = snap(nm(y_of + dy))
        pins.append((
            sig, "INPUT", HLAYER,
            -POWER_PIN_OUT_NM, y - POR_PIN_HALF_NM,
            POR_PIN_IN_NM, y + POR_PIN_HALF_NM,
        ))

    # Reset pins (south met2): openframe X facing the south xres pad / xres_buf.
    # -2 um outside, 0.28 um inside, 0.28 um along the edge.
    for sig, x_of in zip(WRAPPER_RESET_PINS_SOUTH, OF_WRAP_RESET_X_UM):
        x = snap(nm(x_of))
        pins.append((
            sig, "INPUT", VLAYER,
            x - RESET_PIN_HALF_NM, -POWER_PIN_OUT_NM,
            x + RESET_PIN_HALF_NM, RESET_PIN_IN_NM,
        ))

    # mask_rev bus (south met2): the openframe packed bus, shifted with the
    # programming block so each pin keeps the same offset from the block origin.
    block_x = nm(UID_PROG_X_UM) - OFF
    dx0 = nm(MASK_REV_DX_UM)
    pitch = nm(MASK_REV_PITCH_UM)
    width = nm(MASK_REV_WIDTH_UM)
    for i in range(MASK_REV_COUNT):
        x1 = snap(block_x + dx0 + i * pitch)
        pins.append((
            f"mask_rev[{i}]", "INPUT", VLAYER,
            x1, -MASK_REV_PIN_OUT_NM,
            x1 + width, MASK_REV_PIN_IN_NM,
        ))

    return pins, WW, HH, OFF


def gen_pin_template_def(inv):
    """Emit a pins-only DEF template for the user-area wrapper.

    Each GPIO owns 17 pad signals (13 control outputs, 2 inputs, 2 analog
    inouts) plus 2 buffered-constant inputs (gpio_loopback_one/zero from its
    constant_block).  We pin every one of them on the die edge *directly facing*
    that GPIO's pad, clustered around the pad's along-edge coordinate.  Consumed via
    FP_DEF_TEMPLATE + Odb.ApplyDEFTemplate when hardening the wrapper, this
    replaces the pin-placement algorithm with exact, pad-aligned locations so
    the padframe's pad<->wrapper nets are short straight hops instead of long
    detours across a congested channel.

    N/S pins sit on a vertical routing layer (met2), E/W on the horizontal
    layer (met3): sky130 preferred directions are vertical for met2/met4 and
    horizontal for met3, so each edge's pins align with the axis the padframe
    router uses to reach them.
    """
    UPM = 1000                       # DEF database units per micron
    GRID = 5                         # sky130 manufacturing grid (nm)

    def nm(um):
        return int(round(um * UPM))

    def snap(v):
        return int(round(v / GRID)) * GRID

    pins, WW, HH, OFF = _wrapper_pins(inv)

    # Power / ground edge ports: one SPECIAL multi-PORT pin per rail. Each
    # clamp pad copies an openframe clamp (Clamp.src) and gets that clamp's
    # ports at the same offsets and widths, on the same nets. A clamped3 pad
    # has three: its own supply twice and, between them, the other rail of its
    # clamp. These coexist with the wrapper PDN ring pins
    # (FP_TEMPLATE_MATCH_MODE permissive); the edge ports are the padframe
    # landing sites.
    of_power = [p for p in openframe_pins() if p["base"] in CORE_RAILS]
    half_pad = nm(75.0) // 2          # clamp cells are 75 um along the edge
    power_ports = {rail: [] for rail in CORE_RAILS}  # rail -> [(x1,y1,x2,y2)]
    used = set()
    for s in "WENS":
        for c in inv["clp"][s]:
            src_side, src_coord = c.src
            centre = nm(src_coord)
            mine = [(i, p) for i, p in enumerate(of_power)
                    if p["side"] == src_side
                    and abs((p["lo"] + p["hi"]) // 2 - centre) <= half_pad]
            if c.pkg not in {p["base"] for _, p in mine}:
                raise RuntimeError(
                    f"openframe has no {c.pkg} port at its {src_side} clamp @ {src_coord}")
            delta = snap(nm(c.coord) - centre) - OFF
            for i, p in mine:
                used.add(i)
                if p["layer"] != POWER_PIN_LAYER or (p["out"], p["inn"]) != (
                        POWER_PIN_OUT_NM, POWER_PIN_IN_NM):
                    raise RuntimeError(f"unexpected openframe {p['base']} port shape")
                lo, hi = p["lo"] + delta, p["hi"] + delta
                if s == "S":
                    box = (lo, -p["out"], hi, p["inn"])
                elif s == "N":
                    box = (lo, HH - p["inn"], hi, HH + p["out"])
                elif s == "W":
                    box = (-p["out"], lo, p["inn"], hi)
                else:  # E
                    box = (WW - p["inn"], lo, WW + p["out"], hi)
                power_ports[p["base"]].append(box)
    if len(used) != len(of_power):
        raise RuntimeError(
            f"{len(of_power) - len(used)} openframe power ports belong to no clamp")

    for name, _direction, _layer, x1, y1, x2, y2 in pins:
        outside = min(x1, x2) < 0 or min(y1, y2) < 0 or max(x1, x2) > WW or max(y1, y2) > HH
        inside = max(x1, x2) > 0 and max(y1, y2) > 0 and min(x1, x2) < WW and min(y1, y2) < HH
        if not (outside and inside):
            raise RuntimeError(f"{name} pin does not cross the prBoundary: {(x1, y1, x2, y2)}")
    mask_pins = [p for p in pins if p[0].startswith("mask_rev[")]
    if len(mask_pins) != MASK_REV_COUNT:
        raise RuntimeError(f"expected {MASK_REV_COUNT} mask_rev pins, got {len(mask_pins)}")

    n_pins = len(pins) + sum(1 for r in CORE_RAILS if power_ports[r])
    out = [
        "VERSION 5.8 ;",
        'DIVIDERCHAR "/" ;',
        'BUSBITCHARS "[]" ;',
        "DESIGN double_wide_openframe_project_wrapper ;",
        f"UNITS DISTANCE MICRONS {UPM} ;",
        f"DIEAREA ( 0 0 ) ( {WW} {HH} ) ;",
        f"PINS {n_pins} ;",
    ]
    for name, direction, layer, x1, y1, x2, y2 in pins:
        out.append(f"- {name} + NET {name} + DIRECTION {direction} + USE SIGNAL")
        out.append(f"  + LAYER {layer} ( {x1} {y1} ) ( {x2} {y2} ) + PLACED ( 0 0 ) N ;")
    for rail in CORE_RAILS:
        ports = power_ports[rail]
        if not ports:
            continue
        use = "GROUND" if rail in GND_RAIL_NAMES else "POWER"
        out.append(f"- {rail} + NET {rail} + SPECIAL + DIRECTION INOUT + USE {use}")
        for i, (x1, y1, x2, y2) in enumerate(ports):
            end = " ;" if i == len(ports) - 1 else ""
            out.append("  + PORT")
            out.append(
                f"    + LAYER {POWER_PIN_LAYER} ( {x1} {y1} ) ( {x2} {y2} )"
                f" + PLACED ( 0 0 ) N{end}"
            )
    out.append("END PINS")
    out.append("END DESIGN")
    out.append("")
    return "\n".join(out)


def gen_summary(inv):
    n = inv["n_gpio"]
    gmap = []
    for s in "WENS":
        for o in inv["sig"][s]:
            bond = along_of(s, o.lo, PAD_WIDTH_GPIO_UM, BOND_CX_UM["gpio"])
            gmap.append(dict(g=o.g, side=s, domain=o.domain,
                             coord=round(bond, 3), inst=o.inst))
    gmap.sort(key=lambda d: d["g"])
    counts = {s: dict(gpio=len(inv["sig"][s]), clamp=len(inv["clp"][s])) for s in "WENS"}
    return dict(
        n_gpio=n,
        die_um=[DW_W_UM, DW_H_UM],
        counts_per_side=counts,
        pkg_counts=inv["pkg_counts"],
        gpio_index_map=gmap,
        reset=inv.get("reset"),
        por=dict(
            inst=POR_INST,
            location_um=list(POR_LOCATION_UM),
            orientation=POR_ORIENT,
        ),
    )


# --------------------------------------------------------------------------- #
def analyze(inv):
    print(f"n_gpio = {inv['n_gpio']}  die = {DW_W_UM} x {DW_H_UM} um")
    for s in "WENS":
        print(f"  {s}: gpio={len(inv['sig'][s])}  clamp={len(inv['clp'][s])}")
    print("  package nets:", inv["pkg_counts"])


def write(path, text):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    print(f"  wrote {path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mag", required=True)
    ap.add_argument("--out-tcl")
    ap.add_argument("--out-yaml")
    ap.add_argument("--out-json")
    ap.add_argument("--out-rtl")
    ap.add_argument("--out-wrapper")
    ap.add_argument("--out-defines")
    ap.add_argument("--out-config")
    ap.add_argument("--out-def-template")
    ap.add_argument("--out-pad-blackboxes")
    ap.add_argument("--out-por-reset-blackboxes")
    ap.add_argument(
        "--ef-io-v",
        default=DEFAULT_EF_IO_V,
        help="PDK sky130_ef_io.v (used to copy ef_io composite pad port lists)",
    )
    ap.add_argument(
        "--openframe-def",
        default=DEFAULT_OPENFRAME_DEF,
        help="caravel openframe_project_wrapper.def (the wrapper pins are copied from it)",
    )
    ap.add_argument("--analyze", action="store_true")
    args = ap.parse_args()
    OPENFRAME_DEF["path"] = args.openframe_def

    uses = parse_mag(args.mag)
    classify(uses)
    inv = build_inventory(uses)
    analyze(inv)

    if args.analyze:
        return 0
    if args.out_tcl:
        write(args.out_tcl, gen_pad_pos_tcl(inv))
    if args.out_yaml:
        write(args.out_yaml, gen_pad_lists_yaml(inv))
    if args.out_json:
        write(args.out_json, json.dumps(gen_summary(inv), indent=2))
    if args.out_rtl:
        write(args.out_rtl, gen_padframe_rtl(inv))
    if args.out_wrapper:
        write(args.out_wrapper, gen_wrapper_rtl(inv, empty=True))
    if args.out_config:
        write(args.out_config, gen_config_yaml(inv))
    if args.out_pad_blackboxes:
        write(args.out_pad_blackboxes, gen_pad_ef_io_blackboxes_v(inv, args.ef_io_v))
    if args.out_por_reset_blackboxes:
        write(args.out_por_reset_blackboxes, gen_por_reset_blackboxes_v())
    if args.out_def_template:
        write(args.out_def_template, gen_pin_template_def(inv))
    if args.out_defines:
        write(args.out_defines,
              "// AUTO-GENERATED\n"
              "`ifndef DW_DEFINES_VH\n`define DW_DEFINES_VH\n"
              f"`define DW_OPENFRAME_IO_PADS {inv['n_gpio']}\n"
              "`endif\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
