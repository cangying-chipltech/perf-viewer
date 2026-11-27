"""把终端日志里的 ANSI 转义序列渲染为安全 HTML（颜色、粗体、下划线等）。

只处理展示型 SGR 序列；光标移动、清屏、OSC 标题等控制序列会被丢弃，
避免日志里出现乱码或不可见控制字符。
"""

import html
import re

_DEFAULT_FG = "#d7dce3"
_DEFAULT_BG = "#10151c"

# xterm 16 色（适配深色终端背景）。
_PALETTE = (
    "#000000", "#cd3131", "#0dbc79", "#e5e510",
    "#2472c8", "#bc3fbc", "#11a8cd", "#e5e5e5",
    "#666666", "#f14c4c", "#23d18b", "#f5f543",
    "#3b8eea", "#d670d6", "#29b8db", "#ffffff",
)

_ESCAPE_RE = re.compile(
    r"\x1b\[([0-9;:]*)m"                    # SGR：颜色/样式
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC：窗口标题等
    r"|\x1b\[[0-?]*[ -/]*[@-~]"             # 其他 CSI：光标移动等
    r"|\x1b[@-_]"                            # 双字符 ESC
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class _State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.fg = None
        self.bg = None
        self.bold = False
        self.faint = False
        self.italic = False
        self.underline = False
        self.strike = False
        self.reverse = False

    def style(self) -> str:
        fg, bg = self.fg, self.bg
        if self.reverse:
            fg, bg = bg or _DEFAULT_BG, fg or _DEFAULT_FG
        parts = []
        if fg:
            parts.append(f"color:{fg}")
        if bg:
            parts.append(f"background-color:{bg}")
        if self.bold:
            parts.append("font-weight:600")
        if self.faint:
            parts.append("opacity:.65")
        if self.italic:
            parts.append("font-style:italic")
        decorations = []
        if self.underline:
            decorations.append("underline")
        if self.strike:
            decorations.append("line-through")
        if decorations:
            parts.append("text-decoration:" + " ".join(decorations))
        return ";".join(parts)


def _int(value: str):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _color256(index: int) -> str:
    if 0 <= index < 16:
        return _PALETTE[index]
    if 16 <= index <= 231:
        index -= 16
        levels = (0, 95, 135, 175, 215, 255)
        r, g, b = levels[index // 36], levels[(index // 6) % 6], levels[index % 6]
        return f"#{r:02x}{g:02x}{b:02x}"
    if 232 <= index <= 255:
        level = 8 + (index - 232) * 10
        return f"#{level:02x}{level:02x}{level:02x}"
    return _DEFAULT_FG


def _extended_color(parts: list[str], pos: int):
    """解析 38/48 后的颜色参数，返回 (颜色, 消耗的参数个数)。"""
    if pos >= len(parts):
        return None, 0
    mode = _int(parts[pos])
    if mode == 5 and pos + 1 < len(parts):
        index = _int(parts[pos + 1])
        return (_color256(index) if index is not None else None), 2
    if mode == 2 and pos + 3 < len(parts):
        rgb = [_int(parts[pos + offset]) for offset in (1, 2, 3)]
        if all(value is not None for value in rgb):
            r, g, b = (max(0, min(255, value)) for value in rgb)
            return f"#{r:02x}{g:02x}{b:02x}", 4
    return None, 1


def _apply_sgr(state: _State, params: str):
    if not params:
        state.reset()
        return
    parts = params.split(";")
    if len(parts) == 1 and ":" in parts[0]:
        parts = parts[0].split(":")
    index = 0
    while index < len(parts):
        code = _int(parts[index])
        if code is None:
            index += 1
            continue
        if code == 0:
            state.reset()
        elif code == 1:
            state.bold = True
        elif code == 2:
            state.faint = True
        elif code == 3:
            state.italic = True
        elif code == 4 or code == 21:
            state.underline = True
        elif code == 7:
            state.reverse = True
        elif code == 9:
            state.strike = True
        elif code == 22:
            state.bold = state.faint = False
        elif code == 23:
            state.italic = False
        elif code == 24:
            state.underline = False
        elif code == 27:
            state.reverse = False
        elif code == 29:
            state.strike = False
        elif 30 <= code <= 37:
            state.fg = _PALETTE[code - 30]
        elif code == 39:
            state.fg = None
        elif 40 <= code <= 47:
            state.bg = _PALETTE[code - 40]
        elif code == 49:
            state.bg = None
        elif 90 <= code <= 97:
            state.fg = _PALETTE[code - 90 + 8]
        elif 100 <= code <= 107:
            state.bg = _PALETTE[code - 100 + 8]
        elif code in (38, 48):
            color, used = _extended_color(parts, index + 1)
            if color:
                if code == 38:
                    state.fg = color
                else:
                    state.bg = color
            index += used
        index += 1


def render_ansi(text: str) -> tuple[str, bool]:
    """返回 (HTML, 是否包含 ANSI 样式)。

    HTML 已转义，可直接放进模板并用 safe 输出。
    """
    if not text:
        return "", False
    state = _State()
    out: list[str] = []
    has_ansi = False
    open_span = False
    cursor = 0
    for match in _ESCAPE_RE.finditer(text):
        chunk = text[cursor:match.start()]
        if chunk:
            clean = _CONTROL_RE.sub("", chunk)
            if clean:
                out.append(html.escape(clean, quote=False))
        if match.group(1) is not None:
            has_ansi = True
            if open_span:
                out.append("</span>")
                open_span = False
            _apply_sgr(state, match.group(1))
            style = state.style()
            if style:
                out.append(f'<span style="{style}">')
                open_span = True
        cursor = match.end()
    tail = _CONTROL_RE.sub("", text[cursor:])
    if tail:
        out.append(html.escape(tail, quote=False))
    if open_span:
        out.append("</span>")
    return "".join(out), has_ansi