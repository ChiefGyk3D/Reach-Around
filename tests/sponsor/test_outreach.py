# SPDX-License-Identifier: Apache-2.0
import ast
import tempfile
import os
import json
from datetime import date
from pathlib import Path

import pytest

from kitpdfharness import build_instance, kit_doc, make_config
from reach_around.kit.measures_file import measures_document, load_measures_for_build
from reach_around.sponsor.outreach import draft, write_draft
from reach_around.sponsor.ratecard import RateCard


@pytest.fixture
def inputs(monkeypatch):
    # The sandbox remaps parent directory owners; retain all other reader checks.
    monkeypatch.setattr("reach_around.kit.binding._check_dir", lambda fd, me: None)
    old = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            yield build_inputs(Path(directory))
    finally:
        os.umask(old)


def build_inputs(tmp_path):
    config, site, gated = build_instance(tmp_path, make_config(kit_doc()))
    binding = json.loads((gated / 'kit-binding.json').read_text())
    document = measures_document(config, None, None, date(2027, 3, 10), binding)
    measures = tmp_path / 'kit-measures.json'
    measures.write_text(json.dumps(document))
    rows = load_measures_for_build(measures, gated)['measures']
    row = next(row for row in rows if row['value'] is not None and row['unit'] != 'percent')
    card = RateCard(min_booking=98765)
    return measures, gated, row, card


def make_draft(inputs, notes=''):
    measures, gated, row, card = inputs
    return draft(brand='Example', category='games', notes=notes, sender='Creator',
                 opt_out='Reply to decline', measures_path=measures, gated_dir=gated,
                 rate_card=card, entries=[f"measure:{row['platform']}:{row['key']}", 'rate_card:min_booking'])


def test_real_sources_and_caution_are_written(inputs, tmp_path):
    result = make_draft(inputs)
    path = tmp_path / 'draft.txt'
    write_draft(path, result)
    text = path.read_text()
    assert str(inputs[2]['value']) in text and '98765' in text
    assert 'check the current rules' in text.lower()
    assert 'Reply to decline' in text


def test_unsupported_number_cannot_be_supplied_as_a_claim(inputs):
    with pytest.raises(ValueError, match='numbers'):
        make_draft(inputs, notes='We reach 87654321 people')
    with pytest.raises(ValueError):
        draft(brand='Example', category='games', notes='', sender='Creator',
              opt_out='Reply to decline', measures_path=inputs[0], gated_dir=inputs[1],
              rate_card=inputs[3], entries=['measure:invented:87654321'])


def test_no_network_or_send_surface():
    import reach_around.sponsor.outreach as module
    tree = ast.parse(Path(module.__file__).read_text())
    assert not any(isinstance(n, (ast.Import, ast.ImportFrom)) and
                   any(a.name.split('.')[0] in {'socket', 'requests', 'urllib', 'http', 'smtplib', 'subprocess'} for a in n.names)
                   for n in ast.walk(tree))
    assert not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and
                   n.name in {'send', 'post'} for n in ast.walk(tree))
