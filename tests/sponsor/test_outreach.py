# SPDX-License-Identifier: Apache-2.0
import ast
from pathlib import Path

import pytest

from reach_around.sponsor.outreach import NumberSource, check_numbers, draft, write_draft


def test_draft_records_claims_and_writes_cautions(tmp_path):
    sources = [NumberSource('audience measure', '1200'), NumberSource('rate card', '75')]
    result = draft(brand='Example', category='games', notes='A good fit',
                   sender='Creator', opt_out='Reply to decline', sources=sources)
    assert '1200' in result.body and '75' in result.body
    assert result.claims == tuple(sources)
    assert 'audience measure' in result.used
    path = tmp_path / 'draft.txt'
    write_draft(path, result)
    text = path.read_text()
    assert result.subject in text and result.body in text
    assert 'check the current rules' in text.lower()
    assert 'Reply to decline' in text


def test_every_number_is_checked_in_all_owner_text(tmp_path):
    sources = [NumberSource('measure', '1200')]
    assert check_numbers('1200 and 12', sources) == ('12',)
    assert check_numbers('1,200', sources) == ('1,200',)
    with pytest.raises(ValueError, match='numbers'):
        draft(brand='Example 42', category='games', notes='', sender='Creator',
              opt_out='Reply to decline', sources=sources)


def test_no_network_or_send_surface():
    import reach_around.sponsor.outreach as module
    tree = ast.parse(Path(module.__file__).read_text())
    assert not any(isinstance(n, (ast.Import, ast.ImportFrom)) and
                   any(a.name.split('.')[0] in {'socket', 'requests', 'urllib', 'http', 'smtplib', 'subprocess'} for a in n.names)
                   for n in ast.walk(tree))
    assert not any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and
                   n.name in {'send', 'post'} for n in ast.walk(tree))
