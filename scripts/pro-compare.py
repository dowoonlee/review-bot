"""Compare planning on saved diffs offline. Never call a model or post a review."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lib import batches, pro_review


def compare(directory):
    counts = Counter()
    agents = [pro_review.CORE, *pro_review.SPECIALISTS]
    for path in directory.glob('*.json'):
        snapshot = json.loads(path.read_text())
        files = snapshot.get('files')
        if not files:
            counts['skipped'] += 1
            continue
        groups, unavailable = batches.plan(files)
        counts['snapshots'] += 1
        counts['missingDiff'] += len(unavailable)
        counts['batches'] += len(groups)
        if len(groups) > 1:
            counts['standardTasks'] += 1
            counts['proTasks'] += 1
        payload = snapshot.get('payload') or {}
        retained = {(f.get('path'), f.get('title')) for f in payload.get('findings', [])}
        for i, group in enumerate(groups, 1):
            plan = pro_review.plan(group, agents)
            assert plan[pro_review.CORE] == group
            for specialist in pro_review.SPECIALISTS:
                selected = {f['filename'] for f in plan.get(specialist, [])}
                tag = 'batch-%03d-%s' % (i, specialist)
                task = (payload.get('_tasks') or {}).get(tag, {})
                for finding in task.get('findings', []):
                    counts['historicSpecialistFindings'] += 1
                    if (finding.get('path') or '').removeprefix('./') not in selected:
                        counts['outsideSpecialistScope'] += 1
                        if (finding.get('path'), finding.get('title')) in retained:
                            counts['outsideRetainedByPathTitle'] += 1
            counts['standardTasks'] += len(agents)
            counts['proTasks'] += len(plan)
            counts['standardDiffChars'] += len(agents) * sum(len(f.get('patch') or '') for f in group)
            for name, selected in plan.items():
                counts[name] += 1
                counts['proDiffChars'] += sum(len(f.get('patch') or '') for f in selected)
    return counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkpoints', type=Path)
    args = parser.parse_args()
    if not args.checkpoints.is_dir():
        parser.error('checkpoint directory not found')
    print(json.dumps(compare(args.checkpoints), indent=2))
