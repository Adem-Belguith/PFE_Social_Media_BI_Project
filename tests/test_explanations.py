"""
Tests for how explanations and news text are presented to users.

No database or network is required.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pytest

from etl.ml.explain import group_contributions

NAMES = ["platform_Facebook", "platform_Instagram", "platform_LinkedIn",
         "hour_sin", "hour_cos", "text_length"]


def test_one_hot_group_is_named_after_the_posts_own_value():
    # A LinkedIn post: the credit for *not* being on Facebook or Instagram
    # belongs to its platform, so it must not appear as "platform_Instagram".
    row = np.array([0.0, 0.0, 1.0, 0.5, 0.8, 120.0])
    shap_row = np.array([-0.01, -0.03, 0.02, 0.004, 0.006, 0.05])
    grouped = group_contributions(row, shap_row, NAMES)
    assert set(grouped) == {"platform_LinkedIn", "hour_sin", "text_length"}
    assert grouped["platform_LinkedIn"] == pytest.approx(-0.02)
    assert grouped["hour_sin"] == pytest.approx(0.01)


def test_grouping_keeps_the_total_contribution():
    rng = np.random.default_rng(0)
    row = np.array([1.0, 0.0, 0.0, 0.1, 0.9, 80.0])
    shap_row = rng.normal(size=len(NAMES))
    grouped = group_contributions(row, shap_row, NAMES)
    assert sum(grouped.values()) == pytest.approx(shap_row.sum())


def test_unseen_value_falls_back_to_the_attribute_name():
    row = np.array([0.0, 0.0, 0.0, 0.0, 1.0, 10.0])
    grouped = group_contributions(row, np.ones(len(NAMES)), NAMES)
    assert grouped["platform"] == pytest.approx(3.0)


def test_news_text_decodes_html_entities_even_when_double_escaped():
    pytest.importorskip("feedparser")
    from app.api.ai.news import _clean_text

    assert _clean_text("s&#8217;invite") == "s’invite"
    assert _clean_text("d&amp;#8217;Entreprise ") == "d’Entreprise"
    assert _clean_text("plain text") == "plain text"
