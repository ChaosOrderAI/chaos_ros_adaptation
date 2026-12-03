#!/usr/bin/env bash
# Render the mermaid diagrams in docs/architecture-diagram.md to PNG.
#
# Output: docs/assets/architecture/diagram-<n>-<name>.png at 2x scale, white
# background, natural (unclamped) size. Requires network access on first run
# (npx downloads @mermaid-js/mermaid-cli plus its headless chromium).
# Chinese text needs a CJK font installed (Noto Sans CJK SC is present on the
# onboard images).
#
# Usage: scripts/render_architecture_diagrams.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO_ROOT/docs/architecture-diagram.md"
OUT="$REPO_ROOT/docs/assets/architecture"
WORK="$(mktemp -d /tmp/chaos-diagram-render.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$OUT"

python3 - "$SRC" "$WORK" <<'EOF'
import re
import sys
from pathlib import Path

md = Path(sys.argv[1]).read_text()
blocks = re.findall(r'```mermaid\n(.*?)```', md, re.S)
names = ['0-overview', '1-layers', '2-sequence', '3-slam', '4-bringup', '5-deps']
if len(blocks) != len(names):
    raise SystemExit(f'expected {len(names)} mermaid blocks, found {len(blocks)}')
for name, block in zip(names, blocks):
    (Path(sys.argv[2]) / f'{name}.mmd').write_text(block.rstrip() + '\n')
EOF

# useMaxWidth: false keeps each diagram at its natural size instead of being
# compressed into the viewport width.
cat > "$WORK/mermaid-config.json" <<'EOF'
{
  "flowchart": { "useMaxWidth": false },
  "sequence": { "useMaxWidth": false }
}
EOF

cat > "$WORK/puppeteer.json" <<'EOF'
{ "args": ["--no-sandbox", "--disable-setuid-sandbox", "--font-render-hinting=none"] }
EOF

for f in "$WORK"/*.mmd; do
  name="$(basename "$f" .mmd)"
  echo "rendering diagram-$name.png"
  npx -y @mermaid-js/mermaid-cli@11 \
    -i "$f" \
    -o "$OUT/diagram-$name.png" \
    -b white -s 2 \
    -c "$WORK/mermaid-config.json" \
    -p "$WORK/puppeteer.json"
done

echo "done: $OUT"
ls -la "$OUT"
