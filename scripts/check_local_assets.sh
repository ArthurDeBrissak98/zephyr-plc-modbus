#!/usr/bin/env bash
# Verify the dashboard serves the vendored Chart.js locally (no CDN), and that
# the page no longer references any external origin.
set -u

# Resolves REPO and PY from this file's location and PATH (see the helper);
# hardcoding either one breaks on any machine but the author's.
# shellcheck source=scripts/_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"

FAILED=0

echo "=== vendored asset present? ==="
for f in host/static/vendor/chart.umd.js host/static/vendor/chart.js.LICENSE.md; do
    if [ -s "$f" ]; then
        echo "  OK   $f ($(wc -c < "$f") bytes)"
    else
        echo "  MISSING $f"; FAILED=1
    fi
done

echo
echo "=== template must not reference an external origin ==="
if grep -n "https\?://" host/templates/index.html | grep -v "^\s*$"; then
    echo "  FAIL - external URL still referenced (see above)"; FAILED=1
else
    echo "  OK   no external URLs in the template"
fi

echo
echo "=== Flask must serve /static/vendor/chart.umd.js with JS content type ==="
"$PY" - <<'PYEOF'
import sys
sys.path.insert(0, "host")
import dashboard

client = dashboard.app.test_client()
r = client.get("/static/vendor/chart.umd.js")
ctype = r.headers.get("Content-Type", "")
print(f"  GET /static/vendor/chart.umd.js -> {r.status_code}, {ctype}, {len(r.data)} bytes")
ok = r.status_code == 200 and len(r.data) > 100000 and "javascript" in ctype
print("  RESULT:", "PASS" if ok else "FAIL")

r2 = client.get("/")
body = r2.data.decode("utf-8", "replace")
print(f"  GET / -> {r2.status_code}, {len(body)} bytes")
if "cdn.jsdelivr.net" in body:
    print("  RESULT: FAIL - rendered page still points at the CDN")
    sys.exit(1)
if "/static/vendor/chart.umd.js" not in body:
    print("  RESULT: FAIL - local chart script not referenced")
    sys.exit(1)
print("  RESULT: PASS - page references the local asset only")
sys.exit(0 if ok else 1)
PYEOF
RC=$?
[ $RC -eq 0 ] || FAILED=1

echo
if [ $FAILED -eq 0 ]; then echo "LOCAL ASSET CHECKS PASSED"; else echo "SOME CHECKS FAILED"; fi
exit $FAILED
