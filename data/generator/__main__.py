"""命令行入口：uv run python -m data.generator --seed N [--out DIR]"""

from __future__ import annotations

import argparse

from . import ROOT, generate


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m data.generator", description="按种子生成合成数据")
    parser.add_argument("--seed", type=int, required=True, help="随机种子；开发用 42")
    parser.add_argument("--out", help="输出目录，缺省 data/synthetic/seed_<N>/")
    args = parser.parse_args()
    out = generate(args.seed, args.out)
    shown = out.relative_to(ROOT) if out.is_relative_to(ROOT) else out
    print(f"seed {args.seed} → {shown}")


if __name__ == "__main__":
    main()
