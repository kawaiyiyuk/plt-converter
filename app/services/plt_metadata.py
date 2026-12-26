import math

from .plt_parser import DEFAULT_UNITS_PER_INCH
from .plt_conversion_parser import parse_conversion_plt


def inspect_plt(source, units_per_inch=DEFAULT_UNITS_PER_INCH, *, allow_dash_estimate=False,
                include_dimension_bounds=False):
    if not isinstance(source, (bytes, bytearray)) or not source:
        raise ValueError('PLT 文件为空')
    try:
        unit_scale = float(units_per_inch)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError('units_per_inch 参数无效') from error
    if not math.isfinite(unit_scale) or unit_scale <= 0:
        raise ValueError('units_per_inch 必须是大于 0 的有限数值')
    return parse_conversion_plt(source, units_per_inch=units_per_inch, _inspect_only=True,
                     allow_dash_estimate=allow_dash_estimate,
                     include_dimension_bounds=include_dimension_bounds)
