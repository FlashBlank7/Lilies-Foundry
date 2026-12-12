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
from .templates import TEMPLATES, scaffold_package
from .distill import (export_hf_distill_bundle, ingest_hf_distill_result, load_training_jsonl,
                      distill_package, synthesize_candidates,
                      validate_teacher_provenance)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _parser():
    parser = _Parser(prog="python -m foundry.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="从模板创建工作流项目")
    init.add_argument("target_dir", type=Path)
    init.add_argument("--template", required=True, choices=TEMPLATES)
    init.add_argument("--package-id")
    init.add_argument("--name")
    studio = sub.add_parser("studio", help="启动工厂开发控制台")
    studio.add_argument("--workspace", type=Path, default=Path.cwd())
    studio.add_argument("--lock-workspace", action="store_true")
    studio.add_argument("--host", default="127.0.0.1")
    studio.add_argument("--port", type=int, default=8765)
    studio.add_argument("--access-token")
    studio.add_argument("--source-data-dir", type=Path)
    studio.add_argument("--no-browser", action="store_true")
    build = sub.add_parser("build", help="validate a package and optionally pin a declared model slot")
    build.add_argument("package", type=Path)
    build.add_argument("--sample", type=Path)
    build.add_argument("--update-model-slot", nargs=2, metavar=("SLOT", "SHA256"),
                       help="pin a declared asset or a workflow LLM slot to its primary CAS digest")
    train = sub.add_parser("distill", help="filter candidates and train a CPU projection adapter")
    train.add_argument("package", type=Path)
    train.add_argument("--step")
    source = train.add_mutually_exclusive_group(required=True)
    source.add_argument("--candidates", type=Path, help="JSONL with per-record teacher provenance")
    source.add_argument("--rows", type=Path, help="JSONL of input objects for a teacher endpoint")
    source.add_argument("--result", type=Path, help="verify a trained PEFT result instead of training a projection")
    train.add_argument("--base-model-dir", type=Path, help="base config for PEFT to GGUF conversion")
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
    install.add_argument("--no-activate", action="store_true", help="stage this version without selecting it")
    export = sub.add_parser("export-hf-distill-bundle", help="prepare a transformer training bundle")
    export.add_argument("package", type=Path)
    export.add_argument("--step")
    export.add_argument("--train-rows", type=Path, required=True)
    export.add_argument("--eval-rows", type=Path, required=True)
    export.add_argument("--assertion-script", type=Path, required=True)
    export.add_argument("--out", type=Path, required=True)
    ingest = sub.add_parser("ingest-hf-distill-result", help="verify and ingest transformer training artifacts")
    ingest.add_argument("package", type=Path)
    ingest.add_argument("result", type=Path)
    ingest.add_argument("--step")
    ingest.add_argument("--adapter-choice", choices=("sft", "dpo", "orpo"), default="dpo")
    ingest.add_argument("--assertion-script", type=Path, required=True)
    ingest.add_argument("--data-dir", type=Path, required=True)
    ingest.add_argument("--output-dir", type=Path, required=True)
    ingest.add_argument("--base-model-dir", type=Path, help="base config directory for GGUF export")
    ingest.add_argument("--update-slot", help="create or update the selected LLM slot pin on the package copy")
    return parser


def _distill(args):
    if args.result:
        return distill_package(args.package, None, args.output_dir, args.data_dir, step_id=args.step,
                               base_model_dir=args.base_model_dir, result_archive_or_dir=args.result,
                               assertion_script=args.assertion_script, objective=args.objective)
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
    return distill_package(args.package, candidates, args.output_dir, args.data_dir, step_id=args.step,
                              base_model_dir=args.base_model_dir, objective=args.objective, rank=args.rank, dimension=args.dimension, steps=args.steps,
                              seed=args.seed, assertion_script=args.assertion_script,
                              base_model_name_or_path=args.base_model_name_or_path)


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
        if args.command == "init":
            result = scaffold_package(args.target_dir, args.template, args.package_id, args.name)
        elif args.command == "studio":
            import uvicorn
            from .studio import create_studio_app

            app = create_studio_app(args.workspace, host=args.host, lock_workspace=args.lock_workspace,
                                    access_token=args.access_token, source_data_dir=args.source_data_dir)
            if not args.no_browser:
                import webbrowser
                from threading import Timer

                host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
                if ":" in host:
                    host = f"[{host}]"
                Timer(1, webbrowser.open, args=[f"http://{host}:{args.port}/studio/"]).start()
            uvicorn.run(app, host=args.host, port=args.port, workers=1, proxy_headers=False)
            return 0
        elif args.command == "build":
            result = compile_or_validate_package(args.package, args.sample, args.update_model_slot)
        elif args.command == "distill":
            with redirect_stdout(sys.stderr):
                result = _distill(args)
        elif args.command == "export-hf-distill-bundle":
            bundle = export_hf_distill_bundle(args.package, args.train_rows, args.eval_rows,
                                             args.assertion_script, args.out, step_id=args.step)
            result = {key: bundle[key] for key in ("bundle_sha256", "expected_contract_hash")}
        elif args.command == "ingest-hf-distill-result":
            result = ingest_hf_distill_result(args.package, args.result, args.assertion_script, args.data_dir,
                                              args.output_dir, adapter_choice=args.adapter_choice,
                                              step_id=args.step, update_slot=args.update_slot,
                                              base_model_dir=args.base_model_dir)
        elif args.command == "bundle":
            bindings = _json_value(args.adapter_registrations.read_bytes()) if args.adapter_registrations else []
            if not isinstance(bindings, list):
                raise ValueError("expected an array of adapter registrations")
            result = export_offline_bundle(args.package, args.data_dir, args.bundle_dir, bindings)
        else:
            base = _json_value(args.base_model_config.read_bytes()) if args.base_model_config else None
            result = import_offline_bundle(args.bundle_dir, args.data_dir, args.packages_dir, base,
                                          activate=not args.no_activate)
    except Exception as exc:
        print(json.dumps(dict(error=type(exc).__name__, message=str(exc)), ensure_ascii=True))
        return 1
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
