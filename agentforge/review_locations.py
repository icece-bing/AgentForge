"""Line coordinates for ordinary unified diffs. Never guess a corrected line."""
from dataclasses import dataclass
import re

HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$')


@dataclass
class Patch:
    annotated: str
    targets: dict
    sources: dict


def parse(diff):
    rows = diff.splitlines()
    targets, sources, annotated = {}, {}, []
    i = 0
    target = None
    while i < len(rows):
        row = rows[i]
        i += 1
        if row.startswith('diff --git '):
            target = None
        if row.startswith('--- ') and i < len(rows) and rows[i].startswith('+++ '):
            name = rows[i][4:].split('\t')[0]
            if name.startswith('"'):
                return None  # Git's quoted paths require decoding.
            target = name.removeprefix('b/')
            targets.setdefault(target, set())
            sources.setdefault(target, set())
            annotated.extend([row, rows[i]])
            i += 1
            continue
        header = HUNK.fullmatch(row)
        annotated.append(row)
        if not header:
            if row.startswith(('@@', '+', '-')): return None
            continue
        if target is None: return None
        old, old_count, new, new_count = (int(x) if x is not None else 1 for x in header.groups())
        if (old_count and not old) or (new_count and not new): return None
        while old_count or new_count:
            if i == len(rows): return None
            line = rows[i]
            i += 1
            if line == r'\ No newline at end of file': continue
            marker = line[:1]
            if marker not in (' ', '+', '-'): return None
            has_old, has_new = marker != '+', marker != '-'
            if (has_old and not old_count) or (has_new and not new_count): return None
            annotated.append(f'{old if has_old else "-"} | {new if has_new else "-"} | {line}')
            if has_old:
                sources[target].add(old)
                old += 1
                old_count -= 1
            if has_new:
                targets[target].add(new)
                new += 1
                new_count -= 1
    if not any(targets.values()) and not any(sources.values()): return None
    return Patch('\n'.join(annotated), targets, sources)


def inspect_locations(patch, findings):
    checks = []
    for f in findings:
        file, line = f['file'], f['line']
        if patch is None:
            status = 'unmapped_diff'
        elif file not in patch.targets:
            status = 'file_outside_patch'
        elif line in patch.targets[file]:
            status = 'visible_new_line'
        elif line in patch.sources[file]:
            status = 'old_coordinate_only'
        else:
            status = 'outside_visible_hunks'
        checks.append({'file': file, 'line': line, 'status': status})
    return checks

