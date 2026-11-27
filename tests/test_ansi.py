from app.ansi import render_ansi


class TestRenderAnsi:
    def test_renders_sgr_colors(self):
        html, has_ansi = render_ansi(
            "\x1b[1;97m3\x1b[0m\x1b[38;5;39m───\x1b[0m")
        assert has_ansi
        assert "\x1b" not in html
        assert "color:#ffffff" in html
        assert "font-weight:600" in html
        assert "color:#00afff" in html
        assert ">───<" in html

    def test_truecolor_and_reset(self):
        html, _ = render_ansi("\x1b[38;2;1;2;3mX\x1b[0mY")
        assert "color:#010203" in html
        assert html.endswith("</span>Y")

    def test_plain_text_unchanged_and_escaped(self):
        html, has_ansi = render_ansi("<script>alert(1)</script>\nok")
        assert not has_ansi
        assert html == "&lt;script&gt;alert(1)&lt;/script&gt;\nok"

    def test_drops_cursor_control_sequences(self):
        html, has_ansi = render_ansi("\x1b[2K\x1b[1Aready\n")
        assert not has_ansi
        assert html == "ready\n"

    def test_osc_title_is_stripped(self):
        html, _ = render_ansi("\x1b]0;title\x07content")
        assert html == "content"

    def test_empty(self):
        assert render_ansi("") == ("", False)