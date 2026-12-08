# -*- coding: utf-8 -*-
"""
@author: Luis Victor-Gallardo, Andrey Salazar-Vargas
"""



import multiprocessing as mp
import pandas as pd
import numpy as np
import os, os.path, sys, errno
import math, time
from copy import deepcopy
import random
# <<< MOVING YEAR / MASTER VARIABLE: shared constants
MASTER_NEUTRAL_VALUE = 1.0   # kept for reference; RAW master value is used (see Change 9)
_EMPTY_CELL = ('', '-', 'nan', 'NaN', 'None', 'n.a.')   # placeholders meaning 'not specified'
# <<< YES_OFF: the zeroing offset is read PER ROW from the 'Dep_Offset_Years'
# column of Interface_RDM.xlsx (see DEP_OFFSET_COL below). No global constant.
DEP_OFFSET_COL = 'Dep_Offset_Years'   # interface column holding the YES_OFF offset
# <<< RAMP_PLATEAU: optional per-row column. 'YES' inverts the year draw (u -> 1-u) so
# an EARLY target year pairs with a HIGH multiplier instead of a low one.
INVERT_YEAR_COL = 'Invert_Year_Draw'
# <<< EXP_PLATEAU: curvature of the "flat first, then dip" glide (see interpolation_exp_plateau).
# 1.0 == linear (identical to Ramp_Plateau); > 1 (e.g. 2-3) HOLDS near the baseline first
# then dips increasingly to the target (rounded shoulder at the top -- the shape wanted for
# the emission futures); < 1 gives the opposite (an early dip that eases in). Single tunable
# knob shared by every Exp_Plateau row. To SAMPLE curvature across futures instead of fixing
# it, that would need its own uncertainty row/hypercube dimension -- not done here.
EXP_PLATEAU_CURVATURE = 1.75
import re, linecache, gc, csv, scipy, shutil
from pyDOE import * # SOURCE: https://pypi.org/project/lhsmdu/. https://pythonhosted.org/pyDOE/randomized.html#latin-hypercube
import pyarrow
import pickle

# Save a copy of the original sys.path
original_sys_path = sys.path.copy()

# Get the path of the "workflow" folder
workflow_path = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
# Get the path of the current script's directory (for local imports)
_script_dir = os.path.dirname(os.path.abspath(__file__))

# Temporarily add "workflow" to sys.path
sys.path.append(workflow_path)

try:
    # Import the module
    import z_auxiliar_code as AUX
finally:
    # Restore the original sys.path
    sys.path = original_sys_path

# Import local dataset creators from the same directory
sys.path.insert(0, _script_dir)
import local_dataset_creator_0
import local_dataset_creator_f


############################################################################################################################################################################################################
#
#  Two-anchor (intermediate-year) trajectory support
#  -------------------------------------------------
#  The baseline pipeline pins a single LHS target at the final year and
#  interpolates baseline -> final. To also control an INTERMEDIATE year
#  (e.g. 2030 for livestock demand), set two per-row columns in the
#  Uncertainty_Table:
#
#      Intermediate_Year_of_Uncertainty   e.g. 2030   (per row, blank = off)
#      Intermediate_Value                  e.g. 12.5   (per row, fixed value)
#
#  When both are present (and Initial_Year < Intermediate_Year < final year),
#  the trajectory becomes piecewise:
#      baseline(Initial_Year) -> Intermediate_Value @ Intermediate_Year
#                             -> final_value         @ last_year_analysis
#  The intermediate value is a FIXED level read from the table (same across
#  futures); the final value remains the per-future LHS sample.
#
#  NOTE: each segment is interpolated LINEARLY (in multiplicative mode the
#  table values are treated as multipliers of the baseline at each anchor
#  year). The per-segment shape does NOT follow Logistic/Step/non-linear in
#  two-anchor mode; if you need shaped segments that is a later extension.
#  When the columns are absent/blank, the original single-anchor AUX.*
#  behavior is reproduced EXACTLY.
#
############################################################################################################################################################################################################


def _interp_two_anchor(time_list, value_list, mid_value, mid_year,
                       final_value, last_year, initial_year,
                       multiplicative=False):
    """Two-anchor trajectory.

    multiplicative=True  (e.g. Final_Value_Multiplicative on a Time_Series):
        Interpolate a MULTIPLIER through the anchors and apply it to the
        baseline at every year, so the baseline's time profile (shape) is
        preserved and the future hugs the future-0 curve, just scaled:
            multiplier = 1.0        at initial_year
                       = mid_value  at mid_year
                       = final_value at last_year   (linear between anchors)
            new[year]  = baseline[year] * multiplier[year]

    multiplicative=False (absolute targets):
        Straight segments in absolute space:
            baseline(initial_year) -> mid_value @ mid_year -> final_value @ last_year
    """
    new_values = list(value_list)

    if multiplicative:
        # Interpolate the multiplier through (initial_year,1) -> (mid_year,mid)
        # -> (last_year,final), then scale the baseline at each year.
        for i, yr in enumerate(time_list):
            if yr <= initial_year:
                mult = 1.0
            elif yr <= mid_year:
                frac = (yr - initial_year) / float(mid_year - initial_year)
                mult = 1.0 + frac * (float(mid_value) - 1.0)
            else:
                frac = (yr - mid_year) / float(last_year - mid_year)
                mult = float(mid_value) + frac * (float(final_value) - float(mid_value))
            new_values[i] = float(value_list[i]) * mult
        return new_values

    # ---- absolute mode: straight segments between absolute targets ----
    try:
        base_idx = time_list.index(initial_year)
    except ValueError:
        base_idx = 0
    base_val = float(value_list[base_idx])
    for i, yr in enumerate(time_list):
        if yr <= initial_year:
            continue
        elif yr <= mid_year:
            frac = (yr - initial_year) / float(mid_year - initial_year)
            new_values[i] = base_val + frac * (float(mid_value) - base_val)
        else:
            frac = (yr - mid_year) / float(last_year - mid_year)
            new_values[i] = float(mid_value) + frac * (float(final_value) - float(mid_value))
    return new_values


def dispatch_interpolation(Math_Type, Explored_Parameter_of_X,
                           time_list, value_list, final_value,
                           last_year, initial_year,
                           intermediate_year=None, intermediate_value=None,
                           reference_initial_year=None):
    """Single point that chooses the trajectory interpolation.

    If a valid intermediate (year, value) pair is supplied and lies strictly
    between initial_year and last_year, build a two-anchor piecewise path.
    Otherwise reproduce the original single-anchor AUX.* dispatch exactly.
    """
    # <<< VALUE_AT_INITIAL_YEAR: the flexed target is anchored to the (possibly
    # moving) Initial_Year_of_Uncertainty, NOT the last model year. `initial_year`
    # carries the per-future SAMPLED onset (Y); `reference_initial_year` carries the
    # FIXED Initial_Year_of_Uncertainty (O). When the caller passes no reference
    # (a fixed-year row) O == Y and the hold window collapses to nothing.
    if Explored_Parameter_of_X == 'Value_at_Initial_year_of_uncertainty':
        _ref = reference_initial_year if reference_initial_year is not None else initial_year
        # <<< PRE_TARGET_RAMP: for this explored parameter Intermediate_Year_of_Uncertainty
        # is re-used as the RAMP START year R (same re-use as Ramp_Plateau). Blank -> no ramp.
        return interpolation_value_at_initial_year(
            time_list, value_list, final_value,
            Math_Type, _ref, initial_year, last_year,
            ramp_start_year=intermediate_year)

    # <<< RAMP_PLATEAU: handled BEFORE the two-anchor test, because it re-uses the SAME
    # column (Intermediate_Year_of_Uncertainty) with a different meaning -- the RAMP
    # START year rather than a mid-horizon anchor. Without this early return a populated
    # Intermediate_Min/Max would silently hijack the row.
    if Math_Type == 'Ramp_Plateau':
        return interpolation_ramp_plateau(
            time_list, value_list, final_value, initial_year, intermediate_year)

    # <<< EXP_PLATEAU: the SHAPED ("flat first, then dip") twin of Ramp_Plateau. Same
    # plumbing -- fixed ramp start = Intermediate_Year_of_Uncertainty, per-future SAMPLED
    # target year (initial_year), plateau level = multiplier x baseline[target] -- but the
    # descending segment holds near the baseline first and then dips (rounded shoulder at
    # the top) instead of a straight line. curvature=1 reproduces Ramp_Plateau exactly; the
    # strength is the module constant EXP_PLATEAU_CURVATURE. Handled BEFORE the two-anchor
    # test for the same reason as Ramp_Plateau: it re-uses the Intermediate_Year column as
    # the ramp START, so a populated Intermediate_Min/Max must not hijack the row.
    if Math_Type == 'Exp_Plateau':
        return interpolation_exp_plateau(
            time_list, value_list, final_value, initial_year, intermediate_year,
            curvature=EXP_PLATEAU_CURVATURE)

    # <<< DOUBLE STEP: a Step row with an intermediate anchor must stay a STEP.
    # Without this guard the generic two_anchor branch below fires first and
    # LINEARLY interpolates baseline -> intermediate -> final, silently discarding
    # X_Mathematical_Type='Step'. Here final_value is the FIRST plateau (Min/Max,
    # from initial_year) and intermediate_value is the SECOND plateau
    # (Intermediate_Min/Max, from intermediate_year).
    if (Math_Type == 'Step'
            and intermediate_year is not None and intermediate_value is not None
            and initial_year < intermediate_year < last_year):
        return interpolation_double_step(
            time_list, value_list,
            final_value, intermediate_value,
            initial_year, intermediate_year)

    two_anchor = (
        intermediate_year is not None and intermediate_value is not None
        and initial_year < intermediate_year < last_year
    )
    if two_anchor:
        multiplicative = (Explored_Parameter_of_X == 'Final_Value_Multiplicative')
        return _interp_two_anchor(
            time_list, value_list,
            intermediate_value, intermediate_year,
            final_value, last_year, initial_year,
            multiplicative=multiplicative,
        )

    # ---- original single-anchor behavior (unchanged) ----
    # <<< MOVING YEAR (Shift): relocate baseline profile onto the sampled onset year.
    if Math_Type == 'Shift' and Explored_Parameter_of_X == 'Onset_Year':
        # initial_year is ALREADY the per-future sampled year (Change 9 overwrites it).
        return interpolation_shift_onset(time_list, value_list, initial_year)
    # <<< MOVING YEAR (Shift/Final_Year): value stays at its active level until the
    # sampled year, then turns to 0 -- for retirements/decommissioning (e.g. Morupule).
    if Math_Type == 'Shift' and Explored_Parameter_of_X == 'Final_Year':
        return interpolation_final_year(time_list, value_list, initial_year)
    if Math_Type == 'Time_Series':
        if Explored_Parameter_of_X == 'Final_Value_Multiplicative':
            return AUX.interpolation_multiplicative_final(time_list, value_list, final_value, last_year, initial_year)
        return AUX.interpolation_non_linear_final(time_list, value_list, final_value, last_year, initial_year)
    elif Math_Type == 'Constant':
        return AUX.interpolation_constant_trajectory(time_list, value_list, initial_year)
    elif Math_Type == 'Linear':
        return AUX.interpolation_linear(time_list, value_list, final_value, last_year, initial_year)
    elif Math_Type == 'Logistic':
        return AUX.interpolation_logistic_trajectory(time_list, value_list, final_value, last_year, initial_year)
    elif Math_Type == 'Step':
        return AUX.interpolation_step(time_list, value_list, final_value, initial_year)
    return list(value_list)


# <<< MOVING YEAR (Shift): relocate a profile so its first nonzero value lands
# on the sampled onset year; zero-fill vacated years; drop values past the end.
def interpolation_shift_onset(time_list, value_list, sampled_onset_year):
    vals = [float(v) for v in value_list]
    nz = [i for i, v in enumerate(vals) if v != 0.0]
    if not nz:
        return vals
    delta = int(sampled_onset_year) - int(time_list[nz[0]])
    if delta == 0:
        return vals
    new_vals = [0.0] * len(vals)
    for i in nz:
        j = i + delta
        if 0 <= j < len(new_vals):
            new_vals[j] = vals[i]
    return new_vals

# <<< MOVING YEAR (Shift/Final_Year): hold the active (pre-drop) value up to the
# year BEFORE the sampled year, then 0 from the sampled year onward. Flexes the
# year a value 'turns off' -- e.g. ResidualCapacity of PWRCOA002 (Morupule B):
# 0.6 until the sampled decommission year, 0 from that year. Handles both
# EARLIER retirement (shrinks the plateau) and LATER retirement (extends the
# 0.6 into years that were originally 0).
def interpolation_final_year(time_list, value_list, sampled_final_year):
    # Y = first year the value becomes 0 (same convention as before: sampling the
    # baseline's own first-zero year reproduces the baseline exactly).
    #   EARLIER end (Y <= last active year): years >= Y set to 0.
    #   LATER end   (Y >  last active year + 1): years after the last active year and
    #               before Y are filled with the LAST active value.
    # Every other year keeps its ORIGINAL value: leading zeros before the active
    # block, and the shape of the active block itself (no flattening).
    vals = [float(v) for v in value_list]
    nz = [i for i, v in enumerate(vals) if v != 0.0]
    if not nz:
        return vals
    last = nz[-1]                 # last active (nonzero) index in the baseline
    last_val = vals[last]         # value carried forward when the end is extended
    Y = int(sampled_final_year)
    out = []
    for i, y in enumerate(time_list):
        if int(y) >= Y and i >= nz[0]:
            out.append(0.0)       # truncate (only from the active block onward)
        elif i > last:
            out.append(last_val)  # extend the end up to Y-1
        else:
            out.append(vals[i])   # untouched original value
    return out


# <<< RAMP_PLATEAU: baseline -> linear ramp -> flat plateau.
# Three inputs, all already carried by the pipeline:
#   start_year   = Intermediate_Year_of_Uncertainty (FIXED, e.g. 2025). The year the
#                  futures begin to diverge from one another.
#   target_year  = the per-future SAMPLED year, drawn from
#                  [Initial_Year_of_Uncertainty, Initial_Year_2] (e.g. 2035..2045).
#   multiplier   = the per-future LHS draw from [Min_Value, Max_Value]. It scales the
#                  BASELINE VALUE OF THE TARGET YEAR -- which is what makes this
#                  'Initial_Value_Multiplicative' rather than Final_Value_Multiplicative:
#                  the anchor is the (moving) year of uncertainty, not the last model year.
# Shape:
#   year <  start_year   -> baseline, untouched
#   start_year..target   -> straight line from baseline[start_year] to the target level
#   year >  target_year  -> FLAT at the target level. A true plateau in model units, not a
#                           constant multiplier, so it holds even if the baseline drifts.
# The target is computed per member from that member's OWN baseline, so one row can cover
# several commodities/technologies and they all fan proportionally.
def interpolation_ramp_plateau(time_list, value_list, multiplier, target_year, start_year):
    years = [int(y) for y in time_list]
    vals = [float(v) for v in value_list]
    if not years:
        return vals

    # ---- target level = multiplier x baseline at the sampled target year ----
    Y = int(target_year)
    if Y in years:
        base_at_Y = vals[years.index(Y)]
    elif Y > years[-1]:
        base_at_Y = vals[-1]      # target year past the horizon: fall back to the last year
    else:
        base_at_Y = vals[0]
    target = float(multiplier) * base_at_Y

    # ---- ramp start ----
    S = years[0] if start_year is None else int(start_year)
    if S < years[0]:
        S = years[0]
    if S >= Y:
        # Degenerate (ramp starts at or after the target year): behave as a step at the
        # target rather than dividing by zero or silently doing nothing.
        return [vals[i] if years[i] < Y else target for i in range(len(vals))]
    base_at_S = vals[years.index(S)] if S in years else vals[0]

    out = []
    for i, yr in enumerate(years):
        if yr < S:
            out.append(vals[i])
        elif yr <= Y:
            frac = (yr - S) / float(Y - S)
            out.append(base_at_S + frac * (target - base_at_S))
        else:
            out.append(target)
    return out


# <<< EXP_PLATEAU: baseline -> SHAPED "flat first, then dip" glide -> flat plateau.
# Identical contract to interpolation_ramp_plateau (same three inputs: the fixed ramp
# START year, the per-future SAMPLED target year, and the multiplier that scales the
# baseline of the target year to give the plateau level). The ONLY difference is the
# shape of the descending segment: instead of a straight line it follows
#     value(y) = target + (base_at_S - target) * (1 - frac ** curvature)
# where frac walks 0 -> 1 from the ramp start to the target year. curvature = 1 is the
# straight line (identical to Ramp_Plateau); curvature > 1 makes the curve HOLD near the
# baseline first (a rounded shoulder at the top) and then dip increasingly, landing EXACTLY
# on the target at the sampled year, then holding flat; curvature < 1 flips that into an
# early dip that eases into the target. With multiplier = 0 the plateau level is 0, giving
# a "flat first, then dip to zero" glide -- the shape requested for the emission futures
# (hold near the baseline off the plateau, then curve down to a per-future net-zero year).
def interpolation_exp_plateau(time_list, value_list, multiplier, target_year, start_year,
                              curvature=1.75):
    years = [int(y) for y in time_list]
    vals = [float(v) for v in value_list]
    if not years:
        return vals

    # ---- target level = multiplier x baseline at the sampled target year ----
    Y = int(target_year)
    if Y in years:
        base_at_Y = vals[years.index(Y)]
    elif Y > years[-1]:
        base_at_Y = vals[-1]      # target year past the horizon: fall back to the last year
    else:
        base_at_Y = vals[0]
    target = float(multiplier) * base_at_Y

    # ---- ramp start ----
    S = years[0] if start_year is None else int(start_year)
    if S < years[0]:
        S = years[0]
    if S >= Y:
        # Degenerate (ramp starts at or after the target year): behave as a step at the
        # target rather than dividing by zero or silently doing nothing.
        return [vals[i] if years[i] < Y else target for i in range(len(vals))]
    base_at_S = vals[years.index(S)] if S in years else vals[0]

    # <<< EXP_PLATEAU: curvature must be a positive real. Fall back to linear (1.0) on
    # anything else -- a NaN or <=0 knob should degrade loudly-but-safely to Ramp_Plateau
    # behaviour rather than poison the slice with NaN or invert the glide.
    try:
        p_exp = float(curvature)
        if p_exp != p_exp or not (p_exp > 0.0):   # reject NaN and <= 0
            p_exp = 1.0
    except (TypeError, ValueError):
        p_exp = 1.0

    out = []
    for i, yr in enumerate(years):
        if yr < S:
            out.append(vals[i])
        elif yr <= Y:
            frac = (yr - S) / float(Y - S)          # 0 at start -> 1 at target
            # "flat first, then dip": w stays near 1 early and only falls to 0 near the
            # target year, so the curve HOLDS near baseline (rounded shoulder at the top)
            # and then dips increasingly. curvature > 1 = flat-then-dip; = 1 = linear;
            # < 1 = the opposite (an early dip that eases into the target).
            w = 1.0 - frac ** p_exp                 # 1 -> 0
            out.append(target + (base_at_S - target) * w)
        else:
            out.append(target)
    return out


# <<< DOUBLE STEP: a Step math_type that ALSO carries an intermediate anchor.
# Produces a TWO-LEVEL step (not the linear two-anchor ramp):
#     year <  year_1              -> baseline, untouched
#     year_1 <= year <  year_2    -> level_1 (drawn from Min_Value/Max_Value)
#     year >= year_2              -> level_2 (drawn from Intermediate_Min/Max)
# This is what 'a step in <year_1> and another step in <year_2>' means, e.g.
# an EV-share cap that jumps at 2035 and again at 2050. Both levels are ABSOLUTE
# target values (as in AUX.interpolation_step), NOT multipliers, so a baseline of
# 0.98 can be replaced outright.
def interpolation_double_step(time_list, value_list, level_1, level_2,
                              year_1, year_2):
    y1 = int(year_1)
    y2 = int(year_2)
    out = []
    for yr, v in zip(time_list, value_list):
        yr = int(yr)
        if yr < y1:
            out.append(v)
        elif yr < y2:
            out.append(float(level_1))
        else:
            out.append(float(level_2))
    return out


# <<< VALUE_AT_INITIAL_YEAR: the flexed target is anchored to the (possibly moving)
# Initial_Year_of_Uncertainty rather than to the last model year. Two years drive it:
#   reference_year (O) = the FIXED Initial_Year_of_Uncertainty (e.g. 2030). It marks
#                        where the baseline stops and defines the 'pre-target' level
#                        that gets extended across any delay -- the baseline value of
#                        the year BEFORE O (e.g. 2029, the last intermediary target).
#   onset_year (Y)     = the per-future SAMPLED year in [O, Initial_Year_2] (e.g. 2032).
#                        The flexed target is REACHED at Y and held flat to the end.
# Shape for a Step (the crop supply target case):
#   year <  O      -> baseline, untouched  (the 25/39/52/66 % intermediary ramp)
#   O <= yr < Y    -> HOLD the pre-target level (baseline[O-1]); this 'extends the
#                     value from the year before O' across the delay window
#   year >= Y      -> the sampled target (ABSOLUTE for Step, as interpolation_step)
# When Y == O (Initial_Year_2 blank, or a future that samples O) the hold window is
# empty and the target simply applies from O onward.
# For Linear / Logistic / Time_Series the [O, Y) window RAMPS pre-target -> target so
# the target is reached at Y (then flat); there the level is a multiplier on the
# reference-year baseline rather than an absolute. Step is the path the interface uses.
# <<< PRE_TARGET_RAMP: optional ramp_start_year R (< O). When set, the years R < yr < O
# are REBUILT as a straight line from the baseline value at R (0.0 if R is not a model
# year) to the SAMPLED target at O, so the intermediary years scale with the target:
#   R=2025, target 50% at O=2030 -> 10 / 20 / 30 / 40 % in 2026..2029
#   R=2025, target 30% at O=2030 ->  6 / 12 / 18 / 24 % in 2026..2029
# Years <= R stay baseline. The hold window [O, Y) then holds the NEW O-1 value.
_PRE_RAMP_DIAG_COUNT = [0]   # <<< PRE_TARGET_RAMP: limits diagnostic prints
_YES_OFF_NOTE_COUNT = [0]    # <<< HOLD-FROM FIX: limits YES_OFF baseline/offset notes
def interpolation_value_at_initial_year(time_list, value_list, target,
                                        math_type, reference_year, onset_year,
                                        last_year, ramp_start_year=None):
    years = [int(y) for y in time_list]
    vals = [float(v) for v in value_list]
    if not years:
        return vals
    O = int(reference_year)
    Y = int(onset_year)
    if Y < O:
        Y = O
    mt = str(math_type).strip()

    # <<< PRE_TARGET_RAMP: normalise R; ignore it unless it lies before O.
    R = None
    if ramp_start_year is not None:
        try:
            R = int(ramp_start_year)
        except (TypeError, ValueError):
            R = None
    if R is not None and R >= O:
        R = None

    # pre-target level = baseline value of the year BEFORE the reference year.
    if (O - 1) in years:
        pre_value = vals[years.index(O - 1)]
    elif O in years:
        pre_value = vals[years.index(O)]
    else:
        pre_value = vals[0]

    # target level reached at the onset year.
    if mt == 'Step':
        target_level = float(target)                      # ABSOLUTE (interpolation_step convention)
    else:
        base_at_O = vals[years.index(O)] if O in years else pre_value
        target_level = base_at_O * float(target)          # multiplier on the reference-year baseline

    # <<< PRE_TARGET_RAMP: ramp anchor and the rebuilt pre-target level.
    if R is not None:
        ramp_anchor = vals[years.index(R)] if R in years else 0.0
        if (O - 1) > R:
            pre_value = ramp_anchor + ((O - 1 - R) / float(O - R)) * (target_level - ramp_anchor)
        else:
            pre_value = ramp_anchor

    shaped = (mt in ('Linear', 'Logistic', 'Time_Series')) and (Y > O)
    out = []
    for i, yr in enumerate(years):
        if yr < O:
            if R is not None and yr > R:                  # <<< PRE_TARGET_RAMP: R -> target at O
                frac = (yr - R) / float(O - R)
                out.append(ramp_anchor + frac * (target_level - ramp_anchor))
            else:
                out.append(vals[i])                       # baseline, untouched
        elif yr < Y:
            if shaped:                                    # ramp pre_value -> target across [O, Y)
                frac = (yr - O) / float(Y - O)
                if mt == 'Logistic':
                    frac = 1.0 / (1.0 + math.exp(-6.0 * (frac - 0.5)))
                out.append(pre_value + frac * (target_level - pre_value))
            else:
                out.append(pre_value)                     # Step: hold the pre-target level
        else:
            out.append(target_level)                      # onset reached -> flat target
    # <<< PRE_TARGET_RAMP: diagnostic -- first few calls only.
    if _PRE_RAMP_DIAG_COUNT[0] < 6:
        _PRE_RAMP_DIAG_COUNT[0] += 1
        _show = [(yr, round(a, 4), round(b, 4)) for yr, a, b in zip(years, vals, out)
                 if yr <= O + 1]
        print(f'    PRE_TARGET_RAMP diag: R={R} O={O} Y={Y} target={target} '
              f'(year, baseline, new): {_show}')
    return out



'''
We implement OSEMOSYS in a procedimental code
The main features are:
inherited_scenarios : implemented in procedimental code
function_C_mathprog_parallel : we will insert it all in a function to run in parallel
interpolation : implemented in a function for linear of non-linear time-series
'''

############################################################################################################################################################################################################
#
#  FIX: Post-perturbation sign correction for UDC EV penetration constraints
#
#  MATHEMATICAL CONTEXT:
#  ---------------------
#  The EV penetration UDCs encode a cap on electric vehicle share:
#
#      Cap_ELC / (Cap_CONV + Cap_ELC) <= p
#
#  Rearranged as a linear inequality for the solver:
#
#      -p * Cap_CONV + (1-p) * Cap_ELC <= 0       [UDCTag = 0, UDCConstant = 0]
#
#  Where p is the maximum allowed EV penetration fraction (e.g., 0.02 = 2%).
#
#  This means:
#    - Conventional technology coefficients (diesel/gasoline) MUST be negative (-p)
#    - Electric technology coefficients MUST be positive (1-p)
#
#  PROBLEM:
#  --------
#  LHS perturbations can add deltas to these coefficients that accumulate over
#  the model horizon. When the base coefficient is small (e.g., -0.02), the
#  delta can push it past zero, inverting the sign. With all positive coefficients
#  and RHS = 0, the only solution is zero capacity for all technologies in the
#  constraint, which contradicts existing demand and causes infeasibility.
#
#  Example (2TRAHTREVCAP in Scenario1_1):
#    Year 2045: coef_diesel = -0.0005 (barely negative, OK)
#    Year 2046: coef_diesel = +0.0005 (positive, BREAKS the constraint)
#    => Error: 'EBb4_EnergyBalanceEachYear4_ICR(RE1,TRAHTR,2046)': 0 >= 2.76937
#
#  FIX:
#  ----
#  After all perturbations are applied, scan UDC coefficients for the 7 EV
#  penetration constraints. If any coefficient has the wrong sign, clamp it
#  to a small epsilon preserving the mathematically required sign.
#
############################################################################################################################################################################################################


def fix_udc_ev_penetration_coefficients(inherited_scenarios, scenario_list, all_futures,
                                        ev_udcs, conventional_patterns, electric_pattern,
                                        log_dir=None):
    """
    Post-perturbation validation and correction of UDC EV penetration coefficients.

    Scans UDCMultiplierTotalCapacity, UDCMultiplierNewCapacity, and
    UDCMultiplierActivity for the EV penetration UDCs. If any conventional
    (diesel/gasoline) technology coefficient is non-negative, it is clamped to
    -EPSILON. If any electric technology coefficient is non-positive, it is
    clamped to +EPSILON.

    Parameters
    ----------
    inherited_scenarios : dict
        Nested dict: inherited_scenarios[scenario][future][parameter][key] = list
        where key in {'r', 't', 'u', 'y', 'value'}.
    scenario_list : list
        List of scenario names (e.g., ['Scenario1']).
    all_futures : list
        List of future indices (e.g., [1, 2, ..., N]).
    ev_udcs : list
        List of EV penetration UDC names (derived from B1_Model_Structure.xlsx,
        filtered by 'EVCAP' suffix).
    conventional_patterns : list
        Substring patterns that classify conventional technologies
        (e.g., ['DSL', 'DSH', 'GSL']). Read from Interface_RDM.xlsx Setup sheet.
    electric_pattern : str
        Substring pattern that classifies electric technologies
        (e.g., 'ELC'). Read from Interface_RDM.xlsx Setup sheet.
    log_dir : str or None
        If provided, correction logs are written per-future to this directory.

    Returns
    -------
    corrections_summary : dict
        Maps (scenario, future) to a list of correction tuples.
    """

    EV_UDCS = ev_udcs
    CONVENTIONAL_PATTERNS = conventional_patterns
    ELECTRIC_PATTERN = electric_pattern

    # -------------------------------------------------------------------------
    # Epsilon: the clamping value. Small enough to not materially change the
    # constraint economics, but large enough to avoid numerical noise.
    # With EPSILON = 0.001, the implied EV cap is ~0.1%, which is negligible
    # and preserves the directional intent of the original constraint.
    # -------------------------------------------------------------------------
    EPSILON = 0.001

    # -------------------------------------------------------------------------
    # UDC parameters that participate in the constraint
    # (all three appear in both UDC1 and UDC2 equations in the model)
    # -------------------------------------------------------------------------
    UDC_PARAMS = [
        'UDCMultiplierTotalCapacity',
        'UDCMultiplierNewCapacity',
        'UDCMultiplierActivity',
    ]

    corrections_summary = {}
    total_corrections = 0

    for scen in scenario_list:
        if scen not in inherited_scenarios:
            continue

        # ---------------------------------------------------------------------
        # Build the sign reference from the UNPERTURBED baseline (future 0).
        #
        # The baseline holds the mathematically intended sign for every
        # (param, udc, tech, year). The EV caps do NOT share a single sign
        # convention: BAU uses electric>0 / conventional<0, whereas BPNT's
        # car/bus/LTR/MCY/MNB caps use the OPPOSITE (electric<0 / conventional>0),
        # and HTR/MTR differ again. A hard-coded "conventional<0 / electric>0"
        # rule is therefore wrong for some scenarios and silently overwrites
        # correct coefficients with +/-EPSILON (this is what zeroed out the
        # BPNT EV mandate). Referencing the baseline sign is convention-agnostic:
        # we correct a coefficient only if the perturbation actually FLIPPED its
        # sign relative to baseline, clamping it back to EPSILON with the
        # baseline's sign.
        # ---------------------------------------------------------------------
        baseline_sign = {}
        base_fut = 0
        if base_fut in inherited_scenarios[scen]:
            for param_name in UDC_PARAMS:
                bdata = inherited_scenarios[scen][base_fut].get(param_name)
                if not bdata or 'u' not in bdata or 't' not in bdata or 'value' not in bdata:
                    continue
                b_years = bdata.get('y', ['?'] * len(bdata['value']))
                for j in range(len(bdata['value'])):
                    u = str(bdata['u'][j])
                    if u not in EV_UDCS:
                        continue
                    bv = float(bdata['value'][j])
                    key = (param_name, u, str(bdata['t'][j]), str(b_years[j]))
                    baseline_sign[key] = (bv > 0) - (bv < 0)   # +1, -1, or 0

        for fut in all_futures:
            if fut not in inherited_scenarios[scen]:
                continue

            corrections_key = (scen, fut)
            corrections_summary[corrections_key] = []

            for param_name in UDC_PARAMS:
                if param_name not in inherited_scenarios[scen][fut]:
                    continue

                data = inherited_scenarios[scen][fut][param_name]

                # Verify the expected data structure keys exist
                if 'u' not in data or 't' not in data or 'value' not in data:
                    continue

                n_entries = len(data['value'])
                udc_list = data['u']
                tech_list = data['t']
                year_list = data.get('y', ['?'] * n_entries)
                value_list = data['value']

                for i in range(n_entries):
                    udc_name = str(udc_list[i])

                    # Only check the 7 EV penetration UDCs
                    if udc_name not in EV_UDCS:
                        continue

                    tech_name = str(tech_list[i])
                    year = str(year_list[i])
                    value = float(value_list[i])

                    # ---------------------------------------------------------
                    # SIGN CHECK AND CORRECTION (baseline-referenced)
                    # ---------------------------------------------------------
                    want = baseline_sign.get((param_name, udc_name, tech_name, year))
                    if not want:
                        # No baseline reference for this entry (or baseline is
                        # exactly 0): leave the coefficient untouched.
                        continue

                    cur = (value > 0) - (value < 0)
                    if value != 0 and cur != want:
                        # Perturbation flipped the sign relative to baseline ->
                        # clamp back to EPSILON carrying the baseline's sign.
                        old_value = value
                        new_value = want * EPSILON
                        data['value'][i] = new_value
                        corrections_summary[corrections_key].append(
                            (udc_name, year, tech_name, param_name, old_value, new_value)
                        )
                        total_corrections += 1

    # -------------------------------------------------------------------------
    # Logging: write per-future correction logs
    # -------------------------------------------------------------------------
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        for (scen, fut), corr_list in corrections_summary.items():
            if corr_list:
                log_file = os.path.join(log_dir, f'{scen}_{fut}_udc_corrections.log')
                with open(log_file, 'w') as lf:
                    lf.write(f'UDC EV Penetration Sign Correction Log\n')
                    lf.write(f'Scenario: {scen}, Future: {fut}\n')
                    lf.write(f'Total corrections: {len(corr_list)}\n')
                    lf.write('-' * 90 + '\n')
                    lf.write(f'{"UDC":<20} {"Year":<6} {"Technology":<20} {"Parameter":<35} {"Old":>12} {"New":>12}\n')
                    lf.write('-' * 90 + '\n')
                    for udc, year, tech, param, old_val, new_val in corr_list:
                        lf.write(f'{udc:<20} {year:<6} {tech:<20} {param:<35} {old_val:>12.10f} {new_val:>12.10f}\n')

    # -------------------------------------------------------------------------
    # Console summary
    # -------------------------------------------------------------------------
    if total_corrections > 0:
        print(f'    UDC EV Sign Fix: Applied {total_corrections} correction(s) across all futures.')
        # Per-UDC summary
        udc_counts = {}
        for corr_list in corrections_summary.values():
            for udc, year, tech, param, old_val, new_val in corr_list:
                udc_counts[udc] = udc_counts.get(udc, 0) + 1
        for udc, count in sorted(udc_counts.items()):
            print(f'      {udc}: {count} correction(s)')
    else:
        print('    UDC EV Sign Fix: No corrections needed.')

    return corrections_summary


############################################################################################################################################################################################################
#
#  FIX: Post-perturbation emission limit consistency check
#
#  PROBLEM:
#  --------
#  When LHS perturbations increase demands (e.g., AccumulatedAnnualDemand for
#  livestock commodities), the technologies that satisfy those demands MUST
#  operate at higher levels.  If those technologies emit into a capped emission
#  (e.g., LVSCO2eq), the increased activity may push total emissions above the
#  AnnualEmissionLimit, causing infeasibility — even when the emission limit
#  itself was NOT perturbed.
#
#  ALGORITHM:
#  ----------
#  For each emission with a finite AnnualEmissionLimit, compute the theoretical
#  minimum emissions required to satisfy all AccumulatedAnnualDemand obligations:
#
#    min_emission(e, y) = SUM over commodities c of:
#        demand(c, y) * min over techs T producing c of (EmissionRatio(T,e) / OutputRatio(T,c))
#
#  A commodity only contributes if ALL technologies that produce it also emit
#  to emission e (i.e., there is no "clean" alternative).  If at least one
#  technology produces the commodity without emitting e, the demand can
#  theoretically be met with zero contribution to e.
#
#  If min_emission(e, y) > AnnualEmissionLimit(e, y), the limit is raised to:
#        new_limit = min_emission * (1 + margin)
#
#  FIX:
#  ----
#  After all perturbations are applied, scan all emissions with finite limits
#  and adjust them upward when demand-driven activity makes them infeasible.
#
############################################################################################################################################################################################################


def fix_emission_limit_consistency(inherited_scenarios, scenario_list, all_futures,
                                   margin=0.05, limit_threshold=99999, log_dir=None):
    """
    Post-perturbation validation: ensures AnnualEmissionLimit is consistent
    with AccumulatedAnnualDemand obligations.

    When demand perturbations force technologies to operate above what the
    emission budget allows, the limit is raised to the minimum feasible
    level plus a safety margin.

    Parameters
    ----------
    inherited_scenarios : dict
        Nested dict: inherited_scenarios[scenario][future][parameter][key] = list
    scenario_list : list
        List of scenario names.
    all_futures : list
        List of future indices.
    margin : float
        Safety margin above the minimum required emissions (default 5%).
    limit_threshold : float
        Limits above this value are considered "effectively unlimited" and skipped.
    log_dir : str or None
        If provided, correction logs are written per-future to this directory.

    Returns
    -------
    corrections_summary : dict
        Maps (scenario, future) to a list of correction tuples.
    """

    corrections_summary = {}
    total_corrections = 0

    for scen in scenario_list:
        if scen not in inherited_scenarios:
            continue

        for fut in all_futures:
            if fut not in inherited_scenarios[scen]:
                continue

            sd = inherited_scenarios[scen][fut]
            corrections_key = (scen, fut)
            corrections_summary[corrections_key] = []

            # Skip if essential parameters are missing
            required_params = ['AnnualEmissionLimit', 'EmissionActivityRatio',
                               'OutputActivityRatio', 'AccumulatedAnnualDemand']
            if any(p not in sd for p in required_params):
                continue

            ael_data = sd['AnnualEmissionLimit']
            ear_data = sd['EmissionActivityRatio']
            oar_data = sd['OutputActivityRatio']
            aad_data = sd['AccumulatedAnnualDemand']

            # ---- Build lookup structures ----

            # demand_map: {(commodity, year): demand_value}
            demand_map = {}
            for i in range(len(aad_data['value'])):
                commodity = str(aad_data['f'][i])
                year = str(aad_data['y'][i])
                val = float(aad_data['value'][i])
                if val > 0:
                    demand_map[(commodity, year)] = val

            if not demand_map:
                continue

            # output_map: {(tech, mode, year, commodity): output_ratio}
            output_map = {}
            for i in range(len(oar_data['value'])):
                tech = str(oar_data['t'][i])
                mode = str(oar_data['m'][i])
                year = str(oar_data['y'][i])
                commodity = str(oar_data['f'][i])
                val = float(oar_data['value'][i])
                if val > 0:
                    output_map[(tech, mode, year, commodity)] = val

            # emission_ratio_map: {(tech, emission, mode, year): ratio}
            emission_ratio_map = {}
            for i in range(len(ear_data['value'])):
                tech = str(ear_data['t'][i])
                emission = str(ear_data['e'][i])
                mode = str(ear_data['m'][i])
                year = str(ear_data['y'][i])
                val = float(ear_data['value'][i])
                emission_ratio_map[(tech, emission, mode, year)] = val

            # commodity_producers: {(commodity, year): set of (tech, mode)}
            commodity_producers = {}
            for (tech, mode, year, commodity), out_ratio in output_map.items():
                key = (commodity, year)
                if key not in commodity_producers:
                    commodity_producers[key] = set()
                commodity_producers[key].add((tech, mode))

            # ---- Check each emission limit ----

            for i in range(len(ael_data['value'])):
                emission = str(ael_data['e'][i])
                year = str(ael_data['y'][i])
                limit_val = float(ael_data['value'][i])

                if limit_val >= limit_threshold:
                    continue  # effectively unlimited, skip

                # Compute minimum emissions from demanded commodities
                min_total_emission = 0.0

                for (commodity, yr), demand_val in demand_map.items():
                    if yr != year:
                        continue

                    producers = commodity_producers.get((commodity, yr), set())
                    if not producers:
                        continue

                    # For each producer, check if it emits this emission
                    has_clean_option = False
                    min_intensity = float('inf')

                    for (tech, mode) in producers:
                        er_key = (tech, emission, mode, year)
                        if er_key in emission_ratio_map:
                            er_val = emission_ratio_map[er_key]
                            if er_val <= 0:
                                # Negative or zero emission = clean option
                                has_clean_option = True
                            else:
                                out_ratio = output_map.get((tech, mode, year, commodity), 1.0)
                                intensity = er_val / out_ratio
                                min_intensity = min(min_intensity, intensity)
                        else:
                            # No emission ratio entry = clean option
                            has_clean_option = True

                    if not has_clean_option and min_intensity < float('inf'):
                        min_total_emission += demand_val * min_intensity

                # Adjust limit if the minimum required exceeds it
                if min_total_emission > limit_val:
                    new_limit = round(min_total_emission * (1 + margin), 10)
                    ael_data['value'][i] = new_limit
                    corrections_summary[corrections_key].append(
                        (emission, year, limit_val, new_limit, min_total_emission)
                    )
                    total_corrections += 1

    # -------------------------------------------------------------------------
    # Logging: write per-future correction logs
    # -------------------------------------------------------------------------
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        for (scen, fut), corr_list in corrections_summary.items():
            if corr_list:
                log_file = os.path.join(log_dir, f'{scen}_{fut}_emission_limit_corrections.log')
                with open(log_file, 'w') as lf:
                    lf.write('Emission Limit Consistency Correction Log\n')
                    lf.write(f'Scenario: {scen}, Future: {fut}\n')
                    lf.write(f'Margin: {margin*100:.1f}%\n')
                    lf.write(f'Total corrections: {len(corr_list)}\n')
                    lf.write('-' * 100 + '\n')
                    lf.write(f'{"Emission":<15} {"Year":<6} {"Old Limit":>14} {"Min Required":>14} {"New Limit":>14}\n')
                    lf.write('-' * 100 + '\n')
                    for em, yr, old_lim, new_lim, min_req in corr_list:
                        lf.write(f'{em:<15} {yr:<6} {old_lim:>14.6f} {min_req:>14.6f} {new_lim:>14.6f}\n')

    # -------------------------------------------------------------------------
    # Console summary
    # -------------------------------------------------------------------------
    if total_corrections > 0:
        print(f'    Emission Limit Fix: Applied {total_corrections} correction(s) across all futures.')
        emission_counts = {}
        for corr_list in corrections_summary.values():
            for em, yr, old_lim, new_lim, min_req in corr_list:
                emission_counts[em] = emission_counts.get(em, 0) + 1
        for em, count in sorted(emission_counts.items()):
            print(f'      {em}: {count} correction(s)')
    else:
        print('    Emission Limit Fix: No corrections needed.')

    return corrections_summary


############################################################################################################################################################################################################
# fix_re_nonre_share_per_row
# ----------------------------------------------------------------------------
#   Per-row, opt-in post-perturbation fixer that enforces a sum-to-constant
#   invariant between a Renewable and a non-Renewable group of technologies.
#
#   Activation is controlled by three Uncertainty_Table columns:
#     RE_Techs       semicolon-separated list of RE technologies
#     NonRE_Techs    semicolon-separated list of non-RE technologies
#     Sum_To_Value   target sum (defaults to 1.0 if blank)
#
#   The fixer runs only for rows where both RE_Techs and NonRE_Techs are
#   populated. The RE side is treated as the source of truth (already
#   perturbed by the main pipeline). For each (Region, Year) the non-RE
#   side is rewritten uniformly to:
#
#       new_NonRE_value = Sum_To_Value - |mean(RE_values_in_(R,Y))|
#
#   This enforces a PER-COEFFICIENT share invariant
#   (|coef_RE| + coef_NonRE == Sum_To_Value), matching Path B (YES_ADD/DEP).
#   Assumptions: the RE group is uniform (all RE techs share one coefficient,
#   as is the case for a share constraint) and follows the sign convention
#   RE negative / non-RE positive (hence the abs()).
#
#   Per row design: configuration lives next to the uncertainty that needs
#   it. Rows without these columns populated are unaffected.
############################################################################################################################################################################################################


def fix_re_nonre_share_per_row(inherited_scenarios, scenario_list, all_futures,
                               experiment_dictionary, log_dir=None):
    """Enforce sum-to-constant between RE and non-RE technologies, per row.

    For each X_Num row in experiment_dictionary with both RE_Techs and
    NonRE_Techs populated, this function:
      1. Identifies the parameter to adjust (Exact_Parameters_Involved_in_Osemosys).
      2. Identifies every optional second set (e.g. UDC names) and enforces the
         invariant independently for each one.
      3. For each (Region, Year), reads the perturbed values of RE_Techs and
         rewrites each NonRE_Techs coefficient to `Sum_To_Value - |mean(RE)|`,
         enforcing the per-coefficient share invariant
         `|coef_RE| + coef_NonRE == Sum_To_Value`.

    Returns
    -------
    list of (x_num, scenario, future, region, year, tech, old, new) tuples
    """
    corrections = []
    n_rows_active = 0

    for x_num, row_info in experiment_dictionary.items():
        # <<< SECONDARY: these rows also populate RE_Techs/NonRE_Techs, but they encode a
        # reallocation (handled by apply_secondary_reallocation), NOT a sum-to-constant
        # share. Running this fixer on them would overwrite the reallocated values.
        if str(row_info.get('Dependency_Flag', 'NO')).strip().upper() in SECONDARY_ALL_FLAGS:
            continue
        re_techs = row_info.get('RE_Techs') or []
        nonre_techs = row_info.get('NonRE_Techs') or []
        if not re_techs or not nonre_techs:
            continue

        sum_to_value = row_info.get('Sum_To_Value')
        if sum_to_value is None:
            sum_to_value = 1.0

        params = row_info.get('Exact_Parameters_Involved_in_Osemosys') or []
        if not params:
            continue
        parameter = params[0]

        # Honor EVERY second set listed (e.g. multiple UDC names), not just the
        # first. Each second set defines an INDEPENDENT sum-to-constant group, so
        # the invariant is enforced per second-set value in the loop below.
        # A row with no real second set falls back to [None] (the parameter has
        # no second dimension to filter on).
        # <<< RE/NonRE SECOND-SET: prefer the DEDICATED column. Fall back to the
        # general Involved_Second_Sets_in_Osemosys only for backward compatibility.
        second_sets = row_info.get('Involved_Second_Sets_for_RE_and_NonRE_Tech') or []
        if not second_sets:
            second_sets = row_info.get('Involved_Second_Sets_in_Osemosys') or []
        second_set_values = [c for c in second_sets if c and c != '-']
        if not second_set_values:
            second_set_values = [None]
        # Scenarios this row applies to (a bpnt-only row must not scan bau).
        involved_scen = [str(s).strip() for s in (row_info.get('Involved_Scenarios') or [])
                         if str(s).strip() and str(s).strip() != '-']

        initial_year = row_info.get('Initial_Year_of_Uncertainty')
        try:
            initial_year_int = int(initial_year) if initial_year is not None else None
        except (TypeError, ValueError):
            initial_year_int = None
        # <<< PRE_TARGET_RAMP: the RE side is also rewritten in R < yr < O, so the NonRE
        # side must be rebalanced from R+1 too, otherwise |RE|+|NonRE| != Sum_To_Value there.
        if (row_info.get('Explored_Parameter_of_X') == 'Value_at_Initial_year_of_uncertainty'
                and initial_year_int is not None):
            _r = row_info.get('Intermediate_Year')
            if _r is not None and int(_r) < initial_year_int:
                initial_year_int = int(_r) + 1

        n_rows_active += 1
        print(f'    RE/NonRE Fix [X_Num={x_num}]: parameter={parameter}, '
              f'second_sets={second_set_values!r}, |RE|={len(re_techs)}, |NonRE|={len(nonre_techs)}, '
              f'Sum_To_Value={sum_to_value}, from_year={initial_year_int}')

        for scen in scenario_list:
            if scen not in inherited_scenarios:
                continue
            # <<< RE/NonRE SECOND-SET: skip scenarios this row does not apply to.
            if involved_scen and str(scen) not in involved_scen:
                continue
            for fut in all_futures:
                if fut not in inherited_scenarios[scen]:
                    continue
                sd = inherited_scenarios[scen][fut]
                pdata = sd.get(parameter)
                if pdata is None:
                    continue
                # Each second set (UDC) is an independent sum-to-constant group;
                # process them one at a time so techs shared across UDCs at the
                # same (r, y) never collide in idx_by_key below.
                for second_set in second_set_values:
                    # <<< RE/NonRE SECOND-SET: locate the data column holding this
                    # second-set value. Scan EVERY set-column (not a hardcoded
                    # shortlist) so detection cannot silently fail.
                    second_key = None
                    if second_set is not None:
                        for candidate in pdata.keys():
                            if candidate in ('value', 'y', 't', 'r'):
                                continue
                            try:
                                if second_set in [str(x) for x in pdata[candidate]]:
                                    second_key = candidate
                                    break
                            except TypeError:
                                continue
                        if second_key is None:
                            # The second set was REQUIRED but is absent from this
                            # scenario's data. Never proceed unfiltered: without the
                            # filter, a tech owning several rows at the same (r,t,y)
                            # (e.g. PWRCOA003: PWRREN + PWRCOA003BAL) would collapse
                            # and the fix could read/write the WRONG row. Skip.
                            if involved_scen and str(scen) in involved_scen:
                                print(f'    RE/NonRE Fix WARNING [X_Num={x_num}]: second set '
                                      f'{second_set!r} not found in {parameter} for involved '
                                      f'scenario {scen!r}; skipping this group.')
                            continue

                    # Lookup (r, t, y) -> idx, STRICTLY filtered to this second set.
                    # Both the RE read and the non-RE write use this same filtered
                    # map, so non-RE techs are only perturbed on rows belonging to
                    # the declared second set.
                    idx_by_key = {}
                    n_entries = len(pdata.get('value', []))
                    for i in range(n_entries):
                        r = str(pdata['r'][i])
                        t = str(pdata['t'][i])
                        y = str(pdata['y'][i])
                        if second_key is not None and str(pdata[second_key][i]) != second_set:
                            continue
                        idx_by_key[(r, t, y)] = i

                    # Collect all (r, y) pairs the RE side covers
                    ry_pairs = set()
                    for t in re_techs:
                        for (r, tt, y), _i in idx_by_key.items():
                            if tt == t:
                                ry_pairs.add((r, y))

                    for (r, y) in sorted(ry_pairs):
                        if initial_year_int is not None:
                            try:
                                if int(y) < initial_year_int:
                                    continue
                            except (TypeError, ValueError):
                                pass

                        re_sum = 0.0
                        re_found = 0
                        for t in re_techs:
                            i = idx_by_key.get((r, t, y))
                            if i is not None:
                                re_sum += float(pdata['value'][i])
                                re_found += 1
                        if re_found == 0:
                            continue

                        # Per-coefficient share invariant: |coef_RE| + coef_NonRE
                        # == Sum_To_Value. The RE group is uniform (all techs share
                        # one coefficient), so its magnitude is the mean over the RE
                        # techs actually present. abs() handles the sign convention
                        # (RE coefficients are negative, non-RE positive).
                        re_coef = abs(re_sum / re_found)
                        # Magnitude of the NonRE coefficient that makes
                        # |coef_RE| + |coef_NonRE| == Sum_To_Value.
                        new_magnitude = sum_to_value - re_coef

                        for t in nonre_techs:
                            i = idx_by_key.get((r, t, y))
                            if i is None:
                                continue
                            old = float(pdata['value'][i])
                            # <<< SIGN FIX: keep the NonRE coefficient's own sign.
                            # For EV-cap UDCs the conventional techs carry a NEGATIVE
                            # coefficient (-p); writing the bare positive magnitude
                            # (Sum_To_Value - |RE|) flips it and makes the cap
                            # infeasible. Preserve sign(old); if old is exactly 0 the
                            # sign is unknowable, so fall back to whatever sign the
                            # RE side is NOT using (RE and NonRE always oppose): here
                            # RE is positive for the EV caps, so default NonRE to -1.
                            nonre_sign = -1.0 if old < 0 else (1.0 if old > 0 else -1.0)
                            new = round(nonre_sign * new_magnitude, 10)
                            if abs(old - new) > 1e-9:
                                pdata['value'][i] = new
                                corrections.append((x_num, scen, fut, r, y, t, old, new))

    if log_dir and corrections:
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, 're_nonre_share_corrections.log')
        with open(log_path, 'w') as fh:
            fh.write('x_num,scenario,future,region,year,tech,old,new\n')
            for row in corrections:
                fh.write(','.join(str(x) for x in row) + '\n')

    if n_rows_active == 0:
        print('    RE/NonRE Fix: no rows opt-in to this fix (columns RE_Techs/NonRE_Techs both empty).')
    elif corrections:
        print(f'    RE/NonRE Fix: applied {len(corrections)} correction(s) across all futures.')
    else:
        print('    RE/NonRE Fix: no corrections needed (perturbed values already sum to target).')

    return corrections


############################################################################################################################################################################################################
#
#  SECONDARY dependency: post-perturbation reallocation between two groups
#  ----------------------------------------------------------------------
#
#  PURPOSE
#  -------
#  A "SECONDARY" row does NOT perturb the model on its own. It runs AFTER every
#  ordinary perturbation has been applied and RE-DISTRIBUTES the already
#  perturbed values of one parameter between two groups of technologies or
#  commodities. Typical use case: a modal shift in transport, where public
#  transport demand grows at the expense of private vehicles.
#
#      RE_Techs      = TRABUS ; TRAMNB    <- the group that GAINS
#      NonRE_Techs   = TRACAR ; TRAMCY    <- the group that LOSES
#      Exact_Parameters_Involved_in_Osemosys = AccumulatedAnnualDemand
#      Min_Value / Max_Value = 1.0 / 1.2  <- LHS-sampled gain factor per future
#
#  "SECONDARY_DEP" FOLLOWER ROWS
#  -----------------------------
#  A demand shift is rarely enough on its own: the technologies that serve the
#  demand usually carry their own constraints (expansion limits, UDC constants,
#  ...) which must move by the SAME factor or the model is asked to satisfy a
#  demand it is not allowed to meet.
#
#  Rows marked Dependency='SECONDARY_DEP' immediately BELOW a SECONDARY row
#  inherit the factors that row computed and apply them to a DIFFERENT
#  parameter with a DIFFERENT member list. They sample nothing, own no
#  Min_Value/Max_Value, and never re-balance: they simply multiply.
#
#      X_Num 40  SECONDARY      AccumulatedAnnualDemand
#                               RE   = TRABUS ; TRAMNB
#                               NonRE= TRACAR ; TRAMCY
#      X_Num 41  SECONDARY_DEP  TechnologyActivityIncreaseByModeLimit
#                               RE   = TRAELCBUSCUR ; ... ; TRADSLMNBNEW
#                               NonRE= TRADSLCARCUR ; ... ; TRAGSLMCYCUR
#      X_Num 42  SECONDARY_DEP  UDCConstant
#                               RE   = TRABUSCAP
#                               NonRE= TRACARCAP ; TRAMCYCAP
#
#  A follower keeps its OWN Exact_Parameters_Involved_in_Osemosys, RE_Techs,
#  NonRE_Techs, Involved_Second_Sets_for_RE_and_NonRE_Tech and
#  Involved_Scenarios; everything else (multiplier, profile, onset year,
#  balancing mode) comes from its primary. The chain must be CONTIGUOUS in
#  X_Num: any non-SECONDARY row in between ends it.
#
#  INTERFACE COLUMNS READ (on the SECONDARY row itself)
#  ----------------------------------------------------
#    Dependency                                  'SECONDARY'
#    Exact_Parameters_Involved_in_Osemosys       parameter(s) to reallocate
#                                                (must already be perturbed by
#                                                 other rows of the experiment)
#    Min_Value / Max_Value                       bounds of the LHS-sampled
#                                                multiplier m applied to the
#                                                GAINING group
#    RE_Techs                                    gaining techs / commodities
#    NonRE_Techs                                 losing techs / commodities
#    Involved_Second_Sets_for_RE_and_NonRE_Tech  optional second-set filter
#                                                (e.g. MODE_OF_OPERATION, UDC);
#                                                each value is an INDEPENDENT
#                                                balancing group
#    Sum_To_Value                                what is conserved (see below)
#    Initial_Year_of_Uncertainty                 first year of the reallocation
#    X_Mathematical_Type                         'Step' -> step change,
#                                                anything else -> linear ramp
#    Involved_Scenarios                          scenarios the row applies to
#
#  Involved_First_Sets_in_Osemosys is IGNORED for SECONDARY rows: the members
#  are taken from RE_Techs / NonRE_Techs.
#
#  Sum_To_Value SEMANTICS
#  ----------------------
#    blank / '-' / 'SUM' / 'AUTO'  -> CONSERVE_SUM (default). The invariant is
#        the DYNAMIC sum of every member listed in RE_Techs + NonRE_Techs, read
#        from the already perturbed values at each (region, year). Whatever the
#        gaining group takes is removed from the losing group, so the total is
#        untouched. This is the mass-conserving modal-shift behaviour.
#    a number (e.g. 1.0)           -> FIXED_TOTAL. Same as above but the two
#        groups are forced to sum to that constant instead of to their own sum.
#    'MIRROR'                      -> the losing group is multiplied by (2 - m):
#        +20% on the gainers becomes -20% on the losers. The total is NOT
#        conserved unless the two groups happen to be equal in size.
#    'INVERSE'                     -> the losing group is multiplied by (1 / m).
#        The total is NOT conserved.
#    'SHARE'                       -> Min_Value / Max_Value stop being multipliers
#        and become the TARGET SHARE of the gaining group, as a fraction of the
#        listed members only (RE_Techs + NonRE_Techs), reached at the last model
#        year. The losing group takes the remainder, so the two shares sum to 1
#        by construction and the total is conserved. Use this when the quantity
#        you actually want to steer is the split itself -- e.g. "public transport
#        rises from today's 45% to somewhere between 55% and 70% by 2055" ->
#        Min_Value=0.55, Max_Value=0.70. Far easier to interpret in an RDM
#        experiment than a multiplier on demand.
#
#  MECHANICS
#  ---------
#  For every (parameter, second set, region, year):
#
#      frac(y)   = 0.0 before Initial_Year_of_Uncertainty, then a linear ramp
#                  0 -> 1 to the last model year (or 1.0 immediately when
#                  X_Mathematical_Type='Step')
#      m(y)      = 1 + (m_final - 1) * frac(y)        [multiplier modes]
#      s(y)      = s_now + (s_target - s_now) * frac(y)          [SHARE mode]
#      S_up      = sum of the CURRENT (already perturbed) values of RE_Techs
#      S_down    = sum of the CURRENT (already perturbed) values of NonRE_Techs
#      S_target  = S_up + S_down          (CONSERVE_SUM)   or the fixed number
#      S_up_new  = S_up * m(y)                       [multiplier modes]
#                  or s(y) * (S_up + S_down)         [SHARE mode]
#      f_down    = (S_target - S_up_new) / S_down
#
#  Each member is then scaled by its group factor, so the composition WITHIN
#  each group is preserved and only the split BETWEEN the groups moves. The
#  reallocation sits on top of the existing perturbation instead of replacing
#  it, which is why it must run after PART 3.
#
#  Because both factors are uniform across their group, they are also exactly
#  what a SECONDARY_DEP follower needs: the pair (f_up, f_down) is recorded per
#  (scenario, future, region, year) and replayed onto the follower's members.
#  Followers are therefore mode-agnostic: they inherit FACTORS, never the mode,
#  so SHARE works for them exactly like MIRROR or CONSERVE_SUM and needs no
#  extra configuration on the follower row.
#
#  If the gaining group would consume more than the whole target, the losing
#  group is clamped at zero (demands can never go negative) and the gaining
#  group is capped at S_target so the invariant still holds. Such clamps are
#  reported once per row.
#
############################################################################################################################################################################################################

SECONDARY_FLAG = 'SECONDARY'
SECONDARY_DEP_FLAG = 'SECONDARY_DEP'
SECONDARY_ALL_FLAGS = (SECONDARY_FLAG, SECONDARY_DEP_FLAG)

# Sum_To_Value tokens that mean "conserve the group's own dynamic sum".
_SECONDARY_DYNAMIC_TOKENS = ('', '-', 'NAN', 'NONE', 'N.A.', 'SUM', 'AUTO', 'TOTAL', 'DYNAMIC')


def parse_secondary_balance_mode(raw_cell):
    """Interpret the Sum_To_Value cell of a SECONDARY row.

    Returns
    -------
    (mode, fixed_total) where mode is one of
        'CONSERVE_SUM' | 'FIXED_TOTAL' | 'MIRROR' | 'INVERSE'
    and fixed_total is a float only for 'FIXED_TOTAL' (None otherwise).
    """
    token = '' if raw_cell is None else str(raw_cell).strip().upper()
    if token in _SECONDARY_DYNAMIC_TOKENS:
        return 'CONSERVE_SUM', None
    if token in ('MIRROR', 'SYMMETRIC', 'SYMMETRICAL'):
        return 'MIRROR', None
    if token in ('INVERSE', 'RECIPROCAL'):
        return 'INVERSE', None
    if token in ('SHARE', 'SHARES', 'SHARE_TARGET'):
        return 'SHARE', None
    try:
        return 'FIXED_TOTAL', float(token)
    except (TypeError, ValueError):
        return 'CONSERVE_SUM', None


def secondary_year_fraction(year, initial_year, last_year, is_step):
    """How far along the transition a given year sits, on a 0 -> 1 scale.

    0.0 before `initial_year` (nothing moves). From `initial_year` the value
    either jumps straight to 1.0 (is_step=True, matching X_Mathematical_Type=
    'Step') or ramps linearly to 1.0 at `last_year` -- the
    Final_Value_Multiplicative convention used everywhere else in the pipeline.
    A ramp is the default because a discontinuous jump in demand is rarely a
    plausible future.

    Every balancing mode shares this profile; only what gets interpolated
    differs (a multiplier for MIRROR/CONSERVE_SUM/..., a share for SHARE).
    """
    if initial_year is not None and year < initial_year:
        return 0.0
    if is_step:
        return 1.0
    if initial_year is None or last_year is None or last_year <= initial_year:
        return 1.0
    if year >= last_year:
        return 1.0
    return float(year - initial_year) / float(last_year - initial_year)


def secondary_year_multiplier(year, initial_year, last_year, m_final, is_step):
    """Multiplier applied to the gaining group in a given year (1.0 -> m_final)."""
    frac = secondary_year_fraction(year, initial_year, last_year, is_step)
    return 1.0 + (m_final - 1.0) * frac


def resolve_member_key(parameter, pdata, member_names, df_params_sets_vari, sets_structure):
    """Find the column of `pdata` that holds the technology/commodity names.

    The first set of a parameter is NOT always TECHNOLOGY: AccumulatedAnnualDemand
    is keyed by COMMODITY ('f'), while UDCMultiplierActivity is keyed by
    TECHNOLOGY ('t'). The structure sheets are consulted first; if that lookup
    fails (or the resolved key is absent from the data), we fall back to scanning
    every set column for one that actually contains the listed members, so a
    mis-declared parameter cannot silently write to the wrong dimension.
    """
    resolved = None
    try:
        set1_name = df_params_sets_vari.loc['Set1', parameter]
        resolved = sets_structure['initial'][sets_structure['set'].index(set1_name)]
    except (KeyError, ValueError, TypeError):
        resolved = None
    if resolved is not None and resolved in pdata:
        return resolved

    wanted = set(str(x) for x in member_names)
    for candidate in pdata.keys():
        if candidate in ('value', 'y', 'r'):
            continue
        try:
            if wanted & set(str(x) for x in pdata[candidate]):
                return candidate
        except TypeError:
            continue
    return None


def read_secondary_row(x_num, row_info, is_follower):
    """Validate a SECONDARY / SECONDARY_DEP row and return its configuration.

    Returns a dict, or None when the row is unusable (the reason is printed).
    """
    tag = 'SECONDARY_DEP' if is_follower else 'SECONDARY'

    up_group = [t for t in (row_info.get('RE_Techs') or []) if t and t != '-']
    down_group = [t for t in (row_info.get('NonRE_Techs') or []) if t and t != '-']
    if not up_group or not down_group:
        print(f'    {tag} [X_Num={x_num}]: SKIPPED - both RE_Techs (gaining group) and '
              f'NonRE_Techs (losing group) must be populated.')
        return None
    overlap = set(up_group) & set(down_group)
    if overlap:
        print(f'    {tag} [X_Num={x_num}]: SKIPPED - {sorted(overlap)} appear in BOTH '
              f'RE_Techs and NonRE_Techs; a member cannot gain and lose at the same time.')
        return None

    params = [p for p in (row_info.get('Exact_Parameters_Involved_in_Osemosys') or [])
              if p and p != '-']
    if not params:
        print(f'    {tag} [X_Num={x_num}]: SKIPPED - '
              f'Exact_Parameters_Involved_in_Osemosys is empty.')
        return None

    second_sets = [c for c in (row_info.get('Involved_Second_Sets_for_RE_and_NonRE_Tech') or [])
                   if c and c != '-']
    if not second_sets:
        second_sets = [None]

    cfg = {
        'tag': tag,
        'up_group': up_group,
        'down_group': down_group,
        'params': params,
        'second_sets': second_sets,
        'involved_scen': [str(sc).strip() for sc in (row_info.get('Involved_Scenarios') or [])
                          if str(sc).strip() and str(sc).strip() != '-'],
    }

    if is_follower:
        # Everything else is inherited from the primary.
        return cfg

    values_per_future = row_info.get('Values')
    if not values_per_future:
        print(f'    {tag} [X_Num={x_num}]: SKIPPED - no LHS draws were stored for this row. '
              f'Check X_Mathematical_Type (use e.g. Time_Series or Step).')
        return None

    try:
        initial_year_int = int(row_info.get('Initial_Year_of_Uncertainty'))
    except (TypeError, ValueError):
        initial_year_int = None

    balance_mode, fixed_total = parse_secondary_balance_mode(
        row_info.get('Sum_To_Value_Raw', row_info.get('Sum_To_Value')))

    # The master variable rescales ordinary perturbations in PART 3. A SECONDARY
    # row reads its RAW draw (a share target under SHARE mode, a multiplier
    # otherwise), where a master rescaling would be meaningless. Say so loudly
    # instead of silently ignoring the column.
    _infl = str(row_info.get('Master_Influence', 'NO')).strip().upper()
    if _infl in ('MASTER', 'DIRECT', 'INDIRECT'):
        print(f'    {tag} [X_Num={x_num}]: WARNING - Master_Influence={_infl} is IGNORED on '
              f'SECONDARY rows; the raw Min_Value/Max_Value draw is used. Clear the cell to '
              f'silence this.')

    if balance_mode == 'SHARE':
        _bad = [v for v in values_per_future
                if isinstance(v, (int, float)) and (v < 0.0 or v > 1.0)]
        if _bad:
            print(f'    {tag} [X_Num={x_num}]: WARNING - Sum_To_Value=SHARE means Min_Value/'
                  f'Max_Value are TARGET SHARES and must sit in [0, 1], but {len(_bad)} sampled '
                  f'value(s) fall outside it (e.g. {_bad[0]}). They will be clamped.')

    cfg.update({
        'values_per_future': values_per_future,
        'initial_year': initial_year_int,
        'is_step': str(row_info.get('Math_Type', '')).strip() in ('Step', 'Constant'),
        'balance_mode': balance_mode,
        'fixed_total': fixed_total,
    })
    return cfg


def apply_secondary_reallocation(inherited_scenarios, scenario_list, all_futures,
                                 experiment_dictionary, df_params_sets_vari,
                                 dict_sets_structure, time_range_vector, log_dir=None):
    """Apply every SECONDARY row of the Uncertainty_Table, plus its followers.

    Runs after PART 3, so the values it reads are the ones the ordinary
    perturbations already produced. See the header block above for the full
    description of the interface columns, the balancing modes and the
    SECONDARY_DEP follower rows.

    Returns
    -------
    list of (x_num, scenario, future, parameter, second_set, region, year,
             member, group, old, new) tuples
    """
    # ------------------------------------------------------------- inventory
    # Printed unconditionally so a row that never fires is obvious from the log
    # rather than from an empty output file three steps downstream.
    _flag_of = {xn: str(experiment_dictionary[xn].get('Dependency_Flag', 'NO')).strip().upper()
                for xn in sorted(experiment_dictionary.keys())}
    _sec_rows = {xn: fl for xn, fl in _flag_of.items() if fl in SECONDARY_ALL_FLAGS}
    print(f'    SECONDARY: scanned {len(_flag_of)} Uncertainty_Table row(s); '
          f'{len(_sec_rows)} carry a SECONDARY flag.')
    if _sec_rows:
        for xn, fl in _sec_rows.items():
            _ri = experiment_dictionary[xn]
            print(f'      X_Num={xn}: {fl} | param={_ri.get("Exact_Parameters_Involved_in_Osemosys")} '
                  f'| Sum_To_Value_Raw={_ri.get("Sum_To_Value_Raw")!r} '
                  f'| Math_Type={_ri.get("Math_Type")!r} '
                  f'| Values stored={"YES" if _ri.get("Values") else "NO"} '
                  f'| scenarios={_ri.get("Involved_Scenarios")} '
                  f'| RE={len(_ri.get("RE_Techs") or [])} NonRE={len(_ri.get("NonRE_Techs") or [])}')
    else:
        print(f'      Distinct Dependency values seen: {sorted(set(_flag_of.values()))}')
        print(f'      -> No row reached the experiment with Dependency=SECONDARY. Check the '
              f'spelling of the Dependency cell in Interface_RDM.xlsx.')

    corrections = []
    n_rows_active = 0
    last_year_default = None
    if time_range_vector:
        try:
            last_year_default = int(time_range_vector[-1])
        except (TypeError, ValueError):
            last_year_default = None

    def run_row(x_num, cfg, factors_in, factors_out, primary_initial_year=None):
        """Walk the model data for one row.

        factors_in  -- None for a primary (it computes its own factors);
                       for a follower, the {(scen, fut, region, year): (f_up, f_down)}
                       map recorded by its primary.
        factors_out -- dict the primary fills in for its followers (None for a follower).
        """
        is_follower = factors_in is not None
        stats = {'clamped': 0, 'missing_second': 0, 'no_factor': 0, 'conflicts': 0}

        for scen in scenario_list:
            if scen not in inherited_scenarios:
                continue
            if cfg['involved_scen'] and str(scen) not in cfg['involved_scen']:
                continue
            sets_structure = dict_sets_structure.get(scen) if dict_sets_structure else None

            for fut in all_futures:
                if fut not in inherited_scenarios[scen]:
                    continue

                m_final = None
                if not is_follower:
                    # Future f (1-based) maps to LHS draw index f-1, the same
                    # convention used by fut_id in PART 3.
                    try:
                        m_final = float(cfg['values_per_future'][fut - 1])
                    except (IndexError, TypeError, ValueError):
                        continue
                    if m_final != m_final:   # NaN is not an exception
                        continue

                scen_data = inherited_scenarios[scen][fut]

                for parameter in cfg['params']:
                    pdata = scen_data.get(parameter)
                    if pdata is None or not pdata.get('value'):
                        continue

                    member_key = resolve_member_key(
                        parameter, pdata, cfg['up_group'] + cfg['down_group'],
                        df_params_sets_vari, sets_structure)
                    if member_key is None:
                        if fut == all_futures[0]:
                            print(f'    {cfg["tag"]} WARNING [X_Num={x_num}]: could not locate the '
                                  f'technology/commodity column of {parameter} in scenario {scen!r}; '
                                  f'skipping this parameter.')
                        continue

                    has_region = 'r' in pdata
                    n_entries = len(pdata['value'])

                    for second_set in cfg['second_sets']:
                        # Locate the column carrying the second-set filter. As in
                        # fix_re_nonre_share_per_row, a declared-but-missing second
                        # set is a hard skip: running unfiltered could reallocate
                        # rows that belong to a different group entirely.
                        second_key = None
                        if second_set is not None:
                            for candidate in pdata.keys():
                                if candidate in ('value', 'y', 'r', member_key):
                                    continue
                                try:
                                    if second_set in [str(v) for v in pdata[candidate]]:
                                        second_key = candidate
                                        break
                                except TypeError:
                                    continue
                            if second_key is None:
                                stats['missing_second'] += 1
                                continue

                        # (region, year) -> {member: [row indices]}
                        grouped = {}
                        for i in range(n_entries):
                            member = str(pdata[member_key][i])
                            if member not in cfg['up_group'] and member not in cfg['down_group']:
                                continue
                            if second_key is not None and str(pdata[second_key][i]) != second_set:
                                continue
                            region = str(pdata['r'][i]) if has_region else ''
                            try:
                                year = int(pdata['y'][i])
                            except (TypeError, ValueError):
                                continue
                            if not is_follower and cfg['initial_year'] is not None \
                                    and year < cfg['initial_year']:
                                continue
                            grouped.setdefault((region, year), {}).setdefault(member, []).append(i)

                        for (region, year), members in sorted(grouped.items()):
                            up_idx, down_idx = [], []
                            for member, idx_list in members.items():
                                if member in cfg['up_group']:
                                    up_idx.extend(idx_list)
                                else:
                                    down_idx.extend(idx_list)

                            if is_follower:
                                # Replay the primary's factors. A follower does not
                                # re-balance: it only multiplies, so it does not need
                                # both groups to be present at this (region, year).
                                pair = factors_in.get((scen, fut, region, year))
                                if pair is None:
                                    # Years before the primary's onset carry no factor
                                    # BY DESIGN; only report gaps after that point.
                                    if primary_initial_year is None or year >= primary_initial_year:
                                        stats['no_factor'] += 1
                                    continue
                                factor_up, factor_down = pair
                            else:
                                if not up_idx or not down_idx:
                                    continue
                                frac = secondary_year_fraction(
                                    year, cfg['initial_year'], last_year_default,
                                    cfg['is_step'])
                                if frac <= 0.0:
                                    # Identity year (typically the onset year of a ramp).
                                    # Record it anyway so followers see a factor rather
                                    # than a gap, and report nothing.
                                    if factors_out is not None:
                                        factors_out.setdefault((scen, fut, region, year), (1.0, 1.0))
                                    continue
                                m_year = 1.0 + (m_final - 1.0) * frac

                                sum_up = sum(float(pdata['value'][i]) for i in up_idx)
                                sum_down = sum(float(pdata['value'][i]) for i in down_idx)

                                if cfg['balance_mode'] == 'SHARE':
                                    # Min_Value/Max_Value are the TARGET SHARE of the
                                    # gaining group, as a fraction of the listed members.
                                    # The group's share is walked from wherever the other
                                    # perturbations left it toward that target, so the
                                    # last model year lands exactly on the sampled share
                                    # and the total is conserved by construction.
                                    total = sum_up + sum_down
                                    if total <= 0.0 or sum_up == 0.0 or sum_down == 0.0:
                                        continue
                                    s_target = m_final
                                    if s_target < 0.0 or s_target > 1.0:
                                        s_target = min(max(s_target, 0.0), 1.0)
                                        stats['clamped'] += 1
                                    s_now = sum_up / total
                                    s_year = s_now + (s_target - s_now) * frac
                                    factor_up = (s_year * total) / sum_up
                                    factor_down = ((1.0 - s_year) * total) / sum_down
                                elif cfg['balance_mode'] in ('MIRROR', 'INVERSE'):
                                    factor_up = m_year
                                    if cfg['balance_mode'] == 'MIRROR':
                                        factor_down = 2.0 - m_year
                                    else:
                                        factor_down = (1.0 / m_year) if m_year != 0 else 0.0
                                    if factor_down < 0.0:
                                        factor_down = 0.0
                                        stats['clamped'] += 1
                                else:
                                    if sum_up == 0.0 or sum_down == 0.0:
                                        # Nothing to move, or nowhere to move it from.
                                        continue
                                    target = (sum_up + sum_down) \
                                        if cfg['balance_mode'] == 'CONSERVE_SUM' \
                                        else float(cfg['fixed_total'])
                                    sum_up_new = sum_up * m_year
                                    if sum_up_new > target:
                                        # The gaining group cannot swallow more than the
                                        # whole target: cap it and empty the losing group
                                        # rather than writing negative values.
                                        sum_up_new = target
                                        stats['clamped'] += 1
                                    factor_up = sum_up_new / sum_up
                                    factor_down = (target - sum_up_new) / sum_down
                                    if factor_down < 0.0:
                                        factor_down = 0.0

                                if factors_out is not None:
                                    key = (scen, fut, region, year)
                                    prev = factors_out.get(key)
                                    if prev is None:
                                        factors_out[key] = (factor_up, factor_down)
                                    elif abs(prev[0] - factor_up) > 1e-9 \
                                            or abs(prev[1] - factor_down) > 1e-9:
                                        # Several parameters / second sets on one primary
                                        # produced different factors for the same
                                        # (region, year). Followers can only replay one
                                        # pair, so the FIRST is kept.
                                        stats['conflicts'] += 1

                            for group_name, idx_list, factor in (('up', up_idx, factor_up),
                                                                 ('down', down_idx, factor_down)):
                                if abs(factor - 1.0) < 1e-12:
                                    continue
                                for i in idx_list:
                                    old = float(pdata['value'][i])
                                    new = round(old * factor, 10)
                                    if abs(old - new) > 1e-12:
                                        pdata['value'][i] = new
                                        corrections.append((x_num, scen, fut, parameter,
                                                            second_set if second_set is not None else '-',
                                                            region, year, str(pdata[member_key][i]),
                                                            group_name, old, new))
        return stats

    def report(x_num, cfg, stats):
        tag = cfg['tag']
        if stats['missing_second']:
            print(f'    {tag} WARNING [X_Num={x_num}]: a declared second set was absent from the '
                  f'data in {stats["missing_second"]} (scenario, future, parameter) case(s); those '
                  f'groups were left untouched.')
        if stats['clamped']:
            print(f'    {tag} WARNING [X_Num={x_num}]: the losing group was clamped at zero in '
                  f'{stats["clamped"]} (region, year) case(s) - the sampled multiplier exceeds what '
                  f'the group can give up. Consider lowering Max_Value.')
        if stats['no_factor']:
            print(f'    {tag} WARNING [X_Num={x_num}]: the primary produced no factor for '
                  f'{stats["no_factor"]} (region, year) case(s), usually years before its '
                  f'Initial_Year_of_Uncertainty. Those entries were left untouched.')
        if stats['conflicts']:
            print(f'    {tag} WARNING [X_Num={x_num}]: this primary produced conflicting factors '
                  f'for {stats["conflicts"]} (region, year) case(s) across its parameters/second '
                  f'sets. Followers replay the FIRST pair; split the row if that is not intended.')

    # ------------------------------------------------------------------ rows
    # Sorted by X_Num so a SECONDARY_DEP row can attach to the SECONDARY row
    # immediately above it. The chain must be contiguous, exactly like the
    # YES_*/DEP chains handled in PART 3.
    primary_factors = None
    primary_xnum = None
    primary_initial_year = None

    for x_num in sorted(experiment_dictionary.keys()):
        row_info = experiment_dictionary[x_num]
        flag = str(row_info.get('Dependency_Flag', 'NO')).strip().upper()

        if flag == SECONDARY_FLAG:
            cfg = read_secondary_row(x_num, row_info, is_follower=False)
            if cfg is None:
                primary_factors, primary_xnum, primary_initial_year = None, None, None
                continue
            n_rows_active += 1
            _total_txt = f' (total={cfg["fixed_total"]})' if cfg['balance_mode'] == 'FIXED_TOTAL' else ''
            if cfg['balance_mode'] == 'SHARE':
                _vals = [v for v in cfg['values_per_future'] if isinstance(v, (int, float))]
                if _vals:
                    _total_txt = f' (target share {min(_vals):.4f}..{max(_vals):.4f})'
            print(f'    SECONDARY [X_Num={x_num}]: params={cfg["params"]}, '
                  f'gaining={cfg["up_group"]}, losing={cfg["down_group"]}, '
                  f'second_sets={cfg["second_sets"]!r}, balance={cfg["balance_mode"]}{_total_txt}, '
                  f'from_year={cfg["initial_year"]}, profile={"step" if cfg["is_step"] else "ramp"}')
            factors = {}
            stats = run_row(x_num, cfg, factors_in=None, factors_out=factors)
            report(x_num, cfg, stats)
            primary_factors, primary_xnum = factors, x_num
            primary_initial_year = cfg['initial_year']

        elif flag == SECONDARY_DEP_FLAG:
            if primary_factors is None:
                print(f'    SECONDARY_DEP [X_Num={x_num}]: SKIPPED - no SECONDARY row directly '
                      f'above it. A follower must sit immediately below its primary (only other '
                      f'SECONDARY_DEP rows may come between).')
                continue
            cfg = read_secondary_row(x_num, row_info, is_follower=True)
            if cfg is None:
                continue
            n_rows_active += 1
            print(f'    SECONDARY_DEP [X_Num={x_num}]: follows X_Num={primary_xnum} | '
                  f'params={cfg["params"]}, gaining={cfg["up_group"]}, '
                  f'losing={cfg["down_group"]}, second_sets={cfg["second_sets"]!r}')
            stats = run_row(x_num, cfg, factors_in=primary_factors, factors_out=None,
                            primary_initial_year=primary_initial_year)
            report(x_num, cfg, stats)

        else:
            # Any other row ends the chain.
            primary_factors, primary_xnum, primary_initial_year = None, None, None

    if log_dir and corrections:
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, 'secondary_reallocation.log')
        with open(log_path, 'w') as fh:
            fh.write('x_num,scenario,future,parameter,second_set,region,year,member,group,old,new\n')
            for row in corrections:
                fh.write(','.join(str(x) for x in row) + '\n')

    if n_rows_active == 0:
        print('    SECONDARY: no rows use Dependency=SECONDARY.')
    elif corrections:
        print(f'    SECONDARY: applied {len(corrections)} reallocation(s) across all futures.')
    else:
        print('    SECONDARY: no reallocations applied (check the sampled range and Initial_Year).')

    return corrections

####
def set_first_list( Executed_Scenario ):
    #
    # Get the directory of the current script
    current_script_path = os.path.dirname(os.path.abspath(__file__))
    # Construct the full path to the Excel file, relative to the script's directory
    dir_futures = os.path.join(current_script_path, 'Experimental_Platform', 'Futures', Executed_Scenario)
    first_list_raw = os.listdir( dir_futures )
    #
    global first_list
    first_list = [e for e in first_list_raw if ( '.csv' not in e ) and ( 'Table' not in e ) and ( '.py' not in e ) and ( '__pycache__' not in e ) ]

############################################################################################################################################################################################################
# <<< NUMERICAL RE-SOLVE: read the solution status from a CPLEX .sol (XML) header.
CPLEX_STAT_OPTIMAL_INFEAS = 5   # "optimal with unscaled infeasibilities"
def _cplex_sol_status(sol_path):
    """Return (solutionStatusValue:int|None, solutionStatusString:str) from a CPLEX .sol file."""
    try:
        with open(sol_path, 'r', errors='ignore') as fh:
            head = fh.read(8000)
    except OSError:
        return None, ''
    m_val = re.search(r'solutionStatusValue="(\d+)"', head)
    m_str = re.search(r'solutionStatusString="([^"]*)"', head)
    return (int(m_val.group(1)) if m_val else None,
            m_str.group(1) if m_str else '')

############################################################################################################################################################################################################
def main_executer(n1, Executed_Scenario, time_vector, scenario_list,solver,osemosys_model,parameters_to_print,threads_cplex_gurobi=1,time_cbc=0):
    print('# ' + str(n1+1) + ' of ' + Executed_Scenario )
    set_first_list( Executed_Scenario )
    file_aboslute_address = os.path.abspath("0_experiment_manager.py")
    file_adress = os.path.dirname(os.path.abspath(__file__))
    #
    case_address = os.path.join(file_adress, 'Experimental_Platform', 'Futures', Executed_Scenario, first_list[n1] )
    #
    str_scen_fut = first_list[n1].split('_')
    str_scen, str_fut = str_scen_fut[0], str_scen_fut[-1]

    if str_scen in scenario_list:
        #
        this_case = [ e for e in os.listdir( case_address ) if '.txt' in e ]
        #
        str_start = "start /B start cmd.exe @cmd /k cd " + file_adress
        #
        data_file = case_address.replace('./','').replace('/','\\') + '\\' + str( this_case[0] )
        output_file = case_address.replace('./','').replace('/','\\') + '\\' + str( this_case[0] ).replace('.txt','') + '_Output'
        #
        model_file = os.path.join(file_adress.replace('1_Experiment',''), osemosys_model)
        
        if solver == 'glpk':
            str_solve = 'glpsol -m '+ str( model_file ) +' -d ' + str( data_file )  +  " -o " + str( output_file ) + '.txt'
        else:
            str_matrix = 'glpsol -m ' + str( model_file ) + ' -d ' + str( data_file ) + ' --wlp ' + str( output_file ) + '.lp --check'
            os.system( str_start and str_matrix )
            
            if solver == 'cbc':
                str_solve = 'cbc ' + str( output_file ) + '.lp sec ' + str( time_cbc ) + ' solve -solu ' + str( output_file ) + '.sol'

            elif solver == 'cplex':
                if os.path.exists(output_file + '.sol'):
                    shutil.os.remove(output_file + '.sol')
                # <<< CPLEX TIME LIMIT: per-future log file + wall-clock time limit (seconds)
                # read from the Setup sheet's Time_CBC cell. 0/blank -> no limit (a literal
                # 'set timelimit 0' would stop CPLEX immediately).
                cplex_opts = (
                    '"set threads ' + str( threads_cplex_gurobi ) + '" '
                    '"set logfile ' + str( output_file ) + '.log" '
                )
                if time_cbc and int(time_cbc) > 0:
                    cplex_opts += '"set timelimit ' + str( int(time_cbc) ) + '" '
                str_solve = ('cplex -c "read ' + str( output_file ) + '.lp" '
                             + cplex_opts +
                             '"optimize" "write ' + str( output_file ) + '.sol"')

            elif solver == 'gurobi':
                if os.path.exists(output_file + '.sol'):
                    shutil.os.remove(output_file + '.sol')
                str_solve = 'gurobi_cl Threads=' + str( threads_cplex_gurobi ) + ' ResultFile=' + str( output_file ) + '.sol ' + str( output_file ) + '.lp'
        os.system( str_start and str_solve )
        time.sleep(1)
        #
        # <<< NUMERICAL RE-SOLVE: CPLEX status 5 = "optimal with unscaled infeasibilities"
        # (optimal on the scaled model, but constraint violations above tolerance once
        # unscaled). Re-solve once with numerically safer settings so the future ends up
        # cleanly 'optimal' or 'infeasible'. If status 5 persists, the .sol is kept but a
        # flag file is written so the future can be excluded from RDM metrics.
        if solver == 'cplex' and os.path.exists(output_file + '.sol'):
            _st_code, _st_str = _cplex_sol_status(output_file + '.sol')
            if _st_code == CPLEX_STAT_OPTIMAL_INFEAS:
                print(f'!!! {str_scen}_{str_fut}: "{_st_str}" -> numerically safe CPLEX re-solve')
                shutil.copyfile(output_file + '.sol', output_file + '_first_attempt.sol')
                os.remove(output_file + '.sol')
                str_resolve = ('cplex -c "set read scale 1" "read ' + str( output_file ) + '.lp" '
                               '"set threads ' + str( threads_cplex_gurobi ) + '" '
                               '"set logfile ' + str( output_file ) + '_resolve.log" ')
                if time_cbc and int(time_cbc) > 0:
                    str_resolve += '"set timelimit ' + str( int(time_cbc) ) + '" '
                str_resolve += ('"set emphasis numerical y" '
                                '"set lpmethod 2" '
                                '"set simplex tolerances markowitz 0.5" '
                                '"display problem stats" '
                                '"optimize" '
                                '"display solution quality" '
                                '"write ' + str( output_file ) + '.sol"')
                os.system( str_resolve )
                time.sleep(1)
                if os.path.exists(output_file + '.sol'):
                    _st2_code, _st2_str = _cplex_sol_status(output_file + '.sol')
                    print(f'    {str_scen}_{str_fut}: re-solve status = {_st2_str} ({_st2_code})')
                    if _st2_code == CPLEX_STAT_OPTIMAL_INFEAS:
                        with open(output_file + '_NUMERICAL_WARNING.txt', 'w') as _fw:
                            _fw.write(f'{str_scen}_{str_fut}: still "{_st2_str}" after numerically safe re-solve.\n'
                                      f'Treat as numerically unreliable; exclude from RDM metrics.\n'
                                      f'See {output_file}_resolve.log (problem stats + solution quality).\n')
                else:
                    print(f'    {str_scen}_{str_fut}: re-solve wrote no .sol (infeasible or time limit). '
                          f'See {output_file}_resolve.log')
        #

        if solver == 'cbc' or solver == 'cplex' or solver == 'gurobi':
            # <<< CPLEX TIME LIMIT: a timed-out or infeasible future may leave no .sol;
            # skip post-processing instead of crashing this process.
            if not os.path.exists(output_file + '.sol'):
                print(f'!!! No .sol for {str_scen}_{str_fut} (time limit or infeasible) '
                      f'-- skipping post-processing. See {output_file}.log')
                return
            AUX.data_processor_new(output_file + '.sol',
                                   './workflow/1_Experiment/0_From_Confection/B1_Model_Structure.xlsx',
                                   str_scen,
                                   str_fut,
                                   solver,
                                   parameters_to_print,
                                   'parquet')
        elif solver == 'glpk':
            AUX.data_processor_new(output_file + '.txt',
                                   './workflow/1_Experiment/0_From_Confection/B1_Model_Structure.xlsx',
                                   str_scen,
                                   str_fut,
                                   solver,
                                   parameters_to_print,
                                   'parquet')
        #
        # AUX.create_output_dataset_future_0(n1, str_scen, time_vector, first_list,'./workflow/1_Experiment/0_From_Confection/B1_Model_Structure.xlsx')
        #
        # AUX.create_output_dataset_future_00(0, time_vector, first_list,'./workflow/1_Experiment/0_From_Confection/B1_Model_Structure.xlsx')
    #
    else:
        print('!!! At execution, we skip: future ', str_fut, ' and scenario ', str_scen, ' !!!' )
        #
    #
def function_C_mathprog_parallel( fut_index, scen, inherited_scenarios, unpackaged_useful_elements, num_time_slices_SDP):
    #
    scenario_list =                     unpackaged_useful_elements[0]
    S_DICT_sets_structure =             unpackaged_useful_elements[1]
    S_DICT_params_structure =           unpackaged_useful_elements[2]
    list_param_default_value =          unpackaged_useful_elements[3]
    print_adress =                      unpackaged_useful_elements[4]
    all_futures =                       unpackaged_useful_elements[5]
    parameters_in_the_model =           unpackaged_useful_elements[7]
    parameters_without_values =         unpackaged_useful_elements[8]
    special_sets =                      unpackaged_useful_elements[9]
    #
    list_param_default_value_params = list( list_param_default_value['Parameter'] )
    list_param_default_value_value = list( list_param_default_value['Default_Value'] )
    #
    # header = ['Scenario','Parameter','REGION','TECHNOLOGY','COMMODITY','EMISSION','MODE_OF_OPERATION','TIMESLICE','YEAR','SEASON','DAYTYPE','DAILYTIMEBRACKET','STORAGE','STORAGEINTRADAY','STORAGEINTRAYEAR','UDC','Value']
    header_indices = ['Scenario','Parameter','r','t','f','e','m','l','y','ls','ld','lh','s','sd','sy','u','value']
    #
    fut = all_futures[fut_index]
    #
    print('# This is future:', fut, ' and scenario ', scenario_list[scen] )
    #
    try:
        # Get the directory of the current script
        current_script_path = os.path.dirname(os.path.abspath(__file__))
        # Construct the full path to the Excel file, relative to the script's directory
        scen_file_dir = os.path.join(current_script_path, print_adress, str( scenario_list[scen] ), str( scenario_list[scen] ) + '_' + str( fut ))
        os.makedirs( scen_file_dir, exist_ok=True )
    except OSError as exc:
        if exc.errno != errno.EEXIST:
            raise
        pass
    #
    this_scenario_data = inherited_scenarios[ scenario_list[scen] ][ fut ]
    #
    g_path = os.path.join(current_script_path, print_adress, str( scenario_list[scen] ), str( scenario_list[scen] ) + '_' + str( fut ),str( scenario_list[scen] ) + '_' + str( fut ) + '.txt')
    # print(g_path)
    g= open( g_path ,"w+")
    g.write( '###############\n#    Sets     #\n###############\n#\n' )
    # g.write( 'set DAILYTIMEBRACKET :=  ;\n' )
    # g.write( 'set DAYTYPE :=  ;\n' )
    # g.write( 'set SEASON :=  ;\n' )
    # g.write( 'set STORAGE :=  ;\n' )
    #
    for n1 in range( len( S_DICT_sets_structure['set'] ) ):
        if S_DICT_sets_structure['number_of_elements'][n1] >= 0:
            g.write( 'set ' + S_DICT_sets_structure['set'][n1] + ' := ' )
            #
            for n2 in range( S_DICT_sets_structure['number_of_elements'][n1] ):
                if S_DICT_sets_structure['set'][n1] == 'YEAR' or S_DICT_sets_structure['set'][n1] == 'MODE_OF_OPERATION':
                    g.write( str( int( S_DICT_sets_structure['elements_list'][n1][n2] ) ) + ' ' )
                else:
                    g.write( str( S_DICT_sets_structure['elements_list'][n1][n2] ) + ' ' )
            g.write( ';\n' )
    #
    g.write( '\n' )
    g.write( '###############\n#    Parameters     #\n###############\n#\n' )
    #
    for p in range( len( list( this_scenario_data.keys() ) ) ):
        #
        this_param = list( this_scenario_data.keys() )[p]
        #
        default_value_list_params_index = list_param_default_value_params.index( this_param )
        default_value = float( list_param_default_value_value[ default_value_list_params_index ] )
        #
        this_param_index = S_DICT_params_structure['parameter'].index( this_param )
        this_param_keys = S_DICT_params_structure['index_list'][this_param_index]
        #
        if len( this_scenario_data[ this_param ]['value'] ) != 0:
            #
            if len(this_param_keys) != 2:
                g.write( 'param ' + this_param + ' default ' + str( default_value ) + ' :=\n' )
            else:
                g.write( 'param ' + this_param + ' default ' + str( default_value ) + ' :\n' )
            #
            #-----------------------------------------#
            if len(this_param_keys) == 1: #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$
                second_last_set_element = this_scenario_data[ this_param ][ this_param_keys[0] ] # header_indices.index( this_param_keys[-2] ) ]
                second_last_set_element_unique = [] # list( set( second_last_set_element ) )
                for u in range( len( second_last_set_element ) ):
                    if second_last_set_element[u] not in second_last_set_element_unique:
                        second_last_set_element_unique.append( second_last_set_element[u] )

                #
                for s in range( len( second_last_set_element_unique ) ):
                    g.write( second_last_set_element_unique[s] + ' ' )
                    value_indices = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[0] ] ) if x == str( second_last_set_element_unique[s] ) ]
                    these_values = []
                    for val in range( len( value_indices ) ):
                        these_values.append( this_scenario_data[ this_param ]['value'][ value_indices[val] ] )
                    for val in range( len( these_values ) ):
                        g.write( str( these_values[val] ) + ' ' )
                    g.write('\n') #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$
            #-----------------------------------------#
            elif len(this_param_keys) == 2: #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$
                # get the last and second last parameters of the list:
                last_set_element = this_scenario_data[ this_param ][ this_param_keys[-1] ] # header_indices.index( this_param_keys[-1] ) ]
                last_set_element_unique = [] # list( set( last_set_element ) )
                for u in range( len( last_set_element ) ):
                    if last_set_element[u] not in last_set_element_unique:
                        last_set_element_unique.append( last_set_element[u] )
                #
                for y in range( len( last_set_element_unique ) ):
                    g.write( str( last_set_element_unique[y] ) + ' ')
                g.write(':=\n')
                #
                second_last_set_element = this_scenario_data[ this_param ][ this_param_keys[-2] ] # header_indices.index( this_param_keys[-2] ) ]
                second_last_set_element_unique = [] # list( set( second_last_set_element ) )
                for u in range( len( second_last_set_element ) ):
                    if second_last_set_element[u] not in second_last_set_element_unique:
                        second_last_set_element_unique.append( second_last_set_element[u] )
                if this_param_keys[-2] == 'l':
                    second_last_set_element_unique_temp = second_last_set_element_unique
                    second_last_set_element_unique = []
                    for sdp in range(num_time_slices_SDP):
                        second_last_set_element_unique.append(second_last_set_element_unique_temp[sdp])
                #
                for s in range( len( second_last_set_element_unique ) ):
                    g.write( second_last_set_element_unique[s] + ' ' )
                    value_indices = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[-2] ] ) if x == str( second_last_set_element_unique[s] ) ]
                    these_values = []
                    for val in range( len( value_indices ) ):
                        these_values.append( this_scenario_data[ this_param ]['value'][ value_indices[val] ] )
                    for val in range( len( these_values ) ):
                        g.write( str( these_values[val] ) + ' ' )
                    g.write('\n') #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$
            #%%%
            elif len(this_param_keys) == 3:
                this_set_element_unique_all = []
                for pkey in range( len(this_param_keys)-2 ):
                    for i in range( 2, len(header_indices)-1 ):
                        if header_indices[i] == this_param_keys[pkey]:
                            this_set_element = this_scenario_data[ this_param ][ header_indices[i] ]
                    this_set_element_unique_all.append( list( set( this_set_element ) ) )
                #
                this_set_element_unique_1 = deepcopy( this_set_element_unique_all[0] )
                #
                for n1 in range( len( this_set_element_unique_1 ) ): #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$
                    g.write( '[' + str( this_set_element_unique_1[n1] ) + ',*,*]:\n' )
                    # get the last and second last parameters of the list:
                    last_set_element = this_scenario_data[ this_param ][ this_param_keys[-1] ] # header_indices.index( this_param_keys[-1] ) ]
                    last_set_element_unique = [] # list( set( last_set_element ) )
                    for u in range( len( last_set_element ) ):
                        if last_set_element[u] not in last_set_element_unique:
                            last_set_element_unique.append( last_set_element[u] )
                    #
                    for y in range( len( last_set_element_unique ) ):
                        g.write( str( last_set_element_unique[y] ) + ' ')
                    g.write(':=\n')
                    #
                    second_last_set_element = this_scenario_data[ this_param ][ this_param_keys[-2] ] #header_indices.index( this_param_keys[-2] ) ]
                    second_last_set_element_unique = [] # list( set( second_last_set_element ) )
                    for u in range( len( second_last_set_element ) ):
                        if second_last_set_element[u] not in second_last_set_element_unique:
                            second_last_set_element_unique.append( second_last_set_element[u] )
                    #
                    for s in range( len( second_last_set_element_unique ) ):
                        g.write( second_last_set_element_unique[s] + ' ' )
                        #
                        value_indices_s = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[-2] ] ) if x == str( second_last_set_element_unique[s] ) ]
                        value_indices_n1 = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[0] ] ) if x == str( this_set_element_unique_1[n1] ) ]
                        #
                        r_index = set(value_indices_s) & set(value_indices_n1)
                        #
                        value_indices = list( r_index )
                        value_indices.sort()
                        #
                        these_values = []
                        for val in range( len( value_indices ) ):
                            these_values.append( this_scenario_data[ this_param ]['value'][ value_indices[val] ] )
                        for val in range( len( these_values ) ):
                            g.write( str( these_values[val] ) + ' ' )
                        g.write('\n') #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$
            #%%%
            elif len(this_param_keys) == 4:
                this_set_element_unique_all = []
                for pkey in range( len(this_param_keys)-2 ):
                    for i in range( 2, len(header_indices)-1 ):
                        if header_indices[i] == this_param_keys[pkey]:
                            this_set_element = this_scenario_data[ this_param ][ header_indices[i] ]
                            this_set_element_unique_all.append( list( set( this_set_element ) ) )
                #
                this_set_element_unique_1 = deepcopy( this_set_element_unique_all[0] )
                this_set_element_unique_2 = deepcopy( this_set_element_unique_all[1] )
                this_set_element_unique_2.sort()
                #
                for n1 in range( len( this_set_element_unique_1 ) ):
                    count_storage = 0
                    for n2 in range( len( this_set_element_unique_2 ) ): #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$
                        g.write( '[' + str( this_set_element_unique_1[n1] ) + ',' + str( this_set_element_unique_2[n2] ) + ',*,*]:\n' )
                        # get the last and second last parameters of the list:
                        last_set_element = this_scenario_data[ this_param ][ this_param_keys[-1] ] # header_indices.index( this_param_keys[-1] ) ]
                        last_set_element_unique = [] # list( set( last_set_element ) )
                        #
                        second_last_set_element = this_scenario_data[ this_param ][ this_param_keys[-2] ] # header_indices.index( this_param_keys[-2] ) ]
                        second_last_set_element_unique = [] # list( set( second_last_set_element ) )
                        
                        for u in range( len( last_set_element ) ):
                            if last_set_element[u] not in last_set_element_unique:
                                last_set_element_unique.append( last_set_element[u] )
                        
                        for u in range( len( second_last_set_element ) ):
                            if second_last_set_element[u] not in second_last_set_element_unique:
                                second_last_set_element_unique.append( second_last_set_element[u] )
                        
                        #
                        if this_param == 'TechnologyToStorage' or this_param == 'TechnologyFromStorage':
                            last_set_element = this_scenario_data[ this_param ][ this_param_keys[-2] ]
                            last_set_element_unique = []
                            second_last_set_element = this_scenario_data[ this_param ][ this_param_keys[-1] ]
                            second_last_set_element_unique = [] 
                            for u in range( len( last_set_element ) ):
                                if last_set_element[u] not in last_set_element_unique:
                                    last_set_element_unique.append( last_set_element[u] )
                            
                            for u in range( len( second_last_set_element ) ):
                                if second_last_set_element[u] not in second_last_set_element_unique:
                                    second_last_set_element_unique.append( second_last_set_element[u] )
                                    
                                    
                        for y in range( len( last_set_element_unique ) ):
                            if this_param == 'TechnologyToStorage' or this_param == 'TechnologyFromStorage':
                                g.write( str( second_last_set_element_unique[count_storage]  ) + ' ')
                            else:
                                g.write( str( last_set_element_unique[y] ) + ' ')
                        if this_param != 'TechnologyToStorage' or this_param != 'TechnologyFromStorage':
                            g.write(':=\n')
                        else:
                            g.write( str( last_set_element_unique[y] ) + ' ')
                        
                        if this_param == 'TechnologyToStorage' or this_param == 'TechnologyFromStorage':
                            second_last_set_element_unique_iter = [this_set_element_unique_2[n2]]
                        else:
                            second_last_set_element_unique_iter = second_last_set_element_unique
                        
                        if this_param_keys[-2] == 'l':
                            second_last_set_element_unique_iter_temp = second_last_set_element_unique_iter
                            second_last_set_element_unique_iter = []
                            for sdp in range(num_time_slices_SDP):
                                second_last_set_element_unique_iter.append(second_last_set_element_unique_iter_temp[sdp])
                        
                        #
                        for s in range( len( second_last_set_element_unique_iter ) ):                                  
                            if (this_param == 'TechnologyToStorage' or this_param == 'TechnologyFromStorage'):
                                for p in range(len(second_last_set_element_unique_iter)):
                                    value_indices_s = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[-2] ] ) if x == str( second_last_set_element_unique[s] ) ]
                                    value_indices_n1 = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[0] ] ) if x == str( this_set_element_unique_1[n1] ) ]
                                    value_indices_n2 = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[1] ] ) if x == str( this_set_element_unique_2[n2] ) ]
                                    # r_index = set(value_indices_s) & set(value_indices_n1) & set(value_indices_n2)
                                    r_index = set(value_indices_n1) & set(value_indices_n2)
                                    value_indices = list( r_index )
                                    value_indices.sort()
                                    #
                                    these_values = []
                                    for val in range( len( value_indices ) ):
                                        these_values.append( this_scenario_data[ this_param ]['value'][ value_indices[val] ] )
                                    if these_values != []:
                                        if p == 0:
                                            # g.write( second_last_set_element_unique[count_storage] + ' ' )
                                            g.write( last_set_element_unique[y] + ' ' )
                                    for val in range( len( these_values ) ):
                                        g.write( str( these_values[val] ) + ' ' )
                                count_storage += 1
                            #
                            else:
                                value_indices_s = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[-2] ] ) if x == str( second_last_set_element_unique[s] ) ]
                                value_indices_n1 = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[0] ] ) if x == str( this_set_element_unique_1[n1] ) ]
                                value_indices_n2 = [ i for i, x in enumerate( this_scenario_data[ this_param ][ this_param_keys[1] ] ) if x == str( this_set_element_unique_2[n2] ) ]
                                r_index = set(value_indices_s) & set(value_indices_n1) & set(value_indices_n2)
                                value_indices = list( r_index )
                                value_indices.sort()
                                #
                                these_values = []
                                for val in range( len( value_indices ) ):
                                    these_values.append( this_scenario_data[ this_param ]['value'][ value_indices[val] ] )
                                if these_values != []:
                                    g.write( second_last_set_element_unique[s] + ' ' )                                    
                                for val in range( len( these_values ) ):
                                    g.write( str( these_values[val] ) + ' ' )
                            if these_values != []:
                                g.write('\n') #$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$$

            #%%%
            if len(this_param_keys) == 5:
                # print(5, p, this_param)
                this_set_element_unique_all = []
                last_set_element_unique = []
                second_last_set_element_unique = []
                for pkey in range(len(this_param_keys)-2):
                    for i in range(2, len(header_indices)-1):
                        if header_indices[i] == this_param_keys[pkey]:
                            this_set_element = this_scenario_data[this_param][header_indices[i]]
                            this_set_element_unique_all.append(list(set(this_set_element)))
                #
                this_set_element_unique_1 = deepcopy(this_set_element_unique_all[0])
                this_set_element_unique_2 = deepcopy(this_set_element_unique_all[1])

                last_set_element = np.array(this_scenario_data[this_param][this_param_keys[-1]])
                last_set_element_unique = np.unique(last_set_element)

                second_last_set_element = np.array(this_scenario_data[this_param][this_param_keys[-2]])
                second_last_set_element_unique = np.unique(second_last_set_element)

                long_list1 = this_scenario_data[this_param][this_param_keys[1]]
                long_list2 = this_scenario_data[this_param][this_param_keys[2]]
                concat_result = list(map(lambda x, y: x + '-' + y, long_list1, long_list2))
                concat_result_set = list(set(concat_result))
                
                # print('second_last_set_element',second_last_set_element)
                # sys.exit()
                n1_faster_temp = str()
                n2_faster_temp = str()
                second_last_set_element_unique_temp = str()
                nx_temp = 0.11
                
                for n1 in range(len(this_set_element_unique_1)):
                    for nx in range(len(concat_result_set)):
                        n1_faster = concat_result_set[nx].split('-')[0]
                        n2_faster = concat_result_set[nx].split('-')[1]

                        for s in range(len(second_last_set_element_unique)):
                            value_indices_s = [i for i, x in enumerate(this_scenario_data[this_param][this_param_keys[-2]]) if x == str(second_last_set_element_unique[s])]
                            value_indices_n1 = [i for i, x in enumerate(this_scenario_data[this_param][this_param_keys[0]]) if x == str(this_set_element_unique_1[n1])]
                            value_indices_n2 = [i for i, x in enumerate(this_scenario_data[this_param][this_param_keys[1]]) if x == str(n1_faster)]
                            value_indices_n3 = [i for i, x in enumerate(this_scenario_data[this_param][this_param_keys[2]]) if x == str(n2_faster)]

                            r_index = set(value_indices_s) & set(value_indices_n1) & set(value_indices_n2) & set(value_indices_n3)
                            value_indices = list(r_index)
                            value_indices.sort()
                            

                            if len(value_indices) != 0:
                                if nx != nx_temp:    
                                    g.write('[' + str(this_set_element_unique_1[n1]) + ',' + str(n1_faster) + ',' + str(n2_faster) + ',*,*]:\n')

                                    for y in range(len(last_set_element_unique)):
                                        g.write(str(last_set_element_unique[y]) + ' ')
                                    g.write(':=\n')

                                g.write(second_last_set_element_unique[s] + ' ')

                                these_values = []
                                for val in range(len(value_indices)):
                                    these_values.append(this_scenario_data[this_param]['value'][value_indices[val]])
                                for val in range(len(these_values)):
                                    g.write(str(these_values[val]) + ' ')
                                
                                nx_temp = nx
                                    
                                g.write('\n')


            #-----------------------------------------#
            g.write( ';\n\n' )

    #
    # remember the default values for printing:
    for param_without_values in parameters_without_values:
        this_param_default_value = list_param_default_value.loc[list_param_default_value["Parameter"] == param_without_values, "Default_Value"].values[0]
        g.write(f'param {param_without_values} default {this_param_default_value} :=\n;\n')
    # for new_final_set in special_sets:
    #     g.write(new_final_set)
    g.write('#\n' + 'end;\n')
    g.close()
    #
    # Pre-process the data file to add commodity-technology-mode sets and CRF/PvAnnuity
    from preprocess_data import main as preprocess_main
    preprocess_main(g_path, g_path)
    #
    ###########################################################################################################################
    # Furthermore, we must print the inputs separately for fast deployment of the input matrix:
    basic_header_elements = [ 'Future.ID', 'Strategy.ID', 'Strategy', 'Commodity', 'Technology', 'Emission', 'TimeSlice',
                             'Year', 'Mode_of_operation', 'Season', 'Daytype', 'Dailytimebracket', 'Storage', 'Storageintraday',
                             'Storageintrayear', 'Udc']#
    #
    parameters_to_print = parameters_in_the_model
    #
    input_params_table_headers = basic_header_elements + parameters_to_print
    all_data_row = []
    all_data_row_partial = []
    #
    combination_index = {}   # <<< COMBINATION-KEY FIX: label tuple -> row position
    synthesized_all_data_row = []
    #
    # memory elements for all OSeMOSYS indexes:
    index_config = {
        'f':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        't':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'e':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'l':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '000' },
        'y':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'm':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'ls': { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'ld': { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'lh': { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        's':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'sd': { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'sy': { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
        'u':  { 'unique_list': [], 'counter_list': [], 'unique_counter_list': [], 'counter': 1, 'padding': '0'   },
    }
    # Order must match basic_header_elements (after Future.ID, Strategy.ID, Strategy)
    index_keys_ordered = ['f', 't', 'e', 'l', 'y', 'm', 'ls', 'ld', 'lh', 's', 'sd', 'sy', 'u']
    #
    for p in range( len( parameters_to_print ) ):
        #
        this_p_index = S_DICT_params_structure[ 'parameter' ].index( parameters_to_print[p] )
        this_p_index_list = S_DICT_params_structure[ 'index_list' ][ this_p_index ]
        # print('ACA')
        # print(parameters_to_print[p])
        # print(this_p_index_list)
        #
        for n in range( 0, len( this_scenario_data[ parameters_to_print[p] ][ 'value' ] ) ):
            #
            single_data_row = []
            single_data_row_partial = []
            #
            single_data_row.append( fut )
            single_data_row.append( scen )
            single_data_row.append( scenario_list[scen] )
            #
            # <<< COMBINATION-KEY FIX: the row key is the TUPLE of the actual set labels.
            # It used to be the per-set counters glued together without a separator
            # (e.g. f=1,t=23 and f=12,t=3 both gave '123'), so two different label
            # combinations could share a key. The second one's value was then written
            # onto the first one's row and its own row never appeared in *_Input.csv /
            # .parquet (e.g. OutputActivityRatio LNDOTCHI/CRPOTC landed on
            # BSTOPTOURHET/TOURHET). The solver's .txt file was never affected; only
            # this input table (and everything read from it) was.
            key_parts = []
            #
            for key in index_keys_ordered:
                if key in this_p_index_list:
                    value = this_scenario_data[ parameters_to_print[p] ][key][n]
                    single_data_row.append(value)
                    key_parts.append(str(value))
                else:
                    single_data_row.append('')
                    key_parts.append('')
            #
            this_combination = tuple(key_parts)
            #
            for aux_p in range( len(basic_header_elements), len(basic_header_elements) + len( parameters_to_print ) ):
                if aux_p == p + len(basic_header_elements):
                    single_data_row.append( this_scenario_data[ parameters_to_print[p] ][ 'value' ][n] ) # Filling the correct data point
                    single_data_row_partial.append( this_scenario_data[ parameters_to_print[p] ][ 'value' ][n] )
                else:
                    single_data_row.append( '' )
                    single_data_row_partial.append( '' )
            #
            all_data_row.append( single_data_row )
            all_data_row_partial.append( single_data_row_partial )
            #
            if this_combination not in combination_index:
                combination_index[ this_combination ] = len( synthesized_all_data_row )
                synthesized_all_data_row.append( single_data_row )
            else:
                ref_combination_index = combination_index[ this_combination ]
                ref_parameter_index = input_params_table_headers.index( parameters_to_print[p] )
                synthesized_all_data_row[ ref_combination_index ][ ref_parameter_index ] = deepcopy( single_data_row_partial[ ref_parameter_index-len( basic_header_elements ) ] )
                #
            #
        #
    #
    ###########################################################################################################################

    # Make a DataFrame with the data
    param_parquet_path = os.path.join(current_script_path, 'Experimental_Platform', 'Futures', scenario_list[scen], str( scenario_list[scen] ) + '_' + str( fut ), str( scenario_list[scen] ) + '_' + str( fut ) + '_Input.parquet')
    data_dict = {header: [row[i] for row in synthesized_all_data_row] for i, header in enumerate(input_params_table_headers)}
    df = pd.DataFrame(data_dict)

    # Define the columns to exclude in lowercase
    columns_to_exclude = [
        'strategy', 'future.id', 'region', 'commodity', 'technology', 'emission',
        'timeslice', 'mode_of_operation', 'season', 'daytype',
        'dailytimebracket', 'storage', 'storageintraday', 'storageintrayear',
        'udc', 'scen_fut'
    ]
    
    # Loop through all columns, normalize names before comparing
    for col in df.columns:
        if col.lower() not in columns_to_exclude:  # Case-insensitive check
            try:
                df[col] = pd.to_numeric(df[col], errors='coerce')  # Convert to float, NaNs for invalids
                df[col] = df[col].fillna(0)  # Replace NaNs
                df = df.dropna(subset=[col])  # Drop rows with remaining NaNs
            except Exception as e:
                print(f"Warning: Could not convert column {col} to numeric: {e}")



    
    dic_columnas={'Commodity':'COMMODITY','Technology':'TECHNOLOGY','Emission':'EMISSION','Season':'SEASON','Year':'YEAR','TimeSlice':'TIMESLICE','Region':'REGION',
                  'Mode_of_operation':'MODE_OF_OPERATION', 'Daytype':'DAYTYPE', 'Dailytimebravket':'DAILYTIMEBRACKET', 'Storage':'STORAGE', 'Storageintraday':'STORAGEINTRADAY',
                  'Storageintrayear':'STORAGEINTRAYEAR', 'Udc':'UDC'}
    df = df.rename(columns=dic_columnas)
    # Save as Parquet file
    df.to_parquet(param_parquet_path, engine='pyarrow', index=False)
    df.to_csv(param_parquet_path.replace('parquet','csv'), index=False, sep=';')

    
    
    
    
    # param_txt_path = param_parquet_path.replace('_Input','.txt')
    
    # # Isolate params in subfiles
    # data_per_param, special_sets = AUX.isolate_params(param_txt_path)
    # # print(param_txt_path,scen)
    # # print(data_per_param)
    
    # # Generate CSV parameters files for each scenario
    # list_dataframes, dict_dataframes, parameters_without_values = AUX.generate_df_per_param(scenario_list[scen], 
    #                                     data_per_param,
    #                                     num_time_slices_SDP)

    # # Create future 0 input dataset'
    # AUX.create_input_dataset_future_0(list_dataframes,
    #                                   scenario_list[scen],
    #                                   scen,
    #                                   fut,
    #                                   g_path.replace('.txt',''))
    
    
    # return data_per_param
#

#
if __name__ == '__main__':
    
    # Take the solver from the script call
    main_path = sys.argv
    solver = main_path[1]
    osemosys_model = main_path[2]
    Interface_RDM = main_path[3]
    shape_file = main_path[4]
    
    # solver = 'cplex'
    # osemosys_model = 'model.v.5.4.txt'
    # Interface_RDM = r'C:\Users\ClimateLeadGroup\Desktop\CLG_repositories\osemosys-rdm\src\Interface_RDM.xlsx'
    # shape_file = r'C:\Users\ClimateLeadGroup\Desktop\CLG_repositories\osemosys-rdm\src\workflow\2_Miscellaneous\shape_of_demand.csv'

    book=pd.ExcelFile(Interface_RDM)
    '''
    Let us define parameters to print 
    '''
    parameters_to_print = book.parse( 'To_Print' , 0)
    
    '''
    Let us define some control inputs internally:
    '''
    # generator_or_executor = 'None'
    generator_or_executor = 'Both'
    # generator_or_executor = 'Generator'
    # generator_or_executor = 'Executor'
    inputs_txt_csv = 'Both'
    # inputs_txt_csv = 'csv'
    parallel_or_linear = 'Parallel'
    # parallel_or_linear = 'Linear'
    


    #############################################################################################################################
    '''
    # 1.A) We extract the strucute setup of the model based on 'Structure.xlsx'
    '''
    # Get the directory of the current script
    current_script_path = os.path.dirname(os.path.abspath(__file__))
    # Construct the full path to the Excel file, relative to the script's directory
    structure_filename = os.path.join(current_script_path, '0_From_Confection', 'B1_Model_Structure.xlsx')
    structure_file = pd.ExcelFile(structure_filename)
    structure_sheetnames = structure_file.sheet_names  # see all sheet names
    sheet_sets_structure = pd.read_excel(open(structure_filename, 'rb'),
                                         header=None,
                                         sheet_name=structure_sheetnames[0])
    sheet_params_structure = pd.read_excel(open(structure_filename, 'rb'),
                                           header=None,
                                           sheet_name=structure_sheetnames[1])
    sheet_vars_structure = pd.read_excel(open(structure_filename, 'rb'),
                                         header=None,
                                         sheet_name=structure_sheetnames[2])

    S_DICT_sets_structure = {'set':[],'initial':[],'number_of_elements':[],'elements_list':[]}
    for col in range(1,len(sheet_sets_structure.iloc[1, 1:].tolist())+1):
        S_DICT_sets_structure['set'].append( sheet_sets_structure.iat[0, col] )
        S_DICT_sets_structure['initial'].append( sheet_sets_structure.iat[1, col] )
        S_DICT_sets_structure['number_of_elements'].append( int( sheet_sets_structure.iat[2, col] ) )
        #
        element_number = int( sheet_sets_structure.iat[2, col] )
        this_elements_list = []
        if element_number >= 0:
            for n in range( 1, element_number+1 ):
                this_elements_list.append( sheet_sets_structure.iat[2+n, col] )
        S_DICT_sets_structure['elements_list'].append( this_elements_list )
    #
    S_DICT_params_structure = {'category':[],'parameter':[],'number_of_elements':[],'index_list':[]}
    param_category_list = []
    for col in range(1,len(sheet_params_structure.iloc[1, 1:].tolist())+1):
        if str( sheet_params_structure.iat[0, col] ) != '':
            param_category_list.append( sheet_params_structure.iat[0, col] )
        S_DICT_params_structure['category'].append( param_category_list[-1] )
        S_DICT_params_structure['parameter'].append( sheet_params_structure.iat[1, col] )
        S_DICT_params_structure['number_of_elements'].append( int( sheet_params_structure.iat[2, col] ) )
        #
        index_number = int( sheet_params_structure.iat[2, col] )
        this_index_list = []
        for n in range(1, index_number+1):
            this_index_list.append( sheet_params_structure.iat[2+n, col] )
        S_DICT_params_structure['index_list'].append( this_index_list )
    #
    S_DICT_vars_structure = {'category':[],'variable':[],'number_of_elements':[],'index_list':[]}
    var_category_list = []
    for col in range(1,len(sheet_vars_structure.iloc[1, 1:].tolist())+1):
        if str( sheet_vars_structure.iat[0, col] ) != '':
            var_category_list.append( sheet_vars_structure.iat[0, col] )
        S_DICT_vars_structure['category'].append( var_category_list[-1] )
        S_DICT_vars_structure['variable'].append( sheet_vars_structure.iat[1, col] )
        S_DICT_vars_structure['number_of_elements'].append( int( sheet_vars_structure.iat[2, col] ) )
        #
        index_number = int( sheet_vars_structure.iat[2, col] )
        this_index_list = []
        for n in range(1, index_number+1):
            this_index_list.append( sheet_vars_structure.iat[2+n, col] )
        S_DICT_vars_structure['index_list'].append( this_index_list )    
    #############################################################################################################################
    global time_range_vector # This is the variable that manages time throughout the experiment
    time_range_vector = [ int(i) for i in S_DICT_sets_structure[ 'elements_list' ][0] ]
    
    global final_year
    final_year = time_range_vector[-1]
    global initial_year
    initial_year = time_range_vector[0]
    
    '''
    For all effects, read all the user-defined scenarios in future 0, created by hand in Base_Runs_Generator.py ;
    These data parameters serve as the basis to implement the experiment.
    '''

    '''
    Part 1: the experiment data generator for N samplles that are DEFINED BY USER
    Part 2: read all relevant inputs based on the SPD heritage
    Part 3: the manipulation of the base data where applicable and generation of new data
        (read the column 'Explored_Parameter_is_Relative_to_Baseline' of Uncertainty_Table)
        NOTE: part 3 has a strict manipulation procedure
        NOTE: part 3 must execute the experiment entirely
    CONTROL ACTION 1: Select the scenario that you want to generate (USER INPUT).
    CONTROL ACTION 2: select all the futures that you want to process in this run, from beginning to end
    Part 4: print the new .txt files
    '''
    
    setup_table = book.parse( 'Setup' , 0)
    scenarios_to_reproduce = str( setup_table.loc[ 0 ,'Scenario_to_Reproduce'] )
    experiment_ID = str( setup_table.loc[ 0 ,'Experiment_ID'] )
    region = str( setup_table.loc[ 0 ,'Region'] )
    threads_cplex_gurobi = int( setup_table.loc[ 0 ,'Threads_CPLEX_Gurobi'] )
    time_cbc = int( setup_table.loc[ 0 ,'Time_CBC'] )
    # EV sign-correction configuration (read from Setup sheet, semicolon-separated)
    _raw_conv = setup_table.loc[ 0 ,'EV_Conventional_Patterns']
    _raw_elec = setup_table.loc[ 0 ,'EV_Electric_Pattern']
    _raw_udcs = setup_table.loc[ 0 ,'EV_UDCs']
    ev_config_is_empty = (
        pd.isna(_raw_conv) or str(_raw_conv).strip() == '' or
        pd.isna(_raw_elec) or str(_raw_elec).strip() == '' or
        pd.isna(_raw_udcs) or str(_raw_udcs).strip() == ''
    )
    if ev_config_is_empty:
        conv_patterns = []
        elec_pattern  = ''
        ev_udcs       = []
        print('    WARNING: EV sign-correction config is incomplete in Setup sheet '
              '(EV_Conventional_Patterns, EV_Electric_Pattern, or EV_UDCs is empty). '
              'UDC EV sign correction will be SKIPPED.')
    else:
        conv_patterns = str(_raw_conv).split(';')
        elec_pattern  = str(_raw_elec).strip()
        ev_udcs       = str(_raw_udcs).split(';')
    df_Params_Sets_Vari = book.parse( 'Params_Sets_Vari' )
    
    # Step 1: Remove the 'parameter' column and store its values to use as index
    new_index = df_Params_Sets_Vari['parameter'].reset_index(drop=True)
    df_Params_Sets_Vari1=df_Params_Sets_Vari
    df_Params_Sets_Vari = df_Params_Sets_Vari.drop(columns='parameter')
    
    # Step 2: Replace NaN values in the index (empty cells) with meaningful labels
    new_index = new_index.fillna('')  # Replace NaN with empty strings
    new_index.iloc[0] = 'Number'      # Rename first row index
    new_index.iloc[1] = 'Set1'        # Rename second row index
    new_index.iloc[2] = 'Set2'        # Rename third row index
    new_index.iloc[3] = 'Set3'        # Rename fourth row index
    
    # Step 3: Assign the updated labels as the new index of the DataFrame
    df_Params_Sets_Vari.index = new_index
    
    # Step 4: Extract the mapping from the existing dictionary
    initials = S_DICT_sets_structure['initial']
    full_names = S_DICT_sets_structure['set']
    
    # Step 5: Create a dictionary for easy replacement: {'y': 'YEAR', ...}
    replacement_dict = dict(zip(initials, full_names))
    
    # Step 6: Define the rows (index values) that need to be processed
    rows_to_replace = ['Set1', 'Set2', 'Set3']
    
    # Step 7: Replace the values in those rows using the mapping
    for row in rows_to_replace:
        df_Params_Sets_Vari.loc[row] = df_Params_Sets_Vari.loc[row].replace(replacement_dict)

    #
    # global Initial_Year_of_Uncertainty
    # Initial_Year_of_Uncertainty = int( setup_table.loc[ 0 ,'Initial_Year_of_Uncertainty'] )
    
    '''''
    ################################# PART 1 #################################
    '''''
    print('1: I start by reading the Uncertainty Table and systematically perturbing the paramaters.')
    uncertainty_table = book.parse( 'Uncertainty_Table' )
    # use .loc to access [row, column name]
    # experiment_variables = list( uncertainty_table.columns )
    #
    np.random.seed( 555 )
    P = len( uncertainty_table.index ) # variables to vary
    N = int( setup_table.loc[ 0 ,'Number_of_Runs'] )  # number of samples

    # Here we need to define the number of elements that need to be included in the hypercube
    # list_xlrm_IDs = uncertainty_table['XLRM_ID']
    # ignore_indices = [p for p in range(len(list_xlrm_IDs)) if list_xlrm_IDs[p] == 'none']  # these are positions where we should not ask for a lhs sample
    ignore_indices = []                  
    subtracter = 0
    col_idx = {}
    for p in range( P ):
        if p in ignore_indices:
            subtracter += 1
            col_idx.update({p:'none'})
        else:
            col_idx.update({p:p-subtracter})

    hypercube = lhs( P-subtracter , samples = N )
    # hypercube[p] gives vector with values of variable p across the N futures, hence len( hypercube[p] ) = N
    experiment_dictionary = {}
    # all_dataset_address = './1_Baseline_Modelling/'

    # Ciclo para N futuros
    for n in range( N ):
        this_future_X_change_direction = [] # up or down
        this_future_X_change = [] # this is relative to baseline
        this_future_X_param = [] # this is NOT relative to baseline
        this_future_X_intermediate = [] # TWO-ANCHOR: sampled multiplier at the intermediate year (None if row not two-anchor)
        this_future_X_start_year_list = [] # <<< MOVING YEAR: per-future sampled onset year
        this_future_X_change_direction_year = [] # up or down
        this_future_X_change_year = [] # this is relative to baseline
        this_future_X_param_year = [] # this is NOT relative to baseline
        #
        X_Num_unique = []
        X_Num = []
        X_Cat = []
        # Exact_Param_Num = []
        
        # Ciclo para P lineas de uncertidumbre
        for p in range( P ):
            # Here we extract crucial infromation for each row:
            #
            math_type = str( uncertainty_table.loc[ p ,'X_Mathematical_Type'] )
            Explored_Parameter_of_X = str( uncertainty_table.loc[ p ,'Explored_Parameter_of_X'] )
            #
            Involved_Scenarios = str( uncertainty_table.loc[ p ,'Involved_Scenarios'] ).replace(' ','').split(';')
            Involved_First_Sets_in_Osemosys = str( uncertainty_table.loc[ p ,'Involved_First_Sets_in_Osemosys'] ).replace(' ','').split(';')
            Involved_Second_Sets_in_Osemosys = str( uncertainty_table.loc[ p ,'Involved_Second_Sets_in_Osemosys'] ).replace(' ','').split(';')
            Involved_Third_Sets_in_Osemosys = str( uncertainty_table.loc[ p ,'Involved_Third_Sets_in_Osemosys'] ).replace(' ','').split(';')
            # Emission_Involved = str( uncertainty_table.loc[ p ,'Emission_Involved'] ).replace(' ','').split(';')
            # Emission_Mode_Operations = str( uncertainty_table.loc[ p ,'Emission_Mode_Operations'] ).replace(' ','').split(';')
            Exact_Parameters_Involved_in_Osemosys = str( uncertainty_table.loc[ p ,'Exact_Parameters_Involved_in_Osemosys'] ).replace(' ','').split(';')
            Exact_X = str( uncertainty_table.loc[ p ,'X_Plain_English_Description'] )
            Initial_Year_of_Uncertainty_EP = int( uncertainty_table.loc[ p ,'Initial_Year_of_Uncertainty'] )

            # <<< MOVING YEAR: optional 2nd anchor year. If 'Initial_Year_2' is a real
            # year, the START year is SAMPLED per future in [Initial_Year, Initial_Year_2].
            Initial_Year_2_EP = None
            if 'Initial_Year_2' in uncertainty_table.columns:
                _iy2_raw = uncertainty_table.loc[p, 'Initial_Year_2']
                if str(_iy2_raw).strip() not in _EMPTY_CELL:
                    Initial_Year_2_EP = int(float(_iy2_raw))
                    if Initial_Year_2_EP < Initial_Year_of_Uncertainty_EP:
                        Initial_Year_of_Uncertainty_EP, Initial_Year_2_EP = Initial_Year_2_EP, Initial_Year_of_Uncertainty_EP

            # <<< MASTER VARIABLE: read influence flag (MASTER / DIRECT / INDIRECT / NO).
            Master_Influence_Flag = 'NO'
            if 'Master_Influence' in uncertainty_table.columns:
                _mi_raw = str(uncertainty_table.loc[p, 'Master_Influence']).strip().upper()
                if _mi_raw in ('MASTER', 'DIRECT', 'INDIRECT'):
                    Master_Influence_Flag = _mi_raw
            # Emssion_year_0 = str( uncertainty_table.loc[ p ,'Emssion_year_0'] )

            # Read Dependency column (for complementary dependencies between consecutive rows)
            # Supported values:
            #   NO        – independent row (no dependency)
            #   DEP       – this row is the dependent (its values are computed from the previous YES_* row)
            #   YES_ADD   – this row is the primary; next row (DEP) uses additive dependency
            #   YES_PROP  – this row is the primary; next row (DEP) uses proportional dependency
            #   YES_PROP_ELASTIC – primary; next row (DEP) uses proportional dependency
            #                      scaled by an LHS draw in the DEP row's [Min,Max]:
            #                      new_dep = baseline_dep * (new_pri/baseline_pri) * scale
            #   YES_ELAST – this row is the primary; next row (DEP) uses elastic dependency
            # YES and SI are kept as aliases for YES_ADD for backward compatibility
            try:
                Dependency_Flag = str(uncertainty_table.loc[p, 'Dependency']).strip().upper()
            except KeyError:
                # Column doesn't exist in older versions - default to NO
                Dependency_Flag = 'NO'

            # Normalize legacy values: YES/SI -> YES_ADD
            if Dependency_Flag in ['YES', 'SI']:
                Dependency_Flag = 'YES_ADD'

            # <<< YES_OFF: per-row zeroing offset, in YEARS, RELATIVE to the year the
            # primary switches off (Y). The dependent is zeroed from year Y + offset.
            #   -1 -> one year EARLIER than the primary  (dep dies in the primary's last active year)
            #    0 -> the SAME year as the primary
            #   +1 -> one year LATER than the primary
            # Read from the DEP row. Blank / missing column -> 0.
            Dep_Offset_Years_EP = 0
            if DEP_OFFSET_COL in uncertainty_table.columns:
                _off_raw = uncertainty_table.loc[p, DEP_OFFSET_COL]
                if str(_off_raw).strip() not in _EMPTY_CELL:
                    try:
                        Dep_Offset_Years_EP = int(float(_off_raw))
                    except (TypeError, ValueError):
                        if n == 0:
                            print(f"WARNING: Row X_Num={uncertainty_table.loc[p, 'X_Num']} has non-numeric "
                                  f"{DEP_OFFSET_COL}='{_off_raw}'. Defaulting to 0.")
                        Dep_Offset_Years_EP = 0

            # <<< RAMP_PLATEAU: optional inversion of the target-year draw. The year and
            # the multiplier share one hypercube draw, so by default a LATE target year
            # pairs with a HIGH multiplier. Set Invert_Year_Draw='YES' to flip that and
            # get the fast+high / slow+low pairing instead.
            _invert_year_draw = False
            if INVERT_YEAR_COL in uncertainty_table.columns:
                if str(uncertainty_table.loc[p, INVERT_YEAR_COL]).strip().upper() in (
                        'YES', 'Y', 'TRUE', '1', 'SI'):
                    _invert_year_draw = True

            # <<< RAMP_PLATEAU: read-time validation. These are configuration mistakes
            # that would otherwise fail silently (a flat row, or every future on one year).
            # <<< RAMP_PLATEAU / EXP_PLATEAU: both share the same interface contract
            # (Initial_Value_Multiplicative; sampled target year via Initial_Year_2; ramp
            # START via Intermediate_Year_of_Uncertainty), so both get the same read-time
            # validation. Messages name the actual math_type.
            if math_type in ('Ramp_Plateau', 'Exp_Plateau') and n == 0:
                _rp_id = uncertainty_table.loc[p, 'X_Num']
                if Explored_Parameter_of_X != 'Initial_Value_Multiplicative':
                    print(f"WARNING: Row X_Num={_rp_id} is {math_type} but "
                          f"Explored_Parameter_of_X='{Explored_Parameter_of_X}'. "
                          f"{math_type} always reads Min/Max as a multiplier on the "
                          f"baseline of the sampled target year; use "
                          f"'Initial_Value_Multiplicative'.")
                if Initial_Year_2_EP is None:
                    print(f"WARNING: Row X_Num={_rp_id} is {math_type} but "
                          f"Initial_Year_2 is blank, so the target year is FIXED at "
                          f"{Initial_Year_of_Uncertainty_EP} in every future.")
                _rp_start = (uncertainty_table.loc[p, 'Intermediate_Year_of_Uncertainty']
                             if 'Intermediate_Year_of_Uncertainty'
                             in uncertainty_table.columns else None)
                if _rp_start is None or str(_rp_start).strip() in _EMPTY_CELL:
                    print(f"WARNING: Row X_Num={_rp_id} is {math_type} but "
                          f"Intermediate_Year_of_Uncertainty (the RAMP START year) is "
                          f"blank. The ramp will start at the first model year.")
                elif int(float(_rp_start)) >= int(Initial_Year_of_Uncertainty_EP):
                    print(f"WARNING: Row X_Num={_rp_id} is {math_type} but the ramp "
                          f"start ({int(float(_rp_start))}) is not before the earliest "
                          f"target year ({Initial_Year_of_Uncertainty_EP}); the row "
                          f"will behave as a step.")

            # <<< SECONDARY: a post-processing reallocation row. It perturbs nothing on its
            # own and is neither a primary nor a dependent, so it never joins a YES_*/DEP chain.
            VALID_DEP_FLAGS = ['NO', 'DEP', 'YES_ADD', 'YES_PROP', 'YES_PROP_ELASTIC', 'YES_ELAST', 'YES_OFF',
                               SECONDARY_FLAG, SECONDARY_DEP_FLAG]
            if Dependency_Flag not in VALID_DEP_FLAGS and n == 0:
                print(f"WARNING: Row X_Num={uncertainty_table.loc[p, 'X_Num']} has invalid Dependency='{Dependency_Flag}'. Defaulting to NO. Valid: {VALID_DEP_FLAGS}")
                Dependency_Flag = 'NO'

            # Validate Dependency configuration
            # Note: Row 0 CAN have Dependency=YES_* (it means row 1 depends on row 0)
            if p == P-1 and Dependency_Flag in ['YES_ADD', 'YES_PROP', 'YES_PROP_ELASTIC', 'YES_ELAST', 'YES_OFF'] and n == 0:
                # Only print warning once (when n == 0)
                print(f"WARNING: Last row (X_Num={X_Num[-1]}) has Dependency={Dependency_Flag} but there's no next row to depend on it")

            # Validate that DEP rows are preceded by a YES_* row
            if Dependency_Flag == 'DEP' and p == 0 and n == 0:
                print(f"WARNING: First row (X_Num={uncertainty_table.loc[p, 'X_Num']}) has Dependency=DEP but there's no previous row to be primary")

            # Validate dependency chains at read time
            if p > 0 and n == 0:
                prev_flag = str(uncertainty_table.loc[p-1, 'Dependency']).strip().upper()
                if prev_flag in ['YES', 'SI']:
                    prev_flag = 'YES_ADD'
                # After a YES_* row, the next row must be DEP
                if prev_flag in ['YES_ADD', 'YES_PROP', 'YES_PROP_ELASTIC', 'YES_ELAST', 'YES_OFF'] and Dependency_Flag != 'DEP':
                    print(f"WARNING: Row X_Num={uncertainty_table.loc[p, 'X_Num']} should have Dependency=DEP (previous row has {prev_flag})")
                # A DEP row must have a YES_* or another DEP before it (chain back to YES_*)
                if Dependency_Flag == 'DEP' and prev_flag not in ['YES_ADD', 'YES_PROP', 'YES_PROP_ELASTIC', 'YES_ELAST', 'YES_OFF', 'DEP']:
                    print(f"WARNING: Row X_Num={uncertainty_table.loc[p, 'X_Num']} has Dependency=DEP but previous row has Dependency={prev_flag} (expected YES_* or DEP)")

            #
            #######################################################################
            # print(1,p)
            # print(2,p)
            # print(3,p)
            # sys.exit(3)
            X_Num.append( int( uncertainty_table.loc[ p ,'X_Num'] ) )
            X_Cat.append( str( uncertainty_table.loc[ p ,'X_Category'] ) )
            # Exact_Param_Num.append( int( uncertainty_table.loc[ p ,'Explored_Parameter_Number'] ) )
            #
            this_min = uncertainty_table.loc[ p , 'Min_Value' ]
            this_max = uncertainty_table.loc[ p , 'Max_Value' ]
            #
            # <<< RANGE ORDER GUARD: a row entered with Min_Value > Max_Value yields a
            # NEGATIVE scale, and scipy.stats.uniform.ppf then returns NaN for EVERY
            # future -- a silent poisoning of this row's sampled target. Order the
            # bounds (warning once) so the intended range is honoured. Correctly
            # ordered rows are unaffected: _lo_v/_hi_v == this_min/this_max.
            _lo_v = min(this_min, this_max)
            _hi_v = max(this_min, this_max)
            if _hi_v != this_max and n == 0:
                print(f"WARNING: Row X_Num={uncertainty_table.loc[p, 'X_Num']} has "
                      f"Min_Value ({this_min}) > Max_Value ({this_max}); bounds were "
                      f"reversed so the range samples correctly (scipy.ppf would "
                      f"otherwise return NaN for every future).")
            this_loc = _lo_v
            this_loc_scale = _hi_v - _lo_v

            
            #
            hyper_col_idx = col_idx[p]
            if hyper_col_idx != 'none':
                evaluation_value_preliminary = hypercube[n].item(hyper_col_idx)
            else:
                evaluation_value_preliminary = 1
            #
            # <<< DEGENERATE RANGE GUARD: scipy.stats.uniform.ppf returns NaN when
            # scale == 0 (i.e. Min_Value == Max_Value). A NaN here silently poisons
            # 'Values' for that row. Harmless for Shift rows (only the year is used),
            # but fatal for YES_ELAST, where 'Values' IS the elasticity: every
            # dependent value becomes NaN and the run dies downstream.
            if this_loc_scale == 0:
                evaluation_value = float(this_min)
            else:
                evaluation_value = scipy.stats.uniform.ppf(evaluation_value_preliminary, this_loc, this_loc_scale)
            #
            
            # this_min_year = uncertainty_table.loc[ p , 'Emis_min_year' ]
            # this_max_year = uncertainty_table.loc[ p , 'Emis_max_year' ]
            # #
            # if this_min_year != '-' and this_max_year != '-':
            #     this_loc_year = this_min_year
            #     this_loc_scale_year = this_max_year - this_min_year
            #     evaluation_value_year = scipy.stats.uniform.ppf(evaluation_value_preliminary, this_loc_year, this_loc_scale_year)
            #
            #######################################################################
            # here, we program the direction dependencies:
            # this_depending_on_X_list = str( uncertainty_table.loc[ p ,'Sign_Dependency_on_Specified_Xs'] ).replace(' ','').split(';')
            # if ( p > 1 ) and ( str( uncertainty_table.loc[ p ,'Sign_Dependency_on_Specified_Xs'] ) != 'n.a.' ) and ( len(this_depending_on_X_list) == 1 ):
            #     #
            #     depending_on_X = int( uncertainty_table.loc[ p ,'Sign_Dependency_on_Specified_Xs'] )
            #     #
            #     depending_on_X_index = X_Num.index( depending_on_X )
            #     # we modify the direction by changing this_loc and this_loc_scale:
            #     # we apply the correction only if the original probability is incompatible
            #     if str(this_future_X_change_direction[depending_on_X_index]) == 'down' and evaluation_value > 1: # this approach serves for symmentrical or assymetrical experiments
            #         this_loc_scale = 0.5*(this_max - this_min)
            #     elif str(this_future_X_change_direction[depending_on_X_index]) == 'up' and evaluation_value < 1: # this approach serves for symmentrical or assymetrical experiments
            #         this_loc = this_min + 0.5*(this_max - this_min)
            #     #
            #     evaluation_value = scipy.stats.uniform.ppf(evaluation_value_preliminary, this_loc, this_loc_scale)
            # #
            # #######################################################################
            # #
            # if str( uncertainty_table.loc[ p , 'Explored_Parameter_is_Relative_to_Baseline' ] ) == 'YES':
            #     if evaluation_value > 1:
            #         this_future_X_change_direction.append('up')
            #     else:
            #         this_future_X_change_direction.append('down')
            #     #
            #     this_future_X_change.append( evaluation_value )
            #     #
            #     this_future_X_param.append('n.a.')
            #     #

            ######################################################################
            # SAMPLING FIX (removed re-centring block):
            # A leftover unconditional remap here re-drew evaluation_value with a
            # halved scale, pivoting on whether the first-pass value was above or
            # below 1. Effect: symmetric ranges (e.g. 0.5-1.5) were compressed to
            # the middle half (0.75-1.25) with the draw inverted, and ranges
            # entirely above/below 1 (e.g. 0.5-1.0, -0.75--0.25) were folded into
            # one half (0.75-1.0, -0.5--0.25), leaving half the specified
            # uncertainty range unsampled. The first-pass plain-uniform draw at
            # `evaluation_value = uniform.ppf(u, min, max-min)` above is the
            # correct LHS mapping for ALL rows (single-anchor and two-anchor),
            # so the remap and the two-anchor UNDO that compensated for it are
            # both deleted. Only the range clamp is kept.
            ######################################################################
            evaluation_value = max(min(evaluation_value, _hi_v), _lo_v)   # <<< RANGE ORDER GUARD: clamp with ordered bounds
            #
            #######################################################################
            # NOTE: Dependency (YES_ADD/YES_PROP/YES_ELAST) is enforced at
            # value-level in Step 3 (application phase), not here in Step 1.
            # For YES_ADD and YES_PROP, the dependent row's LHS value is kept
            # but overridden during application. For YES_ELAST, the dependent
            # row's LHS value is used as the elasticity parameter (epsilon).
            #######################################################################
            if evaluation_value > 1:
                this_future_X_change_direction.append('up')
            else:
                this_future_X_change_direction.append('down')
            #
            this_future_X_change.append( evaluation_value )

            # <<< MASTER VARIABLE: if this row is the MASTER, force a whole integer
            # in [Min_Value, Max_Value] (e.g. 1..5), reusing this row's LHS draw.
            if Master_Influence_Flag == 'MASTER':
                _m_lo, _m_hi = int(this_min), int(this_max)
                _m_int = _m_lo + int(math.floor(evaluation_value_preliminary * (_m_hi - _m_lo + 1)))
                _m_int = max(_m_lo, min(_m_hi, _m_int))
                this_future_X_change[-1] = _m_int

            # <<< MOVING YEAR / LHS FIX: sample this future's onset from THIS ROW'S
            # HYPERCUBE DRAW, not from random.randint.
            # random.randint sits OUTSIDE the Latin Hypercube, so the onset year was
            # never stratified: with a modest N the sampled years clumped and the ends
            # of [Initial_Year, Initial_Year_2] could go unsampled entirely. Mapping the
            # raw LHS draw u in [0,1) onto the INCLUSIVE integer range (floor mapping,
            # identical to the MASTER variable above) inherits the hypercube's
            # stratification, so the onset years spread evenly across the FULL range.
            if Initial_Year_2_EP is not None:
                _y_lo = int(Initial_Year_of_Uncertainty_EP)
                _y_hi = int(Initial_Year_2_EP)
                # Two-anchor rows: the onset must stay strictly before the intermediate
                # anchor. Shrink the UPPER BOUND *before* the mapping -- clamping AFTER
                # the draw (the old behaviour) piled every over-cap future onto the cap
                # year instead of spreading them across the admissible range.
                # <<< RAMP_PLATEAU / EXP_PLATEAU: this cap is a TWO-ANCHOR rule (the onset
                # must precede the mid anchor). On a Ramp_Plateau/Exp_Plateau row the
                # intermediate year is the ramp START and sits BEFORE the sampled range, so
                # applying the cap would drive _y_hi below _y_lo and pin every future to one
                # year. Skip the cap for both.
                _im_y = uncertainty_table.loc[p, 'Intermediate_Year_of_Uncertainty'] if 'Intermediate_Year_of_Uncertainty' in uncertainty_table.columns else None
                if (math_type not in ('Ramp_Plateau', 'Exp_Plateau') and _im_y is not None
                        and str(_im_y).strip() not in _EMPTY_CELL):
                    _y_hi = min(_y_hi, int(float(_im_y)) - 1)
                if _y_hi < _y_lo:
                    _y_hi = _y_lo
                if hyper_col_idx != 'none':
                    _u_year = float(evaluation_value_preliminary)
                    if _invert_year_draw:
                        _u_year = 1.0 - _u_year
                    _y_int = _y_lo + int(math.floor(_u_year * (_y_hi - _y_lo + 1)))
                    this_future_X_start_year = max(_y_lo, min(_y_hi, _y_int))
                else:
                    # Row carries no hypercube column -> no LHS draw exists for it.
                    this_future_X_start_year = _y_lo
                    if n == 0:
                        print(f"WARNING: Row X_Num={uncertainty_table.loc[p, 'X_Num']} has Initial_Year_2 "
                              f"but no hypercube column; onset fixed at {_y_lo} (no sampling).")
            else:
                this_future_X_start_year = Initial_Year_of_Uncertainty_EP
            this_future_X_start_year_list.append(this_future_X_start_year)
            #
            # ===================== TWO-ANCHOR INTERMEDIATE DRAW =====================
            # Sample the intermediate-year multiplier PLAIN-uniform over
            # [Intermediate_Min, Intermediate_Max], reusing the SAME raw hypercube
            # draw (evaluation_value_preliminary) so each future's 2030 and final
            # points are correlated (coherent fan, lines do not cross). Plain-uniform
            # (NOT the symmetric-around-1 remap above) so ranges entirely below 1
            # (e.g. bpnt 2055) are preserved exactly.
            _int_min = uncertainty_table.loc[p, 'Intermediate_Min'] if 'Intermediate_Min' in uncertainty_table.columns else None
            _int_max = uncertainty_table.loc[p, 'Intermediate_Max'] if 'Intermediate_Max' in uncertainty_table.columns else None
            # Robust guard: rows without a two-anchor spec carry placeholders such
            # as '-', '', NaN, or 'n.a.'. Only activate when BOTH bounds are real
            # numbers; otherwise append None (single-anchor behavior).
            try:
                if (_int_min is not None and _int_max is not None
                        and str(_int_min).strip() not in ('', '-', 'nan', 'NaN', 'None', 'n.a.')
                        and str(_int_max).strip() not in ('', '-', 'nan', 'NaN', 'None', 'n.a.')):
                    this_future_X_intermediate.append(
                        float(_int_min) + evaluation_value_preliminary * (float(_int_max) - float(_int_min)))
                else:
                    this_future_X_intermediate.append(None)
            except (TypeError, ValueError):
                this_future_X_intermediate.append(None)
            # =======================================================================
            #
            this_future_X_param.append('n.a.')
            #
            #
            # if this_min_year != '-' and this_max_year != '-':
            #     if evaluation_value_year > 1: # this approach serves for symmentrical or assymetrical experiments
            #         this_loc_scale = 0.5*(this_max_year - this_min_year)
            #     elif evaluation_value_year < 1: # this approach serves for symmentrical or assymetrical experiments
            #         this_loc_year = this_min_year + 0.5*(this_max_year - this_min_year)
            #     #
            #     evaluation_value_year = scipy.stats.uniform.ppf(evaluation_value_preliminary, this_loc_year, this_loc_scale_year)
            #     #
            #     #######################################################################
            #     if evaluation_value_year > 1:
            #         this_future_X_change_direction_year.append('up')
            #     else:
            #         this_future_X_change_direction_year.append('down')
            #     #
            #     this_future_X_change_year.append( evaluation_value_year )
            #     #
            #     this_future_X_param_year.append('n.a.')
             #   
            #
            #######################################################################
            # We can now store all the information for each future in a dictionary:
            if n == 0: # the dictionary is created only when the first future appears
                #
                ###################################################################################################################################
                if int( uncertainty_table.loc[ p ,'X_Num'] ) not in X_Num_unique: #elif
                    #
                    X_Num_unique.append( int( uncertainty_table.loc[ p ,'X_Num'] ) )
                    #
                    # Relative_to_Baseline = str( uncertainty_table.loc[ p ,'Explored_Parameter_is_Relative_to_Baseline'] )
                    #
                    # experiment_dictionary.update( { X_Num_unique[-1]:{ 'Category':X_Cat[-1], 'Math_Type':math_type, 'Relative_to_Baseline':Relative_to_Baseline, 'Exact_X':Exact_X } } )
                    experiment_dictionary.update( { X_Num_unique[-1]:{ 'Category':X_Cat[-1], 'Math_Type':math_type, 'Exact_X':Exact_X } } )                                                                                                                       
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Involved_Scenarios':Involved_Scenarios })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Involved_First_Sets_in_Osemosys':Involved_First_Sets_in_Osemosys })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Involved_Second_Sets_in_Osemosys':Involved_Second_Sets_in_Osemosys })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Involved_Third_Sets_in_Osemosys':Involved_Third_Sets_in_Osemosys })
                    # experiment_dictionary[ X_Num_unique[-1] ].update({ 'Emission_Involved':Emission_Involved })
                    # experiment_dictionary[ X_Num_unique[-1] ].update({ 'Emission_Mode_Operations':Emission_Mode_Operations })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Exact_Parameters_Involved_in_Osemosys':Exact_Parameters_Involved_in_Osemosys })
                    
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Initial_Year_of_Uncertainty':Initial_Year_of_Uncertainty_EP })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Initial_Year_2':Initial_Year_2_EP })   # <<< MOVING YEAR
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Initial_Years':[0 for x in range( 1, N+1 ) ] })   # <<< MOVING YEAR
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Master_Influence':Master_Influence_Flag })   # <<< MASTER VARIABLE
                    # experiment_dictionary[ X_Num_unique[-1] ].update({ 'Emssion_year_0':Emssion_year_0 })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Dependency_Flag': Dependency_Flag })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Dep_Offset_Years': Dep_Offset_Years_EP })   # <<< YES_OFF
                    # <<< YES_PROP_ELASTIC / STEP-DEP: stash the row's declared Min/Max so the
                    # dependency block (Step 3) can (a) read the DEP row's scalar/step range and
                    # (b) read the PRIMARY row's range to place a Step-DEP level within [Min,Max].
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Min_Value': this_min })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Max_Value': this_max })
                    # Optional RE/non-RE coupling columns (opt-in per row).
                    # Populated only when the row encodes a sum-to-constant
                    # constraint between renewable and non-renewable technologies.
                    re_techs_list = []
                    nonre_techs_list = []
                    sum_to_value = None
                    sum_to_value_raw = None   # <<< SECONDARY: keeps keywords such as MIRROR/SUM
                    if 'RE_Techs' in uncertainty_table.columns:
                        raw = uncertainty_table.loc[p, 'RE_Techs']
                        if raw is not None and str(raw).strip() and str(raw).strip().lower() != 'nan':
                            re_techs_list = [t for t in str(raw).replace(' ', '').split(';') if t]
                    if 'NonRE_Techs' in uncertainty_table.columns:
                        raw = uncertainty_table.loc[p, 'NonRE_Techs']
                        if raw is not None and str(raw).strip() and str(raw).strip().lower() != 'nan':
                            nonre_techs_list = [t for t in str(raw).replace(' ', '').split(';') if t]
                    if 'Sum_To_Value' in uncertainty_table.columns:
                        raw = uncertainty_table.loc[p, 'Sum_To_Value']
                        if raw is not None and str(raw).strip() and str(raw).strip().lower() != 'nan':
                            # <<< SECONDARY: the untouched cell text is kept alongside the numeric
                            # reading, because SECONDARY rows also accept the keywords
                            # SUM / AUTO / MIRROR / INVERSE, which float() cannot represent.
                            sum_to_value_raw = str(raw).strip()
                            try:
                                sum_to_value = float(raw)
                            except (TypeError, ValueError):
                                sum_to_value = None
                    # <<< RE/NonRE SECOND-SET: dedicated column listing the second-set value(s)
                    # (e.g. UDC = PWRREN) that define the sum-to-constant group. It is read ONLY
                    # by fix_re_nonre_share_per_row, and is kept separate from
                    # Involved_Second_Sets_in_Osemosys (which drives the perturbation itself),
                    # so the RE/non-RE fix can be scoped independently of how the row is perturbed.
                    re_nonre_second_sets = []
                    if 'Involved_Second_Sets_for_RE_and_NonRE_Tech' in uncertainty_table.columns:
                        raw = uncertainty_table.loc[p, 'Involved_Second_Sets_for_RE_and_NonRE_Tech']
                        if raw is not None and str(raw).strip() and str(raw).strip().lower() != 'nan':
                            re_nonre_second_sets = [c for c in str(raw).replace(' ', '').split(';') if c and c != '-']
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'RE_Techs': re_techs_list })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'NonRE_Techs': nonre_techs_list })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Sum_To_Value': sum_to_value })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Sum_To_Value_Raw': sum_to_value_raw })   # <<< SECONDARY
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Involved_Second_Sets_for_RE_and_NonRE_Tech': re_nonre_second_sets })
                    # Optional two-anchor (intermediate-year) columns (opt-in per row).
                    # Both must be present to activate two-anchor interpolation.
                    intermediate_year = None
                    intermediate_value = None
                    if 'Intermediate_Year_of_Uncertainty' in uncertainty_table.columns:
                        raw = uncertainty_table.loc[p, 'Intermediate_Year_of_Uncertainty']
                        if raw is not None and str(raw).strip() and str(raw).strip().lower() != 'nan':
                            try:
                                intermediate_year = int(float(raw))
                            except (TypeError, ValueError):
                                intermediate_year = None
                    if 'Intermediate_Value' in uncertainty_table.columns:
                        raw = uncertainty_table.loc[p, 'Intermediate_Value']
                        if raw is not None and str(raw).strip() and str(raw).strip().lower() != 'nan':
                            try:
                                intermediate_value = float(raw)
                            except (TypeError, ValueError):
                                intermediate_value = None
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Intermediate_Year': intermediate_year })
                    # <<< PRE_TARGET_RAMP: confirm what was read for Value_at_Initial rows.
                    if Explored_Parameter_of_X == 'Value_at_Initial_year_of_uncertainty':
                        print(f"PRE_TARGET_RAMP: X_Num={uncertainty_table.loc[p, 'X_Num']} "
                              f"ramp start (Intermediate_Year_of_Uncertainty) read as "
                              f"{intermediate_year!r}; Initial_Year={Initial_Year_of_Uncertainty_EP}")
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Intermediate_Value': intermediate_value })
                    experiment_dictionary[ X_Num_unique[-1] ].update({ 'Futures':[x for x in range( 1, N+1 ) ] })
                    #
                    if math_type in ['Time_Series', 'Discrete_Investments', 'Mult_Adoption_Curve', 'Mult_Restriction', 'Mult_Restriction_Start', 'Mult_Restriction_End', 'Timeslices_Curve', 'Constant', 'Logistic', 'Linear', 'Step', 'Shift', 'Ramp_Plateau', 'Exp_Plateau']:
                        experiment_dictionary[ X_Num_unique[-1] ].update({ 'Explored_Parameter_of_X':Explored_Parameter_of_X } )
                        experiment_dictionary[ X_Num_unique[-1] ].update({ 'Values':[0.0 for x in range( 1, N+1 ) ] })
                        experiment_dictionary[ X_Num_unique[-1] ].update({ 'Intermediate_Values':[None for x in range( 1, N+1 ) ] })  # TWO-ANCHOR: per-future sampled intermediate multiplier
                        experiment_dictionary[ X_Num_unique[-1] ].update({ 'Emission_Years':[0.0 for x in range( 1, N+1 ) ] })
                        # # We fill the data for future n=1 // it is important to note that the future n=0 can have completely different parameters when values are not relative to baseline
                        # if str( uncertainty_table.loc[ p , 'Explored_Parameter_is_Relative_to_Baseline'] ) == 'YES':
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Values' ][0] = this_future_X_change[-1] # here n=0

                            
                        # elif str( uncertainty_table.loc[ p , 'Explored_Parameter_is_Relative_to_Baseline'] ) == 'NO':
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Values' ][0] = this_future_X_param[-1] # here n=0
                            #
                        experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Values' ][0] = this_future_X_change[-1] # here n=0
                        experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Initial_Years' ][0] = this_future_X_start_year_list[-1]   # <<< MOVING YEAR
                        experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Intermediate_Values' ][0] = this_future_X_intermediate[-1]  # TWO-ANCHOR: here n=0
                        # if this_min_year != '-' and this_max_year != '-':
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Emission_Years' ][0] = int(round(this_future_X_change_year[-1],0)) # here n=0
                        # else:
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Emission_Years' ][0] = '-'
                        #
                    #
                #
            #
            ###################################################################################################################################
            else:
                ###################################################################################################################################
                if int( uncertainty_table.loc[ p ,'X_Num'] ) not in X_Num_unique:
                    #
                    X_Num_unique.append( int( uncertainty_table.loc[ p ,'X_Num'] ) )
                    #
                    if math_type in ['Time_Series', 'Discrete_Investments', 'Mult_Adoption_Curve', 'Mult_Restriction', 'Mult_Restriction_Start', 'Mult_Restriction_End', 'Timeslices_Curve', 'Constant', 'Logistic', 'Linear', 'Step', 'Shift', 'Ramp_Plateau', 'Exp_Plateau']:
                        # if str( uncertainty_table.loc[ p , 'Explored_Parameter_is_Relative_to_Baseline'] ) == 'YES':
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Values' ][n] = this_future_X_change[-1]
                        # elif str( uncertainty_table.loc[ p , 'Explored_Parameter_is_Relative_to_Baseline'] ) == 'NO':
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Values' ][n] = this_future_X_param[-1]
                        experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Values' ][n] = this_future_X_change[-1]
                        experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Initial_Years' ][n] = this_future_X_start_year_list[-1]   # <<< MOVING YEAR
                        experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Intermediate_Values' ][n] = this_future_X_intermediate[-1]  # TWO-ANCHOR: future n
                        # if this_min_year != '-' and this_max_year != '-':
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Emission_Years' ][0] = int(round(this_future_X_change_year[-1],0)) # here n=0
                        # else:
                        #     experiment_dictionary[ int( uncertainty_table.loc[ p ,'X_Num'] ) ][ 'Emission_Years' ][0] = '-'
                    #

                u = int( uncertainty_table.loc[ p ,'X_Num'] )
                print(u, len(experiment_dictionary[u].keys()),
                      experiment_dictionary[u]['Category'],
                      # len([i for i in experiment_dictionary[u]['Values'] if float(i) != 0.0])
                      )
    # Diccionario con tabla de incertidumbre con N valores
    #print(experiment_dictionary)
    #sys.exit()
    # <<< EXPERIMENT DESIGN EXPORT: one row per future, one column per X_Num,
    # plus the sampled onset year for moving-year rows. Master row shows its
    # integer draw (1..5) per future. Written next to this script as a CSV.
    try:
        # locate the master row (if any) once
        _master_xnum = None
        for _mx in experiment_dictionary:
            if experiment_dictionary[_mx].get('Master_Influence', 'NO') == 'MASTER':
                _master_xnum = _mx
                break
        _design_rows = []
        for _n in range(N):
            _row = {'Future': _n}
            # single master_value column per future (blank if no master row)
            _master_val = experiment_dictionary[_master_xnum]['Values'][_n] if _master_xnum is not None else ''
            _row['master_value'] = _master_val
            for _x in sorted(experiment_dictionary.keys()):
                _infl = experiment_dictionary[_x].get('Master_Influence', 'NO')
                _tag = f' [{_infl}]' if _infl in ('MASTER', 'DIRECT', 'INDIRECT') else ''
                # <<< SECONDARY: follower rows (and any row whose X_Mathematical_Type
                # is blank) never get a 'Values' list. Fall back to '' instead of
                # letting a KeyError abort the whole design export.
                _vals_x = experiment_dictionary[_x].get('Values')
                _raw = _vals_x[_n] if _vals_x is not None else ''
                _row[f'X{_x}_value{_tag}'] = _raw
                # effective value = raw after master (DIRECT x master, INDIRECT / master)
                _eff = _raw
                if _master_xnum is not None and isinstance(_raw, (int, float)):
                    try:
                        _mv = float(_master_val)
                        if _infl == 'DIRECT' and _mv != 0:
                            _eff = _raw * _mv
                        elif _infl == 'INDIRECT' and _mv != 0:
                            _eff = _raw / _mv
                    except (TypeError, ValueError):
                        _eff = _raw
                _row[f'X{_x}_value_effective'] = _eff
                _iy = experiment_dictionary[_x].get('Initial_Years', None)
                if _iy is not None:
                    _row[f'X{_x}_onset_year'] = _iy[_n]
            _design_rows.append(_row)
        _design_df = pd.DataFrame(_design_rows)
        _design_path = os.path.join(os.getcwd(), 'experiment_design.csv')
        _design_df.to_csv(_design_path, index=False, sep=';')
        print(f'  Experiment design written to: {_design_path}')
        for _x in sorted(experiment_dictionary.keys()):
            if experiment_dictionary[_x].get('Master_Influence', 'NO') == 'MASTER':
                print(f'  Master (X_Num={_x}) per future: {experiment_dictionary[_x]["Values"]}')
    except Exception as _e:
        print(f'  WARNING: could not write experiment_design.csv: {_e}')
    # <<< END EXPERIMENT DESIGN EXPORT
    
    '''''
    ################################# PART 2 #################################
    '''''
    print('2: That is done. Now I initialize some key structural data.')
    '''
    # 2.B) We finish this sub-part, and proceed to read all the base scenarios.
    '''
    header_row = ['PARAMETER','Scenario','REGION','TECHNOLOGY','COMMODITY','EMISSION','MODE_OF_OPERATION','TIMESLICE','YEAR','SEASON','DAYTYPE','DAILYTIMEBRACKET','STORAGE','STORAGEINTRADAY','STORAGEINTRAYEAR','UDC','Value']
    #
    scenario_list = []
    # if scenarios_to_reproduce == 'All':
    #     stable_scenario_list_raw = os.listdir( '1_Baseline_Modelling' )
    #     for n in range( len( stable_scenario_list_raw ) ):
    #         if stable_scenario_list_raw[n] not in ['_Base_Dataset', '_BACKUP'] and '.txt' not in stable_scenario_list_raw[n]:
    #             scenario_list.append( stable_scenario_list_raw[n] )
    if scenarios_to_reproduce == 'Experiment':
        # Get the directory of the current script
        current_script_path = os.path.dirname(os.path.abspath(__file__))
        # Construct the full path to the Excel file, relative to the script's directory
        dir_executables = os.path.join(current_script_path, 'Executables')
        scenario_list = [f.replace('_0', '') for f in os.listdir(dir_executables) if not (f.endswith('.py') or f.endswith('.csv') or f.endswith('__pycache__'))]
    elif scenarios_to_reproduce != 'All' and scenarios_to_reproduce != 'Experiment':
        scenario_list.append( scenarios_to_reproduce )
    #                   
    # This section reads a reference data from executables and frames Structure-OSEMOSYS.xlsx

    # Define the dictionary for calibrated database:
    stable_scenarios = {}
    dict_special_sets = {}
    dict_rows = {}
    dict_S_DICT_params_structure = {}
    dict_S_DICT_sets_structure = {}
    dict_parameters_without_values = {}
    dict_parameters_in_the_model = {}
    for scen in scenario_list:
        stable_scenarios.update( { scen.replace('_0',''):{} } )
    #
    for scen in range( len( scenario_list ) ):
        #
        # Read executable files
        # Isolate params in subfiles
        if scenario_list[scen] != "__pycache__" and not scenario_list[scen].endswith('.csv'):
            scen_file = os.path.join(dir_executables, scenario_list[scen] + '_0/', scenario_list[scen] + '_0.txt')
        data_per_param, special_sets = AUX.isolate_params(scen_file)
        dict_special_sets[scenario_list[scen]] = special_sets
        
        # Create an empty list to store the rows
        rows = []
        
        # Iterate through each key and list in the dictionary
        for key, lines in data_per_param.items():
            if not lines:
                continue  # Skip if the list is empty
        
            first_line = lines[0]
            
            # Example: "param AccumulatedAnnualDemand default 0 :="
            parts = first_line.strip().split()
        
            try:
                # Find "param" and "default" positions
                param_index = parts.index("param") + 1
                default_index = parts.index("default") + 1
        
                parameter = parts[param_index]
                default_value = parts[default_index]
        
                rows.append({"Parameter": parameter, "Default_Value": default_value})
            
            except (ValueError, IndexError):
                # Skip if format is incorrect
                continue
        dict_rows[scenario_list[scen]] = pd.DataFrame(rows)
        
        num_time_slices_SDP = int( setup_table.loc[ 0 ,'Timeslices_model'] )
        
        # Generate CSV parameters files for each scenario
        list_dataframes, dict_dataframes, parameters_without_values = AUX.generate_df_per_param(scenario_list[scen], 
                                            data_per_param,
                                            num_time_slices_SDP)
        
        parameters_without_values.sort()
        dict_parameters_without_values[scenario_list[scen]] = parameters_without_values
        parameters_in_the_model = list(dict_dataframes.keys())
        dict_parameters_in_the_model[scenario_list[scen]] = parameters_in_the_model
        #
        # sys.exit()
        # for param in parameters_to_print_stable:
        for param in parameters_in_the_model:
            stable_scenarios[ scenario_list[scen] ].update( { param:{} } )
            # To extract the parameter input data:
            all_params_list_index = S_DICT_params_structure['parameter'].index(param)
            this_number_of_elements = S_DICT_params_structure['number_of_elements'][all_params_list_index]
            this_index_list = S_DICT_params_structure['index_list'][all_params_list_index]
            #
            for k in range(this_number_of_elements):
                stable_scenarios[ scenario_list[scen] ][ param ].update({this_index_list[k]:[]})
            stable_scenarios[ scenario_list[scen] ][ param ].update({'value':[]})
        #
        for param, value in dict_dataframes.items():            
            # Extract data:
            for index, row_df in value.iterrows():
                row = row_df.to_dict()
                row['Value'] = row.pop(param)
                if row[ header_row[-1] ] != None and row[ header_row[-1] ] != '':
                    #
                    for h in range( 2, len(header_row)-1 ):
                        if row[ header_row[h] ] != None and row[ header_row[h] ] != '':
                            set_index  = S_DICT_sets_structure['set'].index( header_row[h] )
                            set_initial = S_DICT_sets_structure['initial'][ set_index ]
                            stable_scenarios[ scenario_list[scen] ][ param ][ set_initial ].append( row[ header_row[h] ] )
                    stable_scenarios[ scenario_list[scen] ][ param ][ 'value' ].append( row[ header_row[-1] ] )
        
        dict_S_DICT_params_structure[scenario_list[scen]] = S_DICT_params_structure
        dict_S_DICT_sets_structure[scenario_list[scen]] = S_DICT_sets_structure
                    
    # sys.exit(4)
    '''
    # 2.C) We call the default parameters for later use:
    '''
    # Construct the full path to the Excel file, relative to the script's directory

    '''''
    ################################# PART 3 #################################
    '''''
    # We perturb the system that re-applies the uncertainty across parameters using the 'experiment_disctionary'
    '''
    # 3.A) We create a copy of all the scenarios
    '''
    all_futures = [n for n in range(1,N+1)]
    inherited_scenarios = {}
    for n1 in range( len( scenario_list ) ):
        inherited_scenarios.update( { scenario_list[n1]:{} } )
        #
        for n2 in range( len( all_futures ) ):
            copy_stable_dictionary = deepcopy( stable_scenarios[ scenario_list[n1] ] )
            inherited_scenarios[ scenario_list[n1] ].update( { all_futures[n2]:copy_stable_dictionary } )
    '''
    # 3.B) We iterate over the experiment dictionary for the 1 to N futures additional to future 0, implementing the orderly manipulation
    '''
    print('3: That is done. Now I systematically perturb the model parameters.')
    # Broadly speaking, we must perfrom the same calculation across futures, as all futres are independent.
    #
    # We need to store some values for some adjustments:
    spec_store_freheaele = {}
    #
    series_iguales=list()
    
    
    # Ciclo para escenarios S1, S2, S3 u otro
    for s in range( len( scenario_list ) ):
        this_s = s
        fut_id = 0
        #
        S_DICT_params_structure = dict_S_DICT_params_structure[scenario_list[s]]
        S_DICT_sets_structure = dict_S_DICT_sets_structure[scenario_list[s]]
        
        # Get timeslices list
        timeslice_index = S_DICT_sets_structure['set'].index('TIMESLICE')
        all_timeslices = S_DICT_sets_structure['elements_list'][timeslice_index]
            
        # Ciclo para futuros BAU y NDP
        for f in range( 1, len( all_futures )+1 ):
            this_f = f
            spec_store_freheaele.update({this_f:[]})
            #
            # NOTE 0: TotalDemand and Mode Shift must take the BAU SpeecifiedAnnualDemand for coherence.
            TotalDemand = []
            TotalDemand_BASE_BAU = []
            
            # if s==0:
            #     hoja_serie_especial= book.parse( 'Special_TimeSeries' )
            #     encab_series_especiales = list( hoja_serie_especial.columns )[1:]
            #     #unique_count=unique_count+1
            #     number = random.randint(encab_series_especiales[0], encab_series_especiales[len(encab_series_especiales)-1])
            #     series_iguales.append(list(hoja_serie_especial[number]))
            
            # Ciclo para las incertidumbres
            for u in range( 1, len(experiment_dictionary)+1 ):

                # <<< SECONDARY: these rows perturb nothing during PART 3. They reallocate
                # values that OTHER rows have already perturbed, so they are applied once at
                # the end of PART 3 by apply_secondary_reallocation(). Skipping them here
                # also keeps them out of the YES_*/DEP chain logic below.
                if str(experiment_dictionary[u].get('Dependency_Flag', 'NO')).strip().upper() in SECONDARY_ALL_FLAGS:
                    continue

                #######################################################################
                # DEPENDENCY CHECK: If this row (u) has Dependency_Flag=DEP,
                # it depends on the nearest previous row with YES_*.
                # Multiple consecutive DEP rows all depend on the same YES_* primary.
                # Example:  Row 1: YES_PROP  ->  primary
                #           Row 2: DEP       ->  depends on Row 1
                #           Row 3: DEP       ->  depends on Row 1
                #           Row 4: NO        ->  independent
                # We skip normal interpolation and compute values using the dependency mode:
                #   YES_ADD:   new_dep(t) = baseline_dep(t) + (new_pri(t) - baseline_pri(t))
                #   YES_PROP:  new_dep(t) = baseline_dep(t) * (new_pri(t) / baseline_pri(t))
                #   YES_ELAST: new_dep(t) = baseline_dep(t) * (1 + e * (new_pri(t) - baseline_pri(t)) / baseline_pri(t))
                #              where e = LHS-sampled elasticity from the dependent row's Values
                #######################################################################
                if u > 1:
                    this_dep_flag = str(experiment_dictionary[u].get('Dependency_Flag', 'NO')).strip().upper()
                    # Check if this row is dependent (DEP or previous row is YES_*)
                    prev_dep_flag = str(experiment_dictionary[u-1].get('Dependency_Flag', 'NO')).strip().upper()
                    is_dependent = this_dep_flag == 'DEP' or prev_dep_flag in ['YES_ADD', 'YES_PROP', 'YES_PROP_ELASTIC', 'YES_ELAST', 'YES_OFF']

                    if is_dependent:
                        # Search backwards for the nearest YES_* primary row
                        pri_row = None
                        pri_dep_mode = None
                        for search_u in range(u-1, 0, -1):
                            search_flag = str(experiment_dictionary[search_u].get('Dependency_Flag', 'NO')).strip().upper()
                            if search_flag in ['YES_ADD', 'YES_PROP', 'YES_PROP_ELASTIC', 'YES_ELAST', 'YES_OFF']:
                                pri_row = search_u
                                pri_dep_mode = search_flag
                                break
                            elif search_flag != 'DEP':
                                # Hit a NO row before finding YES_* — no valid primary
                                break

                        if pri_row is None:
                            print(f"  WARNING: Row {u} has DEP but no previous YES_* row found. Skipping dependency.")
                            is_dependent = False

                    if is_dependent:
                        # This row (u) is DEPENDENT on row (pri_row)
                        dep_info = experiment_dictionary[u]
                        pri_info = experiment_dictionary[pri_row]
                        prev_dep_flag = pri_dep_mode

                        dep_scenarios = dep_info['Involved_Scenarios']
                        if str(scenario_list[s]) not in dep_scenarios:
                            continue

                        dep_params = dep_info['Exact_Parameters_Involved_in_Osemosys']
                        dep_first_sets = deepcopy(dep_info['Involved_First_Sets_in_Osemosys'])
                        dep_second_sets = dep_info.get('Involved_Second_Sets_in_Osemosys', [])
                        dep_third_sets = dep_info.get('Involved_Third_Sets_in_Osemosys', [])
                        pri_params = pri_info['Exact_Parameters_Involved_in_Osemosys']
                        pri_first_sets = deepcopy(pri_info['Involved_First_Sets_in_Osemosys'])
                        pri_second_sets = pri_info.get('Involved_Second_Sets_in_Osemosys', [])
                        pri_third_sets = pri_info.get('Involved_Third_Sets_in_Osemosys', [])

                        # Validate: both sides must have at least one tech.
                        # Lengths may differ; the downstream loop maps index-by-index
                        # with fallback `pri_first_sets[min(idx, len(pri)-1)]`, so when
                        # `len(dep) > len(pri)` the extra dep techs are paired with the
                        # last primary. This is safe when baselines on each side are
                        # uniform (typical case for shared-share UDCs like RE/non-RE
                        # sum-to-constant constraints): same delta propagates to all
                        # dep entries regardless of which pri index they land on.
                        # When baselines are NOT uniform, see the warning printed below.
                        if len(pri_first_sets) == 0 or len(dep_first_sets) == 0:
                            print(f"\nERROR: Dependency rows {pri_row} (primary, Dependency={prev_dep_flag}) "
                                  f"and {u} (dependent) must each have at least one value in "
                                  f"Involved_First_Sets_in_Osemosys. "
                                  f"Primary has {len(pri_first_sets)} value(s): {pri_first_sets}. "
                                  f"Dependent has {len(dep_first_sets)} value(s): {dep_first_sets}.")
                            sys.exit(1)
                        if len(pri_first_sets) != len(dep_first_sets):
                            print(f"  WARNING: Dependency rows {pri_row} (primary) and {u} (dependent) "
                                  f"have different lengths in Involved_First_Sets_in_Osemosys "
                                  f"({len(pri_first_sets)} vs {len(dep_first_sets)}). "
                                  f"Dependent indices >= {len(pri_first_sets)} will be paired with "
                                  f"the last primary ({pri_first_sets[-1]}). "
                                  f"Assumes uniform baselines on each side.")

                        round_dep = 10

                        # <<< YES_OFF: zeroing offset in years, taken from the DEP row.
                        # Negative = zero the dependent EARLIER than the primary's switch-off.
                        dep_offset_years = int(dep_info.get('Dep_Offset_Years', 0) or 0)

                        # For YES_ELAST, read the LHS-sampled elasticity for this future
                        dep_elasticity = None
                        if prev_dep_flag == 'YES_ELAST':
                            try:
                                dep_elasticity = float(dep_info['Values'][f-1])
                            except (KeyError, IndexError, TypeError):
                                dep_elasticity = 1.0  # fallback to full proportional
                            # NaN is not an exception, so catch it explicitly.
                            if dep_elasticity != dep_elasticity:
                                if f == 1:
                                    print(f"  WARNING: Row {u} elasticity is NaN "
                                          f"(check Min_Value/Max_Value). Falling back to e=1.0.")
                                dep_elasticity = 1.0

                        # <<< YES_PROP_ELASTIC: read the LHS-sampled scalar (drawn in the DEP
                        # row's [Min_Value, Max_Value]) for this future. It multiplies the plain
                        # proportional result: new_dep = baseline_dep * (new_pri/baseline_pri) * scale.
                        dep_prop_scale = 1.0
                        if prev_dep_flag == 'YES_PROP_ELASTIC':
                            try:
                                dep_prop_scale = float(dep_info['Values'][f-1])
                            except (KeyError, IndexError, TypeError):
                                dep_prop_scale = 1.0
                            if dep_prop_scale != dep_prop_scale:  # NaN
                                if f == 1:
                                    print(f"  WARNING: Row {u} YES_PROP_ELASTIC scale is NaN "
                                          f"(check Min_Value/Max_Value). Falling back to 1.0.")
                                dep_prop_scale = 1.0

                        # <<< ELASTIC ONSET FIX: the YES_PROP_ELASTIC scale must only apply from the
                        # DEP row's own Initial_Year_of_Uncertainty. Before that year the dependent
                        # keeps its baseline (the primary's ratio is 1 there, so without this guard
                        # the DEP draw multiplied the WHOLE series, e.g. CO_wxl93 x2.07 from 2023).
                        try:
                            dep_scale_onset_year = int(dep_info.get('Initial_Year_of_Uncertainty'))
                        except (TypeError, ValueError):
                            dep_scale_onset_year = None

                        # <<< STEP-DEP: a dependent row whose own X_Mathematical_Type is 'Step'.
                        # Instead of the primary's prop/add/elast formula, it is pinned to a single
                        # CONSTANT level chosen within the DEP row's [Min_Value, Max_Value]; the
                        # position is driven by how far the primary sits above/below its baseline
                        # (above -> nearer Max, below -> nearer Min). See compute_dep_values.
                        dep_is_step = (str(dep_info.get('Math_Type', '')).strip() == 'Step')
                        def _num_or_none(v):
                            try:
                                x = float(v)
                                return x if x == x else None   # reject NaN
                            except (TypeError, ValueError):
                                return None
                        step_min = _num_or_none(dep_info.get('Min_Value'))
                        step_max = _num_or_none(dep_info.get('Max_Value'))
                        pri_min_val = _num_or_none(pri_info.get('Min_Value'))
                        pri_max_val = _num_or_none(pri_info.get('Max_Value'))
                        if dep_is_step and (step_min is None or step_max is None):
                            if f == 1:
                                print(f"  WARNING: Row {u} is a Step DEP but Min/Max are missing "
                                      f"or non-numeric; falling back to '{prev_dep_flag}' behaviour.")
                            dep_is_step = False
                        # Map the DEP row's onset year to a slice position (Step keeps the
                        # dependent's baseline before the onset, then jumps to the level).
                        step_onset_idx = 0
                        dep_onset_year = None   # <<< STEP-DEP ONSET: year-based, robust to slice length
                        if dep_is_step:
                            _init_yr = dep_info.get('Initial_Year_of_Uncertainty', None)
                            try:
                                _iy = int(_init_yr) if _init_yr not in (None, '', '-') else None
                            except (TypeError, ValueError):
                                _iy = None
                            if _iy is not None:
                                dep_onset_year = _iy
                                step_onset_idx = next((k for k, yy in enumerate(time_range_vector)
                                                       if int(yy) >= _iy), 0)

                        # Helper: compute new dependent values based on dependency mode
                        # dep_current = the dependent's values as they currently stand in
                        # inherited_scenarios (== baseline unless an earlier row touched them).
                        # YES_OFF uses dep_current so it acts as a pure overlay; the other
                        # modes keep using dep_baseline (unchanged behaviour).
                        def compute_dep_values(dep_baseline, dep_current, pri_new, pri_baseline, mode, elasticity, offset_years, rnd,
                                               prop_scale=1.0, is_step_dep=False, step_lo=None, step_hi=None,
                                               pri_lo=None, pri_hi=None, onset_idx=0,
                                               dep_years=None, onset_year=None,
                                               scale_onset_year=None):
                            n_v = min(len(dep_baseline), len(pri_baseline))

                            # <<< STEP-DEP: pin the dependent to a single CONSTANT level within
                            # [step_lo, step_hi]. The level's position is set by the primary's
                            # deviation from its own baseline at the last overlapping year with a
                            # non-zero baseline (the Step 'target' year): above baseline -> nearer
                            # step_hi, below -> nearer step_lo, exactly at baseline -> midpoint.
                            # The deviation is normalised by the primary's declared multiplier
                            # headroom (pri_hi-1 up, 1-pri_lo down) so a primary at the top of its
                            # range lands on step_hi and at the bottom lands on step_lo; when the
                            # primary range is not multiplier-like this defaults to +/-100%.
                            if is_step_dep and step_lo is not None and step_hi is not None:
                                ratio = None
                                for i in range(n_v - 1, -1, -1):
                                    if pri_baseline[i] != 0:
                                        ratio = pri_new[i] / pri_baseline[i]
                                        break
                                if ratio is None:
                                    t = 0.5
                                else:
                                    d = ratio - 1.0
                                    up = (pri_hi - 1.0) if (pri_hi is not None and pri_hi > 1.0) else 1.0
                                    dn = (1.0 - pri_lo) if (pri_lo is not None and pri_lo < 1.0) else 1.0
                                    if d >= 0:
                                        t = 0.5 + 0.5 * (min(1.0, d / up) if up > 0 else 0.0)
                                    else:
                                        t = 0.5 - 0.5 * (min(1.0, (-d) / dn) if dn > 0 else 0.0)
                                t = max(0.0, min(1.0, t))
                                level = step_lo + t * (step_hi - step_lo)
                                # <<< STEP-DEP ONSET (year-based): a Step DEP -- pinned (Min==Max) OR
                                # sampled -- must leave every year BEFORE its own
                                # Initial_Year_of_Uncertainty at baseline, and apply the level only
                                # from that year onward. Match by YEAR (dep_years) so it is correct
                                # regardless of whether the slice length equals time_range_vector.
                                if onset_year is not None and dep_years is not None and len(dep_years) >= n_v:
                                    return [round(dep_baseline[i] if int(dep_years[i]) < int(onset_year)
                                                  else level, rnd) for i in range(n_v)]
                                # Fallbacks (no onset year declared, or no year vector available):
                                if step_lo == step_hi:
                                    # pinned override with no onset -> hold the level everywhere
                                    return [round(level, rnd) for _ in range(n_v)]
                                # sampled -> honour onset by index only when the slice is year-aligned
                                _onset = onset_idx if len(dep_baseline) == len(time_range_vector) else 0
                                out = []
                                for i in range(n_v):
                                    out.append(round(dep_baseline[i] if i < _onset else level, rnd))
                                return out

                            # <<< YES_OFF: find the year the PERTURBED primary switches off
                            # (Y = first zero after its active block) and zero the dependent
                            # from year Y + offset_years onward.
                            #   offset_years = -1 -> dependent dies one year BEFORE the primary
                            #   offset_years =  0 -> same year
                            #   offset_years = +1 -> one year AFTER
                            # off_idx = None -> nothing to do: either the primary never switches
                            # off inside the horizon, or the offset pushes the cut past the end.
                            off_idx = None
                            hold_from = None
                            hold_val = None
                            if mode == 'YES_OFF':
                                on = [i for i in range(len(pri_new)) if pri_new[i] != 0.0]
                                if on and (on[-1] + 1) < len(pri_new):
                                    _cut = (on[-1] + 1) + int(offset_years)
                                    if _cut < n_v:
                                        off_idx = max(0, _cut)

                                # <<< YES_OFF (HOLD): the dependent's baseline stops carrying a
                                # value once the primary retired in the BASE model (e.g.
                                # TechnologyActivityDecreaseByModeLimit for PWRCOA002 is 0 after
                                # 2042). If the sampled retirement is LATER than that, those empty
                                # years must keep the last active value (the 2042 one) instead of
                                # staying at 0 -- otherwise the technology is unconstrained in
                                # exactly the years we just kept it alive.
                                # So: hold the last value forward, up to the cut.
                                # <<< HOLD-FROM FIX: the hold may only fill years the BASELINE
                                # does not cover, i.e. years on or after the BASELINE cut:
                                #   base_cut = (primary baseline's last nonzero + 1) + offset_years
                                # (the same rule as the sampled cut above, applied to the
                                # primary's baseline). Every year before base_cut keeps the
                                # dependent's baseline value exactly. The value carried forward is
                                # the dependent's value in the year just before base_cut; if that
                                # is 0 nothing is held.
                                # It used to start right after the dependent's last nonzero year,
                                # so a dependent whose baseline ends early (PWRCOA002's decrease
                                # limit is 0.05 only for 2022-2024, row 119) was filled with 0.05
                                # from 2025 -- changing baseline years long before
                                # Initial_Year_of_Uncertainty.
                                dep_on = [i for i in range(n_v) if dep_current[i] != 0.0]
                                pri_b_on = [i for i in range(min(n_v, len(pri_baseline))) if pri_baseline[i] != 0.0]
                                if dep_on and pri_b_on:
                                    _base_cut = (pri_b_on[-1] + 1) + int(offset_years)
                                    if 1 <= _base_cut < n_v and dep_current[_base_cut - 1] != 0.0:
                                        hold_from = max(dep_on[-1] + 1, _base_cut)
                                        hold_val = dep_current[_base_cut - 1]
                                    if (dep_on[-1] + 1) != _base_cut and _YES_OFF_NOTE_COUNT[0] < 12:
                                        _YES_OFF_NOTE_COUNT[0] += 1
                                        print(f"  NOTE (YES_OFF): dependent baseline ends at index {dep_on[-1]} but the "
                                              f"baseline cut (primary off + offset {int(offset_years):+d}) is index "
                                              f"{_base_cut}. Baseline years are kept as they are; "
                                              f"{'no hold-forward' if hold_from is None else 'hold value ' + str(hold_val)}. "
                                              f"Check Dep_Offset_Years if the dependent should extend with the primary.")

                            result = []
                            for i in range(n_v):
                                if mode == 'YES_OFF':
                                    # zeroing (from the cut) wins over the hold-forward fill,
                                    # so an EARLY retirement still truncates correctly.
                                    if off_idx is not None and i >= off_idx:
                                        val = 0.0
                                    elif hold_from is not None and i >= hold_from:
                                        val = hold_val
                                    else:
                                        val = dep_current[i]
                                elif mode == 'YES_ADD':
                                    val = dep_baseline[i] + (pri_new[i] - pri_baseline[i])
                                elif mode == 'YES_PROP':
                                    if pri_baseline[i] != 0:
                                        val = dep_baseline[i] * (pri_new[i] / pri_baseline[i])
                                    else:
                                        val = dep_baseline[i]
                                elif mode == 'YES_PROP_ELASTIC':
                                    # proportional, then scaled by the LHS draw in [Min,Max]
                                    # <<< ELASTIC ONSET FIX: scale = 1.0 before the DEP row's onset year
                                    if (scale_onset_year is not None and dep_years is not None
                                            and i < len(dep_years) and int(dep_years[i]) < scale_onset_year):
                                        s_i = 1.0
                                    else:
                                        s_i = prop_scale
                                    if pri_baseline[i] != 0:
                                        val = dep_baseline[i] * (pri_new[i] / pri_baseline[i]) * s_i
                                    else:
                                        val = dep_baseline[i] * s_i
                                elif mode == 'YES_ELAST':
                                    if pri_baseline[i] != 0:
                                        pct_change = (pri_new[i] - pri_baseline[i]) / pri_baseline[i]
                                        val = dep_baseline[i] * (1.0 + elasticity * pct_change)
                                    else:
                                        val = dep_baseline[i]
                                else:
                                    val = dep_baseline[i]
                                result.append(round(val, rnd))
                            return result

                        # Helper: find sorted indices for a parameter given set values,
                        # using only as many set dimensions as the parameter actually has.
                        def find_param_indices(parameter, scenario_data, set_values):
                            """
                            parameter: the OSeMOSYS parameter name
                            scenario_data: inherited_scenarios[scenario][future][parameter] dict
                            set_values: list of (set_name_in_structure, set_value) tuples to filter by
                            Returns sorted list of matching indices, or empty list.
                            """
                            n_sets = int(df_Params_Sets_Vari.loc['Number', parameter])
                            # Only use as many set dimensions as the parameter supports
                            actual_sets = set_values[:n_sets]
                            if not actual_sets:
                                return []
                            # Start with indices from the first set
                            ts_initial_0 = S_DICT_sets_structure['initial'][S_DICT_sets_structure['set'].index(
                                df_Params_Sets_Vari.loc['Set1', parameter])]
                            result = set(i for i, x in enumerate(scenario_data[ts_initial_0]) if x == str(actual_sets[0][1]))
                            # Intersect with additional sets
                            for dim in range(1, len(actual_sets)):
                                set_key = f'Set{dim+1}'
                                ts_initial = S_DICT_sets_structure['initial'][S_DICT_sets_structure['set'].index(
                                    df_Params_Sets_Vari.loc[set_key, parameter])]
                                dim_indices = set(i for i, x in enumerate(scenario_data[ts_initial]) if x == str(actual_sets[dim][1]))
                                result = result & dim_indices
                            return sorted(result)

                        for p_idx in range(len(dep_params)):
                            dep_parameter = dep_params[p_idx]
                            pri_parameter = pri_params[min(p_idx, len(pri_params)-1)]

                            print(dep_parameter)
                            number_sets_dep = int(df_Params_Sets_Vari.loc['Number', dep_parameter])
                            number_sets_pri = int(df_Params_Sets_Vari.loc['Number', pri_parameter])

                            # Iterate over dependent's set combinations
                            dep_first_sets_iter = dep_first_sets if dep_first_sets else ['']
                            dep_second_sets_iter = dep_second_sets if (dep_second_sets and number_sets_dep >= 2) else [None]
                            dep_third_sets_iter = dep_third_sets if (dep_third_sets and number_sets_dep >= 3) else [None]

                            for f_set_dep in range(len(dep_first_sets_iter)):
                                this_set_first_dep = dep_first_sets_iter[f_set_dep]

                                for s_set_dep in range(len(dep_second_sets_iter)):
                                    this_set_second_dep = dep_second_sets_iter[s_set_dep]

                                    for t_set_dep in range(len(dep_third_sets_iter)):
                                        this_set_third_dep = dep_third_sets_iter[t_set_dep]

                                        # Build dep set_values list (only include non-None dimensions)
                                        dep_set_vals = [(None, this_set_first_dep)]
                                        if this_set_second_dep is not None:
                                            dep_set_vals.append((None, this_set_second_dep))
                                        if this_set_third_dep is not None:
                                            dep_set_vals.append((None, this_set_third_dep))

                                        dep_indices = find_param_indices(dep_parameter,
                                            inherited_scenarios[scenario_list[s]][f][dep_parameter],
                                            dep_set_vals)
                                        if not dep_indices:
                                            continue

                                        dep_baseline = [float(v) for v in stable_scenarios[scenario_list[s]][dep_parameter]['value'][dep_indices[0]:dep_indices[-1]+1]]
                                        # <<< STEP-DEP ONSET: the dependent slice's own year vector, used to
                                        # apply the Step level strictly from the DEP row's Initial_Year onward.
                                        dep_years = [int(y) for y in inherited_scenarios[scenario_list[s]][f][dep_parameter]['y'][dep_indices[0]:dep_indices[-1]+1]]
                                        # <<< YES_OFF: the dependent's CURRENT values (possibly already
                                        # perturbed by an earlier row), so YES_OFF overlays instead of
                                        # silently reverting them to baseline.
                                        dep_current = [float(v) for v in inherited_scenarios[scenario_list[s]][f][dep_parameter]['value'][dep_indices[0]:dep_indices[-1]+1]]

                                        # Build pri set_values: map from dep iteration indices,
                                        # but only include as many dimensions as the primary supports
                                        pri_sv1 = pri_first_sets[min(f_set_dep, len(pri_first_sets)-1)]
                                        pri_set_vals = [(None, pri_sv1)]
                                        if number_sets_pri >= 2 and pri_second_sets:
                                            pri_sv2 = pri_second_sets[min(s_set_dep, len(pri_second_sets)-1)]
                                            pri_set_vals.append((None, pri_sv2))
                                        if number_sets_pri >= 3 and pri_third_sets:
                                            pri_sv3 = pri_third_sets[min(t_set_dep, len(pri_third_sets)-1)]
                                            pri_set_vals.append((None, pri_sv3))

                                        pri_indices = find_param_indices(pri_parameter,
                                            inherited_scenarios[scenario_list[s]][f][pri_parameter],
                                            pri_set_vals)
                                        if not pri_indices:
                                            # <<< WHOLE-RANGE PIN: a pinned Step DEP (Min==Max) does not depend on
                                            # the primary at all -- its level is constant. So a primary tech that
                                            # happens not to resolve must NOT silently drop the dependent tech
                                            # (this is what could leave some ';'-listed techs untouched). Write
                                            # the constant across the whole slice for every dep tech.
                                            if dep_is_step and step_min is not None and step_max is not None and step_min == step_max:
                                                _pin_n = len(dep_baseline)
                                                # <<< STEP-DEP ONSET: keep pre-onset years at baseline; pin from Initial_Year on.
                                                if dep_onset_year is not None and len(dep_years) >= _pin_n:
                                                    _pin_vals = [round(dep_baseline[i] if int(dep_years[i]) < int(dep_onset_year)
                                                                       else step_min, round_dep) for i in range(_pin_n)]
                                                else:
                                                    _pin_vals = [round(step_min, round_dep) for _ in range(_pin_n)]
                                                inherited_scenarios[scenario_list[s]][f][dep_parameter]['value'][dep_indices[0]:dep_indices[0]+_pin_n] = _pin_vals
                                            continue

                                        pri_new = [float(v) for v in inherited_scenarios[scenario_list[s]][f][pri_parameter]['value'][pri_indices[0]:pri_indices[-1]+1]]
                                        pri_baseline = [float(v) for v in stable_scenarios[scenario_list[s]][pri_parameter]['value'][pri_indices[0]:pri_indices[-1]+1]]

                                        # <<< YES_OFF: off_idx is a POSITION taken from pri_new but applied to
                                        # the dependent's slice -- both must span the same year vector.
                                        if prev_dep_flag == 'YES_OFF' and len(pri_new) != len(dep_baseline):
                                            print(f"  WARNING: YES_OFF year-vector mismatch: "
                                                  f"{pri_parameter}[{pri_sv1}] has {len(pri_new)} values but "
                                                  f"{dep_parameter}[{this_set_first_dep}] has {len(dep_baseline)}. "
                                                  f"Check Involved_Second_Sets_in_Osemosys (mode) on the DEP row.")

                                        new_dep_values = compute_dep_values(dep_baseline, dep_current, pri_new, pri_baseline, prev_dep_flag, dep_elasticity, dep_offset_years, round_dep,
                                                                            prop_scale=dep_prop_scale, is_step_dep=dep_is_step,
                                                                            step_lo=step_min, step_hi=step_max,
                                                                            pri_lo=pri_min_val, pri_hi=pri_max_val,
                                                                            onset_idx=step_onset_idx,
                                                                            dep_years=dep_years, onset_year=dep_onset_year,
                                                                            scale_onset_year=dep_scale_onset_year)

                                        inherited_scenarios[scenario_list[s]][f][dep_parameter]['value'][dep_indices[0]:dep_indices[0]+len(new_dep_values)] = deepcopy(new_dep_values)

                        # Debug output for first future
                        if f == 1:
                            elast_str = f" | elasticity={dep_elasticity}" if prev_dep_flag == 'YES_ELAST' else ""
                            if prev_dep_flag == 'YES_OFF':
                                elast_str = f" | offset={dep_offset_years:+d} yr(s)"
                            if prev_dep_flag == 'YES_PROP_ELASTIC':
                                elast_str = f" | prop_scale={dep_prop_scale} from {dep_scale_onset_year}"
                            mode_str = 'STEP-DEP' if dep_is_step else prev_dep_flag
                            if dep_is_step:
                                elast_str = f" | step in [{step_min},{step_max}] onset_idx={step_onset_idx}"
                            print(f"  Dependency ({mode_str}): Row {u} dependent on Row {pri_row} | Scenario {scenario_list[s]} Future {f}{elast_str}")

                        continue  # Skip normal interpolation for this dependent row
                #######################################################################

                Exact_X = experiment_dictionary[u]['Exact_X']
                X_Cat = experiment_dictionary[u]['Category']
                Initial_Year_of_Uncertainty = experiment_dictionary[u]['Initial_Year_of_Uncertainty']
                _orig_initial_year_of_uncertainty = Initial_Year_of_Uncertainty   # <<< VALUE_AT_INITIAL_YEAR: fixed reference year, captured BEFORE any moving-year overwrite

                # <<< MASTER VARIABLE: the master row perturbs no parameter itself -> skip it.
                # (fut_id advances once per future at the end of the f-loop, not per u.)
                if experiment_dictionary[u].get('Master_Influence', 'NO') == 'MASTER':
                    continue

                # <<< MOVING YEAR: use THIS future's sampled onset (overwrites the fixed year;
                # all downstream set-paths and dispatch_interpolation then pick it up).
                _iy_list = experiment_dictionary[u].get('Initial_Years', None)
                if _iy_list is not None and _iy_list[fut_id] not in (None, 0):
                    Initial_Year_of_Uncertainty = int(_iy_list[fut_id])

                # Two-anchor (intermediate-year) settings (None when not opted in)
                Intermediate_Year = experiment_dictionary[u].get('Intermediate_Year', None)
                Intermediate_Value = experiment_dictionary[u].get('Intermediate_Value', None)
                Intermediate_Values = experiment_dictionary[u].get('Intermediate_Values', None)  # TWO-ANCHOR: per-future sampled multipliers (preferred over fixed Intermediate_Value)
                # Extract crucial sets and parameters to be manipulated in the model:
                Parameters_Involved = experiment_dictionary[u]['Exact_Parameters_Involved_in_Osemosys']
                First_Involved = deepcopy( experiment_dictionary[u]['Involved_First_Sets_in_Osemosys'] )
                Second_Involved = experiment_dictionary[u]['Involved_Second_Sets_in_Osemosys']
                Third_Involved = experiment_dictionary[u]['Involved_Third_Sets_in_Osemosys']
                # Emission_Involved_Involved = deepcopy( experiment_dictionary[u]['Emission_Involved'] )
                # Emission_Mode_Operations_Involved = deepcopy( experiment_dictionary[u]['Emission_Mode_Operations'] )
                # Emssion_year_0_Involved = deepcopy( experiment_dictionary[u]['Emssion_year_0'] )
                #
                Scenarios_Involved = experiment_dictionary[u]['Involved_Scenarios']
                # Extract crucial identifiers:
                Explored_Parameter_of_X = experiment_dictionary[u]['Explored_Parameter_of_X']
                Math_Type = experiment_dictionary[u]['Math_Type']
                # Relative_to_Baseline = experiment_dictionary[u]['Relative_to_Baseline']
                # Extract the values:
                Values_per_Future =  experiment_dictionary[u]['Values']

                # <<< MASTER VARIABLE: adjust THIS row's value by the RAW master integer.
                #   DIRECT -> X * master ; INDIRECT -> X / master ; NO -> unchanged.
                _this_final_value = float(Values_per_Future[fut_id])
                _this_intermediate_value = (Intermediate_Values[fut_id] if Intermediate_Values is not None else Intermediate_Value)
                _MASTER_X_NUM = None
                for _uu in experiment_dictionary:
                    if experiment_dictionary[_uu].get('Master_Influence', 'NO') == 'MASTER':
                        _MASTER_X_NUM = _uu
                        break
                if _MASTER_X_NUM is not None:
                    _m_val = float(experiment_dictionary[_MASTER_X_NUM]['Values'][fut_id])
                    _infl = experiment_dictionary[u].get('Master_Influence', 'NO')
                    if _infl == 'DIRECT' and _m_val != 0:
                        _this_final_value = _this_final_value * _m_val
                        if _this_intermediate_value is not None:
                            _this_intermediate_value = _this_intermediate_value * _m_val
                    elif _infl == 'INDIRECT' and _m_val != 0:
                        _this_final_value = _this_final_value / _m_val
                        if _this_intermediate_value is not None:
                            _this_intermediate_value = _this_intermediate_value / _m_val
                # Emission_Years_per_Future =  experiment_dictionary[u]['Emission_Years']
                # For the manipulation, we deploy consecutive actions on the system depending on every X parameter:
                # NOTE 1: we will perform the changes in the consecutive order of the Uncertainty_Table, using distance as a final adjustment.
                # NOTE 2: we go ahead with the manipulation of the uncertainty if it is applicable to the scenario we are interested in reproducing.

                ##############################                
                ##############################
                ### Last year of the analysis
                last_year_analysis=time_range_vector[-1]
                ##############################                
                ##############################
                # Lista para asignarle a 'PWRHYDRESI' lo mismo que a 'PWRHYDRESII'
                list_in_memory=list()
                
                round_cs = 10

                if str( scenario_list[s] ) in Scenarios_Involved:
                    # We iterate over the involved parameters of the model here:
                    for p in range( len( Parameters_Involved ) ):
                        this_parameter = Parameters_Involved[p]
                        
                        # if f == 2:
                            
                        #     this_nvs_indices = [
                        #         i for i, (x, y) in enumerate(zip(inherited_scenarios[scenario_list[s]][f]['CapacityFactor']['t'],
                        #                                          inherited_scenarios[scenario_list[s]][f]['CapacityFactor']['l']))
                        #         if x == 'PWRWND016' and y == 'TS02'
                        #     ]
        
                        #     value_list = deepcopy(inherited_scenarios[scenario_list[s]][f]['CapacityFactor']['value'][this_nvs_indices[0]:this_nvs_indices[-1]+1])
                        #     print('Esta',u,X_Cat,value_list)
                        #     # if f == 10 and u == 49:
                        #         # sys.exit()
                        
                        #------------------------------------------------------------------------------------------------------------------------------------------#
                        if Math_Type in ['Time_Series', 'Constant', 'Logistic', 'Linear', 'Step', 'Shift', 'Ramp_Plateau', 'Exp_Plateau'] and Explored_Parameter_of_X in ['Final_Value', 'Final_Value_Multiplicative', 'Onset_Year', 'Final_Year', 'Initial_Value_Multiplicative', 'Value_at_Initial_year_of_uncertainty']:   # <<< MOVING YEAR (Shift)
                            
                            
                            
                            number_sets_by_param = df_Params_Sets_Vari.loc['Number', this_parameter]
                              
                            
                            if number_sets_by_param == 1:
                                set1_by_param = df_Params_Sets_Vari.loc['Set1', this_parameter]
                                
                                # if user select all timeslices
                                if set1_by_param == 'TIMESLICE' and any(option in First_Involved for option in ['All', 'all', 'ALL']):
                                    First_Involved = all_timeslices
                                
                                for f_set in range( len( First_Involved ) ):
                                    tsfirst = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set1_by_param) ]
                                    this_set_first = First_Involved[f_set]
                                    this_set_range_indices_first = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsfirst ] ) if x == str( this_set_first ) ]
                                    #
                                    # find elements in common
                                    this_set_range_indices = this_set_range_indices_first
                                    this_set_range_indices.sort()
                                    # for each index we extract the time and value in a list:
                                    # extracting time:
                                    time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                    time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                                    # extracting value:
                                    value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                    value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                                    #--------------------------------------------------------------------#
                                    if this_parameter == 'TotalTechnologyAnnualActivityLowerLimit':
                                        this_set_range_indices_upper = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ 'TotalTechnologyAnnualActivityUpperLimit' ][ tsfirst ] ) if x == str( this_set_first ) ]
                                        # find elements in common
                                        this_set_range_indices_upper.sort()
                                        if this_set_range_indices_upper != []:
                                            value_list_upper = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalTechnologyAnnualActivityUpperLimit' ]['value'][ this_set_range_indices_upper[0]:this_set_range_indices_upper[-1]+1 ] )
                                            # Get gap between Upper and Lower Limit
                                            gap_list = [upper - lower for upper, lower in zip(value_list_upper, value_list)]
                                    #--------------------------------------------------------------------#
                                    # now that the value is extracted, we must manipulate the result and assign back
                                    new_value_list = deepcopy(dispatch_interpolation(
                                        Math_Type, Explored_Parameter_of_X,
                                        time_list, value_list, _this_final_value,   # <<< MASTER VARIABLE
                                        last_year_analysis, Initial_Year_of_Uncertainty,   # <<< MOVING YEAR (per-future onset)
                                        Intermediate_Year,
                                        _this_intermediate_value,
                                        _orig_initial_year_of_uncertainty))  # <<< MASTER VARIABLE / TWO-ANCHOR / VALUE_AT_INITIAL_YEAR




                                        # import matplotlib.pyplot as plt
                                        # new_value_list_constant = deepcopy(AUX.interpolation_constant_trajectory(time_list, value_list, Initial_Year_of_Uncertainty))
                                        # new_value_list_non_linear = deepcopy(AUX.interpolation_non_linear_final(time_list, value_list, float(Values_per_Future[fut_id]), last_year_analysis, Initial_Year_of_Uncertainty))
                                        # new_value_list_linear = deepcopy(AUX.interpolation_linear(time_list, value_list, float(Values_per_Future[fut_id]), last_year_analysis, Initial_Year_of_Uncertainty))
                                        
                                        
                                        # # Plot original vs interpolated logistic values
                                        # plt.figure(figsize=(12, 6))
                                        # plt.plot(time_list, value_list, label='Original value_list', linestyle='--', marker='o')
                                        # plt.plot(time_list, new_value_list, label='Logistic new_value_list', linestyle='-', marker='x')
                                        # plt.plot(time_list, new_value_list_constant, label='Constant new_value_list', linestyle='-', marker='x')
                                        # plt.plot(time_list, new_value_list_non_linear, label='Non linear new_value_list', linestyle='-', marker='x')
                                        # plt.plot(time_list, new_value_list_linear, label='Linear new_value_list', linestyle='-', marker='x')
                                        
                                        # # Optional vertical line to mark start of logistic behavior
                                        # plt.axvline(x=Initial_Year_of_Uncertainty, color='gray', linestyle=':', label='Start of Uncertainties')
                                        
                                        # # Plot aesthetics
                                        # plt.title(f'Comparison of trajectories to {this_parameter}/{this_set_first}')
                                        # plt.xlabel('Year')
                                        # plt.ylabel('Value')
                                        # plt.grid(True)
                                        # plt.legend()
                                        # plt.tight_layout()
                                        
                                        # plt.show()
                                        
                                        # sys.exit(34)

                                    # print('time_list=',time_list)
                                    # print('value_list=',value_list)
                                    # print('float(Values_per_Future[fut_id])=',float(Values_per_Future[fut_id]))
                                    # print('last_year_analysis=',last_year_analysis)
                                    # print('Initial_Year_of_Uncertainty=',Initial_Year_of_Uncertainty)
                                    
                                    # print('new_value_list=',new_value_list)
                                    # print('new_value_list_2=',new_value_list_2)
                                    # sys.exit(34)
                                        #
                                    new_value_list_rounded = [ round(elem, round_cs) for elem in new_value_list ]
                                    #--------------------------------------------------------------------#
                                    
                                    if this_parameter == 'TotalTechnologyAnnualActivityLowerLimit':
                                        if this_set_range_indices_upper != []:
                                            # Compute new_gap_list
                                            new_gap_list = [upper - lower for upper, lower in zip(value_list_upper, new_value_list_rounded)]
                                            
                                            # Check if there are any negative values
                                            if any(val < 0 for val in new_gap_list):
                                                # Create a corrected list by adding the original gap
                                                corrected_new_value_list = [rounded + gap for rounded, gap in zip(new_value_list_rounded, gap_list)]
                                                
                                                # Save new Upper Limit
                                                inherited_scenarios[scenario_list[s]][f]['TotalTechnologyAnnualActivityUpperLimit']['value'][
                                                    this_set_range_indices_upper[0]:this_set_range_indices_upper[-1] + 1
                                                ] = deepcopy(corrected_new_value_list)
                                    #--------------------------------------------------------------------#
                                    # Assign parameters back: for these subset of uncertainties
                                    inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                                    # inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                            
                            elif number_sets_by_param == 2:
                                set1_by_param = df_Params_Sets_Vari.loc['Set1', this_parameter]
                                set2_by_param = df_Params_Sets_Vari.loc['Set2', this_parameter]
                                
                                # if user select all timeslices
                                if set1_by_param == 'TIMESLICE' and any(option in First_Involved for option in ['All', 'all', 'ALL']):
                                    First_Involved = all_timeslices
                                elif set2_by_param == 'TIMESLICE' and any(option in Second_Involved for option in ['All', 'all', 'ALL']):
                                    Second_Involved = all_timeslices
                                
                                for f_set in range( len( First_Involved ) ):
                                    tsfirst = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set1_by_param) ]
                                    this_set_first = First_Involved[f_set]
                                    this_set_range_indices_first = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsfirst ] ) if x == str( this_set_first ) ]
                                    #
                                    for s_set in range( len( Second_Involved ) ):
                                        tssecond = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set2_by_param) ]
                                        this_set_second = Second_Involved[s_set]
                                        this_set_range_indices_second = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tssecond ] ) if x == str( this_set_second ) ]
                                        #
                                        # find elements in common
                                        this_set_range_indices = list(set(this_set_range_indices_first) & set(this_set_range_indices_second))
                                        if this_set_range_indices != []:
                                            this_set_range_indices.sort()
                                            # for each index we extract the time and value in a list:
                                            # extracting time:
                                            time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                            time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                                            # extracting value:
                                            value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                            value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                                            #--------------------------------------------------------------------#
                                            # now that the value is extracted, we must manipulate the result and assign back
                                            new_value_list = deepcopy(dispatch_interpolation(
                                                Math_Type, Explored_Parameter_of_X,
                                                time_list, value_list, _this_final_value,   # <<< MASTER VARIABLE
                                                last_year_analysis, Initial_Year_of_Uncertainty,   # <<< MOVING YEAR (per-future onset)
                                                Intermediate_Year,
                                                _this_intermediate_value,
                                        _orig_initial_year_of_uncertainty))  # <<< MASTER VARIABLE / TWO-ANCHOR / VALUE_AT_INITIAL_YEAR
                                            #
                                            new_value_list_rounded = [ round(elem, round_cs) for elem in new_value_list ]
                                            #--------------------------------------------------------------------#``
                                            # Assign parameters back: for these subset of uncertainties
                                            inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                                            # inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                                        else:
                                            print(f'Combination of {set1_by_param}:{this_set_first} and {set2_by_param}:{this_set_second} to {this_parameter} does not have any values.')  
                                        
                            elif number_sets_by_param == 3:  
                                set1_by_param = df_Params_Sets_Vari.loc['Set1', this_parameter]
                                set2_by_param = df_Params_Sets_Vari.loc['Set2', this_parameter]
                                set3_by_param = df_Params_Sets_Vari.loc['Set3', this_parameter]
                                
                                # if user select all timeslices
                                if set1_by_param == 'TIMESLICE' and any(option in First_Involved for option in ['All', 'all', 'ALL']):
                                    First_Involved = all_timeslices
                                elif set2_by_param == 'TIMESLICE' and any(option in Second_Involved for option in ['All', 'all', 'ALL']):
                                    Second_Involved = all_timeslices
                                elif set3_by_param == 'TIMESLICE' and any(option in Third_Involved for option in ['All', 'all', 'ALL']):
                                    Third_Involved = all_timeslices
                                
                                for f_set in range( len( First_Involved ) ):
                                    tsfirst = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set1_by_param) ]
                                    this_set_first = First_Involved[f_set]
                                    this_set_range_indices_first = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsfirst ] ) if x == str( this_set_first ) ]
                                    #
                                    for s_set in range( len( Second_Involved ) ):
                                        tssecond = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set2_by_param) ]
                                        this_set_second = Second_Involved[s_set]
                                        this_set_range_indices_second = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tssecond ] ) if x == str( this_set_second ) ]
                                        #
                                        for t_set in range( len( Third_Involved ) ):
                                            tsthird = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set3_by_param) ]
                                            this_set_third = Third_Involved[t_set]
                                            this_set_range_indices_third = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsthird ] ) if x == str( this_set_third ) ]
                                            #
                                            # find elements in common
                                            this_set_range_indices = list(set(this_set_range_indices_first) & set(this_set_range_indices_second) & set(this_set_range_indices_third))
                                            if this_set_range_indices != []:
                                                this_set_range_indices.sort()
                                                # for each index we extract the time and value in a list:
                                                # extracting time:
                                                time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                                time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                                                # extracting value:
                                                value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                                value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                                                #--------------------------------------------------------------------#
                                                # now that the value is extracted, we must manipulate the result and assign back
                                                new_value_list = deepcopy(dispatch_interpolation(
                                                    Math_Type, Explored_Parameter_of_X,
                                                    time_list, value_list, _this_final_value,   # <<< MASTER VARIABLE
                                                    last_year_analysis, Initial_Year_of_Uncertainty,   # <<< MOVING YEAR (per-future onset)
                                                    Intermediate_Year,
                                                    _this_intermediate_value,
                                        _orig_initial_year_of_uncertainty))  # <<< MASTER VARIABLE / TWO-ANCHOR / VALUE_AT_INITIAL_YEAR
                                                #
                                                new_value_list_rounded = [ round(elem, round_cs) for elem in new_value_list ]
                                                #--------------------------------------------------------------------#``
                                                # Assign parameters back: for these subset of uncertainties
                                                inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                                                # inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                                            else:
                                                print(f'Combination of {set1_by_param}:{this_set_first}, {set2_by_param}:{this_set_second} and {set3_by_param}:{this_set_third} to {this_parameter} does not have any values.')                            
                                                        
                                                        
                        
                        if Math_Type=='Timeslices_Curve' and Explored_Parameter_of_X=='Change_Curve':
                            set1_by_param = df_Params_Sets_Vari.loc['Set1', this_parameter]
                            set2_by_param = df_Params_Sets_Vari.loc['Set2', this_parameter]
                            for f_set in range( len( First_Involved ) ):
                                tsfirst = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set1_by_param) ]
                                #
                                this_set_first = First_Involved[f_set]
                                # Read "shape_of_demand.xlsx"
                                df_shapes = pd.read_csv(shape_file)
                                ts_min_value = uncertainty_table.loc[uncertainty_table['X_Num'] == u, 'Min_Value'].values
                                ts_min_value = float(ts_min_value[0])
                                ts_max_value = uncertainty_table.loc[uncertainty_table['X_Num'] == u, 'Max_Value'].values
                                ts_max_value = float(ts_max_value[0])
                                
                                curve_columns = df_shapes.columns.tolist()
                                num_curves = len(curve_columns)
                                
                                # Ensure valueLHS is within the defined range
                                valueLHS = max(min(Values_per_Future[0], ts_max_value), ts_min_value)
                                
                                # Calculate the width of each interval
                                interval_width = (ts_max_value - ts_min_value) / num_curves
                                
                                # Determine which interval valueLHS falls into
                                selected_index = int((valueLHS - ts_min_value) / interval_width)
                                
                                # Handle edge case when valueLHS == tsMaxValue
                                if selected_index == num_curves:
                                    selected_index -= 1
                                
                                # Get the name and data of the selected curve
                                selected_curve_name = curve_columns[selected_index]
                                selected_curve = df_shapes[selected_curve_name].tolist()
                                
                                # if user select all timeslices
                                if any(option in Second_Involved for option in ['All', 'all', 'ALL']):
                                    Second_Involved = all_timeslices
                                
                                if this_parameter == 'SpecifiedDemandProfile':
                                    for s_set in range( len( Second_Involved ) ):
                                        #
                                        this_set_second = Second_Involved[s_set]
                                        #
                                        tssecond = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set2_by_param) ]
                                        this_set_range_indices_fuel = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsfirst ] ) if x == str( this_set_first ) ]
                                        this_set_range_indices_ts = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tssecond ] ) if x == str( this_set_second ) ]
                                        
                                        # find elements in common
                                        this_set_range_indices = list(set(this_set_range_indices_fuel) & set(this_set_range_indices_ts))
                                        this_set_range_indices.sort()
                                        # for each index we extract the time and value in a list:
                                        # extracting time:
                                        time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                        time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                                        # extracting value:
                                        value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                        value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                                        #--------------------------------------------------------------------#
                                        # now that the value is extracted, we must manipulate the result and assign back
                                        new_value_list = [selected_curve[int(all_timeslices.index(this_set_second)) - 1]] * len(value_list)

                                        
                                        
                                        # new_value_list = selected_curve
                                        
                                        # # Adjust new_value_list to match the length of value_list
                                        # original_length = len(value_list)
                                        # new_length = len(new_value_list)
                                        
                                        # if new_length > original_length:
                                        #     # Trim the list if it has too many elements
                                        #     new_value_list = new_value_list[:original_length]
                                        #     print(f"Warning: new_value_list had more elements than value_list. Extra values were removed. For demand shape select.")
                                        # elif new_length < original_length:
                                        #     # Extend the list by repeating the last element
                                        #     if new_value_list:  # Ensure it's not empty
                                        #         last_value = new_value_list[-1]
                                        #         new_value_list += [last_value] * (original_length - new_length)
                                        #         print(f"Warning: new_value_list had fewer elements than value_list. Last value was repeated to match length. For demand shape select.")
                                        #     else:
                                        #         print("Warning: new_value_list is empty and cannot be extended. For demand shape select.")

                                    
                                        #
                                        new_value_list_rounded = [ round(elem, round_cs) for elem in new_value_list ]
                                        #--------------------------------------------------------------------#``
                                        # Assign parameters back: for these subset of uncertainties
                                        inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                                        # inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                                
                        # if Math_Type=='Time_Series' and Explored_Parameter_of_X=='Emission_Curve':
                        #     set1_by_param = df_Params_Sets_Vari.loc['Set1', this_parameter]
                        #     set2_by_param = df_Params_Sets_Vari.loc['Set2', this_parameter]
                        #     set3_by_param = df_Params_Sets_Vari.loc['Set3', this_parameter]
                            
                        #     for f_set in range( len( First_Involved ) ):
                        #         tsfirst = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set1_by_param) ]
                        #         this_set_first = First_Involved[f_set]
                        #         this_set_range_indices_first = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsfirst ] ) if x == str( this_set_first ) ]
                        #         #
                        #         for s_set in range( len( Second_Involved ) ):
                        #             tssecond = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set2_by_param) ]
                        #             this_set_second = Second_Involved[s_set]
                        #             this_set_range_indices_second = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tssecond ] ) if x == str( this_set_second ) ]
                        #             #
                        #             for t_set in range( len( Third_Involved ) ):
                        #                 tsthird = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index(set3_by_param) ]
                        #                 this_set_third = Third_Involved[t_set]
                        #                 this_set_range_indices_third = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsthird ] ) if x == str( this_set_third ) ]
                        #                 #
                        #                 # find elements in common
                        #                 this_set_range_indices = list(set(this_set_range_indices_first) & set(this_set_range_indices_second) & set(this_set_range_indices_third))
                        #                 if this_set_range_indices != []:
                        #                     this_set_range_indices.sort()
                        #                     # for each index we extract the time and value in a list:
                        #                     # extracting time:
                        #                     time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                        #                     time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                        #                     # extracting value:
                        #                     value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                        #                     value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                        #                     #--------------------------------------------------------------------#
                                        
                                        
                                        
                        #                     #--------------------------------------------------------------------#
                        #                     # now that the value is extracted, we must manipulate the result and assign back
                        #                     new_value_list = deepcopy(AUX.interpolation_non_linear_final(time_list, value_list, float(Values_per_Future[fut_id]), last_year_analysis, Initial_Year_of_Uncertainty))
                        #                         #
                        #                     new_value_list_rounded = [ round(elem, round_cs) for elem in new_value_list ]
                        #                     #--------------------------------------------------------------------#``
                        #                     # Assign parameters back: for these subset of uncertainties
                        #                     inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                        #                     # inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                        #                 else:
                        #                     print(f'Combination of {set1_by_param}:{this_set_first}, {set2_by_param}:{this_set_second} and {set3_by_param}:{this_set_third} to {this_parameter} does not have any values.')  
                            
                        '''    
                            
                        if Math_Type=='Time_Series' and Explored_Parameter_of_X=='Multiplier':
                            for a_set in range( len( First_Involved ) ):
                                tsti = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index('TECHNOLOGY') ]
                                #
                                this_set = First_Involved[a_set]
                            
                                if X_Cat == "Floating Solar Capacity" and this_parameter in ['TotalAnnualMaxCapacity', 'TotalAnnualMinCapacity']:
                                    
                                    if this_parameter == 'TotalAnnualMaxCapacity':
                                        this_set_range_indices = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsti ] ) if x == str( this_set ) ]
                                        this_set_range_indices2 = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ 'TotalAnnualMinCapacity' ][ tsti ] ) if x == str( this_set ) ]
                                        # for each index we extract the time and value in a list:
                                        # extracting time:
                                        time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                        time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                                        # extracting value:
                                        value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                        value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                                        #--------------------------------------------------------------------#
                                        # now that the value is extracted, we must manipulate the result and assign back
                                        ####################
                                        ### Si se quisiera a partir de Initial_Year_of_Uncertainty
                                        ####################
                                        # auxiliar_list=list()
                                        # for elemento in range(len(time_list)):
                                        #     if time_list[elemento] >= Initial_Year_of_Uncertainty:
                                        #         print(time_list[elemento])
                                        #         auxiliar_list.append(value_list[elemento]*Values_per_Future[fut_id])
                                        #     else:
                                        #         auxiliar_list.append(value_list[elemento])
                                        
                                        # Asignar restriccion
                                        # max_capacity=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['value'] )
                                        # technology=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['t'] )
                                        # anios=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['y'] )
                                        # region=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['r'] )
                                        #############################
                                        ####### ESTO ES INNECESARIO
                                        #############################
                                        # list_aux_min_capacity=list()
                                        # list_aux_technology=list()
                                        # list_aux_anios=list()
                                        # list_aux_region=list()
                                        # for ite in range(len(technology)):
                                        #     if technology[ite] == this_set:
                                        #         list_aux_region.append(region[ite])
                                        #         list_aux_anios.append(anios[ite])
                                        #         list_aux_technology.append(technology[ite])
                                        #         list_aux_min_capacity.append(0)
                                        # for ite in range(len(list_aux_min_capacity)):
                                        #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['r'].append(list_aux_region[ite])
                                        #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['y'].append(list_aux_anios[ite])
                                        #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['t'].append(list_aux_technology[ite])
                                        #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['value'].append(list_aux_min_capacity[ite])
                                            
                                        
                                        new_value_list = [ite * float(Values_per_Future[fut_id]) for ite in value_list]
                                        new_value_list2 = [ elem*0.99 for elem in new_value_list ]
                                        #new_value_list_rounded = [ round(elem, 4) for elem in new_value_list ]
                                        #--------------------------------------------------------------------#``
                                        # Assign parameters back: for these subset of uncertainties
                                        #inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                                        inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                                        inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['value'][ this_set_range_indices2[0]:this_set_range_indices2[-1]+1 ] = deepcopy(new_value_list2)
                                    
                                    else:
                                        pass
                            
                        if Math_Type=='Time_Series' and Explored_Parameter_of_X=='Special_TimeSeries':
                            # if unique_count==0:
                            #     hoja_serie_especial= book.parse( 'Special_TimeSeries' )
                            #     encab_series_especiales = list( hoja_serie_especial.columns )[1:]
                            #     unique_count=unique_count+1
                            #     number = random.randint(encab_series_especiales[0], encab_series_especiales[len(encab_series_especiales)-1])
                            #     serie_especial=list(hoja_serie_especial[number])
                                
                            for a_set in range( len( First_Involved ) ):
                                tsti = S_DICT_sets_structure['initial'][ S_DICT_sets_structure['set'].index('TECHNOLOGY') ]
                                #
                                this_set = First_Involved[a_set]
                                    
                                if this_parameter == 'TotalTechnologyAnnualActivityUpperLimit' and this_set == 'PWRHYDRESI':
                                    this_set_range_indices = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsti ] ) if x == str( this_set ) ]
                                    this_set_range_indices2 = [ i for i, x in enumerate( inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsti ] ) if x == 'PWRHYDRESII' ]
                                    # for each index we extract the time and value in a list:
                                    # extracting time:
                                    time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                    time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                                    # extracting value:
                                    value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                    value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                                    #--------------------------------------------------------------------#
                                    # now that the value is extracted, we must manipulate the result and assign back
                                    ####################
                                    ### Si se quisiera a partir de Initial_Year_of_Uncertainty
                                    ####################
                                    # auxiliar_list=list()
                                    # for elemento in range(len(time_list)):
                                    #     if time_list[elemento] >= Initial_Year_of_Uncertainty:
                                    #         print(time_list[elemento])
                                    #         auxiliar_list.append(value_list[elemento]*Values_per_Future[fut_id])
                                    #     else:
                                    #         auxiliar_list.append(value_list[elemento])
                                    
                                    # Asignar restriccion
                                    # max_capacity=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['value'] )
                                    # technology=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['t'] )
                                    # anios=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['y'] )
                                    # region=deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMaxCapacity' ]['r'] )
                                    #############################
                                    ####### ESTO ES INNECESARIO
                                    #############################
                                    # list_aux_min_capacity=list()
                                    # list_aux_technology=list()
                                    # list_aux_anios=list()
                                    # list_aux_region=list()
                                    # for ite in range(len(technology)):
                                    #     if technology[ite] == this_set:
                                    #         list_aux_region.append(region[ite])
                                    #         list_aux_anios.append(anios[ite])
                                    #         list_aux_technology.append(technology[ite])
                                    #         list_aux_min_capacity.append(0)
                                    # for ite in range(len(list_aux_min_capacity)):
                                    #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['r'].append(list_aux_region[ite])
                                    #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['y'].append(list_aux_anios[ite])
                                    #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['t'].append(list_aux_technology[ite])
                                    #     inherited_scenarios[ scenario_list[s] ][ f ][ 'TotalAnnualMinCapacity' ]['value'].append(list_aux_min_capacity[ite])
                                        
                                    
                                    #new_value_list = [ite * float(Values_per_Future[fut_id]) for ite in value_list]
                                    
                                    new_value_list = [ite1 * ite2 for ite1, ite2 in zip(value_list, series_iguales[f-1])]
                                    
                                    
                                    #new_value_list_rounded = [ round(elem, 4) for elem in new_value_list ]
                                    #--------------------------------------------------------------------#``
                                    # Assign parameters back: for these subset of uncertainties
                                    #inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                                    inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                                    inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices2[0]:this_set_range_indices2[-1]+1 ] = deepcopy(new_value_list)
                                
                                elif this_parameter == 'CapacityFactor':
                                    this_timeslice_cf = CF_Timeslices_Involved[a_set]
                                    #print(this_parameter,this_set,this_commodity_eff)
                                    this_set_range_indices=list()
                                    for i in range(len(inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsti ])):
                                        if inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ tsti ][i] == str( this_set ) and inherited_scenarios[ scenario_list[ s ] ][ f ][ this_parameter ][ 'l' ][i] == str( this_timeslice_cf ):
                                            this_set_range_indices.append(i)
                                    #print(len(this_set_range_indices))
                                    # for each index we extract the time and value in a list:
                                    # extracting time:
                                    time_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['y'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                    time_list = [ int( time_list[j] ) for j in range( len( time_list ) ) ]
                                    # extracting value:
                                    value_list = deepcopy( inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] )
                                    value_list = [ float( value_list[j] ) for j in range( len( value_list ) ) ]
                                    #--------------------------------------------------------------------#
                                    # now that the value is extracted, we must manipulate the result and assign back
                                    #new_value_list = deepcopy(AUX.interpolation_non_linear_final(time_list, value_list, float(Values_per_Future[fut_id]), last_year_analysis, Initial_Year_of_Uncertainty))
                                    
                                    lista_auxiliar=list()
                                    for ite1 in range(len(series_iguales[f-1])):
                                        if series_iguales[f-1][ite1] == 1:
                                            lista_auxiliar.append(1)
                                        elif series_iguales[f-1][ite1] < 1:
                                            lista_auxiliar.append(Values_per_Future[fut_id])
                                        else:
                                            lista_auxiliar.append(1/Values_per_Future[fut_id])
                                            
                                            
                                    new_value_list = [ite1 * ite2 for ite1, ite2 in zip(value_list, lista_auxiliar)]
                                        #
                                    #new_value_list_rounded = [ round(elem, 4) for elem in new_value_list ]
                                    #--------------------------------------------------------------------#``
                                    # Assign parameters back: for these subset of uncertainties
                                    #inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list_rounded)
                                    inherited_scenarios[ scenario_list[s] ][ f ][ this_parameter ]['value'][ this_set_range_indices[0]:this_set_range_indices[-1]+1 ] = deepcopy(new_value_list)
                                #--------------------------------------------------------------------#
                            #--------------------------------------------------------------------#
                        '''
                        #--------------------------------------------------------------------#
                    #--------------------------------------------------------------------#
            fut_id += 1

    print( '    We have finished the experiment and inheritance' )

    # =========================================================================
    # FIX: Correct UDC EV penetration coefficient signs (in-memory, pre-write)
    # =========================================================================
    # At this point, PART 3 has finished: all LHS perturbations have been
    # applied to `inherited_scenarios` in memory, but NO files have been
    # written yet (pickle serialization and .txt generation happen below).
    #
    # Some perturbations may have flipped the sign of UDC coefficients
    # (e.g., a diesel coefficient going from -0.02 to +0.0005), which
    # makes the EV penetration cap constraint mathematically infeasible.
    #
    # We fix the signs here, so the corrected values flow into pickle
    # serialization (below) and .txt file generation (PART 4).
    # =========================================================================
    current_script_path_fix = os.path.dirname(os.path.abspath(__file__))
    udc_log_dir = os.path.join(current_script_path_fix, 'Experimental_Platform', 'Logs', 'UDC_Corrections')
    if ev_config_is_empty:
        udc_corrections = {}
    else:
        udc_corrections = fix_udc_ev_penetration_coefficients(
            inherited_scenarios, scenario_list, all_futures,
            ev_udcs=ev_udcs,
            conventional_patterns=conv_patterns,
            electric_pattern=elec_pattern,
            log_dir=udc_log_dir
        )
    # =========================================================================

    # =========================================================================
    # SECONDARY: reallocation between two groups, on top of the perturbations
    # =========================================================================
    # Rows whose Dependency column reads SECONDARY do not perturb anything on
    # their own. They read the values the ordinary perturbations have just
    # produced and move a sampled share from the NonRE_Techs group to the
    # RE_Techs group (e.g. a modal shift from cars to buses), keeping the total
    # of both groups intact by default. This has to run BEFORE the emission
    # limit check, so that the check sees the final demand allocation.
    # =========================================================================
    secondary_log_dir = os.path.join(current_script_path_fix, 'Experimental_Platform',
                                     'Logs', 'Secondary_Reallocation')
    apply_secondary_reallocation(
        inherited_scenarios, scenario_list, all_futures,
        experiment_dictionary, df_Params_Sets_Vari,
        dict_S_DICT_sets_structure, time_range_vector,
        log_dir=secondary_log_dir,
    )
    # =========================================================================

    # =========================================================================
    # FIX: Ensure AnnualEmissionLimit is consistent with perturbed demands
    # =========================================================================
    # When LHS perturbations increase demands (e.g., livestock), technologies
    # that satisfy those demands must operate at higher levels.  If those
    # technologies emit into a capped emission (e.g., LVSCO2eq), the increased
    # activity may push total minimum emissions above the AnnualEmissionLimit.
    #
    # This check computes the theoretical minimum emissions needed to satisfy
    # all AccumulatedAnnualDemand and adjusts AnnualEmissionLimit upward
    # (with a 5% margin) when necessary.
    # =========================================================================
    emission_log_dir = os.path.join(current_script_path_fix, 'Experimental_Platform', 'Logs', 'Emission_Limit_Corrections')
    emission_corrections = fix_emission_limit_consistency(
        inherited_scenarios, scenario_list, all_futures,
        margin=0.05, limit_threshold=99999,
        log_dir=emission_log_dir
    )
    # =========================================================================

    # =========================================================================
    # FIX: Enforce RE + non-RE sum-to-constant, per Uncertainty_Table row
    # =========================================================================
    # Activated for any row that populates BOTH RE_Techs and NonRE_Techs
    # columns. For each (Region, Year) on the RE side, the non-RE side is
    # rewritten uniformly so RE_sum + NonRE_sum = Sum_To_Value (default 1.0).
    # Rows without these columns populated are unaffected.
    # =========================================================================
    re_nonre_log_dir = os.path.join(current_script_path_fix, 'Experimental_Platform',
                                    'Logs', 'RE_NonRE_Share_Corrections')
    fix_re_nonre_share_per_row(
        inherited_scenarios, scenario_list, all_futures,
        experiment_dictionary, log_dir=re_nonre_log_dir,
    )
    # =========================================================================

    #
    time_list = []
    #
    # scenario_list_print = scenario_list
    scenario_list_print = [scen for scen in scenario_list if scen != '__pycache__']

    # Before printing the experiment dictionary, be sure to add future 0:
    experiment_dictionary[1]['Futures'] = [0] + experiment_dictionary[1]['Futures']
    experiment_dictionary[1]['Values'] = [3] + experiment_dictionary[1]['Values']

    # Save the dictionary in chunks by scenario and future into Pickle files
    directory_path = "data_inherited_scenarios"
    max_x_per_iter = int(setup_table.loc[0, 'Parallel_Use'])  # Get the number of scenarios per file
    items = list(inherited_scenarios.items())  # Convert inherited_scenarios to a list of items (scenarios)
    total_items = len(items)  # Get the total number of items (scenarios)
    num_files = math.ceil(total_items / max_x_per_iter)  # Calculate the number of files needed
    
    # Iterate through the chunks of scenarios and save each part into a separate file
    for idx in range(num_files):
        start_idx = idx * max_x_per_iter  # Calculate the start index for the chunk of scenarios
        end_idx = min(start_idx + max_x_per_iter, total_items)  # Calculate the end index for the chunk of scenarios
        chunk = dict(items[start_idx:end_idx])  # Create a chunk of the dictionary for the scenarios
        
        # Now we separate each scenario into its futures and save them
        for scenario, futures_dict in chunk.items():  # Iterate over each scenario
            # Convert futures_dict into items (futures)
            items_2 = list(futures_dict.items())  # Convert the futures of each scenario into a list of items
            total_futures = len(items_2)  # Get the total number of futures
            num_futures_files = math.ceil(total_futures / max_x_per_iter)  # Calculate how many files are needed for futures
            
            # Iterate through the chunks of futures for this scenario and save each part into a separate file
            for f_idx in range(num_futures_files):
                start_f_idx = f_idx * max_x_per_iter  # Calculate the start index for the chunk of futures
                end_f_idx = min(start_f_idx + max_x_per_iter, total_futures)  # Calculate the end index for the chunk of futures
                futures_chunk = {scenario:dict(items_2[start_f_idx:end_f_idx])}  # Create a chunk of the dictionary for the futures
                
                if not os.path.exists(directory_path):
                    os.makedirs(directory_path)
                    print(f"Directory created: {directory_path}")
                # Save the chunk of futures into a Pickle file
                file_name = f"data_inherited_scenarios/{scenario}_futures_part_{f_idx + 1}.pkl"  # Define the file name with the scenario and future part
                with open(file_name, 'wb') as f:
                    pickle.dump(futures_chunk, f)  # Save the futures chunk into the file
                print(f"Saved: {file_name}")

    # Empty the original dictionary to free memory
    inherited_scenarios.clear()  # Clear the original dictionary to free memory
    print("The 'inherited_scenarios' dictionary has been cleared.")
               

    if generator_or_executor == 'Generator' or generator_or_executor == 'Both':
        print('4: We will now print the input .txt files of diverse future scenarios.')
    
        print_adress = './Experimental_Platform/Futures/'
    
        
    
        if parallel_or_linear == 'Parallel':
            print('Entered Parallelization')
            
            for fut_id_new in range(len(scenario_list_print)):
                # Collect the elements needed for parallelization
                # Create a DataFrame
                list_param_default_value = pd.DataFrame(dict_rows[scenario_list[fut_id_new]])
                S_DICT_params_structure = dict_S_DICT_params_structure[scenario_list[fut_id_new]]
                S_DICT_sets_structure = dict_S_DICT_sets_structure[scenario_list[fut_id_new]]
                packaged_useful_elements = [scenario_list_print, S_DICT_sets_structure, S_DICT_params_structure,
                                            list_param_default_value,
                                            print_adress, all_futures, time_range_vector,dict_parameters_in_the_model[scenario_list_print[fut_id_new]],
                                            dict_parameters_without_values[scenario_list_print[fut_id_new]], dict_special_sets[scenario_list_print[fut_id_new]]]
                
                # x = len(all_futures) * len(scenario_list_print)
                x = len(all_futures)
                max_x_per_iter = int(setup_table.loc[0, 'Parallel_Use'])  # Number of futures per file
                y = x / max_x_per_iter
                y_ceil = math.ceil(y)
        
                # Iterate over the chunks based on the number of scenarios
                for n in range(0, y_ceil):
                    n_ini = n * max_x_per_iter  # Start index for each chunk
                    processes = []
                    start1 = time.time()
        
                    if n_ini + max_x_per_iter <= x:
                        max_iter = n_ini + max_x_per_iter
                    else:
                        max_iter = x
        
                    # Process each future within the current chunk
                    for n2 in range(n_ini, max_iter):
                        
                        fut_index = n2
                        fut = all_futures[fut_index]
        
                        # Load the appropriate chunk of the 'inherited_scenarios' based on scenario and future
                        file_name = f"data_inherited_scenarios/{scenario_list_print[fut_id_new]}_futures_part_{(fut_index // max_x_per_iter) + 1}.pkl"
                        # print(scenario_list_print[fut_id_new],fut_index,max_x_per_iter)
                        with open(file_name, 'rb') as f:
                            inherited_scenarios = pickle.load(f)  # Load the required part of the scenarios and futures
        
                        # Call the function to process each future and scenario
                        if scenario_list_print[fut_id_new] in scenario_list:
                            # synthesized_all_data_row = function_C_mathprog_parallel(n2, inherited_scenarios, packaged_useful_elements, num_time_slices_SDP)
                            # sys.exit(6)
                            p = mp.Process(target=function_C_mathprog_parallel, args=(n2, fut_id_new, inherited_scenarios, packaged_useful_elements, num_time_slices_SDP))
                            processes.append(p)
                            p.start()
                        else:
                            print(f'!!! At generation, we skip: future {fut} and scenario {scenario_list[fut_id_new]} !!!')
        
                    # Wait for all processes to finish
                    for process in processes:
                        process.join()
        
                    end_1 = time.time()
                    time_elapsed_1 = end_1 - start1
                    print(f"Time elapsed for chunk {n+1}: {time_elapsed_1} seconds")
                    time_list.append(time_elapsed_1)
    
            print(f"The total time for printing input .txt files: {sum(time_list)} seconds")
    
        if parallel_or_linear == 'Linear':
            print('Started Linear Runs')
            for fut_id_new in range(len(scenario_list_print)):
                x = len(all_futures)# * len(scenario_list_print)
                for n in range(x):
                    function_C_mathprog_parallel(n, fut_id_new, inherited_scenarios, packaged_useful_elements, num_time_slices_SDP)


        '''
        ##########################################################################
        '''

        # --- Generate consolidated Energy_Input.csv after all txt files ---
        print('Generating consolidated OSEMOSYS Energy Input CSV...')

        dir_executables_path = os.path.join(current_script_path, 'Executables')
        dir_futures_path = os.path.join(current_script_path, 'Experimental_Platform', 'Futures')

        local_dataset_creator_0.execute_local_dataset_creator_0_inputs(dir_executables_path)
        local_dataset_creator_f.execute_local_dataset_creator_f_inputs(dir_futures_path)

        # Read aggregated baseline inputs
        input_dataset_0_path = os.path.join(dir_executables_path, 'input_dataset_0.csv')
        df_0_input = pd.read_csv(input_dataset_0_path, index_col=None, header=0, low_memory=False)
        df_0_input['Scen_fut'] = df_0_input['Strategy'].astype(str) + "_" + df_0_input['Future.ID'].astype(str)

        # Read aggregated futures inputs
        input_dataset_f_path = os.path.join(dir_futures_path, 'input_dataset_f.parquet')
        df_f_input = pd.read_parquet(input_dataset_f_path, engine='pyarrow')

        # Concatenate
        df_input = pd.concat([df_0_input, df_f_input], axis=0, ignore_index=True)

        # Clean YEAR column
        df_input['YEAR'] = pd.to_numeric(df_input['YEAR'], errors='coerce')
        df_input['YEAR'] = df_input['YEAR'].fillna(0)
        df_input['YEAR'] = df_input['YEAR'].astype(int)

        # Sort
        df_input.sort_values(by=[
            'Strategy', 'Future.ID', 'REGION', 'COMMODITY', 'TECHNOLOGY', 'EMISSION',
            'YEAR', 'TIMESLICE', 'MODE_OF_OPERATION', 'SEASON', 'DAYTYPE',
            'DAILYTIMEBRACKET', 'STORAGE', 'STORAGEINTRADAY', 'STORAGEINTRAYEAR', 'UDC'
        ], inplace=True)

        # Create Results folder at repo root if needed
        repo_root = os.path.abspath(os.path.join(_script_dir, '..', '..', '..'))
        results_dir = os.path.join(repo_root, 'Results')
        os.makedirs(results_dir, exist_ok=True)

        # Save
        input_csv_path = os.path.join(results_dir, f'OSEMOSYS_{region}_Energy_Input.csv')
        df_input.to_csv(input_csv_path, index=None, header=True)
        print(f'Energy Input CSV saved: {input_csv_path}')

    #########################################################################################
    #
    if generator_or_executor == 'Executor' or generator_or_executor == 'Both':
        #
        # Empty the original dictionary to free memory
        inherited_scenarios.clear()  # Clear the original dictionary to free memory
        print("The 'inherited_scenarios' dictionary has been cleared.")
        if os.path.exists(directory_path) and os.path.isdir(directory_path):
            shutil.rmtree(directory_path)
            print(f"Directory deleted: {directory_path}")
        #
        print('5: We will produce the outputs and store the data.')
        #
        for a_scen in range( len( scenario_list_print ) ):
            #
            Executed_Scenario = scenario_list_print[ a_scen ]
            set_first_list(Executed_Scenario)
            #
            x = len(first_list)
            #
            y = x / max_x_per_iter
            y_ceil = math.ceil( y )
            
            for n in range(0,y_ceil):
                print('###')
                n_ini = n*max_x_per_iter
                processes = []
                #
                start1 = time.time()
                #
                if n_ini + max_x_per_iter <= x:
                    max_iter = n_ini + max_x_per_iter
                else:
                    max_iter = x
                #
                for n2 in range( n_ini , max_iter ):

                    p = mp.Process(target=main_executer, args=(n2,Executed_Scenario,time_range_vector,scenario_list_print,solver,osemosys_model,parameters_to_print,threads_cplex_gurobi,time_cbc) )
                    processes.append(p)
                    p.start()
                #
                for process in processes:
                    process.join()
                #
                end_1 = time.time()   
                time_elapsed_1 = -start1 + end_1
                print( str( time_elapsed_1 ) + ' seconds' )
                time_list.append( time_elapsed_1 )
                #
            #
        #
    #
    print('   The total time producing outputs and storing data has been: ' + str( sum( time_list ) ) + ' seconds')
    '''
    ##########################################################################
    '''
    print( 'For all effects, this has been the end. It all took: ' + str( sum( time_list ) ) + ' seconds')
