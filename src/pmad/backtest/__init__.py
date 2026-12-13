"""Run rules over historical data and report the results."""

from pmad.backtest.report import build_report, render_markdown, write_report
from pmad.backtest.runner import RunResult, run_rules

__all__ = ["RunResult", "build_report", "render_markdown", "run_rules", "write_report"]
