"""Tests for ffa_export module."""

import io
import zipfile

import numpy as np
import pandas as pd
import pytest

from ffa_export import export_comparison_csv, export_ffa_to_zip


@pytest.fixture
def mock_ffa():
    return {
        "converged": True,
        "method": "ema",
        "parameters": {
            "mean_log": 3.5,
            "std_log": 0.3,
            "skew_station": -0.1,
            "skew_weighted": -0.2,
            "skew_used": -0.2,
            "regional_skew": -0.07,
            "regional_skew_source": "user",
            "skew_note": "WA Pacific Northwest study",
            "skew_citation": "Mastin and others, 2016, SIR 2016-5118",
            "n_low_outliers": 2,
            "n_mgbt_outliers": 1,
            "peak_codes_applied": {"7": 1, "6": 2},
            "site_classification": {"site_class": "reference", "regulation_override": False},
        },
        "quantile_df": pd.DataFrame(
            {
                "Return Interval (yr)": [1.5, 2, 5, 10, 25, 50, 100, 200, 500],
                "AEP (%)": [66.7, 50.0, 20.0, 10.0, 4.0, 2.0, 1.0, 0.5, 0.2],
                "Flow (cfs)": [
                    1000,
                    2000,
                    5000,
                    8000,
                    12000,
                    15000,
                    20000,
                    25000,
                    35000,
                ],
                "Lower 90% CI": [
                    800,
                    1600,
                    4000,
                    6500,
                    9500,
                    12000,
                    16000,
                    19000,
                    27000,
                ],
                "Upper 90% CI": [
                    1200,
                    2500,
                    6500,
                    10000,
                    16000,
                    20000,
                    27000,
                    35000,
                    50000,
                ],
            }
        ),
        "error": None,
    }


def _make_zip():
    buf = io.BytesIO()
    return zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED), buf


class TestExportFFAToZip:
    def test_export_ffa_creates_expected_files(self, mock_ffa):
        zf, buf = _make_zip()
        with zf:
            export_ffa_to_zip(zf, "12345678", mock_ffa)
        with zipfile.ZipFile(buf) as zr:
            names = zr.namelist()
        assert "12345678/frequency_table.csv" in names
        assert "12345678/lp3_parameters.csv" in names

    def test_frequency_table_csv_has_9_rows(self, mock_ffa):
        zf, buf = _make_zip()
        with zf:
            export_ffa_to_zip(zf, "12345678", mock_ffa)
        with zipfile.ZipFile(buf) as zr:
            content = zr.read("12345678/frequency_table.csv").decode()
        df = pd.read_csv(io.StringIO(content))
        assert len(df) == 9

    def test_parameters_csv_has_expected_columns(self, mock_ffa):
        zf, buf = _make_zip()
        with zf:
            export_ffa_to_zip(zf, "12345678", mock_ffa)
        with zipfile.ZipFile(buf) as zr:
            content = zr.read("12345678/lp3_parameters.csv").decode()
        df = pd.read_csv(io.StringIO(content))
        for col in ["mean_log", "std_log", "method", "converged"]:
            assert col in df.columns

    def test_parameters_csv_records_skew_source_and_outlier_counts(self, mock_ffa):
        zf, buf = _make_zip()
        with zf:
            export_ffa_to_zip(zf, "12345678", mock_ffa)
        with zipfile.ZipFile(buf) as zr:
            content = zr.read("12345678/lp3_parameters.csv").decode()
        row = pd.read_csv(io.StringIO(content)).iloc[0]
        assert row["regional_skew"] == -0.07
        assert row["regional_skew_source"] == "user"
        assert row["skew_citation"].startswith("Mastin")
        assert row["n_low_outliers"] == 2
        assert row["n_mgbt_outliers"] == 1
        assert row["peak_codes_applied"] == "7:1; 6:2"
        assert row["site_class"] == "reference"
        assert not row["regulation_override"]


class TestExportComparisonCSV:
    def test_export_comparison_csv_format(self, mock_ffa):
        site_results = {
            "12345678": {
                "site_name": "Test Creek",
                "drainage_area_sqmi": 100.0,
                "ffa_results": mock_ffa,
            }
        }
        zf, buf = _make_zip()
        with zf:
            export_comparison_csv(zf, site_results)
        with zipfile.ZipFile(buf) as zr:
            content = zr.read("comparison_summary.csv").decode()
        df = pd.read_csv(io.StringIO(content))
        expected_cols = [
            "Site No",
            "Site Name",
            "Drainage Area (sq mi)",
            "100-yr Flow (cfs)",
            "100-yr Flow/DA (cfs/sq mi)",
            "Weighted Skew",
            "Skew Source",
            "PILFs",
            "MGBT Outliers",
            "Method",
            "Converged",
        ]
        for col in expected_cols:
            assert col in df.columns
        assert df["Skew Source"].iloc[0] == "Regional (supplied): WA Pacific Northwest study"
        assert df["MGBT Outliers"].iloc[0] == 1


class TestComparisonWithFailedFit:
    def test_failed_fit_gives_no_q100_and_does_not_raise(self, mock_ffa):
        failed = {"error": "refused", "quantile_df": pd.DataFrame(), "parameters": {}}
        site_results = {
            "12345678": {"site_name": "Ok", "drainage_area_sqmi": 100.0, "ffa_results": mock_ffa},
            "01426500": {"site_name": "Refused", "drainage_area_sqmi": 50.0, "ffa_results": failed},
        }
        zf, buf = _make_zip()
        with zf:
            export_comparison_csv(zf, site_results)
        with zipfile.ZipFile(buf) as zr:
            df = pd.read_csv(
                io.StringIO(zr.read("comparison_summary.csv").decode()),
                dtype=str,
                keep_default_na=False,
            )
        refused = df[df["Site No"] == "01426500"].iloc[0]
        assert refused["100-yr Flow (cfs)"] == ""
        assert refused["100-yr Flow/DA (cfs/sq mi)"] == "N/A"


def test_comparison_csv_finds_a_100yr_interval_with_float_noise(mock_ffa):
    mock_ffa["quantile_df"]["Return Interval (yr)"] = (
        mock_ffa["quantile_df"]["Return Interval (yr)"].astype(float) + 1e-9
    )
    zf, buf = _make_zip()
    with zf:
        export_comparison_csv(
            zf,
            {"1": {"site_name": "Noisy", "drainage_area_sqmi": 100.0, "ffa_results": mock_ffa}},
        )
    with zipfile.ZipFile(buf) as zr:
        df = pd.read_csv(io.StringIO(zr.read("comparison_summary.csv").decode()))
    assert df["100-yr Flow (cfs)"].iloc[0] == 20000
