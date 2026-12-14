#!/usr/bin/env python3
"""既存の調査の PDF を再取得せずに derived/ の読み順版を補う。原文と記録は変更しない。"""

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import corpus  # noqa: E402
import fetch  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topic", type=Path, help="sources/ と fetch-log.jsonl があるフォルダ")
    args = parser.parse_args(argv)
    sources = args.topic / "sources"
    if sources.is_symlink() or not sources.is_dir():
        parser.error("sources/ が無いか symlink")
    try:
        records, malformed = corpus.load_fetch_log(args.topic)
    except (ValueError, OSError) as exc:
        parser.error(fetch.clean(str(exc)))
    if malformed:
        parser.error("fetch-log.jsonl に壊れた行がある")
    # 再取得が失敗しても、それ以前の OK と検証済み原文の組は有効。
    hashes = {r["file"]: r.get("sha256") for r in records
              if r.get("status") == "OK" and isinstance(r.get("file"), str)}
    failed = False
    for pdf in sorted(sources.glob("*.pdf")):
        try:
            if not fetch.valid_source_name(pdf.stem):
                raise ValueError("原文の名前が不正")
            digest = hashes.get(pdf.with_suffix(".txt").name)
            if not isinstance(digest, str) or not digest:
                raise ValueError("fetch-log.jsonl に原文のハッシュが無い")
            created = fetch.refresh_pdf_reading(pdf, expected_txt_sha256=digest)
            print("OK" if created else "CACHED", pdf.name, sep="\t")
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
            failed = True
            print("SKIP", fetch.clean(pdf.name), fetch.clean(str(exc)), sep="\t", file=sys.stderr)
    return int(failed)


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    raise SystemExit(main())
