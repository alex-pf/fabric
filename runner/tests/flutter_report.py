"""Проверка testrun на настоящем `flutter test --reporter json`. Запускает CI, в обычный набор не входит."""
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import testrun

HEAD = "import 'package:flutter/widgets.dart';\nimport 'package:flutter_test/flutter_test.dart';\nvoid main() {\n"
FILES = {
    'old_test.dart': "test('старый', () => expect(1, 1));",
    'issue_1/red_test.dart': "test('красный', () => throw UnimplementedError('нет кода'));",
    'issue_1/widget_test.dart': "testWidgets('виджет', (t) async { await t.pumpWidget(const SizedBox()); expect(find.byType(Row), findsOneWidget); });",
    'issue_1/broken_test.dart': "test('не собирается', () => missing());",
    'issue_1/useless_test.dart': "test('ничего не проверяет', () {});",
    'issue_1/keep_test.dart': "test('прежнее поведение', () => expect(2, 2));",
}

app = Path(sys.argv[1]).resolve()
for old in (app / 'test').rglob('*.dart'):
    old.unlink()
for name, body in FILES.items():
    path = app / 'test' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HEAD + body + '\n}\n')
out = subprocess.run(['flutter', 'test', '--coverage', '--reporter', 'json'], cwd=app, capture_output=True, text=True).stdout
results, finished = testrun.parse(out.splitlines(), str(app))
planned = [dict(id=f'T{i}', file='test/issue_1/' + n + '_test.dart', red=n != 'keep')
           for i, n in enumerate(['red', 'widget', 'broken', 'useless', 'keep'], 1)]
red = testrun.judge(results, finished, planned, red=True)
for row in sorted(results.items()):
    print(row)
print('нарушения:', *red, sep='\n- ')
assert finished is False and len(red) == 2, (finished, red)
assert 'T3' in red[0] and 'не собирается' in red[0] and 'missing' in red[0], red
assert 'T4' in red[1] and 'ничего не проверяет' in red[1], red
assert 'нет кода' in testrun.failures(results, planned)['T1']
assert results['test/old_test.dart', 'старый'][0] == 'passed'
assert len(testrun.judge(results, finished, planned, red=False)) == 3
