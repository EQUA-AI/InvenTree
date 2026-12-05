"""Apply reviewed alarm limits to signal bindings from a file.

Limits decide when somebody is woken up, so they are kept where a change to one
can be argued with in a diff rather than discovered in a database.

There is a second, harder reason this cannot be a one-off script. Activation
clears all six bounds on any binding whose dictionary point changes meaning
(``assets.activation._refresh_binding``) - correctly, because a limit derived
for one measurement must not survive onto another. That makes limits something
a deployment has to be able to *re-apply*, after every re-review, which a file
and a command can do and a hand-edit cannot.

A family may also name channels to exclude, each with its reason. That is not
a convenience: a limit armed on a channel whose own history breaches it raises
a permanent alarm about a machine that is standing still, which is the fastest
way to teach an operator to ignore the system. An exclusion without a reason is
refused, because a channel nobody can explain is not excluded, it is forgotten.

An exclusion also *disarms*. Adding one used to be inert against a channel that
had already been armed - the file would say disarmed and the database would say
125/145 - so the one artefact that is supposed to be the authority on limits was
authoritative in only one direction.

The validation mirrors the dictionary review's: a bound may be set only with a
citation and a reason, the same way a point may be approved only with a note.
The unit check is the one that matters most - a figure derived in degrees
Celsius landing on a signal measured in metres of water would be silently
wrong in the direction that raises alarms nobody can explain.

Arming a limit also *evaluates* it, against every machine the family matched.
Without that the command is inert on a station whose history is a recorded
window: the poller evaluates the machines a poll wrote to, and a fully consumed
window has no further documents to write, so a limit armed after the readings
landed would never be judged at all. Evaluation covers every matched binding,
not only the ones whose bounds moved - re-running the command on an
already-armed estate must still answer "does anything breach this", which is the
question an operator is actually asking when they run it again.

It runs inside the same transaction, so ``--dry-run`` reports how many alarms
the file would raise and then throws them away along with the limits. That
number is the point of the preview: a limit is a decision about waking somebody
up, and the count of people woken is the thing worth seeing before committing.
"""

import json
import re
from collections import Counter
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from assets.health_models import MachineSignalBinding
from assets.models import AssetMachine
from machine_health.services import anomalies as anomaly_services

#: Written alongside the bounds so the detector can count corroborating
#: readings. Kept here rather than derived, because nothing already stored
#: groups detectors correctly: each carries its own ParameterTemplate,
#: ``signal_kind`` is empty estate-wide, and a component mixes winding with core.
VOTE_FIELDS = ('vote_group', 'vote_minimum')

#: Whether a family's figures come from the motor-specific design basis (OEM
#: alarm/trip schedule, nameplate, heat-run report) or are an interim setting.
#: An insulation class alone is a thermal classification, not a protection
#: setting, so a family derived from one must say it is provisional - and the
#: command repeats that on every run, so nobody mistakes it for an OEM figure.
LIMIT_STATUSES = ('provisional', 'approved')

#: What an approval must point at. A free-text basis lets "class F" or "None"
#: pass as a citation, so an approved family names the exact OEM or design
#: document, its revision, the section or table that carries the figures, and
#: the motors and sensors it was confirmed to apply to. Provisional families
#: carry ``"approved_basis": null``.
APPROVED_BASIS_FIELDS = ('document', 'revision', 'section', 'applies_to')

#: The six bounds a family entry may carry.
BOUNDS = (
    'normal_min',
    'normal_max',
    'warn_min',
    'warn_max',
    'critical_min',
    'critical_max',
)


class Command(BaseCommand):
    """Operator-only; the limits themselves are reviewed in the file."""

    help = 'Apply reviewed alarm limits to matching signal bindings'

    def add_arguments(self, parser):
        """Take the limits file; every family is named inside it."""
        parser.add_argument('--limits', type=Path, required=True)
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument(
            '--station',
            type=int,
            default=None,
            help='Restrict to one registered station, by primary key.',
        )

    def load(self, path):
        """Read the file, refusing one that cannot mean what it says."""
        try:
            document = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise CommandError(f'Cannot read limits file: {exc}') from exc
        if not isinstance(document, dict) or document.get('schema_version') != 1:
            raise CommandError('Limits file requires schema_version 1.')
        families = document.get('limits')
        if not isinstance(families, list) or not families:
            raise CommandError('Limits file contains no families.')
        return families

    def validated(self, entry):
        """Re-state the review's own rules, so a file cannot weaken them."""
        for field in ('family', 'match', 'unit', 'citation', 'reasoning'):
            if not str(entry.get(field, '')).strip():
                raise CommandError(
                    f'{entry.get("family", "<unnamed>")}: {field} is required.'
                )
        status = entry.get('status', 'provisional')
        if status not in LIMIT_STATUSES:
            raise CommandError(
                f'{entry["family"]}: status must be one of {LIMIT_STATUSES}.'
            )
        if status == 'approved':
            basis = entry.get('approved_basis')
            missing = (
                list(APPROVED_BASIS_FIELDS)
                if not isinstance(basis, dict)
                else [
                    name
                    for name in APPROVED_BASIS_FIELDS
                    if basis.get(name) is None or not str(basis[name]).strip()
                ]
            )
            if missing:
                raise CommandError(
                    f'{entry["family"]}: an approved family must cite the '
                    'motor-specific design basis in approved_basis '
                    f'(missing: {", ".join(missing)}).'
                )
        bounds = {name: entry[name] for name in BOUNDS if entry.get(name) is not None}
        if not bounds:
            raise CommandError(f'{entry["family"]}: no bound is set.')
        for name, value in bounds.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise CommandError(f'{entry["family"]}: {name} must be a number.')
        if (
            bounds.get('warn_max') is not None
            and bounds.get('critical_max') is not None
            and bounds['warn_max'] > bounds['critical_max']
        ):
            raise CommandError(
                f'{entry["family"]}: warn_max is above critical_max, so the '
                'warning could never be reached before the critical.'
            )
        if (
            bounds.get('warn_min') is not None
            and bounds.get('critical_min') is not None
            and bounds['warn_min'] < bounds['critical_min']
        ):
            raise CommandError(
                f'{entry["family"]}: warn_min is below critical_min, so the '
                'warning could never be reached before the critical.'
            )
        minimum = entry.get('vote_minimum')
        if minimum is not None and (
            not isinstance(minimum, int) or isinstance(minimum, bool) or minimum < 2
        ):
            raise CommandError(
                f'{entry["family"]}: vote_minimum must be an integer of at least '
                '2, or absent. A minimum of one is what no voting already means, '
                'and writing it would hide the choice rather than record it.'
            )
        try:
            pattern = re.compile(entry['match'])
        except re.error as exc:
            raise CommandError(f'{entry["family"]}: match is not a regex: {exc}')
        excluded = {}
        for item in entry.get('exclude', []):
            if not isinstance(item, dict) or not str(item.get('key', '')).strip():
                raise CommandError(f'{entry["family"]}: an exclusion needs a key.')
            # Bay numbering repeats across stations, so PUMP1's first winding
            # exists at all three. An exclusion naming only the tag would
            # silently disarm the same channel on every other station.
            if not str(item.get('station', '')).strip():
                raise CommandError(
                    f'{entry["family"]}: {item["key"]} is excluded without a '
                    'station, and the same tag exists on every station.'
                )
            if not str(item.get('reason', '')).strip():
                raise CommandError(
                    f'{entry["family"]}: {item["key"]} is excluded without a '
                    'reason, and a channel nobody can explain is not excluded, '
                    'it is forgotten.'
                )
            excluded[item['station'], item['key']] = item['reason']
        return pattern, bounds, excluded, minimum

    def handle(self, *args, **options):
        """Apply every family, or preview and roll the whole thing back."""
        families = self.load(options['limits'])
        applied = skipped = unchanged = disarmed = 0
        report = []
        armed_machine_ids = set()

        with transaction.atomic():
            for entry in families:
                pattern, bounds, excluded, minimum = self.validated(entry)
                bindings = MachineSignalBinding.objects.filter(
                    active=True
                ).select_related('dictionary_point__station')
                if options['station'] is not None:
                    bindings = bindings.filter(
                        dictionary_point__station_id=options['station']
                    )
                matched = [b for b in bindings if pattern.match(b.external_key)]
                wrong_unit = [b for b in matched if (b.unit or '') != entry['unit']]
                for binding in wrong_unit:
                    report.append(
                        f'  skipped {binding.external_key}: reviewed unit '
                        f'{binding.unit!r} is not {entry["unit"]!r}'
                    )
                skipped += len(wrong_unit)

                def station_of(binding):
                    point = binding.dictionary_point
                    return point.station.source_key if point else ''

                hit = [
                    b for b in matched if (station_of(b), b.external_key) in excluded
                ]
                skipped += len(hit)

                # An exclusion has to work in both directions. A channel armed
                # before its exclusion existed would otherwise keep the limit
                # for ever - the file would say the channel is disarmed and the
                # database would disagree, which is the failure this file exists
                # to prevent. Clearing is safe because two families may not
                # claim the same tag; the committed file's own test pins that.
                for binding in hit:
                    if any(getattr(binding, name) is not None for name in BOUNDS):
                        for name in BOUNDS:
                            setattr(binding, name, None)
                        # The vote group goes with the limit. A disarmed binding
                        # left in a group would still be counted as a detector
                        # that could have corroborated, and never can.
                        binding.vote_group, binding.vote_minimum = '', None
                        binding.save(update_fields=[*BOUNDS, *VOTE_FIELDS, 'updated_at'])
                        disarmed += 1
                        report.append(
                            f'  disarmed {binding.external_key}: now excluded'
                        )

                for binding in matched:
                    if binding in wrong_unit or binding in hit:
                        continue
                    # Collected before the unchanged short-circuit below, so a
                    # re-run on an already-armed estate still evaluates.
                    armed_machine_ids.add(binding.machine_id)
                    current = {name: getattr(binding, name) for name in BOUNDS}
                    current.update({
                        name: getattr(binding, name) for name in VOTE_FIELDS
                    })
                    wanted = {name: bounds.get(name) for name in BOUNDS}
                    wanted['vote_group'] = entry['family'] if minimum else ''
                    wanted['vote_minimum'] = minimum
                    if current == wanted:
                        unchanged += 1
                        continue
                    for name, value in wanted.items():
                        setattr(binding, name, value)
                    # Validate the bounds, and only the bounds: a binding
                    # carrying some unrelated invalid field is not a reason to
                    # refuse a limit the review settled.
                    binding.full_clean(
                        exclude=[
                            field.name
                            for field in binding._meta.fields
                            if field.name not in (*BOUNDS, *VOTE_FIELDS)
                        ]
                    )
                    binding.save(update_fields=[*BOUNDS, *VOTE_FIELDS, 'updated_at'])
                    applied += 1

                report.append(
                    f'{entry["family"]}: {len(matched)} matched, '
                    f'{len(wrong_unit)} skipped on unit, '
                    f'{len(hit)} excluded by name'
                )
                if entry.get('status', 'provisional') == 'provisional':
                    needed = str(entry.get('basis_required', '')).strip() or (
                        'the OEM alarm/trip schedule for these machines'
                    )
                    report.append(
                        f'  PROVISIONAL {entry["family"]}: not an OEM or '
                        f'design-basis setting; replace with {needed}'
                    )

                if minimum:
                    # A vote minimum larger than the group makes CRITICAL
                    # unreachable on that machine: the detectors can never
                    # corroborate because there are not enough of them. Silence
                    # here would be a limit that looks armed and cannot fire.
                    armed_now = [
                        b for b in matched if b not in wrong_unit and b not in hit
                    ]
                    per_machine = Counter(b.machine_id for b in armed_now)
                    short = sorted(
                        machine for machine, n in per_machine.items() if n < minimum
                    )
                    for machine in short:
                        report.append(
                            f'  WARNING machine {machine} has {per_machine[machine]} '
                            f'armed detector(s) in this family but needs {minimum} '
                            f'to confirm a critical - it can only ever warn'
                        )

            # Inside the transaction, so a preview reports the one number an
            # operator actually needs before arming anything - how many alarms
            # this file raises on the estate as it stands - and then discards
            # them with the limits that produced them.
            raised = 0
            for machine in AssetMachine.objects.filter(pk__in=armed_machine_ids):
                raised += len(anomaly_services.evaluate_thresholds(machine))

            for line in report:
                self.stdout.write(line)
            self.stdout.write(f'applied   : {applied}')
            self.stdout.write(f'unchanged : {unchanged}')
            self.stdout.write(f'skipped   : {skipped}')
            self.stdout.write(f'disarmed  : {disarmed}')
            self.stdout.write(
                f'evaluated : {len(armed_machine_ids)} machines, {raised} breaching'
            )

            if options['dry_run']:
                transaction.set_rollback(True)
                self.stdout.write('Rolled back preview.')
                return
        self.stdout.write('Limits applied.')
