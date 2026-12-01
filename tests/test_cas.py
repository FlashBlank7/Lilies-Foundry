from __future__ import annotations

import hashlib
import stat
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from lilies import (
    BlobIntegrityError, BlobNotFoundError, BlobStore, canonical_contract_hash, validate_sha256,
)


def test_file_and_bytes_share_readonly_blob(tmp_path):
    store = BlobStore(tmp_path)
    data = bytes(range(256)) * 8193
    source = tmp_path / "sample"
    source.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    record = store.ingest_file(source, digest)
    assert (record.sha256, record.size_bytes, record.existed) == (digest, len(data), False)
    path = tmp_path / "blobs" / "sha256" / digest
    assert record.path == store.resolve(digest) == path
    assert store.exists(digest) and path.read_bytes() == data
    before = path.stat()
    assert not before.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    second = store.ingest_bytes(data, digest)
    after = path.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert second.existed and store.list_blobs() == [second]


def test_concurrent_publication(tmp_path):
    store = BlobStore(tmp_path)
    start = threading.Barrier(8)
    data = b"content" * 300000

    def ingest(_):
        start.wait(timeout=10)
        return store.ingest_bytes(data)

    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(ingest, range(8)))
    assert sum(not record.existed for record in records) == 1
    assert list(records[0].path.parent.iterdir()) == [store.resolve(records[0].sha256)]
    assert not records[0].path.stat().st_mode & stat.S_IWUSR


def test_reingest_repairs_writable_blob_in_place(tmp_path):
    store = BlobStore(tmp_path)
    record = store.ingest_bytes(b"content")
    record.path.chmod(0o644)
    before = record.path.stat()
    assert before.st_mode & stat.S_IWUSR
    with pytest.raises(BlobIntegrityError, match="^Blob file is writable; expected read-only$"):
        store.resolve(record.sha256, verify=True)
    reused = store.ingest_bytes(b"content", record.sha256)
    after = reused.path.stat()
    assert reused.existed and reused.path == record.path
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert stat.S_IMODE(after.st_mode) == 0o444


def test_mismatched_digest_and_missing_blob(tmp_path):
    store = BlobStore(tmp_path)
    missing = "a" * 64
    source = tmp_path / "sample"
    source.write_bytes(b"test")
    with pytest.raises(BlobIntegrityError):
        store.ingest_file(source, missing)
    with pytest.raises(BlobIntegrityError):
        store.ingest_bytes(b"", missing)
    assert list(store.directory.iterdir()) == []
    assert not store.exists(missing)
    with pytest.raises(BlobNotFoundError):
        store.resolve(missing, verify=False)


def test_corruption_is_detected_without_replacement(tmp_path):
    store = BlobStore(tmp_path)
    record = store.ingest_bytes(b"first")
    record.path.chmod(0o600)
    record.path.write_bytes(b"other")
    assert store.resolve(record.sha256, verify=False) == record.path
    with pytest.raises(BlobIntegrityError):
        store.resolve(record.sha256)
    with pytest.raises(BlobIntegrityError):
        store.ingest_bytes(b"first")
    assert record.path.read_bytes() == b"other"
    assert record.path.stat().st_mode & stat.S_IWUSR


@pytest.mark.parametrize("value", ["F" * 64, "f" * 63, "f" * 65, "a" * 64 + "\n", "../data", None])
def test_digest_requires_exact_lowercase_hex(value):
    with pytest.raises(ValueError):
        validate_sha256(value)


def test_hash_matches_public_utf8_contract():
    schema = {"type": "object"}
    policy = {"params": {"b": 1, "a": 0}, "id": "策略", "template_version": 1}
    alpha = {"parameters_schema": schema, "description": "", "name": "a"}
    beta = dict(alpha, name="b")
    canonical = (
        '{"context_policy":{"id":"策略","params":{"a":0,"b":1},"template_version":1},'
        '"output_schema":{"type":"object"},"tool_contracts":['
        '{"description":"","name":"a","parameters_schema":{"type":"object"}},'
        '{"description":"","name":"b","parameters_schema":{"type":"object"}}]}'
    )
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert canonical_contract_hash(policy, [beta, dict(alpha, credential="secret", url="private")], schema) == expected
    assert canonical_contract_hash(dict(policy, params={"a": 0, "b": 1}), [alpha, beta], schema) == expected
    assert canonical_contract_hash(dict(policy, template_version=2), [alpha, beta], schema) != expected
    assert canonical_contract_hash(dict(policy, params={}), [alpha, beta], schema) != expected
    assert canonical_contract_hash(policy, [alpha, beta], {}) != expected
    assert canonical_contract_hash(policy, [dict(alpha, description="changed"), beta], schema) != expected


@pytest.mark.parametrize("changes", [{"id": 2}, {"template_version": True}, {"template_version": "1"}, {"params": []}])
def test_invalid_context_policy(changes):
    with pytest.raises(ValueError):
        canonical_contract_hash(dict({"id": "p", "template_version": 1, "params": {}}, **changes), [], {})


@pytest.mark.parametrize("key", [
    "X-Backend", "x-BACKEND-route", "Credentials", "secret", "SECRETS", "Api_Key",
    "TOKEN", "password", "Authorization", "private_URL", "backend_url", "endpoint_url", "base_url",
    "client_secret", "serviceCredentialId", "x-private-route", "X-Auth-Mode", "x-secret-id", "clientApiKey",
    "access_token", "refresh_token", "accessToken", "refreshToken", "id-token", "bearerToken", "privateUrl",
    "auth_token", "authToken", "auth-token", "client-passwd", "urlForPrivateService",
    "private_key", "internal_url", "vaultRef", "x-public",
])
def test_hash_excludes_nested_private_tool_metadata(key):
    policy = {"id": "p", "template_version": 1, "params": {}}
    branch = {"type": "string"}
    tool = {"name": "a", "description": "", "parameters_schema": {"properties": {"value": {"anyOf": [branch]}}}}
    expected = canonical_contract_hash(policy, [tool], {})
    for value in ("first", "rotated"):
        branch[key] = {"value": value}
        assert canonical_contract_hash(policy, [tool], {}) == expected
        assert branch[key] == {"value": value}
    branch["description"] = "new public description"
    assert canonical_contract_hash(policy, [tool], {}) != expected


@pytest.mark.parametrize("keyword", ["properties", "$defs", "definitions", "patternProperties", "dependentSchemas"])
def test_public_subschema_type_affects_hash(keyword):
    policy = {"id": "p", "template_version": 1, "params": {}}
    token = {"type": "string", "client_secret": "first"}
    tool = {"name": "a", "description": "", "parameters_schema": {keyword: {"token": token}}}
    expected = canonical_contract_hash(policy, [tool], {})
    token["client_secret"] = "rotated"
    assert canonical_contract_hash(policy, [tool], {}) == expected
    token["type"] = "integer"
    assert canonical_contract_hash(policy, [tool], {}) != expected


@pytest.mark.parametrize("keyword", [
    "contains", "propertyNames", "additionalItems", "unevaluatedItems", "unevaluatedProperties", "contentSchema",
    "$customSubschema",
])
def test_hash_normalizes_public_subschema(keyword):
    policy = {"id": "p", "template_version": 1, "params": {}}
    branch = {"type": "string"}
    tool = {"name": "a", "description": "", "parameters_schema": {keyword: branch}}
    expected = canonical_contract_hash(policy, [tool], {})
    branch["client_secret"] = "private"
    assert canonical_contract_hash(policy, [tool], {}) == expected
    branch["type"] = "integer"
    assert canonical_contract_hash(policy, [tool], {}) != expected


@pytest.mark.parametrize("keyword", ["dependentRequired", "const", "default", "enum", "examples"])
def test_hash_preserves_keys_in_dependencies_and_literal_values(keyword):
    policy = {"id": "p", "template_version": 1, "params": {}}
    value = {"private_key": ["other"]}
    schema = {keyword: [value] if keyword in ("enum", "examples") else value}
    tool = {"name": "a", "description": "", "parameters_schema": schema}
    expected = canonical_contract_hash(policy, [tool], {})
    value["private_key"].append("required_field")
    assert canonical_contract_hash(policy, [tool], {}) != expected


@pytest.mark.parametrize(("keyword", "value"), [
    ("minContains", 0), ("maxContains", 2), ("readOnly", False), ("writeOnly", True), ("deprecated", False),
    ("$schema", "https://json-schema.org/draft/2020-12/schema"), ("$id", "urn:test"),
    ("$anchor", "item"), ("$dynamicRef", "#item"), ("$dynamicAnchor", "item"),
    ("$recursiveRef", "#"), ("$recursiveAnchor", True), ("$comment", "revision"),
    ("contentEncoding", "base64"), ("contentMediaType", "text/plain"),
])
def test_public_literal_keyword_affects_hash(keyword, value):
    policy = {"id": "p", "template_version": 1, "params": {}}
    tool = {"name": "a", "description": "", "parameters_schema": {}}
    original = canonical_contract_hash(policy, [tool], {})
    tool["parameters_schema"][keyword] = value
    assert canonical_contract_hash(policy, [tool], {}) != original


def test_tool_contract_requires_public_fields_and_unique_names():
    policy = {"id": "p", "template_version": 1, "params": {}}
    tool = {"name": "a", "description": "", "parameters_schema": {}}
    with pytest.raises(ValueError, match="parameters_schema"):
        canonical_contract_hash(policy, [{"name": "a"}], {})
    with pytest.raises(ValueError, match="duplicate"):
        canonical_contract_hash(policy, [tool, tool], {})


def test_vocabulary_uri_and_requirement_affect_hash():
    def digest(uri, required):
        return canonical_contract_hash({"id": "p", "params": {}, "template_version": 1}, [],
                                       {"$vocabulary": {uri: required}})

    assert len({digest("urn:one", True), digest("urn:one", False), digest("urn:two", True)}) == 3


@pytest.mark.parametrize("target", ["tool", "output"])
def test_draft7_dependency_hash_preserves_both_forms(target):
    def digest(schema):
        policy = {"id": "p", "template_version": 1, "params": {}}
        if target == "output":
            return canonical_contract_hash(policy, [], schema)
        return canonical_contract_hash(policy, [{"name": "t", "description": "", "parameters_schema": schema}], {})

    branch = {"properties": {"token": {"type": "integer"}}}
    deps = {"secret": ["api_key"], "payload": branch}
    schema = {"dependencies": deps}
    original = digest(schema)
    branch["properties"]["token"]["private_url"] = "private"
    schema["private_key"] = "private"
    assert digest(schema) == original
    deps["secret"].append("another")
    assert digest(schema) != original
    deps["secret"].pop()
    branch["properties"]["token"]["type"] = "string"
    assert digest(schema) != original
