"""
Streamlit app for USGS Daily Flow Hydrograph Generator

Run with: streamlit run streamlit_app.py
"""

import io
import logging
import os
import re
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Mapping, MutableMapping, Optional, Sequence, Tuple

import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests
import streamlit as st
from scipy import stats

matplotlib.use("Agg")  # Use non-interactive backend

# Import flowfreq
from flowfreq import Hydrograph, __version__
from flowfreq.freq_plot import plot_frequency_curve, plot_peak_flows_with_thresholds
from flowfreq.regional_skew import RegionalSkew, RegionalSkewUnavailable, regional_skew_for_site
from flowfreq.regulation import RegulatedRecordError
from flowfreq.usgs import USGSgage
from flowfreq.waterdata import API_KEY_ENV, set_api_key
from flowfreq.workflow import (
    B17C_DEFAULT_SKEW,
    B17C_DEFAULT_SKEW_SE,
    SKEW_OPTIONS,
    build_skew_curves_dict,
    compute_skew_tables,
    run_ffa,
)

import app_nav
import gage_ui
import ungaged_ui
from ffa_export import export_comparison_csv, export_ffa_to_zip
from ffa_runner import format_parameters_df, format_quantile_df, skew_source_label

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Skew source and the per-site fit. Module-level functions rather than inline
# script, so both run_ffa call sites (download and year-range refit) share one
# path, and so tests can drive them without a Streamlit session.
# ---------------------------------------------------------------------------

SKEW_SOURCE_PUBLISHED = "Published regional study"
SKEW_SOURCE_STATION = "Station skew only"
SKEW_SOURCE_CUSTOM = "Custom value"
SKEW_SOURCE_FALLBACK = f"Nationwide ({B17C_DEFAULT_SKEW})"
SKEW_SOURCE_CHOICES = (
    SKEW_SOURCE_PUBLISHED,
    SKEW_SOURCE_STATION,
    SKEW_SOURCE_CUSTOM,
    SKEW_SOURCE_FALLBACK,
)


@st.cache_data(show_spinner=False, ttl=24 * 3600)
def lookup_published_skew(site_no: str) -> RegionalSkew:
    """Published regional skew for a gage, cached per site.

    Parameters
    ----------
    site_no : str
        USGS site number.

    Returns
    -------
    RegionalSkew

    Raises
    ------
    RegionalSkewUnavailable
        No verified study covers the gage. Exceptions are not cached.
    requests.RequestException
        The Water Data lookup failed.
    """
    return regional_skew_for_site(site_no)


def resolve_skew_choice(
    site_no: str,
    skew_source: str,
    regional_skew: Optional[float],
    regional_skew_se: Optional[float],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Turn the sidebar's skew choice into run_ffa keyword arguments.

    Parameters
    ----------
    site_no : str
        USGS site number, for the published-study lookup.
    skew_source : str
        One of :data:`SKEW_SOURCE_CHOICES`.
    regional_skew, regional_skew_se : float or None
        The custom value and its standard error; used only for
        :data:`SKEW_SOURCE_CUSTOM`.

    Returns
    -------
    tuple of dict
        ``(run_ffa kwargs, provenance)``. Provenance has ``label``, ``note``
        (short), ``citation``, ``advisory``, ``skew`` and ``skew_mse``.

    Raises
    ------
    RegionalSkewUnavailable, requests.RequestException
        From the published-study lookup. Deliberately not caught here: a gage
        no study covers must not quietly get some other skew.
    ValueError
        An unknown ``skew_source``.
    """
    info: Dict[str, Any] = {
        "label": skew_source,
        "note": "",
        "citation": "",
        "advisory": "",
        "skew": None,
        "skew_mse": None,
    }
    if skew_source == SKEW_SOURCE_PUBLISHED:
        rs = lookup_published_skew(site_no)
        # A Plate I value (MT, ND, SD, WY) is a map reading, not a regional study.
        plate_i = rs.skew_region.startswith("Bulletin 17B Plate I")
        info.update(
            note=f"{rs.state} {rs.skew_region}" + ("" if plate_i else " study"),
            citation=rs.citation,
            advisory=rs.advisory,
            skew=rs.skew,
            skew_mse=rs.skew_mse,
        )
        return {"regional_skew": rs.skew, "regional_skew_se": float(np.sqrt(rs.skew_mse))}, info
    if skew_source == SKEW_SOURCE_STATION:
        return {"station_skew_only": True}, info
    if skew_source == SKEW_SOURCE_CUSTOM:
        se = float(regional_skew_se) if regional_skew_se is not None else None
        info.update(
            note="custom value",
            citation="Custom value entered in the app",
            skew=regional_skew,
            skew_mse=se**2 if se is not None else None,
        )
        return {"regional_skew": regional_skew, "regional_skew_se": se}, info
    if skew_source == SKEW_SOURCE_FALLBACK:
        info.update(
            citation="No located source; not a Bulletin 17C value",
            skew=B17C_DEFAULT_SKEW,
            skew_mse=B17C_DEFAULT_SKEW_SE**2,
        )
        return {"use_default_skew": True}, info
    raise ValueError(f"Unknown skew source {skew_source!r}")


def fitted_skew(params: Dict[str, Any]) -> float:
    """The skew the fit actually used.

    ``skew_weighted`` is None under station skew only, so it cannot stand in
    for the fitted skew; ``skew_used`` is set whichever source was chosen.
    """
    for key in ("skew_used", "skew_weighted", "skew_station"):
        value = params.get(key)
        if value is not None:
            return float(value)
    return 0.0


def _ffa_error(message: str, kind: str = "fit") -> Dict[str, Any]:
    """A run_ffa-shaped result carrying only an error.

    ``error_kind`` is ``"skew"``, ``"regulated"``, ``"fit"`` or ``"download"`` (the
    peaks never arrived), so the display can say what the user can do about it.
    """
    return {
        "b17c": None,
        "converged": False,
        "method": None,
        "parameters": {},
        "quantile_df": pd.DataFrame(),
        "error": message,
        "error_kind": kind,
    }


def run_site_ffa(
    site_no: str,
    peak_df: pd.DataFrame,
    *,
    skew_source: str,
    regional_skew: Optional[float],
    regional_skew_se: Optional[float],
    pilf_override: float,
    apply_peak_codes: bool,
    allow_regulated: bool,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
) -> Dict[str, Any]:
    """Fit one gage from the sidebar's choices. Never raises.

    Parameters
    ----------
    site_no : str
        USGS site number; passed to run_ffa so the regulation screen runs.
    peak_df : pd.DataFrame
        ``download_peak_flow`` output: ``water_year``, ``peak_flow_cfs`` and
        ``qualification_code``.
    skew_source, regional_skew, regional_skew_se
        See :func:`resolve_skew_choice`.
    pilf_override : float
        PILF threshold override in cfs; 0 lets MGBT choose.
    apply_peak_codes, allow_regulated : bool
        Passed through to run_ffa.
    start_year, end_year : int, optional
        Water-year window. One mask selects the flows, the years and the
        codes, so the three stay aligned.

    Returns
    -------
    dict
        run_ffa's result, plus ``skew_info`` (see :func:`resolve_skew_choice`)
        and ``error_kind`` when ``error`` is set. On success
        ``parameters["skew_note"]`` and ``parameters["skew_citation"]`` record
        the study behind the skew for the tables and the export.
    """
    if start_year is not None and end_year is not None:
        mask = (peak_df["water_year"] >= start_year) & (peak_df["water_year"] <= end_year)
        peak_df = peak_df.loc[mask]
    peak_df = peak_df.reset_index(drop=True)
    if len(peak_df) == 0:
        return _ffa_error(f"No peaks for USGS {site_no} in the selected year range.")

    try:
        skew_kwargs, skew_info = resolve_skew_choice(
            site_no, skew_source, regional_skew, regional_skew_se
        )
    except RegionalSkewUnavailable as e:
        return _ffa_error(
            f"No published regional skew for USGS {site_no}: {e} Choose "
            f"'{SKEW_SOURCE_STATION}', or '{SKEW_SOURCE_CUSTOM}' with a value from a study "
            "that covers this gage.",
            kind="skew",
        )
    except requests.RequestException as e:
        return _ffa_error(
            f"Regional skew lookup failed for USGS {site_no}: {ungaged_ui.network_message(e)}",
            kind="skew",
        )

    # flowfreq >= 0.10.1 reads None, NaN, pd.NA and "" alike as "no code".
    peak_codes = peak_df["qualification_code"] if "qualification_code" in peak_df else None
    try:
        result = run_ffa(
            peak_flows=peak_df["peak_flow_cfs"].values,
            water_years=peak_df["water_year"].values.astype(int),
            low_outlier_threshold_override=pilf_override or None,
            peak_codes=peak_codes,
            apply_peak_codes=apply_peak_codes,
            site_no=site_no,
            allow_regulated=allow_regulated,
            **skew_kwargs,
        )
    except RegulatedRecordError as e:
        return _ffa_error(str(e), kind="regulated")
    except ValueError as e:
        # run_ffa raises, rather than returns, calling errors: a skew choice it
        # rejects, or peak codes it cannot combine with the other inputs.
        return _ffa_error(str(e))

    result["skew_info"] = skew_info
    if result.get("error"):
        result["error_kind"] = "fit"
    else:
        result["parameters"]["skew_note"] = skew_info["note"]
        result["parameters"]["skew_citation"] = skew_info["citation"]
    return result


#: The Flow Frequency page's fit before any sidebar choice is changed: a published regional
#: skew, peak codes applied, regulated gages refused, MGBT picking the low-outlier
#: threshold, the whole record. The sidebar's widgets start from these values, and the
#: gage page draws its curve with them (:func:`fit_with_defaults`), so the two pages give
#: the same answer for a site until the user changes a setting here.
DEFAULT_FIT_SETTINGS: Dict[str, Any] = {
    "skew_source": SKEW_SOURCE_PUBLISHED,
    "regional_skew": None,
    "regional_skew_se": None,
    "pilf_override": 0.0,
    "apply_peak_codes": True,
    "allow_regulated": False,
}

#: The skew curves the frequency plot and tables show by default (the sidebar's
#: "Skew Options" boxes start with only Weighted Skew ticked).
DEFAULT_SKEW_LABELS: Tuple[str, ...] = ("Weighted Skew",)


def fit_with_defaults(site_no: str, peak_df: pd.DataFrame) -> Dict[str, Any]:
    """:func:`run_site_ffa` with :data:`DEFAULT_FIT_SETTINGS`: the gage page's fit.

    Never raises, as :func:`run_site_ffa`.
    """
    return run_site_ffa(site_no, peak_df, **DEFAULT_FIT_SETTINGS)


def fit_gage_with_defaults(site_no: str) -> Dict[str, Any]:
    """A gage's peaks, downloaded and fitted as the gage page does: the ungaged page's
    overlay. Both steps are the gage page's cached ones.

    Never raises; a failed download comes back under ``error`` as a failed fit does.
    """
    loaded = gage_ui.load_peaks(site_no)
    if "error" in loaded:
        return _ffa_error(loaded["error"], kind="download")
    return gage_ui.fit_curve(site_no, loaded["peaks"], GAGE_PAGE_CURVE)


def frequency_figure(
    ffa_result: Dict[str, Any],
    site_no: str,
    site_name: str,
    *,
    skew_labels: Sequence[str] = DEFAULT_SKEW_LABELS,
    yscale: str = "log",
    max_flow_label: Optional[Dict[str, Any]] = None,
) -> plt.Figure:
    """The library's frequency-curve figure for a successful fit.

    The fitted LP3 curve with its 90% confidence limits and the annual peaks at their
    plotting positions on an AEP axis (:func:`flowfreq.freq_plot.plot_frequency_curve`),
    one curve per skew label. Shared by the Flow Frequency page (display and export) and
    the gage page.
    """
    skew_curves = build_skew_curves_dict(ffa_result, list(skew_labels)) or None
    return plot_frequency_curve(
        ffa_result["b17c"],
        site_name=site_name,
        site_no=site_no,
        skew_curves=skew_curves,
        yscale=yscale,
        max_flow_label=max_flow_label,
    )


def frequency_tables(
    ffa_result: Dict[str, Any], skew_labels: Sequence[str] = DEFAULT_SKEW_LABELS
) -> List[Tuple[str, pd.DataFrame]]:
    """The frequency tables for a successful fit, formatted, with their headings.

    One per skew label (:func:`flowfreq.workflow.compute_skew_tables`), or the fit's own
    quantile table when no label applies. Shared by the Flow Frequency page and the gage
    page.

    Returns
    -------
    list of (str, pandas.DataFrame)
        Markdown heading and the table from :func:`ffa_runner.format_quantile_df`.
    """
    tables = compute_skew_tables(ffa_result, list(skew_labels))
    if tables:
        return [
            (
                f"**Frequency Table — {label}** (Return intervals 1.5–500 years)",
                format_quantile_df(tbl),
            )
            for label, tbl in tables.items()
        ]
    return [
        (
            "**Frequency Table** (Return intervals 1.5–500 years)",
            format_quantile_df(ffa_result["quantile_df"]),
        )
    ]


def describe_error(exc: Exception) -> str:
    """An exception for the page: web failures as one line naming the service."""
    if isinstance(exc, requests.RequestException):
        return ungaged_ui.network_message(exc)
    return str(exc)


#: What to do about a regulation refusal on the Flow Frequency page.
REGULATED_HINT = (
    "To fit it anyway, tick **Analyze regulated gage** under Flood "
    "Frequency Analysis in the sidebar, then click Update Plots (or download again)."
)
#: The same, from the gage page, which has no sidebar settings of its own.
REGULATED_HINT_GAGE_PAGE = (
    "To fit it anyway, open it on the Flow Frequency page (**Open in Bulletin 17C** "
    "below), tick **Analyze regulated gage** under Flood Frequency Analysis in the "
    "sidebar there, then click Update Plots."
)


def show_ffa_error(
    site_no: str, ffa_result: Dict[str, Any], regulated_hint: str = REGULATED_HINT
) -> None:
    """Show a failed or refused fit, with what the user can do about it.

    ``regulated_hint`` says how to fit a refused regulated gage anyway, from the page
    showing the error.
    """
    message = ffa_result.get("error")
    if not message:
        return
    kind = ffa_result.get("error_kind", "fit")
    if kind == "regulated":
        st.error(f"Flood frequency analysis refused for USGS {site_no}: {message}")
        st.info(regulated_hint)
    elif kind == "skew":
        st.error(f"Flood frequency analysis not run for USGS {site_no}: {message}")
    else:
        st.error(f"Flood frequency analysis failed for USGS {site_no}: {message}")


def show_fit_provenance(ffa_result: Dict[str, Any]) -> None:
    """Skew source, peak codes applied and regulation screen for a fitted gage."""
    params = ffa_result.get("parameters", {})
    info = ffa_result.get("skew_info") or {}
    source = params.get("regional_skew_source")
    st.markdown("**Skew Source**")
    if source == "station":
        st.write("Station skew only -- no regional weighting.")
    elif source == "default":
        st.warning(
            f"Nationwide skew {B17C_DEFAULT_SKEW} (SE {B17C_DEFAULT_SKEW_SE}), which has no "
            "located source. "
            "It has no located source and is not a Bulletin 17C value."
        )
    else:
        skew, mse = info.get("skew"), info.get("skew_mse")
        value = f"{skew:.3f} (MSE {mse:.4f})" if skew is not None and mse else "n/a"
        st.write(f"{info.get('label', 'Regional skew')}: {value}")
        if info.get("citation"):
            st.caption(info["citation"])
        if info.get("advisory"):
            st.warning(info["advisory"])
    st.caption(f"flowfreq regional_skew_source: `{source}`")

    codes = params.get("peak_codes_applied")
    st.markdown("**NWIS Peak Codes Applied**")
    if codes:
        st.write(", ".join(f"code {c}: {n} peak(s)" for c, n in codes.items()))
    elif codes is None:
        st.write("n/a")
    else:
        st.write("None changed the fit.")

    site_class = params.get("site_classification")
    if site_class:
        st.markdown("**Regulation Screen**")
        line = f"Class: {site_class.get('site_class', 'unknown')}"
        if site_class.get("regulation_override"):
            st.warning(f"{line} -- fitted anyway (regulated-gage override).")
        else:
            st.write(line)
        for reason in site_class.get("basis") or []:
            st.caption(reason)


def _configure_api_key() -> None:
    """Pass a Water Data API key from Streamlit secrets to flowfreq, if one is set.

    flowfreq reads ``USGS_API_KEY`` from the environment itself; this covers
    Streamlit Community Cloud, where a key lives in the app's secrets.
    """
    if os.environ.get(API_KEY_ENV):
        return
    try:
        key = st.secrets.get(API_KEY_ENV)
    except Exception:  # no secrets.toml at all raises rather than returning None
        return
    if key:
        set_api_key(str(key))


_configure_api_key()


st.set_page_config(
    page_title="USGS Hydrograph-erator",
    page_icon=":ocean:",
    layout="wide",
)

PAGE_GAGED = "Flow Frequency"
PAGE_UNGAGED = "Ungaged site"
PAGE_GAGE = "Gage"
# ?page=gaged is the Flow Frequency page's old name, kept so older links still land.
_PAGE_PARAMS = {
    "flowfrequency": PAGE_GAGED,
    "gaged": PAGE_GAGED,
    "ungaged": PAGE_UNGAGED,
    "gage": PAGE_GAGE,
}
_SITE_RE = re.compile(r"\d{8,15}")


def requested_page(params: Mapping[str, str]) -> Optional[str]:
    """The page a ``?page=`` query parameter asks for, or ``None``.

    Each page has its own URL path, which is the normal navigation; the parameter is the
    older form of a link to a page, still honoured. ``gage`` takes ``&site=NNNNNNNN``.
    """
    return _PAGE_PARAMS.get(params.get("page", ""))


def auto_run_requested(params: Mapping[str, str], state: MutableMapping[str, Any]) -> bool:
    """Whether to press Download Data on the user's behalf: once per session, for a link
    carrying ``run=1`` (the gage page's Bulletin 17C link).

    Parameters
    ----------
    params : mapping
        The query parameters.
    state : mutable mapping
        Session state; remembers that the run happened, so later reruns wait for the button.
    """
    if params.get("run") != "1" or state.get("_auto_ran"):
        return False
    state["_auto_ran"] = True
    return True


requested = requested_page(st.query_params)
# A site number from the URL (?site=), checked before it reaches any page or markdown.
linked_site = st.query_params.get("site", "")
linked_site = linked_site if _SITE_RE.fullmatch(linked_site) else ""

#: The Flow Frequency page's fit, figure, tables and error display, handed to the gage
#: page so that its in-place curve is this page's analysis, not a second one.
GAGE_PAGE_CURVE = gage_ui.CurveHooks(
    fit=fit_with_defaults,
    figure=frequency_figure,
    tables=frequency_tables,
    show_error=lambda site_no, result: show_ffa_error(
        site_no, result, regulated_hint=REGULATED_HINT_GAGE_PAGE
    ),
)

#: Page title to the name a link gives it, and the query parameters each page reads.
_PAGE_NAME = {PAGE_GAGED: "flowfrequency", PAGE_UNGAGED: "ungaged", PAGE_GAGE: "gage"}
_LINK_PARAMS = {
    "flowfrequency": ("site", "run"),
    "ungaged": ungaged_ui.LINK_PARAMS,
    "gage": ("site",),
}


def link_target(params: Mapping[str, str], current: str) -> Optional[Tuple[str, Dict[str, str]]]:
    """Where a ``?page=`` link leads, when that is not the page being shown.

    Pages have their own URL paths now; ``?page=`` is the older form, which shared links
    and bookmarks still carry. Such a link is redirected to the page's own path.

    Parameters
    ----------
    params : mapping
        The query parameters.
    current : str
        Name of the page the URL's path selects (see :data:`app_nav.PAGE_NAMES`).

    Returns
    -------
    tuple of (str, dict) or None
        The page's name and the query parameters to carry over to it; ``None`` when
        the link names no page, or the current one.
    """
    wanted = requested_page(params)
    name = _PAGE_NAME.get(wanted or "")
    if name is None or name == current:
        return None
    return name, {key: params[key] for key in _LINK_PARAMS[name] if key in params}


def _flow_frequency_page() -> None:
    """The Flow Frequency page is the rest of this script, below the page router."""


def _ungaged_page() -> None:
    ungaged_ui.render(gage_fit=fit_gage_with_defaults)
    st.sidebar.markdown("---")
    st.sidebar.markdown(f"**flowfreq** v{__version__}")


def _gage_page() -> None:
    # The site comes from the URL. Without one -- the browser's Back button returns to
    # this page without resending the query -- show the gage this session last opened.
    if "site" in st.query_params:
        site = linked_site
    else:
        site = st.session_state.get("_gage_site", "")
    if site:
        st.session_state["_gage_site"] = site
        gage_ui.render(site, curve=GAGE_PAGE_CURVE)
    else:
        gage_ui.back_button()
        st.error("That is not a valid USGS site number (8 to 15 digits).")
    st.sidebar.markdown(f"**flowfreq** v{__version__}")


# The gage page is reached from a gage on the map or a link, never from the menu.
_PAGES = {
    "flowfrequency": st.Page(_flow_frequency_page, title=PAGE_GAGED, default=True),
    "ungaged": st.Page(_ungaged_page, title=PAGE_UNGAGED, url_path="ungaged"),
    "gage": st.Page(_gage_page, title=PAGE_GAGE, url_path="gage", visibility="hidden"),
}
app_nav.register(_PAGES)
_shown = st.navigation(list(_PAGES.values()))
# By identity: a page has no title when the script is imported outside Streamlit.
current_page = next((name for name, page in _PAGES.items() if page is _shown), "flowfrequency")
_target = link_target(st.query_params, current_page)
if _target is not None:
    st.switch_page(_PAGES[_target[0]], query_params=_target[1] or None)
_shown.run()
if current_page != "flowfrequency":
    st.stop()

# The Flow Frequency page. The map and gage pages above carry their own headers.
st.title("USGS Hydrograph-erator")
st.markdown(
    "Generate daily flow plots for USGS gages using [flowfreq](https://github.com/pinhead001/flowfreq)"
)
# Arrived from a gage page's "Open in Bulletin 17C" button.
handed_off = bool(linked_site)
# With run=1 the link also asks for the download and analysis to start on arrival.
auto_run = handed_off and auto_run_requested(st.query_params, st.session_state)
if auto_run:
    st.info(f"Downloading site {linked_site} and running Bulletin 17C.")
elif handed_off and not st.session_state.get("_auto_ran"):
    st.info(
        f"Site {linked_site} is filled in and flood frequency analysis is ticked. Press "
        "**Download Data** in the sidebar to run Bulletin 17C."
    )

# Sidebar inputs
st.sidebar.header("Input Parameters")

# Gage input - single or multiple
input_mode = st.sidebar.radio("Input Mode", ["Single Gage", "Multiple Gages"])

if input_mode == "Single Gage":
    # A gage page's "Run Bulletin 17C" link arrives as ?page=flowfrequency&site=NNNNNNNN.
    # The number is kept outside the widget: Streamlit drops the state of widgets a run
    # does not draw, so a trip to the Ungaged page would reset it.
    if handed_off and st.session_state.get("_gage_link") != linked_site:
        st.session_state["_gage_link"] = st.session_state["_gage_number"] = linked_site
    st.session_state.setdefault("_gage_number", "12358500")
    st.session_state["gage_number"] = st.session_state["_gage_number"]
    gage_input = st.sidebar.text_input(
        "USGS Gage Number",
        key="gage_number",
        on_change=lambda: st.session_state.update(_gage_number=st.session_state["gage_number"]),
    )
    gage_list = [gage_input.strip()] if gage_input else []
else:
    gage_input = st.sidebar.text_area(
        "USGS Gage Numbers (one per line or comma-separated)",
        value="12358500\n12449500",
        height=100,
    )
    # Parse input
    gage_list = [g.strip() for g in gage_input.replace(",", "\n").split("\n") if g.strip()]

st.sidebar.markdown(f"**{len(gage_list)} gage(s) selected**")

# Plot options
st.sidebar.header("Plot Options")
show_timeseries = st.sidebar.checkbox("Daily Time Series", value=True)
show_summary = st.sidebar.checkbox("Summary Hydrograph", value=True)
show_fdc = st.sidebar.checkbox("Flow Duration Curve", value=True)

# Y-axis scale options
# Log by default: daily flows and flood quantiles both span orders of magnitude.
scale_mode = st.sidebar.radio(
    "Y-Axis Scale", ["Linear", "Log", "Per Plot"], index=1, horizontal=True
)

if scale_mode == "Per Plot":
    st.sidebar.markdown("**Scale per plot:**")
    yscale_timeseries = (
        "log" if st.sidebar.checkbox("Log: Daily Time Series", value=True) else "linear"
    )
    yscale_summary = (
        "log" if st.sidebar.checkbox("Log: Summary Hydrograph", value=True) else "linear"
    )
    yscale_fdc = "log" if st.sidebar.checkbox("Log: Flow Duration Curve", value=True) else "linear"
    yscale_freq = (
        "log" if st.sidebar.checkbox("Log: Flood Frequency Curve", value=True) else "linear"
    )
    yscale_peak = (
        "log" if st.sidebar.checkbox("Log: Peak Flow Time Series", value=True) else "linear"
    )
else:
    yscale_timeseries = yscale_summary = yscale_fdc = yscale_freq = yscale_peak = scale_mode.lower()

# Date Range Filters (shown when data is loaded)
# Initialize defaults
plot_start = None
plot_end = None
peak_start_year = None
peak_end_year = None

# Create placeholder for date range controls (will be populated after data loads)
date_range_container = st.sidebar.container()

# Flood Frequency Analysis section
st.sidebar.markdown("---")
st.sidebar.subheader("Flood Frequency Analysis")
enable_ffa = st.sidebar.checkbox("Enable Flood Frequency Analysis", value=handed_off)
if enable_ffa:
    skew_source = st.sidebar.radio(
        "Skew Source",
        SKEW_SOURCE_CHOICES,
        index=SKEW_SOURCE_CHOICES.index(DEFAULT_FIT_SETTINGS["skew_source"]),
        help=(
            "Bulletin 17C weights the station skew with a regional skew from a published "
            "study and gives no national default. 'Published regional study' looks the "
            "gage up in flowfreq's table of verified studies; where none covers it, the "
            "fit stops and says so rather than substituting a number."
        ),
    )
    if skew_source == SKEW_SOURCE_CUSTOM:
        regional_skew = st.sidebar.number_input(
            "Regional Skew",
            value=0.0,
            step=0.001,
            format="%.3f",
            help="Generalized skew from a regional skew study that covers this gage.",
        )
        regional_skew_se = st.sidebar.number_input(
            "Regional Skew SE",
            min_value=0.01,
            value=0.40,
            step=0.01,
            format="%.2f",
            help="Standard error of that regional skew (the square root of its MSE).",
        )
    else:
        regional_skew = None
        regional_skew_se = None
    if skew_source == SKEW_SOURCE_FALLBACK:
        st.sidebar.warning(
            f"{B17C_DEFAULT_SKEW} (SE {B17C_DEFAULT_SKEW_SE}) has no located source and is "
            "not a Bulletin 17C value. Use it only for comparison with old runs."
        )
    apply_peak_codes = st.sidebar.checkbox(
        "Apply NWIS peak codes",
        value=DEFAULT_FIT_SETTINGS["apply_peak_codes"],
        help=(
            "Treat qualification codes as peakfq does: code 7 peaks are historic, "
            "3/O/6/C peaks are removed. Untick to fit every peak as an exact value."
        ),
    )
    allow_regulated = st.sidebar.checkbox(
        "Analyze regulated gage",
        value=DEFAULT_FIT_SETTINGS["allow_regulated"],
        help=(
            "Gages classed regulated (GAGES-II dam storage, or peak code 6) are refused: "
            "Bulletin 17C assumes unregulated flows. Tick to fit one anyway; the override "
            "is recorded in the results and the export."
        ),
    )
    show_freq_curve = st.sidebar.checkbox("Frequency Curve", value=True)
    if show_freq_curve:
        label_max_on_freq = st.sidebar.checkbox("Label Max Flow on Curve", value=False)
    else:
        label_max_on_freq = False
    show_peak_timeseries = st.sidebar.checkbox("Peak Flow Time Series", value=True)
    if show_peak_timeseries:
        quantile_options = [1.5, 2, 5, 10, 25, 50, 100, 200, 500]
        show_quantile_lines = st.sidebar.multiselect(
            "Show Return Period Lines",
            options=quantile_options,
            default=[1.5, 25, 100],
            help="Horizontal lines showing flood frequency quantiles",
        )
        show_max_ri = st.sidebar.checkbox("Show Max Peak RI Estimate", value=False)
    else:
        show_quantile_lines = []
        show_max_ri = False
    st.sidebar.markdown("**Skew Options**")
    skew_station_on = st.sidebar.checkbox(
        "Station Skew", value="Station Skew" in DEFAULT_SKEW_LABELS
    )
    skew_weighted_on = st.sidebar.checkbox(
        "Weighted Skew", value="Weighted Skew" in DEFAULT_SKEW_LABELS
    )
    skew_regional_on = st.sidebar.checkbox(
        "Regional Skew", value="Regional Skew" in DEFAULT_SKEW_LABELS
    )
    st.sidebar.markdown("**Low Outliers (PILFs)**")
    pilf_override = st.sidebar.number_input(
        "PILF Threshold Override (cfs)",
        min_value=0.0,
        value=DEFAULT_FIT_SETTINGS["pilf_override"],
        step=100.0,
        format="%.0f",
        help=(
            "Leave at 0 to let the Multiple Grubbs-Beck Test pick the threshold. "
            "A positive value overrides it: every peak below this flow is treated "
            "as a potentially influential low flood and censored out of the fit."
        ),
    )
else:
    skew_source = DEFAULT_FIT_SETTINGS["skew_source"]
    regional_skew = DEFAULT_FIT_SETTINGS["regional_skew"]
    regional_skew_se = DEFAULT_FIT_SETTINGS["regional_skew_se"]
    apply_peak_codes = DEFAULT_FIT_SETTINGS["apply_peak_codes"]
    allow_regulated = DEFAULT_FIT_SETTINGS["allow_regulated"]
    show_freq_curve = False
    label_max_on_freq = False
    show_peak_timeseries = False
    show_quantile_lines = []
    show_max_ri = False
    skew_station_on = "Station Skew" in DEFAULT_SKEW_LABELS
    skew_weighted_on = "Weighted Skew" in DEFAULT_SKEW_LABELS
    skew_regional_on = "Regional Skew" in DEFAULT_SKEW_LABELS
    pilf_override = DEFAULT_FIT_SETTINGS["pilf_override"]

# Download button
download_data = st.sidebar.button("Download Data", type="primary") or auto_run
st.sidebar.caption(
    "Data: USGS Water Data API. Without a key it allows 1,000 requests/hour per IP; "
    f"set `{API_KEY_ENV}` (environment or Streamlit secrets) to raise the limit. "
    "Free key: https://api.waterdata.usgs.gov/signup/"
)

# Initialize session state
if "gage_data" not in st.session_state:
    st.session_state.gage_data = {}  # Stores full daily data for each gage
if "gage_info" not in st.session_state:
    st.session_state.gage_info = {}  # Stores site info for each gage
if "figures" not in st.session_state:
    st.session_state.figures = {}
if "expanded_gage" not in st.session_state:
    st.session_state.expanded_gage = None
if "expanded_plot_idx" not in st.session_state:
    st.session_state.expanded_plot_idx = 0
if "peak_data" not in st.session_state:
    st.session_state.peak_data = {}
if "ffa_results" not in st.session_state:
    st.session_state.ffa_results = {}
if "prev_scale_settings" not in st.session_state:
    st.session_state.prev_scale_settings = None
if "prev_ffa_inputs" not in st.session_state:
    st.session_state.prev_ffa_inputs = None

# Clear figures cache when scale settings change
current_scale_settings = (
    scale_mode,
    yscale_timeseries,
    yscale_summary,
    yscale_fdc,
    yscale_freq,
    yscale_peak,
)
if st.session_state.prev_scale_settings != current_scale_settings:
    st.session_state.figures = {}
    st.session_state.prev_scale_settings = current_scale_settings


def get_plot_list(site_no):
    """Get list of available plots for a gage (excluding stats dataframe)."""
    if site_no not in st.session_state.figures:
        return []
    return [
        name
        for name in st.session_state.figures[site_no].keys()
        if not name.endswith("_stats") and not name.endswith("_data")
    ]


def get_plot_display_name(plot_key):
    """Convert plot key to display name."""
    names = {
        "daily_timeseries": "Daily Time Series",
        "summary_hydrograph": "Summary Hydrograph",
        "flow_duration_curve": "Flow Duration Curve",
        "frequency_curve": "Frequency Curve",
    }
    return names.get(plot_key, plot_key)


def format_date(dt):
    """Format datetime as M/D/YYYY string."""
    return f"{dt.month}/{dt.day}/{dt.year}"


def estimate_ri_from_lp3(flow, mean_log, std_log, skew):
    """Estimate return interval for a flow using LP3 parameters."""
    if flow <= 0 or std_log <= 0:
        return None
    log_flow = np.log10(flow)
    k = (log_flow - mean_log) / std_log
    try:
        non_exceed_prob = stats.pearson3.cdf(k, skew)
        exceed_prob = 1 - non_exceed_prob
        if exceed_prob > 0:
            return 1 / exceed_prob
    except:
        pass
    return None


#: plot_peak_timeseries used to live here. Its four features (return-period
#: lines, max-peak recurrence annotation, PILF/MGBT hollow-bar censoring, and
#: a user-selectable linear/log y-axis) are now all on
#: flowfreq.freq_plot.plot_peak_flows_with_thresholds (TODO.md); the call
#: site below uses that directly.


def generate_plots(
    site_no,
    plot_data,
    gage_info,
    por_start_str=None,
    por_end_str=None,
    yscale_ts="linear",
    yscale_sh="linear",
    yscale_fdc="linear",
):
    """Generate plots for a gage using the provided data."""
    site_figs = {}

    # Daily time series
    if show_timeseries:
        fig1 = Hydrograph.plot_daily_timeseries(
            plot_data,
            site_name=gage_info.get("name"),
            site_no=site_no,
            figsize=(10, 4),
            por_start=por_start_str,
            por_end=por_end_str,
            yscale=yscale_ts,
        )
        site_figs["daily_timeseries"] = fig1

    # Summary hydrograph
    if show_summary:
        fig2 = Hydrograph.plot_summary_hydrograph(
            plot_data,
            site_name=gage_info.get("name"),
            site_no=site_no,
            figsize=(10, 4),
            percentiles=[10, 25, 50, 75, 90],
            por_start=por_start_str,
            por_end=por_end_str,
            yscale=yscale_sh,
        )
        site_figs["summary_hydrograph"] = fig2
        # Store summary stats for export
        site_figs["summary_stats"] = Hydrograph.get_summary_stats(plot_data)

    # Flow duration curve
    if show_fdc:
        fig3, stats_df = Hydrograph.plot_flow_duration_curve(
            plot_data,
            site_name=gage_info.get("name"),
            site_no=site_no,
            figsize=(10, 4),
            por_start=por_start_str,
            por_end=por_end_str,
            yscale=yscale_fdc,
        )
        site_figs["flow_duration_curve"] = fig3
        site_figs["fdc_stats"] = stats_df

    return site_figs


# Download data when button clicked
if download_data and gage_list:
    st.session_state.gage_data = {}
    st.session_state.gage_info = {}
    st.session_state.figures = {}
    st.session_state.peak_data = {}
    st.session_state.ffa_results = {}

    # The FFA year boxes are created with `key=`, and Streamlit lets a stored
    # key win over the `value=` default on every render after the first. Left
    # alone they carry the previous gage's range into the next one: Download
    # fits the new gage's full record, the boxes still read the old years, and
    # the first Update Plots silently refits a subset the user never chose.
    # That is how 12363000 (record from 1922) came up showing 1955-2013
    # inherited from 09355500 and then changed its Q100 on an Update Plots that
    # should have been a no-op. Dropping the keys makes both widgets
    # re-initialise from the new record's own min and max.
    st.session_state.pop("peak_start_year", None)
    st.session_state.pop("peak_end_year", None)
    # The refit trigger compares against the previous inputs; those belonged to
    # the old gage and mean nothing now.
    st.session_state.prev_ffa_inputs = None

    progress_bar = st.progress(0)
    status_text = st.empty()

    for idx, site_no in enumerate(gage_list):
        status_text.text(f"Fetching site info for {site_no}...")

        try:
            gage = USGSgage(site_no)
            # Site info (name, drainage area) comes from the Water Data API
            # since flowfreq 0.10.1. It is a nicety here, not a requirement:
            # a failure leaves the attributes unset and the download proceeds.
            try:
                gage.fetch_site_info()
            except Exception as e:
                logger.warning("Site info lookup failed for %s: %s", site_no, e)
            site_name, drainage_area = gage.site_name, gage.drainage_area

            status_text.text(f"Downloading data for {site_no}...")

            # No dates: download_daily_flow requests the full period of record.
            daily_data = gage.download_daily_flow()

            # Store gage info
            por_start_date = daily_data.index.min()
            por_end_date = daily_data.index.max()

            st.session_state.gage_info[site_no] = {
                "name": site_name or "Unknown",
                "drainage_area": drainage_area,
                "por_start": por_start_date,
                "por_end": por_end_date,
                "records": len(daily_data),
            }

            # Store full daily data
            st.session_state.gage_data[site_no] = daily_data

            # Download peak flows and run FFA if enabled
            if enable_ffa:
                with st.spinner(f"Downloading peak flows for {site_no}..."):
                    try:
                        peak_df = gage.download_peak_flow()
                        st.session_state.peak_data[site_no] = peak_df
                    except Exception as e:
                        st.warning(
                            f"Could not download peak flows for {site_no}: {describe_error(e)}"
                        )
                        st.session_state.peak_data[site_no] = None

                if st.session_state.peak_data.get(site_no) is not None:
                    peak_df = st.session_state.peak_data[site_no]
                    with st.spinner(f"Running flood frequency analysis for {site_no}..."):
                        # Errors and a regulation refusal come back under
                        # "error" and are shown with the gage's results; a
                        # message here would vanish in the st.rerun() below.
                        st.session_state.ffa_results[site_no] = run_site_ffa(
                            site_no,
                            peak_df,
                            skew_source=skew_source,
                            regional_skew=regional_skew,
                            regional_skew_se=regional_skew_se,
                            pilf_override=pilf_override,
                            apply_peak_codes=apply_peak_codes,
                            allow_regulated=allow_regulated,
                        )

        except Exception as e:
            st.error(f"Error processing {site_no}: {describe_error(e)}")

        progress_bar.progress((idx + 1) / len(gage_list))

    status_text.text("Download complete!")
    plt.close("all")
    st.rerun()  # Refresh page to display plots with new data


# Show plot date range controls only if data is loaded
if st.session_state.gage_data:
    with date_range_container:
        st.header("Date Range Filters")
        st.markdown("*Filter plots without re-downloading*")

        # Daily flow date range
        st.markdown("**Daily Flow Range**")
        all_starts = [info["por_start"] for info in st.session_state.gage_info.values()]
        all_ends = [info["por_end"] for info in st.session_state.gage_info.values()]
        overall_start = min(all_starts)
        overall_end = max(all_ends)

        col1, col2 = st.columns(2)
        plot_start = col1.date_input(
            "Start",
            value=overall_start,
            min_value=overall_start,
            max_value=overall_end,
            key="plot_start",
        )
        plot_end = col2.date_input(
            "End",
            value=overall_end,
            min_value=overall_start,
            max_value=overall_end,
            key="plot_end",
        )

        # Peak flow year range (if FFA enabled and peak data exists)
        if enable_ffa and st.session_state.peak_data:
            st.markdown("**Peak Flow Years (for FFA)**")
            st.caption("Click 'Update Plots' to re-run FFA with new range")
            all_peak_years = []
            for site_no, peak_df in st.session_state.peak_data.items():
                if peak_df is not None and len(peak_df) > 0:
                    all_peak_years.extend(peak_df["water_year"].tolist())
            if all_peak_years:
                min_peak_year = int(min(all_peak_years))
                max_peak_year = int(max(all_peak_years))
                col3, col4 = st.columns(2)
                peak_start_year = col3.number_input(
                    "Start Year",
                    min_value=min_peak_year,
                    max_value=max_peak_year,
                    value=min_peak_year,
                    key="peak_start_year",
                )
                peak_end_year = col4.number_input(
                    "End Year",
                    min_value=min_peak_year,
                    max_value=max_peak_year,
                    value=max_peak_year,
                    key="peak_end_year",
                )

        # Update plots button
        if st.button("Update Plots", type="secondary"):
            st.session_state.figures = {}
            # Re-run FFA when anything it depends on changed. The PILF
            # override belongs in here: changing it and not refitting would
            # leave the displayed curve silently stale, which is worse than
            # not offering the control at all.
            current_ffa_inputs = (
                peak_start_year,
                peak_end_year,
                pilf_override,
                skew_source,
                regional_skew,
                regional_skew_se,
                apply_peak_codes,
                allow_regulated,
            )
            if st.session_state.prev_ffa_inputs != current_ffa_inputs:
                st.session_state.prev_ffa_inputs = current_ffa_inputs
                # Re-run FFA with filtered peak data
                if enable_ffa:
                    for site_no in st.session_state.peak_data.keys():
                        peak_df = st.session_state.peak_data[site_no]
                        if peak_df is not None and len(peak_df) > 0:
                            # run_site_ffa filters flows, years and peak codes
                            # by the same year mask, so the codes stay aligned.
                            st.session_state.ffa_results[site_no] = run_site_ffa(
                                site_no,
                                peak_df,
                                skew_source=skew_source,
                                regional_skew=regional_skew,
                                regional_skew_se=regional_skew_se,
                                pilf_override=pilf_override,
                                apply_peak_codes=apply_peak_codes,
                                allow_regulated=allow_regulated,
                                start_year=peak_start_year,
                                end_year=peak_end_year,
                            )

    # Generate/display plots for each gage
    for site_no in st.session_state.gage_data.keys():
        gage_info = st.session_state.gage_info[site_no]
        full_data = st.session_state.gage_data[site_no]

        # Filter data for plot date range
        plot_data = full_data[
            (full_data.index >= pd.Timestamp(plot_start))
            & (full_data.index <= pd.Timestamp(plot_end))
        ]

        if len(plot_data) == 0:
            st.warning(f"No data for {site_no} in selected date range")
            continue

        # Display gage header
        st.subheader(f"USGS {site_no} - {gage_info['name']}")

        # Format POR and plot dates
        por_str = f"{format_date(gage_info['por_start'])} - {format_date(gage_info['por_end'])}"
        plot_str = f"{format_date(plot_data.index.min())} - {format_date(plot_data.index.max())}"
        da_str = f"{gage_info['drainage_area']:,.1f} sq mi" if gage_info["drainage_area"] else "N/A"

        # Display info
        info_cols = st.columns(4)
        info_cols[0].markdown(
            f"**Drainage Area**<br><small>{da_str}</small>", unsafe_allow_html=True
        )
        info_cols[1].markdown(f"**POR**<br><small>{por_str}</small>", unsafe_allow_html=True)
        info_cols[2].markdown(
            f"**Plot Range**<br><small>{plot_str}</small>", unsafe_allow_html=True
        )
        info_cols[3].markdown(
            f"**Records**<br><small>{len(plot_data):,} days</small>",
            unsafe_allow_html=True,
        )

        # A failed or refused fit. Shown here, with the gage, rather than only
        # during the download, whose messages the st.rerun() clears.
        if enable_ffa and site_no in st.session_state.ffa_results:
            show_ffa_error(site_no, st.session_state.ffa_results[site_no])

        # Generate plots if not cached or need refresh
        if site_no not in st.session_state.figures:
            # Determine if we need to show POR annotation (when plot range differs from POR)
            por_start_str = None
            por_end_str = None
            if (
                plot_data.index.min() > gage_info["por_start"]
                or plot_data.index.max() < gage_info["por_end"]
            ):
                por_start_str = format_date(gage_info["por_start"])
                por_end_str = format_date(gage_info["por_end"])

            st.session_state.figures[site_no] = generate_plots(
                site_no,
                plot_data,
                gage_info,
                por_start_str,
                por_end_str,
                yscale_ts=yscale_timeseries,
                yscale_sh=yscale_summary,
                yscale_fdc=yscale_fdc,
            )

        site_figs = st.session_state.figures[site_no]

        # Determine columns based on selected plots
        plot_keys = [k for k in site_figs.keys() if not k.endswith("_stats")]
        if plot_keys:
            cols = st.columns(len(plot_keys))
            for i, plot_key in enumerate(plot_keys):
                with cols[i]:
                    st.pyplot(site_figs[plot_key])

        # Peak flow time series plot
        if show_peak_timeseries and site_no in st.session_state.peak_data:
            peak_df = st.session_state.peak_data[site_no]
            if peak_df is not None and len(peak_df) > 0:
                # Filter by peak year range if set
                if peak_start_year is not None and peak_end_year is not None:
                    peak_df = peak_df[
                        (peak_df["water_year"] >= peak_start_year)
                        & (peak_df["water_year"] <= peak_end_year)
                    ]
                if len(peak_df) == 0:
                    st.warning(f"No peak data for {site_no} in selected year range")
                else:
                    # lp3_params drives both the return-period reference lines
                    # and the max-peak annotation, since both derive from the
                    # same fitted LP3 moments (mean_log/std_log/skew_used)
                    # -- only build it when at least one of the two is wanted
                    # and a real fit is available.
                    lp3_params = None
                    return_periods = (
                        tuple(show_quantile_lines)
                        if show_quantile_lines
                        else (
                            2,
                            5,
                            10,
                            25,
                            50,
                            100,
                        )
                    )
                    if (
                        show_quantile_lines or show_max_ri
                    ) and site_no in st.session_state.ffa_results:
                        ffa = st.session_state.ffa_results[site_no]
                        if not ffa.get("error") and "parameters" in ffa:
                            params = ffa["parameters"]
                            lp3_params = (
                                params["mean_log"],
                                params["std_log"],
                                fitted_skew(params),
                            )

                    # PILF cut actually applied to the fit, so the override is
                    # visible on the record and not only in the parameter table
                    pilf_threshold = None
                    pilf_source = None
                    if site_no in st.session_state.ffa_results:
                        ffa = st.session_state.ffa_results[site_no]
                        if not ffa.get("error"):
                            fp = ffa.get("parameters", {})
                            if fp.get("n_low_outliers", 0) > 0:
                                pilf_threshold = fp.get("low_outlier_threshold")
                                pilf_source = fp.get("low_outlier_source")

                    peak_fig = plot_peak_flows_with_thresholds(
                        peak_df,
                        site_name=gage_info.get("name", ""),
                        site_no=site_no,
                        mgbt_threshold=pilf_threshold,
                        mgbt_threshold_source=pilf_source,
                        lp3_params=lp3_params,
                        return_periods=return_periods,
                        annotate_max_peak=bool(show_max_ri),
                        yscale=yscale_peak,
                    )
                    st.pyplot(peak_fig)

        # Frequency curve plot
        if show_freq_curve and site_no in st.session_state.ffa_results:
            ffa_result = st.session_state.ffa_results[site_no]
            if not ffa_result.get("error") and ffa_result.get("b17c"):
                selected_skew_labels = [
                    lbl
                    for lbl, on in [
                        ("Station Skew", skew_station_on),
                        ("Weighted Skew", skew_weighted_on),
                        ("Regional Skew", skew_regional_on),
                    ]
                    if on
                ]
                # Build max flow label if enabled
                max_flow_label = None
                if label_max_on_freq and site_no in st.session_state.peak_data:
                    peak_df_freq = st.session_state.peak_data[site_no]
                    if peak_df_freq is not None and len(peak_df_freq) > 0:
                        # Filter by peak year range if set
                        if peak_start_year is not None and peak_end_year is not None:
                            peak_df_freq = peak_df_freq[
                                (peak_df_freq["water_year"] >= peak_start_year)
                                & (peak_df_freq["water_year"] <= peak_end_year)
                            ]
                        if len(peak_df_freq) > 0:
                            params = ffa_result.get("parameters", {})
                            max_idx = peak_df_freq["peak_flow_cfs"].idxmax()
                            max_flow = float(peak_df_freq.loc[max_idx, "peak_flow_cfs"])
                            max_year = int(peak_df_freq.loc[max_idx, "water_year"])
                            ri = (
                                estimate_ri_from_lp3(
                                    max_flow,
                                    params.get("mean_log", 0),
                                    params.get("std_log", 1),
                                    fitted_skew(params),
                                )
                                if params
                                else None
                            )
                            max_flow_label = {"flow": max_flow, "year": max_year, "ri": ri}
                freq_fig = frequency_figure(
                    ffa_result,
                    site_no,
                    gage_info.get("name", ""),
                    skew_labels=selected_skew_labels,
                    yscale=yscale_freq,
                    max_flow_label=max_flow_label,
                )
                st.pyplot(freq_fig)

        # FFA results expander
        if enable_ffa and site_no in st.session_state.ffa_results:
            ffa_result = st.session_state.ffa_results[site_no]
            if not ffa_result.get("error"):
                selected_skew_labels = [
                    lbl
                    for lbl, on in [
                        ("Station Skew", skew_station_on),
                        ("Weighted Skew", skew_weighted_on),
                        ("Regional Skew", skew_regional_on),
                    ]
                    if on
                ]
                # The library's screen of the peaks Bulletin 17C fitted (run_ffa).
                if ffa_result.get("stationarity"):
                    gage_ui.stationarity_section(ffa_result["stationarity"])

                with st.expander("Flood Frequency Results", expanded=False):
                    # Show analysis year range
                    if peak_start_year is not None and peak_end_year is not None:
                        st.info(f"Analysis Period: {peak_start_year} - {peak_end_year}")

                    # Convergence badge
                    if ffa_result.get("converged"):
                        st.success("EMA Converged")
                    else:
                        st.warning("MOM Fallback (EMA did not converge)")

                    st.markdown("**LP3 Parameters**")
                    st.dataframe(
                        format_parameters_df(ffa_result["parameters"]),
                        use_container_width=True,
                    )

                    show_fit_provenance(ffa_result)

                    for heading, table in frequency_tables(ffa_result, selected_skew_labels):
                        st.markdown(heading)
                        st.dataframe(table, use_container_width=True)

        st.divider()

    # Multi-gage FFA comparison
    if enable_ffa and len(gage_list) > 1:
        sites_with_ffa = [
            s
            for s in gage_list
            if s in st.session_state.ffa_results
            and not st.session_state.ffa_results[s].get("error")
        ]
        if sites_with_ffa:
            st.subheader("Flood Frequency Comparison")
            rows = []
            for sno in sites_with_ffa:
                r = st.session_state.ffa_results[sno]
                q100 = r["quantile_df"][r["quantile_df"]["Return Interval (yr)"] == 100][
                    "Flow (cfs)"
                ].values
                q100_val = int(q100[0]) if len(q100) > 0 else None
                attrs = st.session_state.gage_info.get(sno, {})
                rows.append(
                    {
                        "Site No": sno,
                        "Site Name": attrs.get("name", sno),
                        "100-yr Flow (cfs)": f"{q100_val:,}" if q100_val else "N/A",
                        "Skew Used": f"{fitted_skew(r['parameters']):.3f}",
                        "Skew Source": skew_source_label(r["parameters"]),
                        "Method": r.get("method", "ema").upper(),
                        "Converged": "Yes" if r.get("converged") else "No",
                    }
                )
            st.dataframe(pd.DataFrame(rows), use_container_width=True)

    plt.close("all")


# Export section
if st.session_state.gage_data:
    st.sidebar.header("Export")

    # Select which gages to export
    selected_gages = st.sidebar.multiselect(
        "Select gages to export",
        options=list(st.session_state.gage_data.keys()),
        default=list(st.session_state.gage_data.keys()),
    )

    if selected_gages:
        # Create ZIP file in memory
        zip_buffer = io.BytesIO()

        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for site_no in selected_gages:
                gage_info = st.session_state.gage_info[site_no]
                full_data = st.session_state.gage_data[site_no]
                site_figs = st.session_state.figures.get(site_no, {})

                # Export daily flow data CSV
                csv_buffer = io.StringIO()
                export_df = full_data.copy()
                export_df.index.name = "date"
                export_df.to_csv(csv_buffer)
                zf.writestr(f"{site_no}/daily_flow.csv", csv_buffer.getvalue())

                # Export plots as PNG
                for name, fig in site_figs.items():
                    if name.endswith("_stats"):
                        # Export stats as CSV
                        csv_buffer = io.StringIO()
                        fig.to_csv(csv_buffer, index=False)
                        zf.writestr(f"{site_no}/{name}.csv", csv_buffer.getvalue())
                    else:
                        # Save PNG
                        img_buffer = io.BytesIO()
                        fig.savefig(img_buffer, format="png", dpi=300, bbox_inches="tight")
                        img_buffer.seek(0)
                        zf.writestr(f"{site_no}/{name}.png", img_buffer.read())

                # Export summary stats if not already in figures
                if "summary_stats" not in site_figs and show_summary:
                    summary_stats = Hydrograph.get_summary_stats(full_data)
                    csv_buffer = io.StringIO()
                    summary_stats.to_csv(csv_buffer, index=False)
                    zf.writestr(f"{site_no}/summary_stats.csv", csv_buffer.getvalue())

                # Export peak flow data if available
                if site_no in st.session_state.peak_data:
                    peak_df_export = st.session_state.peak_data[site_no]
                    if peak_df_export is not None and len(peak_df_export) > 0:
                        # Filter by peak year range if set
                        if peak_start_year is not None and peak_end_year is not None:
                            peak_df_export = peak_df_export[
                                (peak_df_export["water_year"] >= peak_start_year)
                                & (peak_df_export["water_year"] <= peak_end_year)
                            ]
                        if len(peak_df_export) > 0:
                            csv_buffer = io.StringIO()
                            peak_df_export.to_csv(csv_buffer, index=False)
                            zf.writestr(f"{site_no}/peak_flows.csv", csv_buffer.getvalue())

                # Export FFA results
                if enable_ffa and site_no in st.session_state.ffa_results:
                    ffa_result = st.session_state.ffa_results[site_no]
                    if not ffa_result.get("error"):
                        selected_skew_labels = [
                            lbl
                            for lbl, on in [
                                ("Station Skew", skew_station_on),
                                ("Weighted Skew", skew_weighted_on),
                                ("Regional Skew", skew_regional_on),
                            ]
                            if on
                        ]
                        freq_fig_for_export = None
                        if show_freq_curve and ffa_result.get("b17c"):
                            # Build max flow label for export if enabled
                            max_flow_label_export = None
                            if label_max_on_freq and site_no in st.session_state.peak_data:
                                peak_df_for_label = st.session_state.peak_data[site_no]
                                if peak_df_for_label is not None and len(peak_df_for_label) > 0:
                                    # Filter by peak year range
                                    if peak_start_year is not None and peak_end_year is not None:
                                        peak_df_for_label = peak_df_for_label[
                                            (peak_df_for_label["water_year"] >= peak_start_year)
                                            & (peak_df_for_label["water_year"] <= peak_end_year)
                                        ]
                                    if len(peak_df_for_label) > 0:
                                        params = ffa_result.get("parameters", {})
                                        max_idx = peak_df_for_label["peak_flow_cfs"].idxmax()
                                        max_flow = float(
                                            peak_df_for_label.loc[max_idx, "peak_flow_cfs"]
                                        )
                                        max_year = int(peak_df_for_label.loc[max_idx, "water_year"])
                                        ri = (
                                            estimate_ri_from_lp3(
                                                max_flow,
                                                params.get("mean_log", 0),
                                                params.get("std_log", 1),
                                                fitted_skew(params),
                                            )
                                            if params
                                            else None
                                        )
                                        max_flow_label_export = {
                                            "flow": max_flow,
                                            "year": max_year,
                                            "ri": ri,
                                        }
                            freq_fig_for_export = frequency_figure(
                                ffa_result,
                                site_no,
                                gage_info.get("name", ""),
                                skew_labels=selected_skew_labels,
                                yscale=yscale_freq,
                                max_flow_label=max_flow_label_export,
                            )
                        export_ffa_to_zip(zf, site_no, ffa_result, freq_fig_for_export)

            # Multi-gage FFA comparison CSV
            if enable_ffa and len(selected_gages) > 1:
                site_results_for_export = {}
                for sno in selected_gages:
                    if sno in st.session_state.ffa_results and not st.session_state.ffa_results[
                        sno
                    ].get("error"):
                        attrs = st.session_state.gage_info.get(sno, {})
                        site_results_for_export[sno] = {
                            "site_name": attrs.get("name", sno),
                            "drainage_area_sqmi": attrs.get("drainage_area", 0),
                            "ffa_results": st.session_state.ffa_results[sno],
                        }
                if site_results_for_export:
                    export_comparison_csv(zf, site_results_for_export)

        zip_buffer.seek(0)

        st.sidebar.download_button(
            label=f"Download {len(selected_gages)} Gage(s) as ZIP",
            data=zip_buffer,
            file_name=f"usgs_data_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip",
            mime="application/zip",
        )

# Footer
st.sidebar.markdown("---")
st.sidebar.markdown(
    f"""
    **flowfreq** v{__version__}
    [GitHub](https://github.com/pinhead001/flowfreq)
    """
)
