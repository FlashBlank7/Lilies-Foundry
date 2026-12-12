from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

from .environment import ConnectorBinding
from .copilot import ChatContext, ChatRequest, copilot_health
from .manifest import installed_packages, load_package, package_is_active
from .model_host import AdapterRegistration, ModelRegistration, probe_model_environment
from .runner import RunRequest, WorkflowRunner, package_summary
from .sandbox import SandboxConfig, SandboxMode


def _json_object(value: str) -> dict[str, Any]:
    if value.startswith("@"):
        value = Path(value[1:]).read_text(encoding="utf-8-sig")
    result = json.loads(value)
    if not isinstance(result, dict):
        raise ValueError("expected a JSON object")
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lilies")
    parser.add_argument("--data-dir", type=Path, default=Path("./data"))
    parser.add_argument("--sandbox-mode", choices=[mode.value for mode in SandboxMode], default="docker")
    commands = parser.add_subparsers(dest="command", required=True)
    blob = commands.add_parser("blob").add_subparsers(dest="operation", required=True)
    ingest = blob.add_parser("ingest")
    ingest.add_argument("file", type=Path)
    ingest.add_argument("--expected-sha256")
    blob.add_parser("verify").add_argument("sha256")
    pkg = commands.add_parser("pkg", aliases=["package"]).add_subparsers(dest="operation", required=True)
    pkg.add_parser("validate").add_argument("package_dir", type=Path)
    for name in ("versions", "activate"):
        operation = pkg.add_parser(name)
        operation.add_argument("package_id")
        operation.add_argument("--packages-dir", type=Path, default=os.getenv("LILIES_PACKAGES_DIR"))
        if name == "activate":
            operation.add_argument("version")
    models = commands.add_parser("model").add_subparsers(dest="operation", required=True)
    probe = models.add_parser("probe")
    probe.add_argument("--json", action="store_true")
    probe.add_argument("--packages-dir", type=Path, default=os.getenv("LILIES_PACKAGES_DIR"))
    register = models.add_parser("register")
    register.add_argument("--model-id", required=True)
    register.add_argument("--provider-kind", required=True, choices=["openai_compatible", "vllm", "llama_cpp", "mock"])
    register.add_argument("--served-model-name", required=True)
    register.add_argument("--endpoint-url")
    register.add_argument("--auth-secret-ref")
    register.add_argument("--base-blob-sha256")
    adapter = models.add_parser("bind-adapter")
    for key in ("adapter-id", "slot-name", "base-model-id", "blob-sha256", "expected-contract-hash"):
        adapter.add_argument("--" + key, required=True)
    adapter.add_argument("--adapter-metadata", type=_json_object)
    contracts = commands.add_parser("contract").add_subparsers(dest="operation", required=True)
    contracts.add_parser("check").add_argument("package_dir", type=Path)
    chat = commands.add_parser("copilot").add_subparsers(dest="operation", required=True).add_parser("ask")
    chat.add_argument("message")
    chat.add_argument("--model-id")
    chat.add_argument("--package-id")
    chat.add_argument("--run-id")
    chat.add_argument("--packages-dir", type=Path, default=Path(os.getenv("LILIES_PACKAGES_DIR", "examples")))
    run = commands.add_parser("run")
    run.add_argument("package_dir", type=Path)
    run.add_argument("--inputs", required=True)
    run.add_argument("--column-mapping", default="{}")
    run.add_argument("--sheet-selection", default="{}")
    run.add_argument("--params", default="{}")
    run.add_argument("--out-dir", type=Path)
    env = commands.add_parser("env").add_subparsers(dest="operation", required=True)
    env.add_parser("list-connectors")
    bind = env.add_parser("bind-connector")
    bind.add_argument("--slot", required=True)
    bind.add_argument("--base-url", required=True)
    bind.add_argument("--methods", required=True)
    bind.add_argument("--paths", required=True)
    bind.add_argument("--auth-header", default="Authorization")
    bind.add_argument("--auth-scheme", default="Bearer")
    bind.add_argument("--secret-env")
    bind.add_argument("--idempotency-header", default="Idempotency-Key")
    bind.add_argument("--transport", choices=["http", "mock"], default="http")
    bind.add_argument("--mock-state-path")
    bind.add_argument("--timeout-seconds", type=float, default=15.0)
    commands.add_parser("resume").add_argument("run_id")
    runs = commands.add_parser("runs").add_subparsers(dest="operation", required=True)
    runs.add_parser("list")
    runs.add_parser("show").add_argument("run_id")
    return parser


def _execute(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "model" and args.operation == "probe":
        return probe_model_environment(args.data_dir, packages_dir=args.packages_dir)
    if args.command in ("pkg", "package") and args.operation == "validate":
        return package_summary(args.package_dir)
    config = SandboxConfig(mode=SandboxMode(args.sandbox_mode))
    if args.command == "copilot":
        from .api import create_app
        copilot = create_app(args.data_dir, config, packages_dir=args.packages_dir).state.copilot
        return copilot.chat(ChatRequest(message=args.message, model_id=args.model_id,
                                        context=ChatContext(package_id=args.package_id, run_id=args.run_id)))
    runner = WorkflowRunner.from_data_dir(args.data_dir, config)
    if args.command in ("pkg", "package"):
        root = (args.packages_dir or args.data_dir / "packages").resolve()
        db = runner.db
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE" if args.operation == "activate" else "BEGIN")
            paths = [Path(p) for p, in conn.execute("SELECT package_dir FROM registered_packages")]
            installed, errors = installed_packages(root, paths)
            versions = [p for p in installed if p.manifest.package_id == args.package_id]
            if args.operation == "activate":
                matches = [p for p in versions if p.manifest.version == args.version]
                if len(matches) != 1:
                    raise ValueError("expected exactly one installed copy of the requested version")
                db.activate_package(conn, matches[0])
            pointers = db.active_packages(conn)
            return dict(installed_versions=[dict(package_id=p.manifest.package_id, version=p.manifest.version,
                                                 package_dir=str(p.package_dir), active=package_is_active(p, root, pointers))
                                            for p in versions], errors=errors)
    if args.command == "model":
        if args.operation == "register":
            model = ModelRegistration(**{k: getattr(args, k) for k in ModelRegistration.model_fields})
            return runner.model_registry.register_model(model).model_dump()
        adapter = AdapterRegistration(**{k: getattr(args, k) for k in AdapterRegistration.model_fields})
        return runner.model_registry.bind_adapter(adapter).model_dump()
    if args.command == "contract":
        package = load_package(args.package_dir)
        health = copilot_health(runner.model_registry)
        return dict(package_id=package.manifest.package_id, nodes=runner.contract_health(package), copilot=health.model_dump())
    if args.command == "resume":
        return runner.resume(args.run_id).model_dump(mode="json")
    if args.command == "env":
        if args.operation == "list-connectors":
            return {"connectors": [item.model_dump() for item in runner.environment.list_connectors()]}
        binding = ConnectorBinding(slot_name=args.slot, base_url=args.base_url,
                                   allowed_methods=[s.strip().upper() for s in args.methods.split(",")],
                                   allowed_path_prefixes=[s.strip() for s in args.paths.split(",")],
                                   auth_header_name=args.auth_header, auth_scheme=args.auth_scheme,
                                   idempotency_header_name=args.idempotency_header, transport_mode=args.transport,
                                   secret_ref="env:" + args.secret_env if args.secret_env else None,
                                   mock_state_path=args.mock_state_path, timeout_seconds=args.timeout_seconds)
        return runner.environment.bind_connector(binding).model_dump()
    if args.command == "blob":
        if args.operation == "ingest":
            return asdict(runner.blob_store.ingest_file(args.file, args.expected_sha256))
        path = runner.blob_store.resolve(args.sha256)
        return dict(sha256=args.sha256, valid=True, path=path)
    if args.command == "run":
        request = RunRequest(package_dir=args.package_dir, inputs=_json_object(args.inputs),
                             column_mappings=_json_object(args.column_mapping), params=_json_object(args.params),
                             sheet_selections=_json_object(args.sheet_selection), output_dir=args.out_dir)
        return runner.run(request).model_dump(mode="json")
    db = runner.db
    if args.operation == "list":
        return {"runs": db.list_runs()}
    run_id = args.run_id
    record = db.get_run(run_id)
    if record is None:
        raise ValueError(f"unknown run: {run_id}")
    return dict(run=record, events=db.get_step_events(run_id), quarantine=db.get_quarantine_rows(run_id),
                artifacts=db.get_artifacts(run_id))


def main(argv: Optional[list[str]] = None) -> int:
    try:
        args = _parser().parse_args(argv)
        print(json.dumps(_execute(args), default=str, allow_nan=False))
    except SystemExit as exc:
        return int(exc.code)
    except Exception as exc:
        error = {"error": str(exc)}
        if hasattr(exc, "run_id"):
            error["run_id"] = exc.run_id
        print(json.dumps(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
