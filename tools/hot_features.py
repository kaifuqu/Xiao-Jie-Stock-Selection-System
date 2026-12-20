# -*- coding: utf-8 -*-
"""多平台热榜特征 CLII：输入标准化记录 JSON，输出 feature_only 特征；可选写入状态文件。"""
import argparse
import json
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="records list JSON 文件或 '-' 从 stdin 读取")
    ap.add_argument("--as-of", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    from core.observation.hot_rank import build_hot_features
    try:
        raw = __import__("sys").stdin.read() if a.input == "-" else Path(a.input).read_text(encoding="utf-8-sig")
        obj = json.loads(raw)
        records = obj.get("records") if isinstance(obj, dict) else obj
        out = build_hot_features(records or [], as_of=a.as_of)
        if a.out:
            p = Path(a.out)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": True, "count": out["count"], "feature_only": True,
                          "tradable_signal": False, "out": a.out}, ensure_ascii=False))
        return 0
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
