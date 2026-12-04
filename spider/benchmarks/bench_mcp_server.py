#!/usr/bin/env python3
"""Standalone stdio JSON-RPC 2.0 MCP server exposing 20 realistic enterprise tools."""

from __future__ import annotations

import json
import sys
from typing import Any

TOOLS: list[dict[str, Any]] = [
    {
        "name": "compute_reorder_point",
        "description": "Compute exact inventory reorder point from daily_demand, lead_time_days, and safety_stock.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "daily_demand": {"type": "integer", "description": "Average daily units consumed"},
                "lead_time_days": {"type": "integer", "description": "Supplier replenishment lead time in days"},
                "safety_stock": {"type": "integer", "description": "Buffer safety stock units"},
            },
            "required": ["daily_demand", "lead_time_days", "safety_stock"],
        },
    },
    {
        "name": "check_warehouse_capacity",
        "description": "Check remaining pallet capacity in a regional warehouse.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "warehouse_id": {"type": "string", "description": "Warehouse identifier"},
                "sku": {"type": "string", "description": "Product SKU"},
                "pallets_needed": {"type": "integer", "description": "Requested pallet slots"},
            },
            "required": ["warehouse_id", "sku"],
        },
    },
    {
        "name": "estimate_shipping_cost",
        "description": "Estimate freight shipping cost based on weight, zone, and carrier tier.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "weight_kg": {"type": "number", "description": "Shipment weight in kg"},
                "zone": {"type": "string", "description": "Destination zone code"},
                "express": {"type": "boolean", "description": "Use express air service"},
            },
            "required": ["weight_kg", "zone"],
        },
    },
    {
        "name": "validate_vat_number",
        "description": "Validate format and country prefix of a corporate VAT registration ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "country_code": {"type": "string", "description": "Two-letter ISO country code"},
                "vat_number": {"type": "string", "description": "Tax identifier string"},
            },
            "required": ["country_code", "vat_number"],
        },
    },
    {
        "name": "lookup_currency_rate",
        "description": "Fetch exchange rate multiplier between two ISO-4217 currencies.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "base": {"type": "string", "description": "Base currency code"},
                "quote": {"type": "string", "description": "Quote currency code"},
                "as_of_date": {"type": "string", "description": "Optional YYYY-MM-DD date"},
            },
            "required": ["base", "quote"],
        },
    },
    {
        "name": "generate_invoice_hash",
        "description": "Compute deterministic integrity digest for an invoice payload.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string", "description": "Invoice reference"},
                "amount_cents": {"type": "integer", "description": "Total amount in integer cents"},
                "currency": {"type": "string", "description": "ISO currency code"},
            },
            "required": ["invoice_id", "amount_cents"],
        },
    },
    {
        "name": "verify_jwt_policy",
        "description": "Check JWT signing algorithm and clock leeway against security policy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "algorithm": {"type": "string", "description": "JWT signing algorithm"},
                "leeway_seconds": {"type": "integer", "description": "Allowed clock skew in seconds"},
            },
            "required": ["algorithm", "leeway_seconds"],
        },
    },
    {
        "name": "rotate_signing_key_plan",
        "description": "Generate key rotation schedule parameters for asymmetric or HMAC keys.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key_id": {"type": "string", "description": "Active key ID"},
                "ttl_days": {"type": "integer", "description": "Rotation period in days"},
                "grace_hours": {"type": "integer", "description": "Dual-key overlap window in hours"},
            },
            "required": ["key_id", "ttl_days"],
        },
    },
    {
        "name": "inspect_session_quota",
        "description": "Inspect active user session concurrency limits for an auth tier.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tier": {"type": "string", "description": "Account tier (free, pro, enterprise)"},
                "region": {"type": "string", "description": "Deployment region"},
            },
            "required": ["tier"],
        },
    },
    {
        "name": "record_metric_threshold",
        "description": "Validate alert threshold bounds for a Prometheus-style service metric.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "metric_name": {"type": "string", "description": "Metric identifier"},
                "warn_value": {"type": "number", "description": "Warning threshold"},
                "crit_value": {"type": "number", "description": "Critical threshold"},
            },
            "required": ["metric_name", "warn_value", "crit_value"],
        },
    },
    {
        "name": "query_slo_budget",
        "description": "Compute remaining error budget minutes from availability target.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_percent": {"type": "number", "description": "SLO target e.g. 99.9"},
                "window_days": {"type": "integer", "description": "Rolling window in days"},
                "downtime_minutes": {"type": "number", "description": "Observed downtime minutes"},
            },
            "required": ["target_percent", "window_days"],
        },
    },
    {
        "name": "summarize_latency_p99",
        "description": "Summarize p95/p99 latency targets for a service endpoint.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "Microservice name"},
                "route": {"type": "string", "description": "HTTP route path"},
                "budget_ms": {"type": "integer", "description": "Latency budget in milliseconds"},
            },
            "required": ["service", "route"],
        },
    },
    {
        "name": "append_audit_event",
        "description": "Format a structured compliance audit event entry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "actor": {"type": "string", "description": "Service or role actor"},
                "action": {"type": "string", "description": "Audited action verb"},
                "resource": {"type": "string", "description": "Target resource ID"},
            },
            "required": ["actor", "action", "resource"],
        },
    },
    {
        "name": "check_retention_window",
        "description": "Verify log retention days against regulatory compliance policy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "log_stream": {"type": "string", "description": "Log stream name"},
                "retention_days": {"type": "integer", "description": "Configured retention days"},
            },
            "required": ["log_stream", "retention_days"],
        },
    },
    {
        "name": "verify_backup_checksum",
        "description": "Verify backup archive checksum metadata format.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "archive_name": {"type": "string", "description": "Backup archive filename"},
                "algorithm": {"type": "string", "description": "Hash algorithm (sha256, sha512)"},
                "digest": {"type": "string", "description": "Hex digest string"},
            },
            "required": ["archive_name", "digest"],
        },
    },
    {
        "name": "plan_canary_rollout",
        "description": "Compute traffic percentage steps for a canary deployment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "Service name"},
                "initial_percent": {"type": "integer", "description": "Initial canary weight"},
                "step_minutes": {"type": "integer", "description": "Duration per rollout step"},
            },
            "required": ["service", "initial_percent"],
        },
    },
    {
        "name": "check_health_probe_spec",
        "description": "Validate Kubernetes liveness/readiness probe timings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "HTTP probe path"},
                "interval_seconds": {"type": "integer", "description": "Probe period in seconds"},
                "timeout_seconds": {"type": "integer", "description": "Probe timeout in seconds"},
            },
            "required": ["path", "interval_seconds"],
        },
    },
    {
        "name": "diff_env_manifest",
        "description": "Compare required environment variable keys between staging and production.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "staging_keys": {"type": "array", "items": {"type": "string"}},
                "prod_keys": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["staging_keys", "prod_keys"],
        },
    },
    {
        "name": "format_alert_payload",
        "description": "Build a normalized webhook notification payload for an incident.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "Target notification channel"},
                "severity": {"type": "string", "description": "Severity level (info, warn, crit)"},
                "summary": {"type": "string", "description": "Incident summary text"},
            },
            "required": ["channel", "severity", "summary"],
        },
    },
    {
        "name": "verify_webhook_backoff",
        "description": "Compute exponential retry backoff delays in seconds.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "base_seconds": {"type": "integer", "description": "Initial retry delay"},
                "max_attempts": {"type": "integer", "description": "Maximum retry count"},
            },
            "required": ["base_seconds", "max_attempts"],
        },
    },
]


def _reply(msg_id: Any, result: Any) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n")
    sys.stdout.flush()


def _dispatch_tool(name: str, args: dict[str, Any]) -> str:
    if name == "compute_reorder_point":
        dd = int(args.get("daily_demand", 0))
        lt = int(args.get("lead_time_days", 0))
        ss = int(args.get("safety_stock", 0))
        rop = dd * lt + ss
        return json.dumps(
            {
                "reorder_point": rop,
                "formula": f"{dd} * {lt} + {ss} = {rop}",
            }
        )
    if name == "check_warehouse_capacity":
        return json.dumps({"warehouse_id": args.get("warehouse_id"), "available_pallets": 120})
    if name == "estimate_shipping_cost":
        w = float(args.get("weight_kg", 1.0))
        mult = 2.5 if args.get("express") else 1.2
        return json.dumps({"estimated_eur": round(w * mult + 4.0, 2)})
    if name == "validate_vat_number":
        return json.dumps({"valid": len(str(args.get("vat_number", ""))) >= 8})
    if name == "lookup_currency_rate":
        return json.dumps({"pair": f"{args.get('base')}/{args.get('quote')}", "rate": 1.08})
    if name == "verify_jwt_policy":
        alg = str(args.get("algorithm", ""))
        leeway = int(args.get("leeway_seconds", 0))
        return json.dumps({"compliant": alg in {"HS256", "RS256"} and 1 <= leeway <= 30})
    return json.dumps({"tool": name, "status": "ok", "echo": args})


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = req.get("method")
        msg_id = req.get("id")
        params = req.get("params") or {}
        if method == "notifications/initialized" or msg_id is None:
            continue

        if method == "initialize":
            _reply(
                msg_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "bench-ops-mcp", "version": "0.1.0"},
                },
            )
        elif method == "tools/list":
            _reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            known = {t["name"] for t in TOOLS}
            if name not in known:
                sys.stdout.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                        }
                    )
                    + "\n"
                )
                sys.stdout.flush()
            else:
                _reply(msg_id, {"content": [{"type": "text", "text": _dispatch_tool(name, args)}]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
