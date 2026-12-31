"""Результаты тестов продукта из потока `flutter test --reporter json` и правила TDD."""
import json
import re

ONE_TEST = {'dart': r'\b(?:test|testWidgets)\s*\(', 'py': r'^\s*def test_\w+', 'js': r'\b(?:it|test)\s*\(',
            'ts': r'\b(?:it|test)\s*\(', 'tsx': r'\b(?:it|test)\s*\('}


def count_tests(path, text):
    pattern = ONE_TEST.get(path.rsplit('.', 1)[-1])
    return len(re.findall(pattern, text, re.M)) if pattern else 1


def parse(lines, root=''):
    """{(файл, имя): (исход, ошибка)}. Исход: passed, failed, skipped; несобранный файл — имя `(сборка)`.

    Второе значение: None — прогон оборван, False — закончен с ошибками, True — успешен.
    """
    suites, tests, errors, results, finished = {}, {}, {}, {}, None
    for line in lines:
        if not line.startswith('{'):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get('type')
        if kind == 'suite':
            path = event['suite'].get('path') or ''
            suites[event['suite']['id']] = path.removeprefix(root.rstrip('/') + '/')
        elif kind == 'testStart':
            tests[event['test']['id']] = (event['test'].get('suiteID'), event['test'].get('name') or '')
        elif kind == 'error':
            errors.setdefault(event['testID'], str(event.get('error') or '')[:1500])
        elif kind == 'testDone' and event['testID'] in tests:
            suite, name = tests[event['testID']]
            path = suites.get(suite, '')
            if name.startswith('loading '):
                if event.get('result') == 'success':
                    continue
                path, name = name.removeprefix('loading ').removeprefix(root.rstrip('/') + '/'), '(сборка)'
            elif event.get('hidden'):
                continue
            outcome = 'skipped' if event.get('skipped') else 'passed' if event.get('result') == 'success' else 'failed'
            results[path, name] = (outcome, errors.get(event['testID'], ''))
        elif kind == 'done':
            finished = event.get('success') is True
    return results, finished


def judge(results, finished, planned, *, red):
    """Нарушения по-русски. `red`: этап тестов — новые обязаны падать; иначе проходит всё."""
    problems = []
    if finished is None:
        problems.append('прогон тестов не завершился')
    files = {t['file']: t for t in planned}
    for (path, name), (outcome, error) in sorted(results.items()):
        if path not in files and outcome != 'passed':
            what = 'пропущен' if outcome == 'skipped' else 'не проходит'
            problems.append(f'{path} · {name}: существующий тест {what}\n{error}')
    for path, item in files.items():
        mine = {name: value for (p, name), value in results.items() if p == path}
        if not mine:
            problems.append(f'{item["id"]} {path}: тест не запускался')
            continue
        for name, (outcome, error) in mine.items():
            if name == '(сборка)':
                problems.append(f'{item["id"]} {path}: не собирается\n{error}')
            elif outcome == 'skipped':
                problems.append(f'{item["id"]} {path}: тест пропущен')
            elif red and item['red'] and outcome == 'passed':
                problems.append(f'{item["id"]} {path}: проходит без реализации, значит ничего не проверяет')
            elif outcome == 'failed' and not (red and item['red']):
                problems.append(f'{item["id"]} {path}: {"проверка прежнего поведения" if red else "тест"} не проходит\n{error}')
    if not red and finished is False and not problems:
        problems.append('прогон тестов завершился с ошибкой вне отдельных тестов')
    return problems


def failures(results, planned):
    """Почему падают новые тесты: по этому ревьюер отличает нехватку кода от ошибки в самом тесте."""
    files = {t['file']: t['id'] for t in planned}
    return {files[p]: error[:600] for (p, _), (outcome, error) in results.items() if p in files and outcome == 'failed'}
