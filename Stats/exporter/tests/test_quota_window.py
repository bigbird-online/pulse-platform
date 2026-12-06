"""The shared quota window table; the Swift suite asserts the same file (QuotaWindowRuleTests)."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pulse_stats import quota_window  # noqa: E402

TABLE = Path(__file__).resolve().parent / 'fixtures/quota-window-cases.json'


def arguments(now, case):
    """Table input -> judge keywords: offsets become an ISO time or epoch seconds; {"raw": x} stays x."""
    given = case['input']

    def raw(key, convert):
        value = given.get(key)
        if isinstance(value, dict):
            return value['raw']
        return None if value is None else convert(value)

    return dict(value=given.get('value'), status=given.get('status', 'available'), reason=given.get('reason'),
                observed_at=raw('observed', lambda o: (now + timedelta(seconds=o)).isoformat()),
                resets_at=raw('resets', lambda o: int(now.timestamp()) + o),
                period_start=raw('period_start', lambda o: int(now.timestamp()) + o),
                window_seconds=given.get('window_seconds'), max_age_seconds=given.get('max_age_seconds'),
                scale=given.get('scale', 'percent'), disabled=given.get('disabled'),
                applicable=given.get('applicable', True))


class QuotaWindowTableTests(unittest.TestCase):
    def test_every_case_in_the_shared_table(self):
        table = json.loads(TABLE.read_text(encoding='utf-8'))
        now = datetime.fromisoformat(table['now'].replace('Z', '+00:00'))
        self.assertGreater(len(table['cases']), 40)
        for case in table['cases']:
            with self.subTest(case['name']):
                self.assertEqual(quota_window.judge(now, **arguments(now, case)),
                                 (case['expect']['state'], case['expect']['reason']))

    def test_values_json_cannot_carry_stay_inside_the_rule(self):
        now = datetime(2026, 11, 26, 12, tzinfo=quota_window.instant('2026-11-26T12:00:00Z').tzinfo)
        stamp = (now - timedelta(minutes=10)).isoformat()
        reset = int(now.timestamp()) + 3600
        for value in (float('nan'), float('inf'), -float('inf'), 10 ** 309, -10 ** 309):
            with self.subTest(value=value):
                self.assertEqual(quota_window.judge(now, value=value, observed_at=stamp, resets_at=reset),
                                 ('unknown', 'invalid_quota_value'))
                self.assertEqual(quota_window.judge(now, value=1, observed_at=stamp, resets_at=value),
                                 ('unknown', 'invalid_quota_window'))



RESOURCE_TABLE = Path(__file__).resolve().parent / 'fixtures/resource-evidence-cases.json'


def resource_rows(table, case, now):
    """Template rows at the case's sampling and expiry, then drop / patch / append, as the Swift test does."""
    import copy
    if case.get('rows') == 'none':
        return []
    at = lambda offset: (now + timedelta(seconds=offset)).isoformat().replace('+00:00', 'Z')  # noqa: E731
    base = [{**row, 'observed_at': at(case.get('observed', -60)), 'expires_at': at(case.get('expires', 1440))}
            for row in copy.deepcopy(table['template'])]
    rows = [row for index, row in enumerate(base) if index not in case.get('drop', [])]
    for patch in case.get('patch', []):
        rows[patch['row']].update({key: at(value['offset']) if isinstance(value, dict) else value
                                   for key, value in patch['set'].items()})
    for extra in case.get('append', []):
        rows.append({**base[extra['copy']], **extra['set']})
    return rows


class ResourceEvidenceTableTests(unittest.TestCase):
    def test_every_case_in_the_shared_table(self):
        from pulse_stats import platform_health
        table = json.loads(RESOURCE_TABLE.read_text(encoding='utf-8'))
        now = datetime.fromisoformat(table['now'].replace('Z', '+00:00'))
        for case in table['cases']:
            with self.subTest(case['name']):
                self.assertEqual(platform_health.evidence(resource_rows(table, case, now), case.get('source'), now),
                                 case['expect'])


if __name__ == '__main__':
    unittest.main()
