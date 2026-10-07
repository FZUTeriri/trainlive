#!/usr/bin/env bash
# 归档测试一键运行（Mac / cpu75 / 节点通用）。
#
#   tests/archiver/run_tests.sh            # 全量
#   tests/archiver/run_tests.sh -k resume  # 只跑名字含 resume 的用例
#
# 为什么用 `-t tests/archiver` 作为 top-level：
# 某些机器（cpu75）的 site-packages 里恰好装了一个第三方 `tests` 包，
# 会把仓库里的 `tests/` 遮蔽掉；把 top-level 设成用例目录即可绕开该问题，
# 也不再依赖仓库根必须是一个可导入的包。
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${here}/../.." && pwd)"
cd "${repo_root}"

pattern="${PATTERN:-test_*.py}"
python3 -m unittest discover -s tests/archiver -t tests/archiver -p "${pattern}" -v "$@"
