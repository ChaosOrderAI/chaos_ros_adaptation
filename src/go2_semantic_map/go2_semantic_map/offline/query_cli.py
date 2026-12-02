"""CLI tool to query a saved SemanticSceneGraph by natural language text."""

from __future__ import annotations

import argparse
import json

from ..core.query import SemanticQueryEngine
from ..core.scene_graph import SemanticSceneGraph


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Query a saved 3D semantic scene graph.")
    parser.add_argument("--map-dir", required=True, help="Directory containing semantic_map.json.")
    parser.add_argument("--query", required=True, help="Text query (e.g. 'fire extinguisher').")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--use-clip", action="store_true", help="Enable CLIP text-embedding similarity.")
    parser.add_argument("--clip-model", default="MobileCLIP-S2")
    parser.add_argument("--clip-pretrained", default="datacompdr")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    sg = SemanticSceneGraph.load(args.map_dir)
    text_encoder = None
    if args.use_clip:
        from ..perception.yoloe_torch import OpenClipEmbedder

        embedder = OpenClipEmbedder(model_name=args.clip_model, pretrained=args.clip_pretrained)
        text_encoder = embedder.encode_text

    engine = SemanticQueryEngine(sg, text_encoder=text_encoder)
    results = engine.query(args.query, top_k=args.top_k)

    if args.as_json:
        print(json.dumps([r.__dict__ for r in results], ensure_ascii=False, indent=2))
        return 0

    if not results:
        print(f"No matches for query: '{args.query}'")
        return 0

    for rank, r in enumerate(results, start=1):
        sp = r.nav_standoff_pose or {}
        print(
            f"{rank}. [{r.object_id}] {r.label} (score={r.score:.3f}, lex={r.lexical_score:.2f}, "
            f"sem={r.semantic_score:.2f}, obs={r.observations}) "
            f"centroid={r.centroid} standoff=({sp.get('x')}, {sp.get('y')}, yaw={sp.get('yaw_rad')})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
