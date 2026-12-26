#!/bin/bash
set -eu
state="$HOME/.local/state/inspiration-inbox"
[ -f "$state/creators.json" ] || { echo '请先完成「一键配置」。'; exit 1; }
python3 - "$(cd "$(dirname "$0")" && pwd)" "$state" <<'PY'
import json,sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from inbox import unfollow_author
state=Path(sys.argv[2])
sources=json.loads((state/'creators.json').read_text(encoding='utf-8'))
if not sources:
    raise SystemExit('当前没有特别关注的作者。')
for index, source in enumerate(sources, 1):
    print(f'{index}. {source.get("url")}')
choice=input('输入要取消关注的序号：').strip()
if not choice.isdigit() or not 1 <= int(choice) <= len(sources):
    raise SystemExit('序号无效。')
url=sources[int(choice)-1]['url']
print('已取消关注。' if unfollow_author(state, url) else '未在关注中。')
PY
