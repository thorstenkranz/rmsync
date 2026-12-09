from datetime import date

from rmsync.dates import notebook_dates


def test_full_dates_are_kept():
    assert notebook_dates([["2023-05-05"], ["2023-05-22"]]) == [("2023-05-05", False), ("2023-05-22", False)]


def test_outlier_breaking_the_order_is_ignored():
    # a misread year in the middle of a chronological notebook
    out = notebook_dates([["2023-08-17"], ["2021-09-30"], [], ["2023-09-11"]])
    assert out == [("2023-08-17", False), ("2023-08-17", True), ("2023-08-17", True), ("2023-09-11", False)]


def test_year_less_dates_get_the_year_of_their_neighbours():
    out = notebook_dates([["2023-02-13"], ["--03-29"], ["04-26", "05-24"], ["11-29"], ["08-21"], ["2025-01-22"]])
    assert [d for d, _ in out] == ["2023-02-13", "2023-03-29", "2023-04-26", "2023-11-29", "2024-08-21", "2025-01-22"]
    assert not any(approx for _, approx in out)


def test_year_less_date_crossing_new_year():
    assert notebook_dates([["2023-12-12"], ["01-09"]])[1] == ("2024-01-09", False)


def test_pages_before_the_first_date_take_the_next_one():
    assert notebook_dates([[], ["2023-06-15"]]) == [("2023-06-15", True), ("2023-06-15", False)]


def test_year_less_only_notebook_is_bounded_by_last_change_and_marked_approximate():
    out = notebook_dates([["--05-16"], ["--06-07"]], last_modified=date(2023, 9, 1))
    assert out[0] == ("2023-05-16", True)


def test_non_chronological_notebook_keeps_page_dates():
    pages = [["2025-03-01"], ["2024-01-01"], ["2023-06-01"], ["2022-02-02"], ["2021-05-05"], ["2026-01-01"]]
    assert [d for d, _ in notebook_dates(pages)] == [p[0] for p in pages]


def test_fixed_dates_win_and_anchor_neighbours():
    # a page with a year slip ("10.01.2024" written in January 2025) and a year-less page after it
    out = notebook_dates([["2024-12-11"], ["2024-01-10"], ["01-22"]], fixed={1: "2025-01-10"})
    assert out == [("2024-12-11", False), ("2025-01-10", False), ("2025-01-22", False)]
