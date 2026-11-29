#include "x86simdsort-static-incl.h"

// NumPy 2.4.6 uses this finite-double argsort in its Windows X86_V3 dispatch.
extern "C" bool aa_batch_order(double *ratios, size_t *indices, size_t len) noexcept {
    try {
        x86simdsortStatic::argsort(ratios, indices, len, true);
        return true;
    } catch (...) { return false; }
}
