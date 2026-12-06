"""Check a local review manifest or publish it with explicit administrator intent."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph
from app.text_release import CorpusReview, prepare_release, publish, release_summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("review", type=Path)
    parser.add_argument("--publish", action="store_true", help="write to the explicitly configured Neo4j instance")
    parser.add_argument("--expected-current", help="required to replace the current text release")
    args = parser.parse_args()
    if args.expected_current and not args.publish:
        parser.error("--expected-current requires --publish")
    review = CorpusReview.model_validate_json(args.review.read_bytes())
    try:
        result = (publish(args.bundle, review, expected_current=args.expected_current) if args.publish else
                  {"status": "validated_locally", **release_summary(prepare_release(args.bundle, review))})
        print(json.dumps(result, indent=2))
    finally:
        graph.close()


if __name__ == "__main__":
    main()
