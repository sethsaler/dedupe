"""Fine local evidence that two aligned images depict the same exposure.

This is deliberately independent of semantic similarity and face detection:
small changes matter wherever they occur, including hair, hands and backgrounds.
"""
from __future__ import annotations

import threading

# Local contrast normalization is the structural term of SSIM. Its stabilizer
# is (0.03 * 255)^2, which prevents JPEG noise in flat regions dominating it.
STRUCTURE_STABILIZER = (0.03 * 255) ** 2
STRUCTURE_ERROR_MAX = 0.25
SMALL_STRUCTURE_ERROR_MAX = 0.15
TINY_STRUCTURE_ERROR_MAX = 0.12
CONTRAST_COLLAPSE_MAX = 0.50
LOCAL_RESIDUAL_MAX = 4.0
RESIDUAL_FLOOR_CAP = 14.0
SOLID_RESIDUAL_MIN = 24.0
SOLID_RESIDUAL_CAP = 40.0
DETAIL_WINDOWS = (7, 15, 31)
SMALL_DETAIL_WINDOWS = (5, 7, 15)
SMALL_THUMBNAIL_SIDE = 256
TINY_THUMBNAIL_SIDE = 192
MIN_CHANGED_WINDOWS = 4

_CV2_LOCK = threading.Lock()
_CV2_UNSET = object()
_CV2_MOD: object = _CV2_UNSET


def _get_cv2():
    """Return cv2 configured for single-threaded worker use, or None if unavailable."""
    global _CV2_MOD
    if _CV2_MOD is not _CV2_UNSET:
        return _CV2_MOD
    with _CV2_LOCK:
        if _CV2_MOD is not _CV2_UNSET:
            return _CV2_MOD
        try:
            import cv2

            set_threads = getattr(cv2, "setNumThreads", None)
            if callable(set_threads):
                set_threads(1)
            _CV2_MOD = cv2
        except ImportError:
            _CV2_MOD = None
        return _CV2_MOD


def _gaussian_blur(arr, sigma: float, cv2):
    """Gaussian blur matching scipy.ndimage.gaussian_filter(..., mode='reflect')."""
    if cv2 is not None:
        rad = int(4.0 * sigma + 0.5)
        ksize = 2 * rad + 1
        return cv2.GaussianBlur(
            arr, (ksize, ksize), sigmaX=sigma, sigmaY=sigma, borderType=cv2.BORDER_REFLECT
        )
    from scipy.ndimage import gaussian_filter

    return gaussian_filter(arr, sigma)


def _uniform_box(arr, window: int, cv2):
    """Mean box filter matching scipy.ndimage.uniform_filter(..., mode='reflect')."""
    if cv2 is not None:
        return cv2.boxFilter(
            arr, -1, (window, window), normalize=True, borderType=cv2.BORDER_REFLECT
        )
    from scipy.ndimage import uniform_filter

    return uniform_filter(arr, window)


def _exposure_match(left, right, valid):
    import numpy as np

    a, b = left[valid][::4], right[valid][::4]
    if not len(a):
        return left
    keep = (a > 10) & (a < 245) & (b > 10) & (b < 245)
    scale, bias = 1.0, float(np.median(b - a))
    for _ in range(3):
        if keep.sum() < 32 or np.std(a[keep]) < 5:
            break
        x, y = a[keep], b[keep]
        scale = float(np.clip(np.mean((x - x.mean()) * (y - y.mean())) / x.var(), .5, 2))
        bias = float(np.median(y - scale * x))
        residual = np.abs(a * scale + bias - b)
        keep &= residual <= max(2.0, float(np.percentile(residual[keep], 85)))
    return np.clip(left * scale + bias, 0, 255)


def _tone_curve_match(
    left,
    right,
    valid,
    *,
    integer_inputs: bool = False,
    raw_left=None,
    raw_right=None,
    cv2=None,
):
    """Map ``left`` intensities onto ``right`` with a monotone curve.

    Accommodates non-linear tone edits (gamma, S-curves, strong contrast) on
    sufficiently large overlaps while falling back to linear exposure matching
    on small masks or low-dynamic-range inputs.
    """
    import numpy as np

    valid_count = int(np.count_nonzero(valid))
    if valid_count < 1024:
        return _exposure_match(left, right, valid)
    all_valid = valid_count == valid.size
    if (
        integer_inputs and cv2 is not None and raw_left is not None and raw_right is not None
        and valid_count <= 2**24
    ):
        # Accumulate directly from the two byte planes instead of allocating
        # three image-sized int64 arrays. Float histogram counts are exact up
        # to 2**24; do all subsequent rank/median arithmetic as integers.
        counts = cv2.calcHist(
            [raw_left, raw_right], [0, 1], None if all_valid else valid.astype(np.uint8),
            [256, 256], [0, 256, 0, 256],
        ).astype(np.int64)
    else:
        a = raw_left if integer_inputs and raw_left is not None else left
        b = raw_right if integer_inputs and raw_right is not None else right
        a, b = (a.ravel(), b.ravel()) if all_valid else (a[valid], b[valid])
        if not integer_inputs:
            a, b = np.clip(np.rint(a), 0, 255), np.clip(np.rint(b), 0, 255)
        bins = a.astype(np.intp) * 256 + b.astype(np.intp)
        counts = np.bincount(bins, minlength=256 * 256).reshape(256, 256)
    totals = counts.sum(axis=1)
    min_samples = max(4, min(20, valid_count // 1024))
    known = totals >= min_samples
    if int(known.sum()) < 8:
        return _exposure_match(left, right, valid)
    cumulative = counts[known].cumsum(axis=1)
    middle = totals[known, None] // 2
    lower = (cumulative > (totals[known, None] - 1) // 2).argmax(axis=1)
    upper = (cumulative > middle).argmax(axis=1)
    curve = np.interp(np.arange(256), np.flatnonzero(known), (lower + upper) / 2)
    curve = np.maximum.accumulate(curve)
    if integer_inputs:
        idx = raw_left if raw_left is not None else left.astype(np.intp)
        return curve.astype(np.float32)[idx]
    clipped = np.clip(left, 0, 255)
    idx0 = np.floor(clipped).astype(np.intp)
    idx1 = np.minimum(255, idx0 + 1)
    frac = clipped - idx0
    return (curve[idx0] * (1.0 - frac) + curve[idx1] * frac).astype(np.float32)


def _warp_affine_inverse(arr, rotation, offset, cv2, *, constant_zero: bool = False):
    """Apply inverse affine transform matching scipy.ndimage.affine_transform(order=1)."""
    import numpy as np

    if cv2 is not None:
        h, w = arr.shape
        m = np.array(
            [
                [rotation[1, 1], rotation[1, 0], offset[1]],
                [rotation[0, 1], rotation[0, 0], offset[0]],
            ],
            dtype=np.float64,
        )
        flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
        if constant_zero:
            return cv2.warpAffine(
                arr, m, (w, h), flags=flags, borderMode=cv2.BORDER_CONSTANT, borderValue=0.0
            )
        return cv2.warpAffine(arr, m, (w, h), flags=flags, borderMode=cv2.BORDER_REPLICATE)
    from scipy.ndimage import affine_transform

    if constant_zero:
        return affine_transform(arr, rotation, offset, order=1, mode="constant", cval=0)
    return affine_transform(arr, rotation, offset, order=1, mode="nearest")


def _register(left, right, valid, cv2=None):
    """Fit only a small whole-frame turn/translation, never local subject motion."""
    import numpy as np

    factor = min(1.0, 128 / max(left.shape))
    if cv2 is not None:
        out_h = max(1, round(left.shape[0] * factor))
        out_w = max(1, round(left.shape[1] * factor))
        if factor < 1.0:
            blur_sigma = 0.8 / factor
            a = cv2.resize(
                _gaussian_blur(left, blur_sigma, cv2),
                (out_w, out_h),
                interpolation=cv2.INTER_LINEAR,
            )
            b = cv2.resize(
                _gaussian_blur(right, blur_sigma, cv2),
                (out_w, out_h),
                interpolation=cv2.INTER_LINEAR,
            )
            mask = (
                cv2.resize(
                    valid.astype(np.uint8), (out_w, out_h), interpolation=cv2.INTER_NEAREST
                )
                > 0
            )
        else:
            a = _gaussian_blur(left, 0.8, cv2)
            b = _gaussian_blur(right, 0.8, cv2)
            mask = valid.copy()
    else:
        from scipy.ndimage import gaussian_filter, zoom

        a = zoom(gaussian_filter(left, 0.8 / factor), factor, order=1)
        b = zoom(gaussian_filter(right, 0.8 / factor), factor, order=1)
        mask = zoom(valid.astype(float), factor, order=0) > 0.99
    mask[:3] = mask[-3:] = False
    mask[:, :3] = mask[:, -3:] = False
    if mask.sum() < 64:
        return left, valid
    # Normalize exposure on the proxy frames so brightness/gamma edits do not
    # saturate the clipped residual loss before spatial alignment runs.
    a_proxy = _exposure_match(a, b, mask)
    b_masked = b[mask]

    def matrix(parameters, shape):
        angle, dy, dx = parameters
        angle = np.deg2rad(angle)
        cos_a = np.cos(angle)
        sin_a = np.sin(angle)
        rotation = np.array([[cos_a, -sin_a], [sin_a, cos_a]])
        center = (np.array(shape) - 1) / 2
        return rotation, center - rotation @ center + np.array([dy, dx])

    def loss(parameters):
        rotation, offset = matrix(parameters, a.shape)
        moved = _warp_affine_inverse(a_proxy, rotation, offset, cv2, constant_zero=False)
        difference = np.abs(moved[mask] - b_masked)
        # A changed mouth or hand must not steer the global alignment.
        return float(np.minimum(difference, 12).mean())

    initial = float(np.minimum(np.abs(a_proxy[mask] - b_masked), 12).mean())
    if initial < 1.0:
        return left, valid
    from scipy.optimize import minimize

    result = minimize(
        loss,
        (0, 0, 0),
        method="Powell",
        bounds=((-3, 3), (-2.0, 2.0), (-2.0, 2.0)),
        options={"maxiter": 16, "xtol": 0.01, "ftol": 0.002},
    )
    if result.fun >= initial * 0.95:
        return left, valid
    angle, dy, dx = result.x
    rotation, offset = matrix((angle, dy / factor, dx / factor), left.shape)
    moved = _warp_affine_inverse(left, rotation, offset, cv2, constant_zero=False)
    # Rotated exports can contain a narrow filled border in either image.
    # Exclude that uncertain edge, including the smoothing kernel's reach.
    border = int(
        np.ceil(
            abs(np.deg2rad(angle)) * max(left.shape) / 2
            + max(abs(dy), abs(dx)) / factor
        )
    ) + 3
    interior = valid.copy()
    interior[:border] = interior[-border:] = False
    interior[:, :border] = interior[:, -border:] = False
    support = (
        _warp_affine_inverse(
            interior.astype(np.float32), rotation, offset, cv2, constant_zero=True
        )
        > 0.999
    )
    return moved, interior & support


def _window_support(mask, window: int, whole_frame: bool, cv2=None):
    """Pixels whose whole ``window`` neighborhood is valid and inside the frame."""
    import numpy as np

    if whole_frame and window % 2:
        # Every pixel is valid, so a window has full support exactly when it
        # lies inside the frame; no filter pass is needed.
        edge = window // 2
        support = np.zeros(mask.shape, dtype=bool)
        support[edge : mask.shape[0] - edge, edge : mask.shape[1] - edge] = True
        return support
    if cv2 is not None and window % 2:
        kernel = np.ones((window, window), dtype=np.uint8)
        return (
            cv2.erode(
                mask.astype(np.uint8),
                kernel,
                borderType=cv2.BORDER_CONSTANT,
                borderValue=0,
            )
            > 0
        )
    from scipy.ndimage import minimum_filter

    return minimum_filter(mask, size=window, mode="constant", cval=0)


def _min_component_area(window: int, valid_area: int, small: bool) -> int:
    if small and window == 5:
        return max(5, min(10, int(valid_area * 0.00022)))
    if small and window == 7:
        return max(6, min(12, int(valid_area * 0.00022)))
    if window == 7:
        return max(32, int(valid_area * 0.00012))
    return max(16, int(valid_area * 0.00015))


def _max_component_size(mask, cv2=None) -> int:
    import numpy as np

    if cv2 is not None:
        n_cc, _labels, stats, _centroids = cv2.connectedComponentsWithStats(
            mask.astype(np.uint8), connectivity=4
        )
        if n_cc <= 1:
            return 0
        return int(stats[1:, cv2.CC_STAT_AREA].max())
    from scipy.ndimage import label

    labels, n_components = label(mask)
    if not n_components:
        return 0
    return int(np.bincount(labels.ravel())[1:].max())


def aligned_detail_matches(left, right, *, valid=None) -> bool:
    """Compare same-sized grayscale arrays (0–255), optionally within an overlap.

    Small rigid registration runs before monotone tone matching so straightening
    and non-linear contrast/gamma edits align cleanly. Pure SSIM structure with
    a contrast-collapse guard and connected-component area checks reject local
    subject edits while tolerating global compression and filtering.
    """
    import numpy as np

    raw_a, raw_b = np.asarray(left), np.asarray(right)
    both_uint8 = raw_a.dtype == np.uint8 and raw_b.dtype == np.uint8
    a = raw_a.astype(np.float32, copy=False)
    b = raw_b.astype(np.float32, copy=False)
    if a.ndim != 2 or a.shape != b.shape or not a.size:
        return False
    mask = np.ones(a.shape, dtype=bool) if valid is None else np.asarray(valid, dtype=bool)
    if (
        mask.shape != a.shape
        or not mask.any()
        or (not both_uint8 and (not np.isfinite(a).all() or not np.isfinite(b).all()))
    ):
        return False
    if np.array_equal(raw_a, raw_b) if both_uint8 else np.array_equal(a, b):
        return True
    cv2 = _get_cv2()
    # Fit toward the brighter image: highlight clipping is reproducible in
    # this direction but cannot be undone in the reverse direction.
    if float(a[mask].mean()) > float(b[mask].mean()):
        a, b = b, a
        raw_a, raw_b = raw_b, raw_a
    a_before = a
    a, mask = _register(a, b, mask, cv2=cv2)
    if not mask.any():
        return False
    int_fast = both_uint8 and (a is a_before)
    a = _tone_curve_match(
        a,
        b,
        mask,
        integer_inputs=int_fast,
        raw_left=raw_a if int_fast else None,
        raw_right=raw_b if int_fast else None,
        cv2=cv2,
    )
    min_dim = min(a.shape)
    small = min_dim <= SMALL_THUMBNAIL_SIDE
    sigma = (
        max(0.35, 0.8 * min_dim / SMALL_THUMBNAIL_SIDE)
        if min_dim < SMALL_THUMBNAIL_SIDE
        else 0.8
    )
    a, b = _gaussian_blur(a, sigma, cv2), _gaussian_blur(b, sigma, cv2)
    difference = np.abs(a - b)
    whole_frame = bool(mask.all())
    residuals = difference.ravel() if whole_frame else difference[mask]
    if float(residuals.max()) <= LOCAL_RESIDUAL_MAX:
        return True
    residual_floor = LOCAL_RESIDUAL_MAX
    solid_floor = None
    checked = False
    valid_area = int(np.count_nonzero(mask))
    if small:
        windows = SMALL_DETAIL_WINDOWS
        scale = min(1.0, min_dim / SMALL_THUMBNAIL_SIDE)
        stabilizer = STRUCTURE_STABILIZER * (scale * scale) * 0.5
        se_max = (
            TINY_STRUCTURE_ERROR_MAX
            if min_dim <= TINY_THUMBNAIL_SIDE
            else SMALL_STRUCTURE_ERROR_MAX
        )
    else:
        windows = DETAIL_WINDOWS
        stabilizer = STRUCTURE_STABILIZER
        se_max = STRUCTURE_ERROR_MAX
    for window in windows:
        if min_dim < window:
            continue
        support = _window_support(mask, window, whole_frame, cv2=cv2)
        if not support.any():
            continue
        checked = True
        local_diff = _uniform_box(difference, window, cv2)
        min_cc = _min_component_area(window, valid_area, small)
        high_residual = support & (local_diff > residual_floor)
        if np.count_nonzero(high_residual) < min_cc:
            continue
        if solid_floor is None:
            # Most re-encodes have no significant patch even at the minimum
            # floor. Only partition the full image when a window could fail.
            p75 = float(np.percentile(residuals, 75))
            residual_floor = max(LOCAL_RESIDUAL_MAX, min(RESIDUAL_FLOOR_CAP, 3.0 * p75))
            solid_floor = max(SOLID_RESIDUAL_MIN, min(SOLID_RESIDUAL_CAP, 4.0 * p75))
            if residual_floor > LOCAL_RESIDUAL_MAX:
                high_residual = support & (local_diff > residual_floor)
                if np.count_nonzero(high_residual) < min_cc:
                    continue
        solid_min = max(9 if small else 16, min_cc // 2)
        solid = support & (local_diff > solid_floor)
        if np.count_nonzero(solid) >= solid_min and _max_component_size(solid, cv2=cv2) >= solid_min:
            return False
        mean_a, mean_b = _uniform_box(a, window, cv2), _uniform_box(b, window, cv2)
        variance_a = np.maximum(0, _uniform_box(a * a, window, cv2) - mean_a * mean_a)
        variance_b = np.maximum(0, _uniform_box(b * b, window, cv2) - mean_b * mean_b)
        covariance = _uniform_box(a * b, window, cv2) - mean_a * mean_b
        denom = 2.0 * np.sqrt(variance_a * variance_b) + stabilizer
        structural_error = 1.0 - np.clip((2.0 * covariance + stabilizer) / denom, 0.0, 1.0)
        contrast_collapse = 1.0 - denom / (variance_a + variance_b + stabilizer)
        changed = high_residual & (
            (structural_error > se_max) | (contrast_collapse > CONTRAST_COLLAPSE_MAX)
        )
        if np.count_nonzero(changed) >= min_cc and _max_component_size(changed, cv2=cv2) >= min_cc:
            return False
    return checked
