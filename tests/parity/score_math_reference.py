"""Synthetic float32 score model for the S9 decomposition experiment."""

import numpy as np

from gear_optimizer.core.jit_setup import jit


@jit(nopython=True, cache=True)
def fast_calculate_score(
    base_value,
    combo_mul,
    fever_mul,
    fever_mask_head,
    count_body_fever,
    count_body_normal,
):
    """Apply the experiment's linear head ramp and constant body value in float32."""
    base_f = np.float32(base_value)
    combo_mul_f = np.float32(combo_mul)
    fever_mul_f = np.float32(fever_mul)

    # floor(x) for positive x is equivalent to int(x) truncation.
    combo_val_per_note = int(base_f * combo_mul_f)
    fever_val_per_note = int(base_f * combo_mul_f * fever_mul_f)

    body_score = (count_body_fever * fever_val_per_note) + (count_body_normal * combo_val_per_note)

    factor = (combo_mul_f - np.float32(1.0)) * base_f / np.float32(100.0)
    total_head = 0
    n_head = len(fever_mask_head)

    for i in range(n_head):
        current_ramp_val = base_f + (np.float32(i + 1) * factor)
        if fever_mask_head[i]:
            val = int(current_ramp_val * fever_mul_f)
        else:
            val = int(current_ramp_val)
        total_head += val

    return int(body_score + total_head)
