import json
import sys

job = json.loads(sys.stdin.read())
errors = []
try:
    import cli
    if "configure" in job:
        for r in cli.configure([str(line) for line in job["configure"]]):
            if not r.success:
                errors.append("%s: %s" % (r.command, r.output or r.notes or "refused"))
    if "execute" in job:
        said = str(cli.execute(str(job["execute"])))
        if "[OK]" not in said:
            errors.append("%s: %s" % (job["execute"], said.strip()[-200:] or "no answer"))
except Exception as e:
    failed = ["%s: %s" % (r.command, r.output or r.notes or "refused") for r in getattr(e, "failed", None) or [] if hasattr(r, "command")]
    errors += failed or ["%s: %s" % (type(e).__name__, e)]
print(json.dumps({"ok": not errors, "errors": [str(e)[:300] for e in errors[:20]]}))
