"""Create explicitly synthetic data so public code runs without redistributing upstream assets."""
import argparse
import json
import sqlite3
from pathlib import Path

from extract_snapshot import SCHEMA, METHODS

ROOT = Path(__file__).resolve().parents[1]


def build_demo(output):
    if output.exists():
        raise FileExistsError("Refusing to overwrite existing snapshot")
    output.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(output) as db:
        db.executescript(SCHEMA)
        for hid, name, latin, count in [("H0003668", "黄芩", "Synthetic example A", 2), ("H0001115", "黄连", "Synthetic example B", 1)]:
            db.execute("INSERT INTO herbs VALUES (?,?,?,?,?)", (hid, name, latin, "合成演示实体；以下关系全部由程序构造，不能用作科研事实。", count))
            db.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", ("herb:" + hid, name + "合成演示", f"合成演示数据中，{name}（{hid}）有 {count} 条药材—成分关系，仅供软件测试。", "SYNTHETIC", hid, "scripts/create_demo.py", "synthetic"))
        compounds = {"C0000001": "合成示例成分甲", "C0000002": "合成示例成分乙"}
        db.executemany("INSERT INTO compounds VALUES (?,?,?,?,?)",
                       [(cid, name, "", "SYNTHETIC", "synthetic") for cid, name in compounds.items()])
        for hid, cid in [("H0003668", "C0000001"), ("H0003668", "C0000002"), ("H0001115", "C0000001")]:
            db.execute("INSERT INTO herb_compound VALUES (?,?,?,?,?)", (hid, cid, "SYNTHETIC", "synthetic", 0))
            db.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", (f"hc:{hid}:{cid}", "合成关系示例", f"程序构造 {hid} → {compounds[cid]}（{cid}），不能用作科研事实。", "SYNTHETIC", hid, "scripts/create_demo.py", "synthetic"))
        synthetic_methods = [(row[0], row[1], "合成软件演示，不含真实药材关系。身份等级不是疗效证据。" if row[0] == "method:identity" else "这是程序构造的合成数据集，不来自真实研究数据库。仅用于演示检索、工具调用和证据展示。", "SYNTHETIC", "", "scripts/create_demo.py", "synthetic") for row in METHODS]
        db.executemany("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", synthetic_methods)
        metadata = {"version": "synthetic-demo-v1", "data_kind": "synthetic",
                    "data_notice": "All relations fabricated solely for software demonstration."}
        db.executemany("INSERT INTO metadata VALUES (?,?)", [(k, json.dumps(v, ensure_ascii=False)) for k,v in metadata.items()])
    print("Created SYNTHETIC software demo:", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "data/ethnomedone.sqlite")
    build_demo(parser.parse_args().output)
