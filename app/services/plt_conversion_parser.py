"""Parse drawings for the standalone PLT converter and its metadata preview."""

from array import array
import math
import os
import re

from .number_tokens import iter_number_tokens
from .plt_parser import (
    DEFAULT_UNITS_PER_INCH, _COMPACT_ARGUMENT_COUNTS, _COORDINATE_PAIR_COMMANDS,
    _HPGL_NUMBER, _LINE_START_COMMANDS, _explicit_label_terminator,
    chord_step_angle, decode_plt, parse_numbers,
)
from .plt_plot_commands import MissingDashReference


# Only the independent converter accepts these file-start markers. Read them
# before choosing an encoding: a UTF-8 BOM may precede GB18030 plot labels.
_PREFIX_BYTES = re.compile(rb'[\t-\r ,;]+|\xef\xbb\xbf|(?P<enter>\x1b%[+-]?[0-9]*[Bb])')
_PREFIX_TEXT = re.compile(r'[\t-\r ,;]+|\ufeff|(?P<enter>\x1b%[+-]?[0-9]*[Bb])')


def _conversion_header(source):
    pattern = _PREFIX_BYTES if isinstance(source, (bytes, bytearray)) else _PREFIX_TEXT
    start = 0
    entered_plotter = False
    while match := pattern.match(source, start):
        start = match.end()
        entered_plotter = entered_plotter or match['enter'] is not None
    return (source[start:] if start else source), entered_plotter


def strip_conversion_header(source):
    return _conversion_header(source)[0]


_CONVERSION_PE_BYTES = re.compile(rb'pe', re.IGNORECASE)
_CONVERSION_LB_BYTES = re.compile(rb'lb', re.IGNORECASE)
_CONVERSION_MULTIBYTE_DT_BYTES = re.compile(rb'dt[ \t\r\n\v\f]*[0-9@-~]', re.IGNORECASE)
_CONVERSION_PE_TEXT = re.compile(r'pe', re.IGNORECASE | re.ASCII)
_CONVERSION_NUL_ERROR = 'PLT 含异常空字节，请从原软件重新导出为 UTF-8 或 GB18030'


class _BytePreservedPlt(str):
    """A one-character-per-byte view with a verified ordinary text encoding."""

    def __new__(cls, text, encoding):
        source = super().__new__(cls, text)
        source.encoding = encoding
        return source


def decode_conversion_plt(source):
    """Decode only the ordinary PLT converter input and keep source bytes intact."""
    data, entered_plotter = _conversion_header(
        source if isinstance(source, (bytes, bytearray)) else str(source or '')
    )
    if isinstance(data, (bytes, bytearray)):
        if data.startswith((b'\xff\xfe', b'\xfe\xff')):
            raise ValueError('PLT 编码无法可靠识别，请另存为 UTF-8 或 GB18030 后重试')
        non_ascii = not data.isascii()
        needs_label_probe = (non_ascii and _CONVERSION_MULTIBYTE_DT_BYTES.search(data) is not None
                             and _CONVERSION_LB_BYTES.search(data) is not None)
        needs_pe_probe = (non_ascii or b'\x00' in data) and _CONVERSION_PE_BYTES.search(data) is not None
        if needs_label_probe or needs_pe_probe:
            bom = b'\xef\xbb\xbf' in source[:len(source) - len(data)]
            return _prepare_byte_preserved_plt(data, entered_plotter, bom, needs_label_probe)
        text = decode_plt(data)
    else:
        text = data

    if text.endswith('\x00') and text[:-1].rstrip(' \t\r\n').endswith(';'):
        text = text[:-1]
    if '\x00' in text and not _CONVERSION_PE_TEXT.search(text):
        raise ValueError(_CONVERSION_NUL_ERROR)
    # 解码前移除文件头中的 BOM，同时把切入 HP-GL/2 的状态交给词法解析。
    if entered_plotter:
        text = '\x1b%0B' + text
    return text


def _complete_conversion_arguments(command, argument):
    if command == 'DT':
        return _explicit_label_terminator(argument) is not None
    count = 0
    for token in iter_number_tokens(argument):
        if _HPGL_NUMBER.fullmatch(token) is None or not math.isfinite(float(token)):
            return False
        count += 1
    if command in _COORDINATE_PAIR_COMMANDS:
        return count % 2 == 0
    allowed_counts = _COMPACT_ARGUMENT_COUNTS.get(command)
    return allowed_counts is None or count in allowed_counts


_CONVERSION_COMMAND = re.compile(r'[A-Za-z]{2}')
# These spellings delimit numeric arguments without changing drawing semantics.
_CONVERSION_NUMERIC_COMMANDS = (_LINE_START_COMMANDS | {'AT', 'RT', 'BZ', 'BR', 'UL', 'WU', 'PM', 'EP', 'FP', 'LA', 'PC', 'TR', 'NP', 'EW'}) - {'CO', 'DT', 'LB', 'SM'}
_CONVERSION_OPCODES = '|'.join(sorted(_CONVERSION_NUMERIC_COMMANDS | {'CO', 'DT', 'SM'}))
_CONVERSION_NEXT_COMMAND = (
    rf'(?:LB|DT|PE|(?:{_CONVERSION_OPCODES})(?:(?![A-Za-z])|(?=(?:LB|PE|{_CONVERSION_OPCODES}))))'
)
_CONVERSION_COMPACT_BOUNDARY = re.compile(r'[;\x1b]|' + _CONVERSION_NEXT_COMMAND, re.IGNORECASE | re.ASCII)
_CONVERSION_LINE_BOUNDARY = re.compile(r'[;\x1b]|[\r\n][ \t\v\f]*(?=' + _CONVERSION_NEXT_COMMAND + r')',
                                       re.IGNORECASE | re.ASCII)
_CONVERSION_OPEN_QUOTE = re.compile(r'[ \t\r\n\v\f]*"')
_CONVERSION_DT = re.compile(r'([\x03!-:<-~])(?:[ \t]*,[ \t]*[01])?')
_CONVERSION_COMPACT_DT = re.compile(
    r'[ \t\v\f]*' + _CONVERSION_DT.pattern + r'[ \t\v\f]*(?=' + _CONVERSION_NEXT_COMMAND + r')',
    re.IGNORECASE | re.ASCII,
)
_CONVERSION_SEPARATORS = ' \t\r\n\v\f,;'
_PRINTER_LANGUAGE_EXIT = '\x1b%-12345X'
_PCL_MODE = re.compile(r'\x1b%[+-]?[0-9]*([AaBb])')
_PCL_PAGE_ARGUMENT = re.compile(r'[+-]?[0-9]*([ACDEFGHLMOPSUZacdefghlmopsuz])')
_PCL_RESOLUTION = re.compile(r'\x1b\*t[+-]?[0-9]+R')
_PJL_LINE = re.compile(r'@PJL(?:[ \t]+([^\r\n\x1b]*))?(?:\r\n?|\n|\Z)', re.IGNORECASE | re.ASCII)
_PJL_ENTER = re.compile(r'ENTER[ \t]+LANGUAGE[ \t]*=[ \t]*(HPGL2|HP-GL/2|PCL)', re.IGNORECASE | re.ASCII)
_PJL_CONTROL = re.compile(r'(?:JOB|EOJ|SET|DEFAULT|COMMENT|RESET|INITIALIZE)(?:[ \t]|\Z)',
                          re.IGNORECASE | re.ASCII)
_PRINTER_FORMAT_ERROR = 'PLT 打印包装包含无法可靠读取的控制指令或数据，请重新导出纯 PLT'
_PRINTER_JOB_ERROR = 'PLT 打印包装含多份独立打印作业，无法确定纸样页位，请分别导出 PLT'


def _pcl_setup_end(text, index):
    # 只跳过无后续载荷的页面设置和分辨率指令，组合命令逐段读取。
    if text.startswith('\x1b&l', index):
        index += 3
        while argument := _PCL_PAGE_ARGUMENT.match(text, index):
            index = argument.end()
            if argument[1].isupper():
                return index
    elif resolution := _PCL_RESOLUTION.match(text, index):
        return resolution.end()
    raise ValueError(_PRINTER_FORMAT_ERROR)


def _closing_quote(text, quote):
    while True:
        quote = text.find('"', quote + 1)
        if quote < 0 or text[quote + 1:quote + 2] != '"':
            return quote
        quote += 1


_GB18030_LABEL_CHARACTER = r'[\x81-\xfe](?:[0-9][\x81-\xfe][0-9]|[\x40-\x7e\x80-\xfe])'
_LABEL_PE_AMBIGUOUS = 'PLT 标注结束符与 PE 编码数据有歧义，请在原软件指定 DT 标注结束符后重新导出'
_LABEL_PROBE = re.compile(r'(?:LB|PE|CO[ \t\v\f\r\n]*")', re.IGNORECASE | re.ASCII)
_LABEL_DRAWING = {'AA', 'AR', 'AT', 'RT', 'BZ', 'BR', 'EA', 'ER', 'RA', 'RR', 'CI', 'IN', 'PA', 'PD', 'PR', 'PU', 'SP'}


def _label_end(text, start, terminator):
    end = text.find(terminator, start)
    multibyte_trail = '@' <= terminator <= '~' or '0' <= terminator <= '9'
    if (end < 0 or not multibyte_trail or not isinstance(text, _BytePreservedPlt)
            or text.encoding != 'gb18030'):
        return end
    # GB18030 的多字节字符可以包含 ASCII 形式的 DT 结束符。
    characters = re.compile(_GB18030_LABEL_CHARACTER + rf'|(?P<delimiter>{re.escape(terminator)})')
    for match in characters.finditer(text, start):
        if match['delimiter']:
            return match.start()
    return -1


def _label_context_end(text, index, stop, *, legacy):
    """Probe without executing any drawing commands in the potential label."""
    terminator = None
    drawing = False
    while index <= stop:
        if text[index] in _CONVERSION_SEPARATORS:
            index += 1
            continue
        match = _CONVERSION_COMMAND.match(text, index)
        if not match:
            return None
        command = match[0].upper()
        start = match.end()
        if command == 'LB':
            delimiter = terminator or (';' if legacy else '\x03')
            end = _label_end(text, start, delimiter)
            if end < 0 and not legacy and not terminator:
                end = text.find(';', start)
            if end < 0 or end >= stop:
                if legacy and drawing and not terminator:
                    raise ValueError('PLT 标注结束符有歧义，请从原软件重新导出或指定 DT')
                return None if legacy else stop + 1
            index = end + 1
            continue
        try:
            argument, index = _conversion_argument(text, start, command)
        except ValueError:
            # The speculative interpretation may just be literal label text.
            return None
        if legacy and command == 'PE' and index > stop:
            from .plt_plot_commands import encoded_polyline

            try:
                for _ in encoded_polyline(argument):
                    pass
            except ValueError:
                return None
            # 默认 ETX 可能同时是标准标注结束符和旧标注后的 PE 数据。
            raise ValueError(_LABEL_PE_AMBIGUOUS)
        if command == 'CO' and index > stop and _CONVERSION_OPEN_QUOTE.match(text, start):
            return index
        if command in {'IN', 'DF'}:
            terminator = None
        elif command == 'DT':
            token = argument.strip()
            dt = _CONVERSION_DT.fullmatch(token)
            if token and not dt:
                return None
            terminator = dt[1] if dt else None
            if not legacy and index > stop:
                return index
        if legacy and command in _LABEL_DRAWING:
            if not _complete_conversion_arguments(command, argument):
                return None
            drawing = True
    return None


def _legacy_label_ends_before_etx(text, start, etx):
    if not _LABEL_PROBE.search(text, start, etx):
        return False
    end = _label_context_end(text, start, etx, legacy=True)
    if end is None:
        return False
    # Prefer the standard label whenever its continuation accounts for the
    # same quote, e.g. literal ;CO" in LB followed by a real CO";" after ETX.
    if _label_context_end(text, etx + 1, end - 1, legacy=False) is not None:
        return False
    while end < len(text) and text[end] in _CONVERSION_SEPARATORS:
        end += 1
    return end == len(text) or _CONVERSION_COMMAND.match(text, end) is not None


def _conversion_argument(text, start, command):
    if command == 'DT':
        # Consume one literal delimiter (possibly a letter) and optional mode
        # before trying to read an adjacent opcode, e.g. DTXLB or DT@,1LB.
        dt = _CONVERSION_COMPACT_DT.match(text, start)
        if dt:
            return dt[0], dt.end()
    if command == 'PE':
        # 数据里的 ASCII 字母及控制字节都不构成新指令。
        end = text.find(';', start)
        if end < 0:
            raise ValueError('PLT 命令 PE 缺少分号结束符')
        return text[start:end], end + 1
    if command == 'CO':
        quote = _CONVERSION_OPEN_QUOTE.match(text, start)
        if quote:
            end = _closing_quote(text, quote.end() - 1)
            if end < 0:
                raise ValueError('PLT 的 CO 注释缺少结束引号')
            return '', end + 1
        end = text.find(';', start)
        return ('', len(text)) if end < 0 else ('', end + 1)

    compact = command in _CONVERSION_NUMERIC_COMMANDS
    pattern = _CONVERSION_COMPACT_BOUNDARY if compact else _CONVERSION_LINE_BOUNDARY
    boundary = pattern.search(text, start)
    if boundary is None:
        return text[start:], len(text)
    argument = text[start:boundary.start()]
    if boundary.group() == '\x1b':
        return argument, boundary.start()
    if boundary.group() == ';' or not compact:
        return argument, boundary.end()
    argument = argument.strip(' \t\r\n\v\f')
    if not _complete_conversion_arguments(command, argument):
        raise ValueError(f'PLT 连写命令 {command} 的参数不完整或格式无效')
    return argument, boundary.start()


def iter_conversion_plt_commands(text, *, encoding_probe=None):
    """Yield commands using the same ordinary grammar for preview and PDF output."""
    index = 0
    explicit_label_terminator = None
    default_etx = text.find('\x03')
    legacy_label_end = None
    printer_mode = 'plot'
    require_plot_command = False
    started = False
    reset_on_return = False
    ended_print_job = False
    next_nul = text.find('\x00')
    while index < len(text):
        if 0 <= next_nul <= index:
            raise ValueError(_CONVERSION_NUL_ERROR)
        if text[index] in _CONVERSION_SEPARATORS or text[index] == '\x04':
            index += 1
            continue
        # 标签和注释由各自的终止符整段读取，只有指令边界才识别打印机控制字节。
        if text[index] == '\x1b':
            if text.startswith(_PRINTER_LANGUAGE_EXIT, index):
                ended_print_job = started
                printer_mode, index = 'pjl', index + len(_PRINTER_LANGUAGE_EXIT)
            elif text.startswith('\x1bE', index):
                reset_on_return = started
                printer_mode, index = 'pcl', index + 2
            elif switch := _PCL_MODE.match(text, index):
                printer_mode = 'plot' if switch[1].upper() == 'B' else 'pcl'
                index = switch.end()
            elif printer_mode == 'pcl' or not started and not require_plot_command:
                printer_mode, index = 'pcl', _pcl_setup_end(text, index)
            else:
                raise ValueError(_PRINTER_FORMAT_ERROR)
            require_plot_command = printer_mode == 'plot'
            continue
        if printer_mode == 'pjl':
            line = _PJL_LINE.match(text, index)
            if not line:
                raise ValueError(_PRINTER_FORMAT_ERROR)
            body = (line[1] or '').rstrip(' \t')
            if enter := _PJL_ENTER.fullmatch(body):
                printer_mode = 'pcl' if enter[1].upper() == 'PCL' else 'plot'
                require_plot_command = printer_mode == 'plot'
            elif body and not _PJL_CONTROL.match(body):
                raise ValueError(_PRINTER_FORMAT_ERROR)
            index = line.end()
            continue
        if printer_mode == 'pcl':
            raise ValueError(_PRINTER_FORMAT_ERROR)
        if require_plot_command and text[index] == '\ufeff':
            index += 1
            continue
        match = _CONVERSION_COMMAND.match(text, index)
        if not match:
            if require_plot_command:
                raise ValueError(_PRINTER_FORMAT_ERROR)
            index += 1
            continue
        require_plot_command = False
        if ended_print_job:
            raise ValueError(_PRINTER_JOB_ERROR)
        started = True
        command = match[0].upper()
        start = match.end()
        if reset_on_return:
            reset_on_return = False
            explicit_label_terminator = None
            # PCL 硬复位后再次绘图需要重新初始化，单独切换绘图模式保留笔位和设置。
            if command != 'IN':
                yield 'IN', ''
        if command == 'LB':
            if explicit_label_terminator is not None:
                end = _label_end(text, start, explicit_label_terminator)
                if end < 0:
                    raise ValueError('PLT 文字标注缺少 DT 指定的结束符')
            else:
                if 0 <= default_etx < start:
                    default_etx = text.find('\x03', start)
                    legacy_label_end = None
                end = default_etx if default_etx >= 0 else len(text)
                semicolon = text.find(';', start, end)
                if semicolon >= 0:
                    if default_etx < 0:
                        end = semicolon
                    else:
                        if legacy_label_end is None:
                            legacy_label_end = _legacy_label_ends_before_etx(text, semicolon, default_etx)
                        if legacy_label_end:
                            end = semicolon
            argument, index = text[start:end], end + 1
            if encoding_probe is not None:
                encoding_probe.extend((_PROBE_LABEL, start, end))
            elif isinstance(text, _BytePreservedPlt):
                argument = argument.encode('latin1').decode(text.encoding)
        else:
            argument, index = _conversion_argument(text, start, command)
            if command == 'PE':
                if encoding_probe is not None:
                    encoding_probe.extend((_PROBE_PE, start, index - 1))
                if start <= next_nul < index:
                    next_nul = text.find('\x00', index)
            if command in {'IN', 'DF'}:
                explicit_label_terminator = None
            elif command == 'DT':
                token = argument.strip()
                if not token:
                    explicit_label_terminator = None
                elif terminator := _CONVERSION_DT.fullmatch(token):
                    explicit_label_terminator = terminator[1]
        if 0 <= next_nul < index:
            raise ValueError(_CONVERSION_NUL_ERROR)
        yield command, argument
    if next_nul >= 0:
        raise ValueError(_CONVERSION_NUL_ERROR)


_CONVERSION_ENCODING_AMBIGUOUS = 'PLT 标注编码有歧义，可能影响裁片线条，请使用带 BOM 的 UTF-8 重新导出，或更换 DT 标注结束符'


_PROBE_LABEL, _PROBE_PE = 0, 1
_PROBE_SPAN_SIZE = 3


class _ConversionCommandLimit(ValueError):
    pass


def _conversion_command_limit():
    return max(1000, int(os.getenv('PLT_MAX_COMMANDS', '250000')))


def _probe_conversion_spans(text, encoding):
    # 三个整数足以记录类型及字节范围，避免为每条命令长期保留字符串。
    spans = array('I')
    maximum_commands = _conversion_command_limit()
    try:
        for count, _ in enumerate(iter_conversion_plt_commands(
                _BytePreservedPlt(text, encoding), encoding_probe=spans), 1):
            if count > maximum_commands:
                raise _ConversionCommandLimit(f'PLT 命令数量过多，最多支持 {maximum_commands} 条')
    except _ConversionCommandLimit:
        raise
    except ValueError as error:
        return spans, error
    return spans, None


def _contains_encoded_polyline(spans):
    return any(spans[index] == _PROBE_PE for index in range(0, len(spans), _PROBE_SPAN_SIZE))


def _valid_conversion_encoding(text, encoding, spans):
    # PE 分号留在文字段中，所以编码字符不能跨越二进制载荷。
    start = 0
    try:
        for index in range(0, len(spans), _PROBE_SPAN_SIZE):
            if spans[index] == _PROBE_PE:
                text[start:spans[index + 1]].encode('latin1').decode(encoding)
                start = spans[index + 2]
        text[start:].encode('latin1').decode(encoding)
    except UnicodeDecodeError:
        return False
    return True


def _prepare_byte_preserved_plt(data, entered_plotter, bom, needs_label_probe):
    raw = data.decode('latin1')
    if raw.endswith('\x00') and raw[:-1].rstrip(' \t\r\n').endswith(';'):
        raw = raw[:-1]
        data = data[:-1]
    prefix = '\x1b%0B' if entered_plotter else ''
    text = prefix + raw
    utf8, utf8_error = _probe_conversion_spans(text, 'utf-8')
    has_pe = _contains_encoded_polyline(utf8)
    if not needs_label_probe and not has_pe:
        return prefix + decode_plt(data)
    valid_utf8 = utf8_error is None and _valid_conversion_encoding(text, 'utf-8', utf8)
    if valid_utf8 and (bom or not needs_label_probe):
        return _BytePreservedPlt(text, 'utf-8')
    # DT 分隔符不会出现在多字节字符中时，两种编码的指令边界相同。
    gb, gb_error = (_probe_conversion_spans(text, 'gb18030') if needs_label_probe else (utf8, utf8_error))
    valid_gb = gb_error is None and _valid_conversion_encoding(text, 'gb18030', gb)
    if valid_utf8 and valid_gb and utf8 != gb:
        raise ValueError(_CONVERSION_ENCODING_AMBIGUOUS)
    if valid_utf8 or valid_gb:
        return _BytePreservedPlt(text, 'utf-8' if valid_utf8 else 'gb18030')
    if utf8_error is not None and gb_error is not None and str(utf8_error) == str(gb_error):
        raise utf8_error
    if utf8 != gb or utf8_error is not None or gb_error is not None:
        raise ValueError(_CONVERSION_ENCODING_AMBIGUOUS)
    return _BytePreservedPlt(text, 'latin1')


_CONVERSION_CURVE_ERROR_MM = 0.2
_CONVERSION_NUMBER_FIELDS = re.compile(r'[^, \t\r\n]+|,')
_CONVERSION_GEOMETRY_ARITY = {
    'IN': {0}, 'DF': {0}, 'SP': {0, 1}, 'IP': {0, 2, 4}, 'SC': {0, 4, 5, 6, 7},
    'CI': {1, 2}, 'AA': {3, 4}, 'AR': {3, 4}, 'PW': {0, 1, 2},
    'EA': {2}, 'ER': {2}, 'EW': {3, 4}, 'WG': {3, 4}, 'AT': {4, 5}, 'RT': {4, 5}, 'BZ': None, 'BR': None,
    'PG': {0, 1}, 'FF': {0}, 'FL': {1}, 'IW': {0, 4}, 'LT': {0, 1, 2, 3},
    'PM': {0, 1}, 'EP': {0}, 'FP': {0, 1}, 'RO': {0, 1}, 'RA': {2}, 'RR': {2},
}
_CIRCLE_CARDINALS = ((1, 0), (0, 1), (-1, 0), (0, -1), (1, 0))


def _conversion_numbers(command, argument, limit):
    # A comma requires a value on each side. Spaces and newlines may also
    # delimit values. Validate the whole group before touching the cursor.
    numbers = []
    expecting_value = True
    for match in _CONVERSION_NUMBER_FIELDS.finditer(argument):
        token = match[0]
        if token == ',':
            if expecting_value:
                raise ValueError(f'PLT 命令 {command} 存在缺失参数，请重新导出')
            expecting_value = True
            continue
        if not _HPGL_NUMBER.fullmatch(token):
            raise ValueError(f'PLT 命令 {command} 的参数格式无效，请重新导出')
        number = float(token)
        if not math.isfinite(number):
            raise ValueError(f'PLT 命令 {command} 的参数必须是有限数值，请重新导出')
        numbers.append(number)
        if len(numbers) > limit:
            raise ValueError(f'PLT 命令 {command} 参数数量超过服务器限制')
        expecting_value = False
    if expecting_value and numbers:
        raise ValueError(f'PLT 命令 {command} 存在缺失参数，请重新导出')
    if command in _COORDINATE_PAIR_COMMANDS:
        if len(numbers) % 2:
            raise ValueError(f'PLT 命令 {command} 的坐标必须成对，请重新导出')
    elif command == 'UL':
        return numbers
    elif command in {'BZ', 'BR'}:
        if not numbers or len(numbers) % 6:
            raise ValueError(f'PLT 命令 {command} 每组需要六个参数，请重新导出')
    elif len(numbers) not in _CONVERSION_GEOMETRY_ARITY[command]:
        raise ValueError(f'PLT 命令 {command} 参数数量无效，请重新导出')
    return numbers


class _ConversionScale:
    def __init__(self, precision_limit):
        self.precision_limit = precision_limit
        self.p1 = (0.0, 0.0)
        self.plot_span = None
        self.spec = None
        self.transform = (1.0, 1.0, self.p1, self.p1)

    def check_precision(self, *values):
        if any(abs(value) > self.precision_limit for value in values):
            raise ValueError('PLT 坐标过大，无法保留物理尺寸精度，请在原软件移近原点后重新导出')

    def set_input_points(self, numbers):
        if not numbers:
            self.p1 = (0.0, 0.0)
            self.plot_span = None
        else:
            self.p1 = tuple(numbers[:2])
            if len(numbers) == 4:
                self.plot_span = (numbers[2] - numbers[0], numbers[3] - numbers[1])
        self.transform = None

    def set_scale(self, numbers):
        if not numbers:
            self.spec = None
        else:
            xmin, xlimit, ymin, ylimit = numbers[:4]
            kind = numbers[4] if len(numbers) >= 5 else 0
            if kind not in (0, 1, 2):
                raise ValueError('PLT 命令 SC 仅支持 0、1、2 三种缩放类型，请重新导出')
            if kind != 1 and len(numbers) > 5:
                raise ValueError('PLT 命令 SC 参数数量无效，请重新导出')
            left = numbers[5] if len(numbers) >= 6 else 50.0
            bottom = numbers[6] if len(numbers) == 7 else 50.0
            if not (0 <= left <= 100 and 0 <= bottom <= 100):
                raise ValueError('PLT 命令 SC 的对齐比例必须在 0 到 100 之间，请重新导出')
            xspan = xlimit if kind == 2 else xlimit - xmin
            yspan = ylimit if kind == 2 else ylimit - ymin
            if not all(math.isfinite(span) and span != 0 for span in (xspan, yspan)):
                raise ValueError('PLT 命令 SC 的两轴范围或比例必须是有限非零数值，请重新导出')
            self.spec = (kind, xmin, ymin, xspan, yspan, left, bottom)
        self.transform = None

    def resolve(self):
        if self.transform is not None:
            return self.transform
        origin_px, origin_py = self.p1
        if self.spec is None:
            self.transform = (1.0, 1.0, (0.0, 0.0), (0.0, 0.0))
            return self.transform
        kind, xmin, ymin, xspan, yspan, left, bottom = self.spec
        if kind == 2:
            sx, sy = xspan, yspan
        else:
            if self.plot_span is None:
                raise ValueError('PLT 命令 SC 缺少设备缩放范围，请用原软件导出明确的 IP 两点坐标后重试')
            plot_width, plot_height = self.plot_span
            if not all(math.isfinite(span) and span != 0 for span in self.plot_span):
                raise ValueError('PLT 命令 IP 的两轴范围必须是有限非零数值，请重新导出')
            self.check_precision(plot_width, plot_height, origin_px + plot_width, origin_py + plot_height)
            sx, sy = plot_width / xspan, plot_height / yspan
            if kind == 1:
                common_scale = min(abs(sx), abs(sy))
                sx, sy = math.copysign(common_scale, sx), math.copysign(common_scale, sy)
                origin_px += (plot_width - xspan * sx) * (left / 100)
                origin_py += (plot_height - yspan * sy) * (bottom / 100)
        if not all(math.isfinite(value) for value in (sx, sy, origin_px, origin_py)) or sx == 0 or sy == 0:
            raise ValueError('PLT 命令 SC 的缩放超出有限数值范围，请重新导出')
        # The translation and user-coordinate origin can cancel the scaled
        # command, hiding an unrepresentable operand behind a small result.
        self.check_precision(*self.p1, origin_px, origin_py, xmin * sx, ymin * sy)
        self.transform = (sx, sy, (xmin, ymin), (origin_px, origin_py))
        return self.transform


def _two_sum(a, b):
    # Preserve the rounding remainder when adding small steps to a large origin.
    total = a + b
    part = total - a
    return total, (a - (total - part)) + (b - part)


def _offset_position(x, y, dx, dy, residual_x=0.0, residual_y=0.0):
    # Only the current pen needs the remainders. Emitted points stay plain x/y.
    sx, ex = _two_sum(x, dx)
    sy, ey = _two_sum(y, dy)
    next_x, next_residual_x = _two_sum(sx, ex + residual_x)
    next_y, next_residual_y = _two_sum(sy, ey + residual_y)
    return (next_x, next_y), (next_residual_x, next_residual_y)


def _turn(point, angle, origin_x=0.0):
    """Quarter turns in plotter units, keeping the feed offset on physical X."""
    if not angle:
        return point
    x, y = point
    if angle == 90:
        return origin_x - y, x - origin_x
    if angle == 180:
        return origin_x - (x - origin_x), -y
    return origin_x + y, origin_x - x


def _parse_conversion_plt(text, units_per_inch, max_chord_error_mm, *, inspect_only=False,
                          measure_solid=False, dash_span=None, include_dimension_bounds=False):
    # The isolated projector image deliberately ships only the legacy parser.
    from .plt_plot_commands import (
        LineType, arc_legs, arc_length, arc_points, bezier_length, clip_segment, cubic_points,
        encoded_polyline,
    )

    maximum_commands = _conversion_command_limit()
    maximum_points = max(1000, int(os.getenv('PLT_MAX_POINTS', '500000')))
    maximum_shapes = max(100, int(os.getenv('PLT_MAX_PATHS', '100000')))
    maximum_text_chars = max(1000, int(os.getenv('PLT_MAX_TEXT_CHARS', '100000')))
    error_mm = min(_CONVERSION_CURVE_ERROR_MM, max_chord_error_mm or _CONVERSION_CURVE_ERROR_MM)
    point_limit_error = f'PLT 坐标点过多，最多支持 {maximum_points} 个'
    # At the standard unit scale, binary64 spacing at 2**52 plotter
    # units is one plotter unit (0.025 mm). Apply the same physical bound
    # for callers with a different units-per-inch value.
    precision_limit = 2**52 * (float(units_per_inch) / DEFAULT_UNITS_PER_INCH)
    # One binary64 epsilon of this much travel is 0.1 mm at any unit scale.
    travel_limit = 4 * precision_limit
    travel_x = travel_y = 0.0
    scale = _ConversionScale(precision_limit)
    current_position = (0.0, 0.0)
    residual = (0.0, 0.0)
    relative = False
    pen_down = False
    pen = 1
    line_width = None
    pen_widths = {}
    lt_argument = None
    lt_generation = 0
    line_type = LineType(units_per_inch, maximum_points)
    edge_chord = 0.35 * float(units_per_inch) / 25.4
    adaptive_curve = None
    curve_integrals = []
    rotation = 0
    page_x = feed_step = 0.0
    window = None
    bounds = [math.inf, math.inf, -math.inf, -math.inf]
    dash_bounds = bounds.copy() if include_dimension_bounds else None
    command_count = 0
    coordinate_command_count = 0
    point_count = 0
    rendered_point_count = 0
    text_char_count = 0
    path_count = 0
    shape_count = 0
    stroke_end = None
    stroke = []
    stroke_styles = []
    shapes = []
    polygon_entry = None
    polygon_contour = None
    polygon_buffer = []

    def physical(point):
        if rotation:
            point = _turn(point, rotation, page_x)
            scale.check_precision(*point)
        return point

    def include(point, extent=bounds):
        x, y = point
        extent[0] = min(extent[0], x)
        extent[1] = min(extent[1], y)
        extent[2] = max(extent[2], x)
        extent[3] = max(extent[3], y)

    def shape(kind, **geometry):
        nonlocal shape_count, path_count
        shape_count += 1
        if shape_count > maximum_shapes:
            raise ValueError(f'PLT 路径过多，最多支持 {maximum_shapes} 条')
        if kind == 'path':
            path_count += 1
        if not inspect_only:
            shapes.append({'id': f'shape-{shape_count}', 'type': kind, 'pen': pen, **geometry})

    def line_style():
        return {'lt_argument': lt_argument, 'line_width_units': line_width, 'lt_generation': lt_generation}

    def flush_stroke():
        nonlocal stroke_end, stroke, stroke_styles
        if stroke_end is not None:
            shape('path', points=stroke, source_segment_styles=stroke_styles, line_width_units=line_width)
        stroke_end = None
        stroke = []
        stroke_styles = []

    def add_counts(movements, rendered=0):
        nonlocal point_count, rendered_point_count
        point_count += movements
        rendered_point_count += rendered
        if point_count > maximum_points or rendered_point_count > maximum_points:
            raise ValueError(point_limit_error)

    def emit(start, end):
        nonlocal stroke_end
        last = end
        if window is not None:
            visible = clip_segment(start, end, window)
            if not visible:
                flush_stroke()
                return
            if start != visible[0]:
                flush_stroke()
            start, end = visible
        truncated = end != last
        if rotation:
            start, end = physical(start), physical(end)
        if stroke_end is not None and stroke_end != start:
            flush_stroke()
        add_counts(0, 1 if stroke_end is not None else 2)
        if stroke_end is None:
            include(start)
            if not inspect_only:
                stroke.append({'x': start[0], 'y': start[1]})
        include(end)
        if not inspect_only:
            stroke.append({'x': end[0], 'y': end[1]})
            stroke_styles.append(line_style())
        stroke_end = end
        if truncated:
            flush_stroke()

    def draw_dot(point):
        flush_stroke()
        emit(point, point)
        flush_stroke()

    def dash_reference():
        # A measured diagonal is only a substitute for LT, never for SC or IP.
        return scale.plot_span if scale.plot_span is not None else dash_span

    def draw_pattern(start, end, fitted=None):
        if dash_bounds is not None and start != end:
            # 尺寸保护计入虚线空隙，窗口外的部分不参与测量。
            clipped = (start, end) if window is None else clip_segment(start, end, window)
            if clipped is not None:
                include(physical(clipped[0]), dash_bounds)
                include(physical(clipped[1]), dash_bounds)
        for segment in line_type.segments(start, end, dash_reference(), fitted):
            if segment is None:
                flush_stroke()
            elif segment[0] == segment[1]:
                draw_dot(segment[0])
            else:
                emit(*segment)

    def draw_adaptive(points):
        if not points:
            return
        period = line_type.fit(points, dash_reference(), curve_integrals)
        if not period:
            draw_dot(points[-1])
            return
        for a, b in zip(points, points[1:]):
            draw_pattern(a, b, period)
        if line_type.kind == -1:
            draw_dot(points[-1])

    def draw_segment(start, end):
        if adaptive_curve is not None:
            if not adaptive_curve:
                adaptive_curve.append(start)
            adaptive_curve.append(end)
        elif line_type.kind is None:
            emit(start, end)
        elif line_type.kind == 0:
            draw_dot(end)
        elif line_type.kind < 0:
            draw_adaptive((start, end))
        else:
            draw_pattern(start, end)

    def draw_curve(callback, *args):
        nonlocal adaptive_curve
        if polygon_entry is not None or line_type.kind is None or line_type.kind >= 0:
            callback(*args)
            return
        adaptive_curve = []
        callback(*args)
        draw_adaptive(adaptive_curve)
        curve_integrals.clear()
        adaptive_curve = None

    def close_polygon_contour(draw_closure):
        nonlocal polygon_contour
        if polygon_contour is None:
            return
        vertices, ink, first_residual = polygon_contour
        polygon_contour = None
        if vertices[-1] != vertices[0]:
            add_counts(1)
            vertices.append(vertices[0])
            ink.append(draw_closure)
        if len(vertices) >= 3:
            polygon_buffer.append((vertices, ink))
        return vertices[0], first_residual

    def polygon_mode(mode):
        nonlocal polygon_entry, polygon_contour, current_position, residual, pen_down, travel_x, travel_y
        if mode not in (0, 1, 2):
            raise ValueError('PLT 命令 PM 只接受 0、1 或 2，请重新导出')
        if mode == 0:
            flush_stroke()
            polygon_buffer.clear()
            polygon_entry = current_position, residual, pen_down, travel_x, travel_y, line_type.phase
            polygon_contour = ([current_position], [], residual)
        elif polygon_entry is not None:
            # PM1 和 PM2 都结束当前子轮廓，闭合线沿用此时的笔状态。
            closed_position = close_polygon_contour(pen_down)
            if mode == 2:
                current_position, residual, pen_down, travel_x, travel_y, line_type.phase = polygon_entry
                polygon_entry = None
            elif closed_position:
                current_position, residual = closed_position

    def plot_polygon(*, fill_outline=False):
        if polygon_entry is not None or not polygon_buffer or not pen:
            return
        flush_stroke()
        saved_phase = line_type.phase
        for vertices, ink in polygon_buffer:
            # Repeated EP/FP is legal, but each replay costs geometry work.
            add_counts(len(ink))
            line_type.reset_phase()
            for index, down in enumerate(ink):
                first, last = vertices[index:index + 2]
                if fill_outline:
                    emit(first, last)
                elif down:
                    draw_segment(first, last)
                else:
                    flush_stroke()
                    line_type.reset_phase()
            flush_stroke()
        line_type.phase = saved_phase

    def start_polygon_curve():
        nonlocal polygon_contour
        if polygon_entry is not None and polygon_contour is None:
            polygon_contour = ([current_position], [], residual)

    def move(point, next_residual, *, absolute_command=False):
        nonlocal current_position, residual, travel_x, travel_y, polygon_contour
        if not all(math.isfinite(value) for value in point):
            raise ValueError('PLT 累计坐标超出有限数值范围')
        scale.check_precision(*point)
        # Opposing moves can cancel after the decimal operands themselves have
        # already lost precision. Only an actual absolute fix breaks this chain.
        travel_x = 0.0 if absolute_command else travel_x + abs(point[0] - current_position[0])
        travel_y = 0.0 if absolute_command else travel_y + abs(point[1] - current_position[1])
        if travel_x > travel_limit or travel_y > travel_limit:
            raise ValueError('PLT 累计位移过大，无法保留物理尺寸精度，请用绝对坐标重新导出')
        add_counts(1)
        start = current_position
        current_position = point
        residual = next_residual
        if polygon_entry is not None:
            if polygon_contour is None:
                polygon_contour = ([point], [], next_residual)
            else:
                vertices, ink, _ = polygon_contour
                vertices.append(point)
                ink.append(pen_down)
        elif pen_down and pen != 0:
            draw_segment(start, point)

    def convert_point(x, y, is_relative):
        sx, sy, (ux, uy), (px, py) = scale.resolve()
        scale.check_precision(x * sx, y * sy)
        if is_relative:
            return _offset_position(*current_position, x * sx, y * sy, *residual)
        offset_x, offset_y = (x - ux) * sx, (y - uy) * sy
        scale.check_precision(offset_x, offset_y)
        point, tail = _offset_position(px, py, offset_x, offset_y)
        if page_x:
            point, tail = _offset_position(*point, page_x, 0, *tail)
        return point, tail

    def checked_point(x, y, is_relative):
        point, tail = convert_point(x, y, is_relative)
        scale.check_precision(*point)
        return point, tail

    def draw_rectangle(numbers, is_relative, fill_outline):
        if not pen:
            return
        (x2, y2), _ = checked_point(*numbers, is_relative)
        x, y = current_position
        vertices = (current_position, (x2, y), (x2, y2), (x, y2), current_position)
        polygon_buffer[:] = [(vertices, (True,) * 4)]
        add_counts(len(vertices))
        # As with FP, preserve the boundary of a fill without adding hatch cuts.
        draw_edge = emit if fill_outline else draw_segment
        for start, end in zip(vertices, vertices[1:]):
            draw_edge(start, end)

    def draw_wedge(numbers, fill_outline):
        radius, start_angle, sweep = numbers[:3]
        if not pen or not radius or not sweep:
            return
        start_angle = max(-32768, min(32767, start_angle)) % 360
        if radius < 0:
            start_angle = (start_angle + 180) % 360
        sweep = max(-360, min(360, sweep))
        radius = abs(radius)
        full = abs(sweep) == 360
        center = current_position
        sx, sy, _, _ = scale.resolve()
        rx, ry = radius * sx, radius * sy
        physical_radius = max(abs(rx), abs(ry))
        scale.check_precision(rx, ry)
        chord = max(0.5, min(180, numbers[3])) if len(numbers) == 4 else 5
        steps = curve_steps(physical_radius, abs(sweep), chord)
        radial_edges = 0 if full else 2
        if point_count + steps + radial_edges + 1 > maximum_points:
            raise ValueError(point_limit_error)

        def at(index):
            angle = start_angle if full and index == steps else (start_angle + sweep * index / steps) % 360
            if angle % 90 == 0:
                cx, cy = _CIRCLE_CARDINALS[int(angle / 90)]
            else:
                theta = math.radians(angle)
                cx, cy = math.cos(theta), math.sin(theta)
            point, tail = _offset_position(*center, rx * cx, ry * cy, *residual)
            scale.check_precision(*point)
            return point, tail

        start, _ = at(0)
        vertices = [start] if full else [center, start]
        add_counts(len(vertices) + (not full))
        for point, _ in arc_points(start, at, steps, math.radians(sweep), physical_radius,
                                   window, edge_chord, not fill_outline and bool(line_type.kind),
                                   radial_angle=math.radians(start_angle),
                                   minor_radius=min(abs(rx), abs(ry))):
            add_counts(1)
            vertices.append(point)
        if not full:
            vertices.append(center)
        polygon_buffer[:] = [(vertices, [True] * (len(vertices) - 1))]
        if fill_outline or line_type.kind is None or line_type.kind >= 0:
            draw_edge = emit if fill_outline else draw_segment
            for first, last in zip(vertices, vertices[1:]):
                draw_edge(first, last)
            return

        # The arc is one adaptive vector. Its two radial edges are straight vectors.
        if not full:
            draw_segment(center, start)
        angle = math.radians(start_angle)
        curve_integrals.append((arc_length, (radius * math.cos(angle), radius * math.sin(angle),
                                             sx, sy, math.radians(sweep))))
        draw_adaptive(vertices if full else vertices[1:-1])
        curve_integrals.clear()
        if not full:
            draw_segment(vertices[-2], center)

    def select_pen(next_pen):
        nonlocal pen, line_width
        flush_stroke()
        line_type.reset_phase()
        pen = next_pen
        line_width = pen_widths.get(pen)

    def relative_point(target):
        point, tail = target
        return ((point[0] - current_position[0]) + (tail[0] - residual[0]),
                (point[1] - current_position[1]) + (tail[1] - residual[1]))

    def draw_bezier(numbers, is_relative):
        # All three BR pairs refer to the same group start. Subdivide
        # local offsets to avoid rounding away tiny features at large x/y.
        a = checked_point(*numbers[:2], is_relative)
        b = checked_point(*numbers[2:4], is_relative)
        end = checked_point(*numbers[4:], is_relative)
        if polygon_entry is not None or (pen_down and pen and line_type.kind != 0):
            start_polygon_curve()
            start, start_tail = current_position, residual
            control1, control2, finish = relative_point(a), relative_point(b), relative_point(end)
            if adaptive_curve is not None:
                curve_integrals.append((bezier_length, (control1, control2, finish)))
            local_window = None
            if window is not None:
                local_window = tuple(v - start[i % 2] for i, v in enumerate(window))
            tolerance = error_mm * float(units_per_inch) / 25.4
            for point in cubic_points((0, 0), control1, control2, finish,
                                      tolerance, local_window, edge_chord, line_type.kind is not None):
                if point is not finish:
                    move(*_offset_position(*start, *point, *start_tail))
        move(*end, absolute_command=not is_relative)

    def draw_three_point_arc(numbers, is_relative):
        mid = checked_point(*numbers[:2], is_relative)
        end = checked_point(*numbers[2:4], is_relative)
        if polygon_entry is None and (not (pen_down and pen) or line_type.kind == 0):
            move(*end, absolute_command=not is_relative)
            return
        sx, sy, _, _ = scale.resolve()
        mx, my = relative_point(mid)
        ex, ey = relative_point(end)
        start_polygon_curve()
        if mx == my == ex == ey == 0:
            if polygon_entry is not None:
                move(*end, absolute_command=not is_relative)
            else:
                add_counts(1)
                draw_dot(current_position)
            return
        legs = arc_legs((mx / sx, my / sy), (ex / sx, ey / sy))
        if not legs:
            move(*end, absolute_command=not is_relative)
            return
        for (dx, dy, sweep), target in zip(legs, (mid, end)):
            user_radius = math.hypot(dx, dy)
            radius = user_radius * max(abs(sx), abs(sy))
            minor_radius = user_radius * min(abs(sx), abs(sy))
            steps = curve_steps(radius, abs(math.degrees(sweep)), numbers[4] if len(numbers) == 5 else 5)
            if point_count + steps > maximum_points:
                raise ValueError(point_limit_error)
            start, start_tail = current_position, residual
            if adaptive_curve is not None:
                curve_integrals.append((arc_length, (dx, dy, sx, sy, sweep)))

            def at(i):
                if i == steps:
                    return target
                theta = sweep * i / steps
                # Offset from the leg start, avoiding cancellation against a
                # distant centre for nearly straight three-point arcs.
                dc, ds = -2 * math.sin(theta / 2) ** 2, math.sin(theta)
                return _offset_position(*start, (dc * dx - ds * dy) * sx,
                                        (ds * dx + dc * dy) * sy, *start_tail)

            for position in arc_points(start, at, steps, sweep, radius, window,
                                       edge_chord, line_type.kind is not None, radial_angle=math.atan2(dy, dx),
                                       minor_radius=minor_radius):
                move(*position, absolute_command=not is_relative and position is target)

    def curve_steps(radius, sweep, requested, *, group=1):
        # Use the largest physical semi-axis. A scaled chord is at most
        # that axis's circular bound away from the scaled curve.
        if not math.isfinite(radius) or radius <= 0:
            raise ValueError('PLT 圆弧半径超出有限数值范围')
        accuracy = math.degrees(chord_step_angle(radius, units_per_inch, error_mm))
        step_angle = min(abs(requested or 5.0), accuracy)
        if line_type.kind:
            step_angle = min(step_angle, 0.5)
        if step_angle == 0 or sweep / maximum_points > step_angle:
            raise ValueError(point_limit_error)
        ratio = sweep / (step_angle * group)
        # Treat roundoff at a whole number of chords the same as preview.
        return group * max(1, math.ceil(ratio - 1e-12 * max(1, ratio)))

    def draw_circle(numbers):
        nonlocal current_position, residual
        buffering = polygon_entry is not None
        if pen == 0 and not buffering:
            return
        if buffering:
            # 圆单独缓存。先按收尾时的笔状态闭合上一段子轮廓。
            closed_position = close_polygon_contour(pen_down)
            if closed_position:
                current_position, residual = closed_position
        radius = numbers[0]
        x, y = current_position
        if radius == 0 or (not buffering and line_type.kind == 0):
            add_counts(2)
            if buffering:
                polygon_buffer.append(([current_position] * 2, [True]))
            else:
                draw_dot(current_position)
            return
        sx, sy, _, _ = scale.resolve()
        rx, ry = radius * sx, radius * sy
        lower = x - abs(rx), y - abs(ry)
        upper = x + abs(rx), y + abs(ry)
        if not all(math.isfinite(value) for value in (*lower, *upper)):
            raise ValueError('PLT 圆形坐标超出有限数值范围')
        scale.check_precision(*lower, *upper)
        steps = curve_steps(max(abs(rx), abs(ry)), 360, numbers[1] if len(numbers) == 2 else 5, group=4)
        plain_circle = not rotation and not buffering and window is None and line_type.kind is None and rx == ry and rx > 0 and radius > 0
        if point_count + steps + 1 > maximum_points:
            raise ValueError(point_limit_error)
        add_counts(1, int(plain_circle))
        quarter = steps // 4
        start = (x + rx, y)
        if adaptive_curve is not None:
            curve_integrals.append((arc_length, (radius, 0, sx, sy, math.tau)))

        def at(index):
            if index % quarter == 0:
                cos_theta, sin_theta = _CIRCLE_CARDINALS[int(index // quarter)]
            else:
                theta = math.tau * index / steps
                cos_theta, sin_theta = math.cos(theta), math.sin(theta)
            return (x + rx * cos_theta, y + ry * sin_theta), (0.0, 0.0)

        vertices = [start] if buffering else None
        clip_points = [{'x': start[0], 'y': start[1]}] if plain_circle and not inspect_only else None
        for end, _ in arc_points(start, at, steps, math.tau, max(abs(rx), abs(ry)),
                                 None if buffering else window, edge_chord,
                                 not buffering and line_type.kind is not None, radial_angle=0,
                                 minor_radius=min(abs(rx), abs(ry))):
            add_counts(1, int(plain_circle))
            if buffering:
                vertices.append(end)
            elif clip_points is not None:
                clip_points.append({'x': end[0], 'y': end[1]})
            elif not plain_circle:
                draw_segment(start, end)
                start = end
        if buffering:
            polygon_buffer.append((vertices, [True] * (len(vertices) - 1)))
        elif plain_circle:
            include(lower)
            include(upper)
            shape('circle', center={'x': x, 'y': y}, radius=rx, steps=steps, line_width_units=line_width,
                  clip_points=clip_points)

    def draw_arc(command, numbers):
        center_x, center_y, sweep = numbers[:3]
        if sweep == 0:
            return
        sx, sy, _, _ = scale.resolve()
        (cx, cy), center_residual = convert_point(center_x, center_y, command == 'AR')
        if command == 'AR':
            dx, dy = -center_x, -center_y
        else:
            dx = ((current_position[0] - cx) + (residual[0] - center_residual[0])) / sx
            dy = ((current_position[1] - cy) + (residual[1] - center_residual[1])) / sy
        radius = math.hypot(dx, dy)
        if not math.isfinite(radius) or not all(math.isfinite(value) for value in (cx, cy)):
            raise ValueError(f'PLT 命令 {command} 的圆弧坐标超出有限数值范围')
        if radius == 0:
            return
        physical_radius = radius * max(abs(sx), abs(sy))
        if not math.isfinite(physical_radius) or physical_radius <= 0:
            raise ValueError(f'PLT 命令 {command} 的圆弧半径超出有限数值范围')
        scale.check_precision(cx, cy, dx * sx, dy * sy)
        drawn = polygon_entry is not None or (pen_down and pen != 0 and line_type.kind != 0)
        if drawn:
            start_polygon_curve()
        steps = 1
        if drawn:
            steps = curve_steps(physical_radius, abs(sweep), numbers[3] if len(numbers) == 4 else 5)
        if point_count + steps > maximum_points:
            raise ValueError(point_limit_error)
        if not drawn:
            sweep = math.fmod(sweep, 360)
        initial_position = current_position, residual
        quadrant_vectors = ((dx, dy), (-dy, dx), (-dx, -dy), (dy, -dx))

        def at(index):
            angle = sweep if index == steps else sweep * index / steps
            remainder = math.fmod(angle, 360)
            if remainder == 0:
                return initial_position
            if remainder % 90 == 0:
                x, y = quadrant_vectors[int(remainder // 90) % 4]
            else:
                theta = math.radians(remainder)
                cos_theta, sin_theta = math.cos(theta), math.sin(theta)
                x = dx * cos_theta - dy * sin_theta
                y = dx * sin_theta + dy * cos_theta
            return _offset_position(cx, cy, x * sx, y * sy, *center_residual)

        if not drawn:
            move(*at(steps))
            return
        if adaptive_curve is not None:
            curve_integrals.append((arc_length, (dx, dy, sx, sy, math.radians(sweep))))
        for position in arc_points(current_position, at, steps, math.radians(sweep), physical_radius,
                                   window, edge_chord, line_type.kind is not None, radial_angle=math.atan2(dy, dx),
                                   minor_radius=radius * min(abs(sx), abs(sy))):
            move(*position)

    for command, argument in iter_conversion_plt_commands(text):
        command_count += 1
        if command_count > maximum_commands:
            raise ValueError(f'PLT 命令数量过多，最多支持 {maximum_commands} 条')
        if command == 'LB':
            text_char_count += len(argument)
            if text_char_count > maximum_text_chars:
                raise ValueError(f'PLT 文本内容过多，最多支持 {maximum_text_chars} 个字符')
            if (polygon_entry is None and argument and pen != 0
                    and (window is None or clip_segment(current_position, current_position, window))):
                anchor = physical(current_position)
                include(anchor)
                shape('text', point={'x': anchor[0], 'y': anchor[1]}, text=argument,
                      **({'rotation': rotation} if rotation else {}))
            continue
        if command in {'CO', 'DT'}:
            continue
        if command == 'PE':
            has_coordinates = False
            for event in encoded_polyline(argument):
                if len(event) == 1:
                    if polygon_entry is None:
                        select_pen(event[0])
                    continue
                x, y, absolute, up = event
                if up:
                    flush_stroke()
                    line_type.reset_phase()
                pen_down = not up
                move(*convert_point(x, y, not absolute), absolute_command=absolute)
                has_coordinates = True
            coordinate_command_count += has_coordinates
            continue
        if command in _COORDINATE_PAIR_COMMANDS:
            numbers = _conversion_numbers(command, argument, (maximum_points - point_count) * 2)
            if command == 'PA':
                relative = False
            elif command == 'PR':
                relative = True
            elif command == 'PU':
                flush_stroke()
                line_type.reset_phase()
                pen_down = False
            else:
                pen_down = True
            if numbers:
                coordinate_command_count += 1
            for index in range(0, len(numbers), 2):
                move(*convert_point(numbers[index], numbers[index + 1], relative), absolute_command=not relative)
            continue
        if polygon_entry is not None and command not in {'PM', 'DF', 'IN', 'CI', 'AA', 'AR', 'AT', 'RT', 'BR', 'BZ'}:
            continue
        if command == 'UL':
            line_type.define(_conversion_numbers(command, argument, 10000))
            continue
        if command in _CONVERSION_GEOMETRY_ARITY:
            numbers = _conversion_numbers(command, argument, 10000)
        else:
            parse_numbers(argument, maximum_values=10000)
            continue
        if command in {'IP', 'SC', 'PW', 'IW'}:
            if line_type.kind is not None and command != 'IW':
                flush_stroke()
            line_type.reset_phase()
        if command in {'DF', 'IN'}:
            polygon_entry = polygon_contour = None
            polygon_buffer.clear()
            flush_stroke()
            line_type.reset()
            window = None
            relative = False
            lt_argument = None
            lt_generation += 1
            if command == 'DF':
                # Default settings keep the plotter position, pen and IP points.
                scale.set_scale([])
                continue
            page_x = 0.0
            rotation = 0
            scale = _ConversionScale(precision_limit)
            current_position = (0.0, 0.0)
            residual = (0.0, 0.0)
            travel_x = travel_y = 0.0
            pen_down = False
            pen = 1
            line_width = None
            pen_widths.clear()
        elif command == 'RO':
            # Keep the pen fixed. The window, scaling and polygon buffer stay
            # in logical coordinates, so they turn with the axes. No paper
            # width is inferred from the output printer's selected sheet.
            angle = numbers[0] if numbers else 0
            if angle not in (0, 90, 180, 270):
                raise ValueError('PLT 命令 RO 仅支持 0、90、180、270 度')
            delta = (rotation - angle) % 360
            current_position = _turn(current_position, delta, page_x)
            scale.check_precision(*current_position)
            residual = _turn(residual, delta)
            if delta in (90, 270):
                travel_x, travel_y = travel_y, travel_x
            rotation = int(angle)
        elif command == 'PM':
            polygon_mode(numbers[0] if numbers else 0)
        elif command in {'EP', 'FP'}:
            plot_polygon(fill_outline=command == 'FP')
        elif command == 'IP':
            scale.set_input_points(numbers)
        elif command == 'SC':
            scale.set_scale(numbers)
        elif command == 'SP':
            if numbers and (not numbers[0].is_integer() or numbers[0] < 0):
                raise ValueError('PLT 命令 SP 的画笔编号必须是非负整数，请重新导出')
            select_pen(int(numbers[0]) if numbers else 1)
        elif command in {'PG', 'FL', 'FF'}:
            if numbers and not re.fullmatch(r'[+-]?[0-9]+', argument.strip()):
                raise ValueError(f'PLT 命令 {command} 的走纸距离必须为整数，请重新导出')
            if command == 'FL':
                feed_step = numbers[0]
                scale.check_precision(feed_step)
                continue
            step = feed_step if command == 'FF' else (numbers[0] if numbers else 0)
            if step:
                flush_stroke()
                pen_down = False
                line_type.reset_phase()
                pen_position = physical(current_position)
                page_x += step
                scale.check_precision(step, page_x)
                if rotation:
                    current_position = _turn(pen_position, 360 - rotation, page_x)
                    scale.check_precision(*current_position)
                if window is not None:
                    left, bottom, right, top = window
                    window = (left + step, bottom, right + step, top)
                    scale.check_precision(*window)
        elif command == 'IW':
            flush_stroke()
            window = None
            if numbers:
                (x0, y0), _ = checked_point(*numbers[:2], False)
                (x1, y1), _ = checked_point(*numbers[2:], False)
                window = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        elif command == 'LT':
            flush_stroke()
            lt_generation += 1
            lt_argument = argument.strip()
            line_type.select(numbers)
            if measure_solid and line_type.kind:
                line_type.kind = None
        elif command in {'CI', 'EA', 'ER', 'RA', 'RR', 'EW', 'WG'}:
            flush_stroke()
            saved_phase = line_type.phase
            line_type.reset_phase()
            if command == 'CI':
                draw_curve(draw_circle, numbers)
            elif command in {'EW', 'WG'}:
                draw_wedge(numbers, command == 'WG')
            else:
                draw_rectangle(numbers, command in {'ER', 'RR'}, command in {'RA', 'RR'})
            flush_stroke()
            line_type.phase = saved_phase
        elif command in {'AT', 'RT'}:
            draw_curve(draw_three_point_arc, numbers, command == 'RT')
        elif command in {'BZ', 'BR'}:
            for index in range(0, len(numbers), 6):
                draw_curve(draw_bezier, numbers[index:index + 6], command == 'BR')
        elif command in {'AA', 'AR'}:
            draw_curve(draw_arc, command, numbers)
        elif command == 'PW' and numbers and numbers[0] >= 0:
            target_pen = int(numbers[1]) if len(numbers) == 2 else pen
            pen_widths[target_pen] = numbers[0]
            if target_pen == pen:
                line_width = numbers[0]

    flush_stroke()
    if not shape_count:
        if inspect_only:
            raise ValueError('没有解析到有效的 PLT 坐标')
        raise ValueError('没有解析到有效的 PLT 矢量内容')
    min_x, min_y, max_x, max_y = bounds
    unit_to_mm = 25.4 / float(units_per_inch)
    width_mm = (max_x - min_x) * unit_to_mm
    height_mm = (max_y - min_y) * unit_to_mm
    if not math.isfinite(width_mm) or not math.isfinite(height_mm):
        raise ValueError('PLT 尺寸无效')
    metrics = {
        'units_per_inch': units_per_inch,
        'min_x': min_x, 'min_y': min_y, 'max_x': max_x, 'max_y': max_y,
        'width_mm': width_mm, 'height_mm': height_mm,
        'point_count': rendered_point_count, 'path_count': path_count,
    }
    if dash_bounds is not None:
        metrics['_dimension_bounds'] = (
            min(min_x, dash_bounds[0]), min(min_y, dash_bounds[1]),
            max(max_x, dash_bounds[2]), max(max_y, dash_bounds[3]),
        )
    if inspect_only:
        return {
            **metrics,
            'width_mm': round(width_mm, 3), 'height_mm': round(height_mm, 3),
            'command_count': command_count,
            'coordinate_command_count': coordinate_command_count,
        }
    return {'shapes': shapes, 'metrics': metrics}


def parse_conversion_plt(source, units_per_inch=DEFAULT_UNITS_PER_INCH, *,
                         max_chord_error_mm=None, _inspect_only=False, allow_dash_estimate=False,
                         include_dimension_bounds=False):
    """Read and validate the source using the standalone conversion rules."""
    if not math.isfinite(float(units_per_inch)) or float(units_per_inch) <= 0:
        raise ValueError('PLT 单位必须为正有限数值')
    if max_chord_error_mm is not None and (not math.isfinite(max_chord_error_mm) or max_chord_error_mm <= 0):
        raise ValueError('PLT 圆弧精度必须为正有限数值')
    args = (decode_conversion_plt(source), units_per_inch, max_chord_error_mm)
    try:
        return _parse_conversion_plt(*args, inspect_only=_inspect_only,
                                     include_dimension_bounds=include_dimension_bounds)
    except MissingDashReference:
        if not allow_dash_estimate:
            raise
    # Measure the unsplit centreline once, independent of paper size,
    # margin and selected pages. Discard the failed pass before retrying.
    bounds = _parse_conversion_plt(*args, inspect_only=True, measure_solid=True)
    span = (bounds['max_x'] - bounds['min_x'], bounds['max_y'] - bounds['min_y'])
    if not math.isfinite(math.hypot(*span)) or not any(span):
        raise ValueError('PLT 虚线缺少 IP，且整图范围不足以估算虚线间隔')
    result = _parse_conversion_plt(*args, inspect_only=_inspect_only, dash_span=span,
                                   include_dimension_bounds=include_dimension_bounds)
    result['dash_estimated'] = True
    return result
