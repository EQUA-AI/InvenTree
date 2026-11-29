"""Guard the recorded-replay boundary against local snapshot persistence."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[2]


def test_replay_snapshot_storage_sources_are_absent():
    """The retired local readers, writers and snapshot migrations are not shipped."""
    retired = [
        'assets/replay_models.py',
        'assets/management/commands/pull_recorded_replay.py',
        'machine_health/replay_store.py',
        'machine_health/replay_pull_db.py',
        'machine_health/replay_admission_service.py',
        'machine_health/replay_admitted_read.py',
        'machine_health/replay_read_lineage.py',
        'machine_health/replay_pull_display.py',
        'machine_health/replay_selection.py',
    ]
    retired.extend(
        f'assets/migrations/{name}'
        for name in (
            '0024_replay_snapshot_storage.py',
            '0025_replay_delivery_attempt.py',
            '0026_replay_admission_provenance.py',
            '0027_replay_read_lineage.py',
            '0028_replay_pull_origin.py',
            '0029_replay_display_target.py',
            'pull_0028_tables.sql',
            'pull_0028_triggers.sql',
            'pull_0028_writer.sql',
            'pull_0029_display.sql',
        )
    )
    assert [name for name in retired if (ROOT / name).exists()] == []


def test_replay_read_does_not_depend_on_snapshot_storage():
    """The retained read boundary must not import local snapshot code or models."""
    tree = ast.parse((ROOT / 'machine_health/replay_read_api.py').read_text())
    imports = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert not any(
        node.module
        in {
            'machine_health.replay_store',
            'machine_health.replay_admitted_read',
            'machine_health.replay_read_lineage',
            'machine_health.replay_pull_display',
        }
        or (
            node.module == 'assets.models'
            and any(item.name == 'ReplaySnapshot' for item in node.names)
        )
        for node in imports
    )


def test_retained_get_fails_closed_without_replay_source():
    """Exercise the GET body without a database or configured Foundry source."""
    tree = ast.parse((ROOT / 'machine_health/replay_read_api.py').read_text())
    view = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == 'ReplayReadView'
    )
    get = next(
        node
        for node in view.body
        if isinstance(node, ast.FunctionDef) and node.name == 'get'
    )
    get.decorator_list = []

    class FixtureNotFoundError(Exception):
        pass

    namespace = {
        'NotFound': FixtureNotFoundError,
        '_authorized_machine': lambda request, pk: SimpleNamespace(exists=lambda: True),
        '_unavailable': lambda: 'unavailable',
    }
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[get], type_ignores=[])),
            '<replay-get>',
            'exec',
        ),
        namespace,
    )
    get = namespace['get']
    assert get(None, object(), 1) == 'unavailable'
    with TestCase().assertRaises(FixtureNotFoundError):
        get(None, object(), 0)
    namespace['_authorized_machine'] = lambda request, pk: SimpleNamespace(
        exists=lambda: False
    )
    with TestCase().assertRaises(FixtureNotFoundError):
        get(None, object(), 1)
