"""Import smoke test for ``streamlit_app.py``.

The app is a top-level script, not a module with a ``main()``: importing it
executes the entire body -- every widget call, every ``st.session_state``
default, and every flowfreq call reachable before the first button press.
Streamlit calls this *bare mode*, widgets return their declared defaults, and
``download_data`` is therefore ``False``, so nothing here contacts NWIS.

That makes a plain import a real check, and it is coverage the app did not
have: CI linted ``flowfreq/`` and ``tests/`` only and ran no app tests at all,
which is why Streamlit changes could not be reviewed with any confidence. This
catches a stale import, a ``NameError`` on a branch no test takes, and -- the
one that matters -- an app call that no longer matches a flowfreq signature.

Skipped when Streamlit is absent, which includes the 3.9 matrix job: Streamlit
requires Python >= 3.10. The ``app`` job in ``.github/workflows/tests.yml``
installs ``app/requirements.txt`` so that this actually runs somewhere.
"""

from __future__ import annotations

import importlib
import logging
import pathlib

import pytest
import requests

pytest.importorskip(
    "streamlit",
    reason="Streamlit not installed; pip install -r app/requirements.txt",
)

# One 'missing ScriptRunContext!' warning per widget call, and the app builds
# dozens. Expected in bare mode, and it would bury a real failure in the log.
logging.getLogger("streamlit.runtime.scriptrunner_utils.script_run_context").setLevel(logging.ERROR)

# Names the app pulls out of flowfreq and ffa_*. If one of these stops
# resolving, the app is broken for every user even though flowfreq's own tests
# are green -- which is exactly the failure this module exists to catch.
WIRED_CALLABLES = (
    "run_ffa",
    "format_parameters_df",
    "format_quantile_df",
    "build_skew_curves_dict",
    "compute_skew_tables",
    "export_comparison_csv",
    "export_ffa_to_zip",
    "plot_frequency_curve",
    "plot_peak_flows_with_thresholds",
    "USGSgage",
    "Hydrograph",
)


@pytest.fixture(scope="module")
def app_module():
    """The imported app. Importing it *is* the smoke test; assertions follow."""
    return importlib.import_module("streamlit_app")


def test_app_imports(app_module):
    assert app_module.__name__ == "streamlit_app"


@pytest.mark.parametrize("name", WIRED_CALLABLES)
def test_wired_entry_point_resolves(app_module, name):
    attr = getattr(app_module, name, None)
    assert attr is not None, f"streamlit_app.py no longer exposes {name}"
    assert callable(attr), f"{name} is not callable"


def test_app_reports_the_installed_hydrolib_version(app_module):
    from flowfreq import __version__

    assert app_module.__version__ == __version__


def test_skew_options_are_offered(app_module):
    """SKEW_OPTIONS drives a sidebar selectbox; an empty one would render a dead control."""
    assert app_module.SKEW_OPTIONS


class TestPilfOverrideWiring:
    """The PILF override was reachable only from Python; now it is in the UI.

    run_ffa has always accepted low_outlier_threshold_override, but
    streamlit_app.py never passed it. These check the wiring end to end: the
    sidebar value reaches run_ffa, and the applied cut is drawn on the record
    rather than only changing a number in the parameter table.
    """

    @staticmethod
    def _peaks():
        import pandas as pd

        from tests.fixtures.big_sandy import SYSTEMATIC_PEAKS

        return pd.DataFrame(
            {
                "water_year": sorted(SYSTEMATIC_PEAKS),
                "peak_flow_cfs": [SYSTEMATIC_PEAKS[y] for y in sorted(SYSTEMATIC_PEAKS)],
            }
        )

    def test_app_passes_the_override_to_run_ffa(self, app_module):
        """Both call sites, not just the download path.

        Both now go through run_site_ffa, which makes the one run_ffa call; each
        call site must hand it the sidebar's override.
        """
        source = pathlib.Path(app_module.__file__).read_text()
        assert source.count("low_outlier_threshold_override=pilf_override or None") == 1
        assert source.count("pilf_override=pilf_override,") == 2

    def test_year_boxes_reset_when_a_new_gage_is_downloaded(self, app_module):
        """A stored widget key outlives the gage it was chosen for.

        Streamlit lets a value stored under `key=` win over the `value=`
        default on every render after the first, so the FFA year boxes carry
        one gage's range into the next. Downloading 12363000 (record from 1922)
        after 09355500 left them reading 1955-2013: the download fit the full
        record and reported Q100 120,106, while the boxes claimed a range that,
        on the next Update Plots, silently refit a subset nobody selected.

        Both keys must be dropped in the download handler, before the widgets
        are rebuilt, or the boxes and the displayed fit disagree.
        """
        source = pathlib.Path(app_module.__file__).read_text()
        start = source.index("if download_data and gage_list:")
        block = source[start : start + 1600]
        assert 'st.session_state.pop("peak_start_year", None)' in block
        assert 'st.session_state.pop("peak_end_year", None)' in block

    def test_refit_trigger_is_cleared_for_the_new_gage(self, app_module):
        """Stale prev_ffa_inputs would suppress the first refit after download."""
        source = pathlib.Path(app_module.__file__).read_text()
        start = source.index("if download_data and gage_list:")
        assert "st.session_state.prev_ffa_inputs = None" in source[start : start + 1600]

    def test_override_participates_in_the_refit_trigger(self, app_module):
        """Changing it without refitting would leave the curve silently stale."""
        source = pathlib.Path(app_module.__file__).read_text()
        start = source.index("current_ffa_inputs = (")
        assert "pilf_override" in source[start : start + 400]

    def test_plot_marks_censored_peaks_when_a_threshold_applies(self, app_module):
        fig = app_module.plot_peak_flows_with_thresholds(
            self._peaks(),
            site_name="Big Sandy",
            site_no="03606500",
            mgbt_threshold=2000.0,
            mgbt_threshold_source="override",
        )
        labels = [t.get_text() for t in fig.axes[0].get_legend().get_texts()]
        assert any("censored" in label for label in labels)
        assert any("2,000 cfs (override)" in label for label in labels)

    def test_plot_is_unchanged_when_no_threshold_applies(self, app_module):
        fig = app_module.plot_peak_flows_with_thresholds(
            self._peaks(), site_name="Big Sandy", site_no="03606500"
        )
        assert fig.axes[0].get_legend() is None

    def test_a_threshold_below_every_peak_censors_nothing(self, app_module):
        """Guard against drawing an empty 'censored' series and a stray legend
        entry -- the threshold line itself still draws (a real, applied cut
        worth showing even when it happens to exclude nothing), just with no
        "censored" wording and no hollow bars."""
        fig = app_module.plot_peak_flows_with_thresholds(
            self._peaks(), site_name="Big Sandy", site_no="03606500", mgbt_threshold=1.0
        )
        labels = [t.get_text() for t in fig.axes[0].get_legend().get_texts()]
        assert not any("censored" in label for label in labels)
        assert all(p.get_facecolor()[3] != 0 for p in fig.axes[0].patches)


# ---------------------------------------------------------------------------
# flowfreq 0.10.0: skew source, peak codes, regulation screen, data source
# ---------------------------------------------------------------------------


def _coded_peaks():
    """Big Sandy's systematic record with codes on two years, as NWIS returns them."""
    import pandas as pd

    from tests.fixtures.big_sandy import SYSTEMATIC_PEAKS

    years = sorted(SYSTEMATIC_PEAKS)
    codes = [None] * len(years)
    codes[0] = "2,7"
    codes[-1] = "6"
    return pd.DataFrame(
        {
            "water_year": years,
            "peak_flow_cfs": [SYSTEMATIC_PEAKS[y] for y in years],
            "qualification_code": pd.array(codes, dtype="string"),
        }
    )


class _RunFfaSpy:
    """Stands in for run_ffa and records the keyword arguments it was given."""

    def __init__(self, raises=None):
        self.calls = []
        self.raises = raises

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return {
            "b17c": None,
            "converged": True,
            "method": "ema",
            "parameters": {"regional_skew_source": "user"},
            "quantile_df": None,
            "error": None,
        }


def _fit(app_module, **overrides):
    kwargs = dict(
        skew_source=app_module.SKEW_SOURCE_STATION,
        regional_skew=None,
        regional_skew_se=None,
        pilf_override=0.0,
        apply_peak_codes=True,
        allow_regulated=False,
    )
    kwargs.update(overrides)
    return app_module.run_site_ffa("03606500", _coded_peaks(), **kwargs)


def _source(app_module):
    return pathlib.Path(app_module.__file__).read_text(encoding="utf-8")


class TestSkewSource:
    """The sidebar's skew choice reaches run_ffa as exactly one flowfreq skew source."""

    def test_no_nationwide_default_wording(self, app_module):
        assert "Nationwide default" not in _source(app_module)

    def test_choices_offered(self, app_module):
        assert app_module.SKEW_SOURCE_CHOICES[0] == app_module.SKEW_SOURCE_PUBLISHED
        assert "-0.302" in app_module.SKEW_SOURCE_FALLBACK

    def test_published_study_value_reaches_run_ffa(self, app_module, monkeypatch):
        from flowfreq.regional_skew import RegionalSkew

        rs = RegionalSkew(
            state="WA",
            skew_region="Pacific Northwest",
            skew=-0.07,
            skew_mse=0.18,
            citation="Mastin and others, 2016, SIR 2016-5118",
        )
        monkeypatch.setattr(app_module, "lookup_published_skew", lambda site_no: rs)
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        result = _fit(app_module, skew_source=app_module.SKEW_SOURCE_PUBLISHED)
        call = spy.calls[0]
        assert call["regional_skew"] == -0.07
        assert call["regional_skew_se"] == pytest.approx(0.18**0.5)
        assert "station_skew_only" not in call and "use_default_skew" not in call
        assert result["skew_info"]["citation"].startswith("Mastin")
        assert result["parameters"]["skew_note"] == "WA Pacific Northwest study"

    def test_plate_i_value_is_not_called_a_study(self, app_module, monkeypatch):
        from flowfreq.regional_skew import RegionalSkew

        rs = RegionalSkew(
            state="MT",
            skew_region="Bulletin 17B Plate I",
            skew=-0.189,
            skew_mse=0.3025,
            citation="Sando and McCarthy, 2018, SIR 2018-5046",
            advisory="BULLETIN 17B PLATE I: ...",
        )
        monkeypatch.setattr(app_module, "lookup_published_skew", lambda site_no: rs)
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        result = _fit(app_module, skew_source=app_module.SKEW_SOURCE_PUBLISHED)
        assert spy.calls[0]["regional_skew_se"] == pytest.approx(0.55)
        assert result["parameters"]["skew_note"] == "MT Bulletin 17B Plate I"
        assert result["skew_info"]["advisory"].startswith("BULLETIN 17B PLATE I")

    def test_unavailable_study_is_an_error_not_a_fallback(self, app_module, monkeypatch):
        from flowfreq.regional_skew import RegionalSkewUnavailable

        def unavailable(site_no):
            raise RegionalSkewUnavailable("No verified regional skew study covers HUC 0204.")

        monkeypatch.setattr(app_module, "lookup_published_skew", unavailable)
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        result = _fit(app_module, skew_source=app_module.SKEW_SOURCE_PUBLISHED)
        assert spy.calls == []
        assert result["error_kind"] == "skew"
        assert "No verified regional skew study covers HUC 0204." in result["error"]

    def test_station_skew_only(self, app_module, monkeypatch):
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        _fit(app_module, skew_source=app_module.SKEW_SOURCE_STATION)
        assert spy.calls[0]["station_skew_only"] is True
        assert "regional_skew" not in spy.calls[0]

    def test_custom_value(self, app_module, monkeypatch):
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        _fit(
            app_module,
            skew_source=app_module.SKEW_SOURCE_CUSTOM,
            regional_skew=0.1,
            regional_skew_se=0.3,
        )
        assert spy.calls[0]["regional_skew"] == 0.1
        assert spy.calls[0]["regional_skew_se"] == 0.3

    def test_fallback_is_offered_as_nationwide(self, app_module):
        assert app_module.SKEW_SOURCE_FALLBACK.startswith("Nationwide (")

    def test_unsourced_fallback_is_explicit(self, app_module, monkeypatch):
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        _fit(app_module, skew_source=app_module.SKEW_SOURCE_FALLBACK)
        assert spy.calls[0]["use_default_skew"] is True

    def test_fitted_skew_under_station_skew_only(self, app_module):
        """skew_weighted is None there; the plots must use skew_used instead."""
        params = {"skew_station": -0.19, "skew_weighted": None, "skew_used": -0.19}
        assert app_module.fitted_skew(params) == -0.19
        assert app_module.fitted_skew({"skew_weighted": -0.1}) == -0.1

    def test_plots_do_not_read_skew_weighted_directly(self, app_module):
        """A station-skew fit crashed the peak plot with float(None)."""
        source = _source(app_module)
        assert 'params["skew_weighted"]' not in source
        assert 'params.get("skew_weighted"' not in source
        assert "['skew_weighted']" not in source

    def test_both_call_sites_pass_the_skew_choice(self, app_module):
        assert _source(app_module).count("skew_source=skew_source,") == 2

    def test_skew_choice_participates_in_the_refit_trigger(self, app_module):
        source = _source(app_module)
        start = source.index("current_ffa_inputs = (")
        block = source[start : source.index(")", start)]
        for name in ("skew_source", "apply_peak_codes", "allow_regulated"):
            assert name in block


class TestPeakCodes:
    def test_codes_and_screen_inputs_reach_run_ffa(self, app_module, monkeypatch):
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        _fit(app_module, apply_peak_codes=False, allow_regulated=True)
        call = spy.calls[0]
        expected = _coded_peaks()["qualification_code"]
        assert len(call["peak_codes"]) == len(expected)
        assert list(call["peak_codes"].dropna()) == list(expected.dropna())
        # Passed through unchanged: flowfreq >= 0.10.1 reads pd.NA as "no code".
        assert call["peak_codes"].isna().iloc[1]
        assert call["apply_peak_codes"] is False
        assert call["allow_regulated"] is True
        assert call["site_no"] == "03606500"

    def test_refit_filters_codes_with_the_flows(self, app_module, monkeypatch):
        """One year mask selects flows, years and codes, so they stay aligned."""
        peaks = _coded_peaks()
        start, end = int(peaks["water_year"].iloc[0]), int(peaks["water_year"].iloc[10])
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        _fit(app_module, start_year=start, end_year=end)
        call = spy.calls[0]
        expected = peaks.iloc[:11]
        assert list(call["water_years"]) == list(expected["water_year"])
        assert list(call["peak_flows"]) == list(expected["peak_flow_cfs"])
        assert len(call["peak_codes"]) == 11
        assert call["peak_codes"].iloc[0] == "2,7"
        assert "6" not in list(call["peak_codes"].dropna())

    def test_empty_year_range_is_an_error(self, app_module, monkeypatch):
        spy = _RunFfaSpy()
        monkeypatch.setattr(app_module, "run_ffa", spy)
        result = _fit(app_module, start_year=1800, end_year=1801)
        assert spy.calls == [] and result["error"]

    def test_real_fit_reports_codes_applied(self, app_module):
        """Unmocked: flowfreq applies the codes and returns its provenance.

        The code 6 peak makes the screen class the gage regulated, so this fit
        needs the override -- which is itself recorded.
        """
        result = _fit(app_module, allow_regulated=True)
        assert result["error"] is None, result["error"]
        params = result["parameters"]
        assert params["regional_skew_source"] == "station"
        assert params["peak_codes_applied"]  # code 7 and code 6 both acted on
        assert "n_mgbt_outliers" in params
        assert params["site_classification"]["site_no"] == "03606500"
        assert params["site_classification"]["regulation_override"] is True

    def test_real_code_6_peak_is_refused_without_the_override(self, app_module):
        """Unmocked: run_ffa raises RegulatedRecordError; the app returns it as an error."""
        result = _fit(app_module)
        assert result["error_kind"] == "regulated"
        assert "classified regulated" in result["error"]

    def test_both_call_sites_pass_the_code_and_screen_choices(self, app_module):
        # Two call sites, plus run_site_ffa's own run_ffa call.
        source = _source(app_module)
        assert source.count("apply_peak_codes=apply_peak_codes,") == 3
        assert source.count("allow_regulated=allow_regulated,") == 3


class TestRegulationScreen:
    def test_refusal_becomes_a_displayable_error(self, app_module, monkeypatch):
        from flowfreq.regulation import RegulatedRecordError

        spy = _RunFfaSpy(raises=RegulatedRecordError("USGS 01426500 is classified regulated"))
        monkeypatch.setattr(app_module, "run_ffa", spy)
        result = _fit(app_module)
        assert result["error_kind"] == "regulated"
        assert "classified regulated" in result["error"]

    def test_refusal_is_shown_with_the_override_hint(self, app_module, monkeypatch):
        shown = []

        class _St:
            def error(self, msg):
                shown.append(("error", msg))

            def info(self, msg):
                shown.append(("info", msg))

        monkeypatch.setattr(app_module, "st", _St())
        app_module.show_ffa_error(
            "01426500", app_module._ffa_error("classified regulated", kind="regulated")
        )
        assert shown[0][0] == "error" and "classified regulated" in shown[0][1]
        assert "Analyze regulated gage" in shown[1][1]

    def test_errors_display_with_the_gage_not_only_during_download(self, app_module):
        """Download-loop messages are wiped by st.rerun(); the display loop must show them."""
        source = _source(app_module)
        start = source.index("# Generate/display plots for each gage")
        assert "show_ffa_error(site_no" in source[start:]


class TestDataSource:
    def test_site_info_failure_does_not_block_the_download(self, app_module):
        """flowfreq >= 0.10.1 reads site info from the Water Data API; a failure
        there is logged and the download proceeds with the attributes unset."""
        source = _source(app_module)
        call = source.index("gage.fetch_site_info()")
        assert "try:" in source[call - 60 : call]
        assert "site_name, drainage_area = gage.site_name, gage.drainage_area" in source
        assert "fill_site_metadata" not in source

    def test_daily_download_does_not_use_legacy_por_dates(self, app_module):
        """The legacy site catalog's first daily row can be another parameter.

        For 12449500 it is water temperature, 2002-04-18 to 2002-09-29, which
        cut the daily record to 165 days. flowfreq fetches the full record
        when given no dates.
        """
        source = _source(app_module)
        assert "daily_data = gage.download_daily_flow()" in source
        assert "gage.daily_por_start" not in source

    def test_api_key_is_mentioned(self, app_module):
        assert "1,000 requests/hour" in _source(app_module)


class TestComparisonExportFiltersErrors:
    def test_failed_fits_are_left_out_of_the_comparison_export(self, app_module):
        source = " ".join(_source(app_module).split())
        block = source.split("site_results_for_export = {}")[1].split("export_comparison_csv")[0]
        assert 'not st.session_state.ffa_results[ sno ].get("error")' in block


@pytest.mark.parametrize(
    "params, page",
    [
        ({"page": "ungaged"}, "Ungaged site"),
        ({"page": "flowfrequency"}, "Flow Frequency"),
        ({"page": "gaged"}, "Flow Frequency"),  # the old name still lands
        ({"page": "gage", "site": "12358500"}, "Gage"),
        ({"page": "nope"}, None),
        ({}, None),
    ],
)
def test_requested_page(app_module, params, page):
    assert app_module.requested_page(params) == page


def _app_with(params, state=None):
    from streamlit.testing.v1 import AppTest

    path = pathlib.Path(__file__).resolve().parent.parent / "streamlit_app.py"
    at = AppTest.from_file(str(path), default_timeout=60)
    for key, value in params.items():
        at.query_params[key] = value
    for key, value in (state or {}).items():
        at.session_state[key] = value
    return at.run()


def _open(at, page="gaged", **query):
    """Run the app again on ``page``, as a ``?page=`` link would.

    Every run names its page, the Flow Frequency page included. Whether AppTest remembers
    a page switch depends on the Streamlit version: 1.63 starts every run on the default
    page, 1.67 stays on the page the last run switched to.
    """
    at.query_params.clear()
    at.query_params["page"] = page
    for key, value in query.items():
        at.query_params[key] = value
    return at.run()


def test_ungaged_param_opens_the_ungaged_page():
    at = _app_with({"page": "ungaged"})
    assert not at.exception
    assert any("Ungaged site" in h.value for h in at.header)


@pytest.mark.parametrize("site", ["<script>alert(1)</script>", "[x](https://evil.example)", "12"])
def test_gage_page_rejects_a_bad_site(site):
    at = _app_with({"page": "gage", "site": site})
    assert not at.exception
    assert not any(site in h.value for h in at.header)
    assert any("not a valid" in e.value for e in at.error)


def test_gage_param_renders_the_gage_page(monkeypatch):
    import gage_ui

    calls = []
    monkeypatch.setattr(gage_ui, "render", lambda site, curve=None: calls.append((site, curve)))
    at = _app_with({"page": "gage", "site": "12340500"})
    assert not at.exception
    assert [site for site, _ in calls] == ["12340500"]
    # The page gets the Flow Frequency page's own analysis for its in-place curve.
    curve = calls[0][1]
    assert isinstance(curve, gage_ui.CurveHooks)
    assert curve.fit.__name__ == "fit_with_defaults"
    assert curve.figure.__name__ == "frequency_figure"
    assert curve.tables.__name__ == "frequency_tables"


def test_gaged_param_prefills_the_gage_number():
    at = _app_with({"page": "gaged", "site": "12340500"})
    assert not at.exception
    assert at.text_input[0].value == "12340500"


def test_gaged_param_ticks_ffa_and_says_what_to_do():
    at = _app_with({"page": "gaged", "site": "12340500"})
    assert not at.exception
    ffa = [c for c in at.checkbox if c.label == "Enable Flood Frequency Analysis"][0]
    assert ffa.value is True
    assert any("12340500" in i.value and "Download Data" in i.value for i in at.info)


def test_map_and_gage_pages_have_their_own_titles():
    at = _app_with({"page": "ungaged"})
    assert not [t for t in at.title if "Hydrograph-erator" in t.value]


def test_bad_site_page_uses_the_back_button():
    at = _app_with({"page": "gage", "site": "12"})
    assert [b for b in at.button if "Back to the map" in b.label]


def test_ungaged_inputs_survive_a_trip_to_the_gaged_page():
    # In the session before the first run rather than typed: under Streamlit 1.63 every
    # AppTest run starts on the Flow Frequency page, which does not draw these inputs, so
    # a typed value would be dropped before the Ungaged page could keep it.
    at = _app_with({"page": "ungaged"}, state={"ungaged_lat": 46.87, "ungaged_lon": -113.99})
    assert at.number_input(key="ungaged_lat").value == 46.87
    # Streamlit drops the state of widgets a run does not draw, as on the Gaged page.
    _open(at)
    _open(at, "ungaged")
    assert not at.exception
    assert at.number_input(key="ungaged_lat").value == 46.87
    assert at.number_input(key="ungaged_lon").value == -113.99


def test_a_hand_off_with_run_starts_the_download_once(app_module):
    # The gage page's Bulletin 17C link carries run=1: the new window downloads and runs
    # the analysis on arrival, once; later reruns wait for the button as usual.
    state = {}
    assert app_module.auto_run_requested({"run": "1"}, state)
    assert not app_module.auto_run_requested({"run": "1"}, state)


def test_no_run_flag_no_automatic_download(app_module):
    assert not app_module.auto_run_requested({}, {})
    assert not app_module.auto_run_requested({"run": "yes"}, {})


def test_flow_frequency_page_defaults_to_a_log_y_axis():
    at = _app_with({})
    scale = next(r for r in at.sidebar.radio if r.label == "Y-Axis Scale")
    assert scale.value == "Log"
    scale.set_value("Per Plot").run()
    boxes = [c for c in at.sidebar.checkbox if c.label.startswith("Log: ")]
    assert len(boxes) == 5 and all(c.value for c in boxes)


def test_flow_frequency_results_show_the_stationarity_screen(app_module):
    """run_ffa's screen of the fitted peaks is drawn with the Bulletin 17C results."""
    source = " ".join(_source(app_module).split())
    block = source.split('with st.expander("Flood Frequency Results"')[0]
    assert 'gage_ui.stationarity_section(ffa_result["stationarity"])' in block


def test_describe_error_shortens_web_failures_only(app_module):
    response = requests.Response()
    response.status_code, response.reason = 503, "Service Unavailable"
    response.url = "https://api.waterdata.usgs.gov/ogcapi/v0/collections/peaks/items?x=1&y=2"
    err = requests.HTTPError("503 Server Error: for url: " + response.url, response=response)
    assert app_module.describe_error(err) == "503 Service Unavailable from api.waterdata.usgs.gov"
    assert app_module.describe_error(ValueError("no peaks")) == "no peaks"


def _gage_box(at):
    return next(t for t in at.sidebar.text_input if t.label == "USGS Gage Number")


def test_a_linked_site_survives_a_trip_to_the_ungaged_page():
    at = _app_with({"page": "gaged", "site": "12340500"})
    _open(at, "ungaged")
    _open(at)
    assert not at.exception
    assert _gage_box(at).value == "12340500"


def test_a_typed_gage_number_survives_a_trip_to_the_ungaged_page():
    at = _app_with({})
    _gage_box(at).set_value("09380000")
    at.run()
    _open(at, "ungaged")
    _open(at)
    assert not at.exception
    assert _gage_box(at).value == "09380000"


def test_a_page_link_is_redirected_to_the_pages_own_address():
    # ?page= is the older form of a link. The page's path replaces it, and parameters
    # the page does not read (here the Flow Frequency page's site and run) are dropped.
    at = _app_with({"page": "ungaged", "site": "12340500", "run": "1"})
    assert not at.exception
    assert any("Ungaged site" in h.value for h in at.header)
    assert not dict(at.query_params)


def test_pages_are_chosen_from_the_navigation_menu_not_a_radio():
    at = _app_with({})
    assert not [r for r in at.sidebar.radio if r.label == "Page"]


def test_a_gage_link_keeps_its_site_through_the_redirect(monkeypatch):
    import gage_ui

    monkeypatch.setattr(gage_ui, "render", lambda site, curve=None: None)
    at = _app_with({"page": "gage", "site": "12340500"})
    assert not at.exception
    # AppTest gives a list on some Streamlit versions and a string on others.
    assert at.query_params["site"] in ("12340500", ["12340500"])
    assert "page" not in at.query_params


def test_the_gage_page_without_a_site_shows_the_gage_last_opened(monkeypatch):
    # The browser's Back button returns to /gage without resending ?site=.
    import gage_ui

    calls = []
    monkeypatch.setattr(gage_ui, "render", lambda site, curve=None: calls.append(site))
    at = _app_with({"page": "gage", "site": "12340500"})
    _open(at, "gage")
    assert not at.exception
    assert calls == ["12340500", "12340500"]


def test_the_gage_page_without_any_site_says_so(monkeypatch):
    import gage_ui

    calls = []
    monkeypatch.setattr(gage_ui, "render", lambda site, curve=None: calls.append(site))
    at = _app_with({"page": "gage"})
    assert not at.exception
    assert not calls
    assert any("not a valid" in e.value for e in at.error)


def test_a_bad_site_is_not_replaced_by_the_gage_last_opened(monkeypatch):
    import gage_ui

    calls = []
    monkeypatch.setattr(gage_ui, "render", lambda site, curve=None: calls.append(site))
    at = _app_with({"page": "gage", "site": "12340500"})
    _open(at, "gage", site="12")
    assert calls == ["12340500"]
    assert any("not a valid" in e.value for e in at.error)


@pytest.mark.parametrize(
    "params, current, target",
    [
        (
            {"page": "ungaged", "lat": "36.1", "lon": "-88.2", "state": "TN", "site": "1"},
            "flowfrequency",
            ("ungaged", {"lat": "36.1", "lon": "-88.2", "state": "TN"}),
        ),
        # The gage page's Bulletin 17C link, should it resolve under /gage.
        (
            {"page": "flowfrequency", "site": "12340500", "run": "1"},
            "gage",
            ("flowfrequency", {"site": "12340500", "run": "1"}),
        ),
        ({"page": "gaged"}, "ungaged", ("flowfrequency", {})),  # the old name
        ({"page": "gage", "site": "12340500"}, "ungaged", ("gage", {"site": "12340500"})),
        ({"page": "gage", "site": "12340500"}, "gage", None),  # already there
        ({"page": "gaged", "site": "12340500"}, "flowfrequency", None),
        ({"page": "nope"}, "flowfrequency", None),
        ({"site": "12340500"}, "gage", None),
    ],
)
def test_link_target(app_module, params, current, target):
    assert app_module.link_target(params, current) == target


# ---------------------------------------------------------------------------
# The gage page's Bulletin 17C curve in place: the Flow Frequency page's analysis
# ---------------------------------------------------------------------------


def _plain_peaks():
    """Big Sandy's systematic record without codes (code 6 would have it refused)."""
    import pandas as pd

    peaks = _coded_peaks()
    return peaks.assign(qualification_code=pd.array([None] * len(peaks), dtype="string"))


def _published_skew(app_module, monkeypatch):
    from flowfreq.regional_skew import RegionalSkew

    rs = RegionalSkew(
        state="TN",
        skew_region="Test region",
        skew=-0.1,
        skew_mse=0.12,
        citation="A study for the test",
    )
    monkeypatch.setattr(app_module, "lookup_published_skew", lambda site_no: rs)


def test_default_fit_settings_are_the_sidebar_defaults():
    """The gage page fits with DEFAULT_FIT_SETTINGS; the Flow Frequency page's sidebar must
    start from the same values, or the two pages disagree before anyone changes a thing."""
    at = _app_with({"page": "flowfrequency", "site": "12340500"})  # FFA ticked, no run
    assert not at.exception
    import streamlit_app as app

    defaults = app.DEFAULT_FIT_SETTINGS
    skew = next(r for r in at.sidebar.radio if r.label == "Skew Source")
    boxes = {c.label: c.value for c in at.sidebar.checkbox}
    pilf = next(n for n in at.sidebar.number_input if n.label.startswith("PILF"))
    assert skew.value == defaults["skew_source"]
    assert boxes["Apply NWIS peak codes"] is defaults["apply_peak_codes"]
    assert boxes["Analyze regulated gage"] is defaults["allow_regulated"]
    assert pilf.value == defaults["pilf_override"]
    shown = [lbl for lbl in ("Station Skew", "Weighted Skew", "Regional Skew") if boxes[lbl]]
    assert tuple(shown) == app.DEFAULT_SKEW_LABELS


def test_fit_with_defaults_is_run_site_ffa_with_the_defaults(app_module, monkeypatch):
    seen = []
    monkeypatch.setattr(
        app_module, "run_site_ffa", lambda site_no, peaks, **kw: seen.append(kw) or {}
    )
    app_module.fit_with_defaults("03606500", _plain_peaks())
    assert seen == [app_module.DEFAULT_FIT_SETTINGS]


def test_fit_gage_with_defaults_downloads_then_fits_as_the_gage_page_does(app_module, monkeypatch):
    import gage_ui

    peaks, seen = _plain_peaks(), []
    monkeypatch.setattr(gage_ui, "load_peaks", lambda site_no: {"peaks": peaks})
    monkeypatch.setattr(
        gage_ui,
        "fit_curve",
        lambda site_no, frame, hooks: seen.append((site_no, frame, hooks)) or {"error": None},
    )
    assert app_module.fit_gage_with_defaults("03606500") == {"error": None}
    assert seen == [("03606500", peaks, app_module.GAGE_PAGE_CURVE)]


def test_fit_gage_with_defaults_reports_a_failed_download_as_a_failed_fit(app_module, monkeypatch):
    import gage_ui

    monkeypatch.setattr(gage_ui, "load_peaks", lambda site_no: {"error": "No peaks just now."})
    monkeypatch.setattr(gage_ui, "fit_curve", lambda *a: pytest.fail("fitted without peaks"))
    result = app_module.fit_gage_with_defaults("03606500")
    assert result["error"] == "No peaks just now." and result["error_kind"] == "download"
    assert result["quantile_df"].empty


def test_fit_with_defaults_matches_the_flow_frequency_page_fit(app_module, monkeypatch):
    """Unmocked EMA: the gage page's fit is the Flow Frequency page's default fit."""
    _published_skew(app_module, monkeypatch)
    ours = app_module.fit_with_defaults("03606500", _plain_peaks())
    theirs = app_module.run_site_ffa(
        "03606500",
        _plain_peaks(),
        skew_source=app_module.SKEW_SOURCE_PUBLISHED,
        regional_skew=None,
        regional_skew_se=None,
        pilf_override=0.0,
        apply_peak_codes=True,
        allow_regulated=False,
    )
    assert ours["error"] is None, ours["error"]
    assert ours["parameters"]["regional_skew"] == pytest.approx(-0.1)
    assert ours["quantile_df"].equals(theirs["quantile_df"])


def test_frequency_figure_and_tables_from_a_real_fit(app_module, monkeypatch):
    import matplotlib.pyplot as plt

    _published_skew(app_module, monkeypatch)
    result = app_module.fit_with_defaults("03606500", _plain_peaks())
    fig = app_module.frequency_figure(result, "03606500", "Big Sandy")
    ax = fig.axes[0]
    assert "Exceedance Probability" in ax.get_xlabel()
    labels = [h.get_label() for h in ax.get_lines()] + [c.get_label() for c in ax.collections]
    assert "Observed Annual Peaks" in labels
    plt.close(fig)
    tables = app_module.frequency_tables(result)
    assert [h for h, _ in tables] == [
        "**Frequency Table — Weighted Skew** (Return intervals 1.5–500 years)"
    ]
    assert "Upper 90% CI" in tables[0][1].columns


def test_frequency_tables_fall_back_to_the_fit_table(app_module, monkeypatch):
    _published_skew(app_module, monkeypatch)
    result = app_module.fit_with_defaults("03606500", _plain_peaks())
    [(heading, table)] = app_module.frequency_tables(result, skew_labels=())
    assert heading.startswith("**Frequency Table** ")
    assert len(table) == len(result["quantile_df"])


def test_gage_page_regulation_refusal_points_to_the_flow_frequency_page(app_module, monkeypatch):
    shown = []

    class _St:
        def error(self, msg):
            shown.append(("error", msg))

        def info(self, msg):
            shown.append(("info", msg))

    monkeypatch.setattr(app_module, "st", _St())
    app_module.GAGE_PAGE_CURVE.show_error(
        "01426500", app_module._ffa_error("classified regulated", kind="regulated")
    )
    # The Flow Frequency page's own message, then a hint that fits a page with no sidebar.
    assert shown[0] == (
        "error",
        "Flood frequency analysis refused for USGS 01426500: classified regulated",
    )
    assert "Flow Frequency page" in shown[1][1] and "Analyze regulated gage" in shown[1][1]


def test_flow_frequency_page_draws_through_the_shared_helpers(app_module):
    source = _source(app_module)
    assert source.count("plot_frequency_curve(") == 1  # inside frequency_figure only
    assert source.count("frequency_figure(") == 3  # its def, the display, the export
    assert source.count("frequency_tables(ffa_result, selected_skew_labels)") == 1


def _gage_curve_page():
    import gage_ui as page

    page.render("03606500", curve=page._TEST_HOOKS)


def _gage_page_with_real_curve(app_module, monkeypatch, peaks):
    """The gage page with the app's own hooks: real run_site_ffa and plot, offline (the
    loaders and the published-skew lookup are stand-ins)."""
    from streamlit.testing.v1 import AppTest

    import gage_ui

    _published_skew(app_module, monkeypatch)
    info = {"site_no": "03606500", "name": "Big Sandy River at Bruceton, TN"}
    daily = _one_year_daily()
    monkeypatch.setattr(gage_ui, "_TEST_HOOKS", app_module.GAGE_PAGE_CURVE, raising=False)
    monkeypatch.setattr(gage_ui, "load_site", lambda site: {"info": info})
    monkeypatch.setattr(gage_ui, "load_peaks", lambda site: {"peaks": peaks})
    monkeypatch.setattr(gage_ui, "load_daily", lambda site: {"daily": daily})
    gage_ui.clear_caches()
    at = AppTest.from_function(_gage_curve_page, default_timeout=60).run()
    next(b for b in at.button if b.label == "Draw the Bulletin 17C curve").click()
    return at.run()


def _one_year_daily():
    import pandas as pd

    days = pd.date_range("2000-10-01", "2001-09-30", freq="D", name="date")
    return pd.DataFrame({"flow_cfs": 100.0}, index=days)


def test_gage_page_draws_the_real_curve_in_place(app_module, monkeypatch):
    import pandas as pd

    from tests.fixtures.big_sandy import SYSTEMATIC_PEAKS

    years = sorted(SYSTEMATIC_PEAKS)
    peaks = _plain_peaks().assign(
        peak_date=pd.to_datetime([f"{y}-03-01" for y in years]),
    )
    at = _gage_page_with_real_curve(app_module, monkeypatch, peaks)
    assert not at.exception
    assert not at.error
    assert at.get("image")
    # The three downloads the page used to promise: the daily record, the peaks, the curve.
    labels = [b.proto.label for b in at.get("download_button")]
    assert {"Daily values (CSV)", "Annual peaks (CSV)", "Fitted curve (CSV)"} <= set(labels)
    assert not any(e.label == "Coming to this page" for e in at.expander)
    assert any("Weighted Skew" in m.value for m in at.markdown)


def test_gage_page_shows_the_regulation_refusal(app_module, monkeypatch):
    import pandas as pd

    from tests.fixtures.big_sandy import SYSTEMATIC_PEAKS

    years = sorted(SYSTEMATIC_PEAKS)
    peaks = _coded_peaks().assign(  # its last peak carries code 6
        peak_date=pd.to_datetime([f"{y}-03-01" for y in years]),
    )
    at = _gage_page_with_real_curve(app_module, monkeypatch, peaks)
    assert not at.exception
    assert any(
        e.value.startswith("Flood frequency analysis refused for USGS 03606500:") for e in at.error
    )
    assert any("Analyze regulated gage" in i.value for i in at.info)
    assert not at.get("image")
