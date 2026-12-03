# BookSim Limitations

## Data Visibility Limits

- Intra-day booking event timing is unobserved, so sub-day bursts are reconstructed rather than directly measured.
- User identifiers are removed, which prevents user-level fairness analysis and restricts fairness evaluation to cohorts.

## Proxy and Modeling Limits

- `is_canceled` is used as a booking-completion proxy and can mix multiple real-world causes.
- Payment duration is an explicit model parameter, not a directly logged field from the source trace.
- Seat allocation in the simulator is stylized for controlled experiments and is not a one-to-one representation of operational room inventory.

## Capacity Inference Limits

- Capacity is inferred from observed peak nightly non-canceled occupancy.
- If true inventory exceeds observed peaks, inferred capacity may underestimate available rooms.
- Room categories with sparse observations are stabilized with minimum-capacity safeguards, which trade realism for simulation continuity.

## Interpretation Limits

- Results should be interpreted as policy and systems-behavior comparisons under transparent assumptions, not as exact operational forecasts.
- Sensitivity checks over timing, payment, and scarcity parameters are necessary before drawing deployment decisions.
