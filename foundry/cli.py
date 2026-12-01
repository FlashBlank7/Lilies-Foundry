"""Command-line entry point for the internal checkout."""
from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

if __name__ == "__main__":
    # The internal CLI runs from source alongside the matching runtime protocol.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lilies.model_host import _json_value

from .compiler import compile_or_validate_package, export_offline_bundle, import_offline_bundle
from .distill import (load_training_jsonl, select_step, synthesize_candidates, train_lora_adapter,
                      validate_teacher_provenance)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _parser():
    parser = _Parser(prog="python -m foundry.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="validate a package and optionally pin a declared model slot")
    build.add_argument("package", type=Path)
    build.add_argument("--sample", type=Path)
    build.add_argument("--update-model-slot", nargs=2, metavar=("SLOT", "SHA256"))
    train = sub.add_parser("distill", help="filter candidates and train a CPU projection adapter")
    train.add_argument("package", type=Path)
    train.add_argument("--step")
    source = train.add_mutually_exclusive_group(required=True)
    source.add_argument("--candidates", type=Path, help="JSONL with per-record teacher provenance")
    source.add_argument("--rows", type=Path, help="JSONL of input objects for a teacher endpoint")
    train.add_argument("--teacher-provider")
    train.add_argument("--teacher-model")
    train.add_argument("--endpoint-url")
    train.add_argument("--api-key-env", help="environment variable containing a teacher credential")
    train.add_argument("--assertion-script", type=Path)
    train.add_argument("--objective", choices=("sft", "dpo", "orpo"), default="sft")
    train.add_argument("--rank", type=int, default=4)
    train.add_argument("--dimension", type=int, default=64)
    train.add_argument("--steps", type=int, default=32)
    train.add_argument("--seed", type=int, default=42)
    train.add_argument("--base-model-name-or-path", default="lilies-hash-projection")
    train.add_argument("--output-dir", type=Path, required=True)
    train.add_argument("--data-dir", type=Path, required=True)
    bundle = sub.add_parser("bundle", help="export a verified package and its CAS assets")
    bundle.add_argument("package", type=Path)
    bundle.add_argument("--data-dir", type=Path, required=True)
    bundle.add_argument("--bundle-dir", type=Path, required=True)
    bundle.add_argument("--adapter-registrations", type=Path, help="JSON array of bindings")
    install = sub.add_parser("import-bundle", help="install a verified offline bundle")
    install.add_argument("bundle_dir", type=Path)
    install.add_argument("--data-dir", type=Path, required=True)
    install.add_argument("--packages-dir", type=Path, required=True)
    install.add_argument("--base-model-config", type=Path, help="JSON model registration")
    return parser


def _distill(args):
    if args.rows or args.teacher_provider is not None or args.teacher_model is not None:
        validate_teacher_provenance(args.teacher_provider, args.teacher_model)
    if args.candidates:
        candidates = load_training_jsonl(args.candidates)
    else:
        if not args.endpoint_url:
            raise ValueError("--rows requires --endpoint-url")
        key = os.environ[args.api_key_env] if args.api_key_env else None
        with args.rows.open(encoding="utf-8") as stream:
            candidates = synthesize_candidates(args.package, (_json_value(s) for s in stream if s.strip()),
                                               args.teacher_provider, args.teacher_model, args.endpoint_url,
                                               step_id=args.step, api_key=key)
    config = select_step(args.package, args.step)
    return train_lora_adapter(candidates, config.model_dump(), args.output_dir, args.data_dir,
                              objective=args.objective, rank=args.rank, dimension=args.dimension, steps=args.steps,
                              seed=args.seed, assertion_script=args.assertion_script,
                              base_model_name_or_path=args.base_model_name_or_path)


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
        if args.command == "build":
            result = compile_or_validate_package(args.package, args.sample, args.update_model_slot)
        elif args.command == "distill":
            with redirect_stdout(sys.stderr):
                result = _distill(args)
        elif args.command == "bundle":
            bindings = _json_value(args.adapter_registrations.read_bytes()) if args.adapter_registrations else []
            if not isinstance(bindings, list):
                raise ValueError("expected an array of adapter registrations")
            result = export_offline_bundle(args.package, args.data_dir, args.bundle_dir, bindings)
        else:
            base = _json_value(args.base_model_config.read_bytes()) if args.base_model_config else None
            result = import_offline_bundle(args.bundle_dir, args.data_dir, args.packages_dir, base)
    except Exception as exc:
        print(json.dumps(dict(error=type(exc).__name__, message=str(exc)), ensure_ascii=True))
        return 1
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
