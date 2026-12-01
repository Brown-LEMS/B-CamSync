"""Check the optical response to a temporary shutter change on a four-view board."""


SHUTTER_ATTEMPTS = 3
# One sensor line in the B0267 5120 x 800 mode is 24.5 microseconds.
LINE_TOLERANCE_US = 25


def probe_exposure_us(requested_us, minimum_us, maximum_us):
    """Choose a tenfold step where possible, requiring at least a twofold change."""
    if not 0 < minimum_us <= requested_us <= maximum_us:
        raise ValueError("Requested exposure is outside the available probe range")
    shorter = max(minimum_us, (requested_us + 9) // 10)
    longer = min(maximum_us, requested_us * 10)
    # Compare the ratios longer/requested and requested/shorter without rounding.
    probe = longer if longer * shorter >= requested_us**2 else shorter
    if max(probe, requested_us) < 2 * min(probe, requested_us):
        raise ValueError("Exposure range cannot provide a twofold shutter probe")
    return probe


def view_luma(np, image):
    """Return one mean 8-bit luma per view, sampling every eighth row and column."""
    if image.ndim != 2 or not image.size or image.shape[1] % 4:
        raise ValueError("Expected a nonempty grayscale strip with four equal-width views")
    return tuple(float(view[::8, ::8].mean()) for view in np.hsplit(image, 4))


def response_passes(requested_us, probe_us, before, probe, restored):
    """Require a visible response in each view and a return close to its starting brightness."""
    if requested_us == probe_us or any(len(stage) != 4 for stage in (before, probe, restored)):
        return False
    for baseline in (before, restored):
        dim, bright = (baseline, probe) if requested_us < probe_us else (probe, baseline)
        if not all(b - d >= max(4, 0.1 * d) for d, b in zip(dim, bright)):
            return False
    return all(abs(end - start) <= max(2, 0.2 * abs(step - start))
               for start, step, end in zip(before, probe, restored))
