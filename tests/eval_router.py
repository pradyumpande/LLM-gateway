import json
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "tests" / "data" / "route_cases.jsonl"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.router.classifier import classify_request


def metrics(rows: list[dict[str, object]], threshold: int) -> dict[str, float | int]:
    hard = [row for row in rows if row["label"] == "strong"]
    easy = [row for row in rows if row["label"] == "cheap"]
    return {
        "threshold": threshold,
        "hard_recall": sum(row["score"] >= threshold for row in hard) / len(hard),
        "easy_recall": sum(row["score"] < threshold for row in easy) / len(easy),
    }


def main() -> None:
    rows = []
    with DATASET.open("r", encoding="utf-8") as data_file:
        for line in data_file:
            if not line.strip():
                continue
            row = json.loads(line)
            payload = {
                "messages": [{"role": "user", "content": row["text"]}],
                **row.get("extra", {}),
            }
            decision = classify_request(payload)
            rows.append(
                {
                    **row,
                    "score": decision.score,
                    "reasons": decision.reasons,
                }
            )

    random.Random(7).shuffle(rows)
    split = len(rows) // 2
    dev, test = rows[:split], rows[split:]
    sweep = [metrics(dev, threshold) for threshold in range(1, 7)]
    print(f"Dataset: {len(rows)} pairs ({len(dev)} dev, {len(test)} held-out)")
    print("Dev threshold sweep:")
    for result in sweep:
        print(
            f"  t={result['threshold']} "
            f"hard_recall={result['hard_recall']:.3f} "
            f"easy_recall={result['easy_recall']:.3f}"
        )

    eligible = [result for result in sweep if result["hard_recall"] >= 0.9]
    if not eligible:
        raise RuntimeError("No threshold achieves at least 0.90 dev hard recall.")
    chosen = max(eligible, key=lambda result: (result["easy_recall"], result["threshold"]))
    threshold = int(chosen["threshold"])
    test_sweep = [metrics(test, value) for value in range(1, 7)]
    held_out = next(result for result in test_sweep if result["threshold"] == threshold)
    print("Held-out threshold sweep:")
    for result in test_sweep:
        print(
            f"  t={result['threshold']} "
            f"hard_recall={result['hard_recall']:.3f} "
            f"easy_recall={result['easy_recall']:.3f}"
        )
    print(
        f"Chosen threshold: {threshold}; held-out "
        f"hard_recall={held_out['hard_recall']:.3f} "
        f"easy_recall={held_out['easy_recall']:.3f}"
    )

    for split_name, split_rows in (("dev", dev), ("held-out", test)):
        misrouted = [
            row
            for row in split_rows
            if (row["label"] == "strong" and row["score"] < threshold)
            or (row["label"] == "cheap" and row["score"] >= threshold)
        ]
        print(f"{split_name} misroutes:")
        for row in misrouted:
            actual_route = "strong" if row["score"] >= threshold else "cheap"
            print(
                f"  label={row['label']} route={actual_route} score={row['score']} "
                f"reasons={','.join(row['reasons']) or '-'} text={row['text']}"
            )


if __name__ == "__main__":
    main()
