import json
import os
from pathlib import Path


def export(root, output):
    receipt = (root / "PREDICTED.json").read_bytes()
    if not 0 < len(receipt) <= 16384:
        raise ValueError("绑定文件大小异常")
    binding = json.loads(receipt)
    if (not binding["handle"] or not binding["receipt"]["signature"] or
            binding["order"]["client_order_id"] != binding["receipt"]["client_order_id"]):
        raise ValueError("回执不匹配")
    output.mkdir(parents=True, exist_ok=True)
    (output / "PREDICTED.json").write_bytes(receipt)


if __name__ == "__main__":
    export(Path(os.getenv("MAKEFUN_BOT_DIR", "/bot")),
           Path(os.getenv("MAKEFUN_OUTPUT_DIR", "/output")))
