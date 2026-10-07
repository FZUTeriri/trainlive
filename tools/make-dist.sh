#!/usr/bin/env bash
# 生成节点分发 tar 包：archiver 包 + tools CLI（**纯标准库**，CP0 无公网 PyPI）。
#
#   tools/make-dist.sh [输出路径]        # 默认 ./trainlive-dist.tar.gz
#
# 包内布局：
#   trainlive-dist/archiver/*.py     归档 agent + 服务端执行器 + F13 判据
#   trainlive-dist/tools/tlive-*     四个 CLI
#   trainlive-dist/install.sh        节点侧安装（拷到 ~/trainlive + 生成 token 文件占位）
#   trainlive-dist/MANIFEST.txt      版本/文件清单/校验和
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
out="${1:-${repo_root}/trainlive-dist.tar.gz}"
version="$(grep -m1 '^VERSION' "${repo_root}/archiver/__init__.py" | cut -d'"' -f2)"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
stage="$(mktemp -d)"
trap 'rm -rf "${stage}"' EXIT

dest="${stage}/trainlive-dist"
mkdir -p "${dest}/archiver" "${dest}/tools"

cp "${repo_root}/archiver/"*.py "${dest}/archiver/"
cp "${repo_root}/tools/tlive-"* "${dest}/tools/"
cp "${repo_root}/tools/_tlive.py" "${dest}/tools/"
chmod 0755 "${dest}/tools/tlive-"*

cat > "${dest}/install.sh" <<'INSTALL'
#!/usr/bin/env bash
# 节点侧安装（CP0）：把包放到 $HOME/trainlive，不装任何第三方依赖。
#   tar xzf trainlive-dist.tar.gz && cd trainlive-dist && ./install.sh
set -euo pipefail
target="${TRAINLIVE_HOME:-$HOME/trainlive}"
mkdir -p "${target}"
cp -r archiver tools "${target}/"
chmod 0755 "${target}"/tools/tlive-*
echo "已安装到 ${target}"
echo "下一步："
echo "  1) 从 cpu75 取内部 CA：scp cpu75:/home/liangzhu/mlflow-prod/certs/ca.crt ${target}/ca.crt"
echo "  2) 建节点并取一次性 token（在 cpu75 上跑，或用 --server 指向服务端）："
echo "     ${target}/tools/tlive-node-add --node \$NODE_ID --token-out ~/.trainlive_token"
echo "  3) 体检： ${target}/tools/tlive-doctor --node \$NODE_ID --token-file ~/.trainlive_token \\"
echo "             --ca-file ${target}/ca.crt --archive-root $HOME/trainlive-archive"
echo "  4) 常驻归档（训练期间）："
echo "     python3 -m archiver.agent --server https://172.16.12.75:15001 --node \$NODE_ID \\"
echo "         --token-file ~/.trainlive_token --ca-file ${target}/ca.crt --bwlimit-kbps 1600000"
INSTALL
chmod 0755 "${dest}/install.sh"

# 不打包任何 token/证书；显式声明
cat > "${dest}/.gitignore" <<'EOF'
*.token
ca.crt
state/
EOF

{
  echo "trainlive archiver dist"
  echo "version: ${version}"
  echo "built_at: ${stamp}"
  echo "python: >=3.9 (stdlib only)"
  echo "files:"
  (cd "${dest}" && find . -type f | sed 's|^\./||' | sort | sed 's/^/  /')
} > "${dest}/MANIFEST.txt"

tar czf "${out}" -C "${stage}" trainlive-dist
sha256sum "${out}" 2>/dev/null || shasum -a 256 "${out}"
echo "已生成：${out}（version=${version}）"
