from datetime import datetime
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from lib import config

BOT = Path(__file__).resolve().parents[1] / 'review-bot'


@pytest.mark.parametrize('start,end,day,clock,allowed', [
    ('09:00', '17:30', 5, '08:59', False), ('09:00', '17:30', 5, '09:00', True),
    ('09:00', '17:30', 5, '17:29', True), ('09:00', '17:30', 5, '17:30', False),
    ('22:00', '07:00', 5, '06:00', False), ('22:00', '07:00', 5, '22:00', True),
    ('22:00', '07:00', 6, '00:00', True), ('22:00', '07:00', 6, '06:59', True),
    ('22:00', '07:00', 6, '07:00', False), ('22:00', '07:00', 6, '23:00', False),
    ('22:00', '07:00', 8, '03:00', True), ('00:00', '07:00', 5, '00:00', True),
])
def test_workday_and_overnight_boundaries(start, end, day, clock, allowed):
    cfg = {'limits': {'reviewHours': dict(start=start, end=end, days=[5, 7])}}
    now = datetime.fromisoformat(f'2024-01-{day:02d}T{clock}:59')
    assert (not config.hours_wait(cfg, now)) == allowed


def test_cli_roundtrip_and_live_reload(tmp_path):
    bot = runpy.run_path(str(BOT))
    path = str(tmp_path / 'config.json')
    original = {'limits': {'maxPerTick': 8}, 'post': {'dryRun': True}}
    config.save_raw(original, path)
    cfg = dict(config.load(path), _config_path=path)
    assert not bot['_hours_wait'](cfg)
    def apply(window, days=None):
        return bot['cmd_hours'](SimpleNamespace(config=path, window=window, days=days), cfg)
    assert apply('22:00-07:00', '7,5,5') == 0
    assert config.review_hours(config.load(path)) == dict(start='22:00', end='07:00', days=[5, 7])
    for window, days in [('10:00-10:00', None), ('23:60-08:00', None), ('24:00-05:00', None),
                         ('9:00-18:00', None), ('22:00-07:00', '0'), ('off', '2')]:
        with pytest.raises(SystemExit):
            apply(window, days)
        assert config.review_hours(config.load(path))['days'] == [5, 7]
    assert apply('off') == 0
    assert config.load_raw(path) == original
    Path(path).write_text(json.dumps({'limits': {'reviewHours': {'days': []}}}))
    assert '오류' in bot['_hours_wait'](cfg)
