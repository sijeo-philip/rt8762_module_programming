"""A mistyped box URL on Configure shows a plain message under the URL field (the SDK's
wording in small text below it), not a traceback, and drops any previous box so the app
shows it is not configured. Headless: StationApp is built without Tk and given stand-in
widgets; the one layout test uses a real Tk root and skips when none can start."""
import pytest

from reference.app import BAD_URL_MESSAGE, StationApp


class _Field:
    def __init__(self, value: str = "") -> None:
        self.value = value

    def get(self) -> str:
        return self.value


class _Label:
    def __init__(self) -> None:
        self.text = ""
        self.state = "normal"
        self.shown = True

    def config(self, **kw) -> None:
        self.text = kw.get("text", self.text)
        self.state = kw.get("state", self.state)

    def grid(self) -> None:
        self.shown = True

    def grid_remove(self) -> None:
        self.shown = False


def _app(url: str) -> StationApp:
    app = StationApp.__new__(StationApp)
    app.session = None
    app.demo_box = None
    app.url, app.key, app.master = _Field(url), _Field("k"), _Field("f05ecd000000-f05ecdffffff")
    app.url_error, app.url_error_detail, app.url_error_row = _Label(), _Label(), _Label()
    for w in ("banner", "current", "reserve", "promote", "box_view", "status"):
        setattr(app, w, _Label())
    app._render = lambda state: None
    app._refresh_box_view = lambda: None
    return app


def test_malformed_url_shows_plain_message_with_sdk_detail():
    app = _app("http://box:notaport")
    app._configure()  # must not raise
    assert app.url_error.text == "That address isn't valid. Use http://<box-address>:<port>"
    assert app.url_error.text == BAD_URL_MESSAGE
    assert "is not a valid URL" in app.url_error_detail.text  # the SDK's wording, small text
    assert app.url_error_row.shown
    assert app.session is None  # nothing configured against a bad URL


def test_url_without_scheme_shows_message():
    app = _app("box-host:3001")
    app._configure()
    assert app.url_error.text == BAD_URL_MESSAGE
    assert "must look like http://<box-host>:<port>" in app.url_error_detail.text


def test_bad_url_after_a_good_one_drops_the_previous_box():
    app = _app("http://127.0.0.1:3001")
    app._configure()
    assert app.session is not None
    app.url.value = "http://box:notaport"
    app._configure()
    assert app.session is None  # not still running against the previous box
    assert app.demo_box is None
    assert app.banner.text.startswith("NOT CONFIGURED")
    assert app.promote.state == "disabled"
    app._login()  # an action button with no box: no traceback, still not configured
    assert app.banner.text.startswith("NOT CONFIGURED")


def test_long_error_does_not_widen_the_window():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display for Tk")
    try:
        root.withdraw()
        app = StationApp(root)
        root.update_idletasks()
        before = root.winfo_reqwidth()
        app.url.delete(0, "end")
        app.url.insert(0, "http://box:" + "notaport" * 20)
        app._configure()
        root.update_idletasks()
        assert app.url_error.cget("text") == BAD_URL_MESSAGE
        assert app.url_error_row.winfo_manager() == "grid"  # shown, under the URL field
        assert int(app.url_error_row.grid_info()["row"]) == 1
        assert root.winfo_reqwidth() == before
    finally:
        root.destroy()


def test_good_url_clears_a_previous_message():
    app = _app("http://box:notaport")
    app._configure()
    app.url.value = "http://127.0.0.1:3001"
    app._configure()
    assert app.url_error.text == ""
    assert app.url_error_detail.text == ""
    assert not app.url_error_row.shown
    assert app.session is not None
