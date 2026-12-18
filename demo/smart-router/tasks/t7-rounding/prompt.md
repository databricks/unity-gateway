Reconcile percentage coupons with decimal invoice rounding. multiply_ratio
must round exact halves away from zero, even for negative corrections, and
remain exact for amounts above 2**53. Keep validation intact.
Keep the existing tests unchanged and run the project suite.
