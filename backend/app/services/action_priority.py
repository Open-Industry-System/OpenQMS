"""AIAG-VDA Action Priority lookup(mirrors frontend utils/fmea.ts calculateAP).

AP is a **table lookup** of (S, O, D), not the RPN product S*O*D.
Ref: AIAG-VDA FMEA Handbook (2019) Appendix C1.5.

The frontend is the spec: this function mirrors `calculateAP` line by line; the backend gate (Step6 S=9-10 + AP=H/M
requires management_review_evidence) computes AP with it. Every change must stay in sync with the frontend
(parity test: tests/test_action_priority.py).
"""


def calculate_ap(s: int, o: int, d: int) -> str:
    """Return 'H' / 'M' / 'L', or '' (S/O/D out of range). Mirrors frontend calculateAP line by line."""
    if s < 1 or s > 10 or o < 1 or o > 10 or d < 1 or d > 10:
        return ""
    # Severity 9-10
    if s >= 9:
        if o >= 4:
            return "H"
        if o == 3 or o == 2:
            return "H" if d >= 7 else "M" if d >= 5 else "L"
        return "L"  # o == 1
    # Severity 7-8
    if s >= 7:
        if o >= 8:
            return "H"
        if o == 6 or o == 7:
            return "H" if d >= 2 else "M"
        if o == 4 or o == 5:
            return "H" if d >= 7 else "M"
        if o == 2 or o == 3:
            return "M" if d >= 5 else "L"
        return "L"  # o == 1
    # Severity 4-6
    if s >= 4:
        if o >= 8:
            return "H" if d >= 5 else "M"
        if o == 6 or o == 7:
            return "M" if d >= 2 else "L"
        if o == 4 or o == 5:
            return "M" if d >= 7 else "L"
        return "L"  # o <= 3
    # Severity 1-3
    if o >= 8:
        return "M" if d >= 5 else "L"
    return "L"
