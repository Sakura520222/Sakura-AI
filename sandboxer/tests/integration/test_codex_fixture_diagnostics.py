"""Test that all native diagnostics serialize only controlled metadata."""

import json

from sandboxer.tests.integration.codex_fixture_diagnostics import (
    NativeFixtureDiagnostics,
)


def test_native_diagnostics_omit_request_error_and_catalog_values(tmp_path):
    diagnostics = NativeFixtureDiagnostics()
    secret = "synthetic-opaque-sensitive-value"
    diagnostics.rpc("turn/start")
    diagnostics.rpc(secret)
    diagnostics.record_body(
        {
            "input": [{"role": secret, "content": [{"url": secret}], secret: secret}],
            "model": secret,
            "tools": [{"name": secret}],
            "max_output_tokens": 123,
            secret: secret,
        },
        "fixture-model",
    )
    diagnostics.record_error(
        {
            "message": secret,
            "additionalDetails": secret,
            "codexErrorInfo": {
                "responseStreamConnectionFailed": {
                    "httpStatusCode": 400,
                    "body": secret,
                }
            },
            "code": -32600,
        }
    )
    diagnostics.reject_socket(
        detail="managed native Responses envelope is not admitted"
    )
    path = tmp_path / "bounded.json"
    diagnostics.save_socket_snapshot(path)
    diagnostics.merge_socket_snapshot(path)
    captured = json.dumps(diagnostics.report())
    assert secret not in captured and secret not in path.read_text(encoding="ascii")
    assert diagnostics.native_error == {
        "category": "responseStreamConnectionFailed",
        "rpc_code": -32600,
        "http_status": 400,
    }
    assert diagnostics.shape["unknown_body_keys"] == 1
    assert diagnostics.shape["unknown_message_keys"] == 1
    assert diagnostics.shape["body_keys"] == [
        "input",
        "max_output_tokens",
        "model",
        "tools",
    ]
    assert diagnostics.report()["socket_failure"] == "native_envelope_rejected"


def test_unclassified_errors_and_snapshot_keys_fail_closed(tmp_path):
    diagnostics = NativeFixtureDiagnostics()
    diagnostics.record_error(
        {"codexErrorInfo": {"unknown_secret": {"httpStatusCode": 777}}}
    )
    path = tmp_path / "bounded.json"
    path.write_text(
        json.dumps(
            {
                "counts": {"provider_socket_read": 7, "unknown_secret": 10},
                "socket_failure": "unknown_secret",
                "shape": {
                    "body_keys": ["input", "unknown_secret"],
                    "unknown_body_keys": 1,
                    "message_keys": ["content", "unknown_secret"],
                    "unknown_message_keys": 1,
                    "message_count": 1,
                    "offered_tool_count": 0,
                    "model_matches": False,
                },
            }
        ),
        encoding="ascii",
    )
    diagnostics.merge_socket_snapshot(path)
    report = diagnostics.report()
    assert "unknown_secret" not in json.dumps(report)
    assert report["native_error"] == {
        "category": "unclassified",
        "rpc_code": None,
        "http_status": None,
    }
    assert report["socket_failure"] is None
    assert report["counts"]["provider_socket_read"] == 7
